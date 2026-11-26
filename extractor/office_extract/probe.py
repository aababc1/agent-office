"""office-probe — read a compute site's logs and report project progress. Nothing is installed.

Sources (each optional; whatever exists is used):
  * Nextflow trace.txt   one line per finished task → per-process done/failed, durations, last activity
  * Nextflow work/       .command.begin without .exitcode → tasks in flight right now
  * .nextflow.log        run start/end, "Submitted process", "Error executing process"
  * plan.yaml stage markers   done files/dirs per run/sample (+ mtime = completion time), FAILED logs
  * squeue -u <user>     my Slurm jobs: RUNNING / PENDING and the pending reason
  * sinfo                partition availability: idle vs allocated nodes → "can more be submitted?"

Output: the same pipeline progress model office-emit writes (pipeline/<run>/progress.json + summary.json),
plus `cluster` (squeue/sinfo) and `nextflow` (per-process) blocks, and an ETA per stage from the
completion rate of the last few hours.

  office-probe once --plan plan.yaml --to https://…workers.dev   (OFFICE_TOKEN)   # or --to DATA_DIR
  office-probe loop --plan plan.yaml --every 300 --to …                            # tmux/nohup on the login node
Dependency-free (python3 ≥ 3.8). Login-node friendly: stat() calls and log reads only.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any

from .emit import RunStore, iso, post
from .plan import expand_vars, load_plan, resolved_paths, stages_for_site

RATE_WINDOWS_H = (3, 12, 48)


# ---------------------------------------------------------------- helpers
def _read_lines(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return [l.rstrip("\n") for l in f]
    except OSError:
        return []


def _run(cmd: list[str], timeout: int = 20) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    # a user's SQUEUE_FORMAT / SINFO_FORMAT would clash with our explicit -o/-O ("-O is incompatible with -o"); run with them unset
    env = {k: v for k, v in os.environ.items() if k not in ("SQUEUE_FORMAT", "SQUEUE_FORMAT2", "SINFO_FORMAT", "SINFO_FORMAT2", "SACCT_FORMAT", "SQUEUE_SORT", "SINFO_SORT")}
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env).stdout
    except (subprocess.SubprocessError, OSError):
        return None


def _parse_ts(s: str) -> float | None:
    s = (s or "").strip()
    if re.fullmatch(r"\d{12,14}", s):          # trace.raw = true: epoch milliseconds (ASSEMBLY_kbds.nf runs)
        return int(s) / 1000.0
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s.strip(), fmt).timestamp()
        except ValueError:
            pass
    return None


def _dur(s: str) -> float | None:
    """Nextflow duration like '1h 23m 4s', '4.5s', '850ms' → seconds."""
    if not s or s == "-":
        return None
    if re.fullmatch(r"\d+", s.strip()):          # trace.raw = true: milliseconds
        return int(s) / 1000.0
    total, found = 0.0, False
    for num, unit in re.findall(r"([\d.]+)\s*(ms|[dhms])", s):
        found = True
        total += float(num) * {"d": 86400, "h": 3600, "m": 60, "s": 1, "ms": 0.001}[unit]
    return total if found else None


def _pctnum(s: str) -> float | None:
    s = (s or "").strip().rstrip("%").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _intnum(s: str) -> int | None:
    s = (s or "").strip()
    return int(s) if s.isdigit() else None


def _bytes_gb(s: str) -> float | None:
    """peak_rss: raw bytes ('12759126016') or formatted ('12.7 GB', '850 MB')."""
    s = (s or "").strip()
    if not s or s == "-":
        return None
    m = re.fullmatch(r"([\d.]+)\s*([KMGT]?B)?", s, re.I)
    if not m:
        return None
    x = float(m.group(1)); u = (m.group(2) or "B").upper()
    return round(x / {"B": 1 << 30, "KB": 1 << 20, "MB": 1 << 10, "GB": 1, "TB": 1 / 1024}[u], 2)


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(q * len(v)))]


# ---------------------------------------------------------------- Nextflow
def read_trace(path: str) -> list[dict[str, Any]]:
    lines = _read_lines(path)
    if not lines:
        return []
    header = lines[0].split("\t")
    out = []
    for l in lines[1:]:
        if not l.strip():
            continue
        row = dict(zip(header, l.split("\t")))
        name = row.get("name", "")
        m = re.match(r"^(.*?)\s*\((.*)\)\s*$", name)
        proc = row.get("process") or (m.group(1) if m else name)
        row["_process"] = proc.split(":")[-1]              # strip workflow prefixes
        row["_tag"] = row.get("tag") or (m.group(2) if m else "")
        row["_complete"] = _parse_ts(row.get("complete", "") or "") or _parse_ts(row.get("start", "") or "")
        row["_submit"] = _parse_ts(row.get("submit", "") or "")
        row["_realtime"] = _dur(row.get("realtime", "") or "")
        row["_cpu"] = _pctnum(row.get("%cpu", "")); row["_rssGB"] = _bytes_gb(row.get("peak_rss", "")); row["_cpus"] = _intnum(row.get("cpus", ""))
        row["_status"] = (row.get("status") or "").upper()
        out.append(row)
    return out


def summarize_trace(rows: list[dict[str, Any]]) -> dict[str, Any]:
    procs: dict[str, dict[str, Any]] = {}
    for r in rows:
        p = procs.setdefault(r["_process"], {"done": 0, "failed": 0, "cached": 0, "other": 0, "tags_done": [], "tags_failed": {}, "realtime": [], "cpu": [], "rss": [], "cpus": [], "lastAt": None, "firstAt": None})
        st = r["_status"]
        if st == "COMPLETED":
            p["done"] += 1; p["tags_done"].append(r["_tag"])
            if r["_realtime"] is not None: p["realtime"].append(r["_realtime"])
            if r.get("_cpu") is not None: p["cpu"].append(r["_cpu"])
            if r.get("_rssGB") is not None: p["rss"].append(r["_rssGB"])
            if r.get("_cpus") is not None: p["cpus"].append(r["_cpus"])
        elif st == "CACHED":
            p["cached"] += 1; p["tags_done"].append(r["_tag"])
        elif st in ("FAILED", "ABORTED"):
            p["failed"] += 1; p["tags_failed"][r["_tag"]] = f"{st} exit={r.get('exit', '?')}"
        else:
            p["other"] += 1
        t = r["_complete"]
        if t:
            p["lastAt"] = max(p["lastAt"] or 0, t); p["firstAt"] = min(p["firstAt"] or t, t)
    for p in procs.values():
        rt = p.pop("realtime"); cpu = p.pop("cpu"); rss = p.pop("rss"); cpus = p.pop("cpus")
        p["realtimeS"] = {"n": len(rt), "p50": _pct(rt, .5), "p90": _pct(rt, .9)} if rt else None
        # task CPU efficiency: %cpu (100 = one core busy for the whole task) against the cpus the task was given → threads actually used
        p["taskCpu"] = {"pctP50": _pct(cpu, .5), "cpus": _pct(cpus, .5) if cpus else None, "coresUsedP50": round(_pct(cpu, .5) / 100, 1), "rssGBp50": _pct(rss, .5) if rss else None, "rssGBmax": max(rss) if rss else None} if cpu else None
        p["lastAt"] = iso(p["lastAt"]) if p["lastAt"] else None
        p["firstAt"] = iso(p["firstAt"]) if p["firstAt"] else None
        p["tags_done"] = sorted(set(p["tags_done"]))
    return procs


def inflight_tasks(work_dir: str, limit: int = 2000) -> list[dict[str, Any]]:
    """Nextflow task dirs that began but have no exit code yet. Cheap: two stat() per dir."""
    out = []
    if not work_dir or not os.path.isdir(work_dir):
        return out
    n = 0
    for begin in glob.iglob(os.path.join(work_dir, "??", "*", ".command.begin")):
        n += 1
        if n > limit:
            break
        d = os.path.dirname(begin)
        if os.path.exists(os.path.join(d, ".exitcode")):
            continue
        try:
            started = os.path.getmtime(begin)
        except OSError:
            continue
        proc, tag = "", ""
        for l in _read_lines(os.path.join(d, ".command.run"))[:40]:
            m = re.search(r"NEXTFLOW TASK:\s*(.+)$", l) or re.match(r"^###\s*name:\s*'?(.+?)'?\s*$", l)   # old `# NEXTFLOW TASK: x (tag)` / new `### name: 'x (tag)'` header
            if m:
                nm = m.group(1).strip(); mm = re.match(r"^(.*?)\s*\((.*)\)$", nm)
                proc = (mm.group(1) if mm else nm).split(":")[-1]; tag = mm.group(2) if mm else ""
                break
        out.append({"process": proc, "tag": tag, "startedAt": iso(started), "runningS": int(time.time() - started), "dir": os.path.relpath(d, work_dir)})
    out.sort(key=lambda x: x["startedAt"])
    return out


def read_nextflow_log(path: str) -> dict[str, Any]:
    lines = _read_lines(path)
    if not lines:
        return {}
    info: dict[str, Any] = {"lines": len(lines)}
    first_ts = last_ts = None
    submitted = cached = errors = 0
    last_error = None
    for l in lines:
        m = re.match(r"^(\w{3}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})", l)
        if m:
            last_ts = m.group(1); first_ts = first_ts or last_ts
        if "Submitted process" in l:
            submitted += 1
        elif "Cached process" in l:
            cached += 1
        elif "Error executing process" in l or "ERROR ~" in l:
            errors += 1; last_error = l[-200:]
        if "Pipeline completed" in l or "Execution complete" in l:
            info["completed"] = True
        if "Nextflow" in l and "version" in l and "version" not in info:
            info["version"] = l.strip()[-80:]
    info.update(first=first_ts, last=last_ts, submitted=submitted, cached=cached, errors=errors, lastError=last_error)
    return info


def read_node_loads(pattern: str, now: float, max_age_s: int = 600) -> list[dict[str, Any]]:
    """Node heartbeats written by a node job every minute: iso  host  load1  ncpu  [procA procB chunk].
    util = load1 / ncpu (1.0 = every core busy). Files older than max_age are ignored (the job ended)."""
    import glob as _glob
    out = []
    for f in sorted(_glob.glob(pattern)):
        try:
            if now - os.path.getmtime(f) > max_age_s:
                continue
            parts = _read_lines(f)[0].rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            load1 = float(parts[2]); ncpu = int(parts[3]) or 1
            out.append({"host": parts[1], "load1": load1, "ncpu": ncpu, "util": round(min(1.0, load1 / ncpu), 3), "at": parts[0],
                        "procs": {"a": int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else None, "b": int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else None},
                        "chunk": parts[6] if len(parts) > 6 else os.path.basename(f)})
        except (OSError, ValueError, IndexError):
            continue
    return out


# ---------------------------------------------------------------- plan stage markers
_STATS_CACHE: dict[str, tuple[float, dict[str, float] | None]] = {}   # path → (mtime, numeric row) — thousands of tiny files, re-read only when they change


def _read_stat_row(path: str, cols: list[str] | None) -> dict[str, float] | None:
    """One header + one data row (metaFun's asm_logs/<sample>.asm.tsv: n_contigs, total_len, n50, n_ge1k, wall_sec, mem_gb …) → {col: number}."""
    try:
        mt = os.stat(path).st_mtime
    except OSError:
        return None
    hit = _STATS_CACHE.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    row: dict[str, float] | None = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [l.rstrip("\n") for l in fh if l.strip()]
        if len(lines) >= 2:
            sep = "\t" if "\t" in lines[0] else ","
            hdr = [h.strip() for h in lines[0].split(sep)]; vals = lines[1].split(sep)
            want = {c.lower() for c in cols} if cols else None
            row = {}
            for h, v in zip(hdr, vals):
                if want is not None and h.lower() not in want: continue
                try:
                    row[h.lower()] = float(v)
                except ValueError:
                    continue
            if not row: row = None
    except OSError:
        row = None
    _STATS_CACHE[path] = (mt, row)
    return row


def unit_stats(spec: dict[str, Any], paths: dict[str, str], unit_group: dict[str, str] | None) -> dict[str, Any] | None:
    """Plan `stats: {glob, cols?, unit_from?}` on a stage: every file is one finished unit's numbers → p50 (and max for *mem* columns)
    overall and per cohort. The unit id is the file name up to the first '.', or `unit_from: parent` for <unit>/<file> layouts."""
    pat = expand_vars(str(spec.get("glob", "")), paths)
    if not pat: return None
    cols = [str(c) for c in (spec.get("cols") or [])] or None
    files = glob.glob(pat)
    if not files: return None
    per: dict[str, list[dict[str, float]]] = {}
    allrows: list[dict[str, float]] = []
    for f in files:
        row = _read_stat_row(f, cols)
        if not row: continue
        uid = os.path.basename(os.path.dirname(f)) if spec.get("unit_from") == "parent" else os.path.basename(f).split(".", 1)[0]
        d = os.path.dirname(f)
        if spec.get("cohort_from") == "grandparent": d = os.path.dirname(d)
        c = (unit_group or {}).get(uid) or os.path.basename(d)
        per.setdefault(c, []).append(row); allrows.append(row)
    if not allrows: return None
    present = {k for r in allrows for k in r}
    keys = [c.lower() for c in cols if c.lower() in present] if cols else sorted(present)   # the plan's order, or alphabetical
    def agg(rows: list[dict[str, float]]) -> dict[str, Any]:
        out: dict[str, Any] = {"n": len(rows)}
        for k in keys:
            v = [r[k] for r in rows if k in r]
            if not v: continue
            out[k] = _pct(v, .5)
            if "mem" in k: out[k + "_max"] = max(v)
        return out
    _STATS_CACHE_PRUNE(set(files))
    return {"cols": keys, "all": agg(allrows), "byCohort": {c: agg(r) for c, r in sorted(per.items())}}


def _STATS_CACHE_PRUNE(keep: set[str]) -> None:
    for p in [p for p in _STATS_CACHE if p not in keep]:
        _STATS_CACHE.pop(p, None)


def _units(path: str) -> list[str]:
    return [l.strip() for l in _read_lines(path) if l.strip() and not l.startswith("#")]


def load_groups(plan: dict[str, Any], paths: dict[str, str]) -> dict[str, dict[str, str]]:
    """plan.groups = {file: $MANIFEST, columns: {run: run_accession, sample: sample_accession, cohort: cohort_accession}}
    → {"run": {run: cohort}, "sample": {sample: cohort}}. A TSV with a header; nothing is parsed out of file names."""
    g = plan.get("groups") or {}
    if not g.get("file"):
        return {}
    cols = g.get("columns") or {}
    gcol = cols.get("cohort") or cols.get("group") or "cohort"
    lines = _read_lines(expand_vars(str(g["file"]), paths))
    if not lines:
        return {}
    header = lines[0].rstrip("\n").split("\t")
    try:
        gi = header.index(gcol)
    except ValueError:
        return {}
    out: dict[str, dict[str, str]] = {}
    for kind in ("run", "sample"):
        col = cols.get(kind)
        if col and col in header:
            ci = header.index(col); m: dict[str, str] = {}
            for l in lines[1:]:
                f = l.rstrip("\n").split("\t")
                if len(f) > max(ci, gi) and f[ci]:
                    m[f[ci]] = f[gi]
            out[kind] = m
    return out


def stage_markers(st: dict[str, Any], paths: dict[str, str], now: float, groups: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    done = st.get("done") or {}
    kind = done.get("kind", "file")
    res: dict[str, Any] = {"name": st["name"], "unit": st["unit"], "kind": kind}
    if kind == "manual":
        return res
    if st["unit"] == "once":
        p = expand_vars(done.get("path", ""), paths)
        ok = os.path.isdir(p) if kind == "dir" else os.path.isfile(p)
        res.update(total=1, done=1 if ok else 0, doneAt=[os.path.getmtime(p)] if ok else [])
        return res
    if kind != "file" and kind != "dir":
        return res
    ufile = expand_vars(str((st.get("units") or {}).get("file", "")), paths)
    units = _units(ufile)
    if not units:
        res.update(total=None, done=0, note=f"unit list missing: {os.path.basename(ufile)}")
        return res
    key = "{run}" if st["unit"] == "run" else "{sample}"
    tmpl = expand_vars(done.get("path", ""), paths)
    gmap = (groups or {}).get(st["unit"]) or {}
    if "{cohort}" in tmpl and not gmap:
        res.update(total=len(units), done=0, note="path uses {cohort} but plan.groups gives no mapping")
        return res
    check = os.path.isdir if kind == "dir" else os.path.isfile
    done_at: list[float] = []; done_ids: list[str] = []
    for u in units:
        p = tmpl.replace(key, u)
        if "{cohort}" in p:
            p = p.replace("{cohort}", gmap.get(u, "_"))
        if check(p):
            done_ids.append(u)
            try:
                done_at.append(os.path.getmtime(p))
            except OSError:
                pass
    failed: dict[str, str] = {}
    flog = expand_vars(str((st.get("failed") or {}).get("log", "")), paths)
    if flog:
        for l in _read_lines(flog):
            parts = l.split()
            if parts and parts[0] not in done_ids:
                failed[parts[0]] = " ".join(parts[1:]) or "FAILED"
    res.update(total=len(units), done=len(done_ids), doneIds=done_ids, failed=failed, doneAt=done_at)
    if gmap:   # per-cohort counts: the viewer's 코호트 보드 and "run the next step for finished cohorts"
        per: dict[str, dict[str, int]] = {}
        for u in units:
            c = gmap.get(u, "_"); per.setdefault(c, {"total": 0, "done": 0, "failed": 0})["total"] += 1
        dset = set(done_ids)
        for u in units:
            c = gmap.get(u, "_")
            if u in dset: per[c]["done"] += 1
            elif u in failed: per[c]["failed"] += 1
        res["groups"] = per
    return res


def rates(done_at: list[float], now: float) -> dict[str, Any]:
    out = {}
    for h in RATE_WINDOWS_H:
        n = sum(1 for t in done_at if now - t <= h * 3600)
        out[f"per_h_{h}h"] = round(n / h, 3)
    return out


def eta(remaining: int, done_at: list[float], now: float) -> dict[str, Any] | None:
    """ETA from the best recent rate window that actually saw completions; None if nothing moved."""
    if remaining <= 0:
        return {"hours": 0, "at": iso(now), "basis": "done"}
    for h in RATE_WINDOWS_H:
        n = sum(1 for t in done_at if now - t <= h * 3600)
        if n >= 3:
            rate = n / h
            return {"hours": round(remaining / rate, 1), "at": iso(now + remaining / rate * 3600), "basis": f"{n} done in last {h}h"}
    return None


# ---------------------------------------------------------------- Slurm
def read_squeue(user: str | None) -> dict[str, Any] | None:
    cmd = ["squeue", "-h", "-o", "%i|%P|%j|%T|%M|%l|%D|%R|%C|%N"] + (["-u", user] if user else [])
    out = _run(cmd)
    if out is None:
        return None
    jobs = []
    for l in out.splitlines():
        f = l.split("|")
        if len(f) < 8:
            continue
        j = {"id": f[0], "partition": f[1], "name": f[2], "state": f[3], "time": f[4], "limit": f[5], "nodes": f[6], "reason": f[7]}
        if len(f) > 9:
            j["cpus"] = int(f[8]) if f[8].isdigit() else None; j["nodelist"] = f[9]
        jobs.append(j)
    # CPU actually consumed by the running jobs (Slurm accounting): util = cpu-time / (elapsed × allocated cores)
    acct = read_sstat([j["id"] for j in jobs if j["state"] == "RUNNING"])
    for j in jobs:
        a = acct.get(j["id"])
        if a and j.get("cpus") and slurm_seconds(j["time"]):
            el = slurm_seconds(j["time"]); busy = a["cpuS"] / el
            j.update(cpuS=a["cpuS"], busyCores=round(busy, 1), util=round(min(1.0, busy / j["cpus"]), 3), maxRssGB=a.get("maxRssGB"))
    by_state: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for j in jobs:
        by_state[j["state"]] = by_state.get(j["state"], 0) + 1
        if j["state"] == "PENDING":
            r = j["reason"].strip("()"); reasons[r] = reasons.get(r, 0) + 1
    by_name: dict[str, dict[str, int]] = {}
    for j in jobs:
        d = by_name.setdefault(j["name"], {}); d[j["state"]] = d.get(j["state"], 0) + 1
    return {"user": user, "jobs": jobs[:200], "byState": by_state, "pendingReasons": reasons, "byName": by_name, "at": iso(time.time())}


def slurm_seconds(t: str) -> int:
    """Slurm time strings: [d-]hh:mm:ss | mm:ss | ss (squeue %M, sstat AveCPU)."""
    t = (t or "").strip()
    if not t or t in ("INVALID", "UNLIMITED", "N/A"):
        return 0
    d = 0
    if "-" in t:
        dd, t = t.split("-", 1); d = int(dd or 0)
    parts = t.split(":")
    try:
        f = [float(x) for x in parts]
    except ValueError:
        return 0
    if len(f) == 3: sec = f[0] * 3600 + f[1] * 60 + f[2]
    elif len(f) == 2: sec = f[0] * 60 + f[1]
    else: sec = f[0]
    return int(d * 86400 + sec)


def _rss_gb(v: str) -> float | None:
    v = (v or "").strip()
    if not v:
        return None
    unit = v[-1].upper(); num = v[:-1] if unit in "KMGT" else v
    try:
        x = float(num)
    except ValueError:
        return None
    return round(x * {"K": 1 / 1048576, "M": 1 / 1024, "G": 1, "T": 1024}.get(unit, 1 / 1048576), 2)


def read_sstat(job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """sstat for the running jobs, one call: per job the CPU time consumed by every step except `extern`
    (AveCPU × NTasks per step; the batch step holds nextflow and everything it forks) and the largest MaxRSS."""
    if not job_ids:
        return {}
    out = _run(["sstat", "-n", "-P", "-a", "-j", ",".join(job_ids), "-o", "JobID,AveCPU,MaxRSS,NTasks"])
    if not out:
        return {}
    acct: dict[str, dict[str, Any]] = {}
    for l in out.splitlines():
        f = l.split("|")
        if len(f) < 4 or not f[0]:
            continue
        base, _, step = f[0].partition(".")
        if step == "extern":
            continue
        n = int(f[3]) if f[3].strip().isdigit() else 1
        a = acct.setdefault(base, {"cpuS": 0, "maxRssGB": None, "steps": 0})
        a["cpuS"] += slurm_seconds(f[1]) * max(1, n); a["steps"] += 1
        rss = _rss_gb(f[2])
        if rss is not None and (a["maxRssGB"] is None or rss > a["maxRssGB"]):
            a["maxRssGB"] = rss
    return acct


def read_squeue_all(partitions: list[str] | None) -> list[dict[str, Any]]:
    """Running jobs of every user on the given partitions (name, user, elapsed, nodelist) — public squeue output."""
    cmd = ["squeue", "-h", "-t", "RUNNING", "-o", "%i|%u|%j|%M|%N"] + (["-p", ",".join(partitions)] if partitions else [])
    out = _run(cmd)
    if not out:
        return []
    jobs = []
    for l in out.splitlines():
        f = l.split("|")
        if len(f) >= 5:
            jobs.append({"id": f[0], "user": f[1], "name": f[2], "time": f[3], "nodelist": f[4]})
    return jobs


def expand_hosts(spec: str) -> list[str]:
    """cpu64-only-[001-003,007] → cpu64-only-001 … (enough for this cluster's names; falls back to the raw string)."""
    m = re.fullmatch(r"([^\[\]]*)\[([^\]]+)\]", spec.strip())
    if not m:
        return [spec.strip()] if spec.strip() else []
    base, body = m.group(1), m.group(2); hosts = []
    for part in body.split(","):
        if "-" in part:
            lo, hi = part.split("-", 1); w = len(lo)
            hosts += [f"{base}{str(n).zfill(w)}" for n in range(int(lo), int(hi) + 1)]
        else:
            hosts.append(f"{base}{part}")
    return hosts


def read_node_states(partitions: list[str] | None) -> dict[str, dict[str, Any]]:
    """Per-node load (slurmd's 1-min load average) and memory from `sinfo -N`: visible to every user, so this is how we see
    how busy OTHER people's exclusive nodes really are. Joined with squeue's NODELIST → user/job per node."""
    cmd = ["sinfo", "-N", "-h", "-O", "NodeList:40,Partition:30,CPUsState:20,CPUsLoad:12,FreeMem:14,Memory:14,StateCompact:14"]
    if partitions:
        cmd += ["-p", ",".join(partitions)]
    out = _run(cmd)
    if not out:
        return {}
    nodes: dict[str, dict[str, Any]] = {}
    for l in out.splitlines():
        f = l.split()
        if len(f) < 7:
            continue
        host, part, cpus, load, free, mem, state = f[:7]
        try:
            a, i, o, t = (int(x) for x in cpus.split("/"))
        except ValueError:
            a = i = o = t = 0
        def num(x):
            try: return float(x)
            except ValueError: return None
        ld = num(load); fm = num(free); mm = num(mem)
        nodes[host] = {"partition": part.rstrip("*"), "alloc": a, "idle": i, "cpus": t, "load": ld, "util": (round(min(1.0, ld / t), 3) if ld is not None and t else None),
                       "freeMemGB": round(fm / 1024, 1) if fm is not None else None, "memGB": round(mm / 1024, 1) if mm is not None else None, "state": state}
    return nodes


def read_sinfo(partitions: list[str] | None) -> dict[str, Any] | None:
    out = _run(["sinfo", "-h", "-o", "%P|%a|%l|%D|%T"])
    if out is None:
        return None
    # Every partition is reported (the compute hall shows CPU and GPU racks alike); the plan's own
    # partitions are flagged `mine` and are what canSubmit is judged on.
    parts: dict[str, dict[str, Any]] = {}
    for l in out.splitlines():
        f = l.split("|")
        if len(f) < 5:
            continue
        name = f[0].rstrip("*")
        p = parts.setdefault(name, {"avail": f[1], "timelimit": f[2], "nodes": {}, "total": 0,
                                    "mine": (not partitions) or name in partitions, "gpu": "gpu" in name.lower()})
        n = int(f[3] or 0); st = f[4]
        p["nodes"][st] = p["nodes"].get(st, 0) + n; p["total"] += n
    for p in parts.values():
        p["idle"] = p["nodes"].get("idle", 0); p["alloc"] = p["nodes"].get("alloc", 0) + p["nodes"].get("mix", 0)
        p["down"] = sum(v for k, v in p["nodes"].items() if k.rstrip("*~#!%$@^-") in ("down", "drain", "drng", "fail", "maint", "inval", "unk", "unknown"))
    return {"partitions": parts, "at": iso(time.time())}


# ---------------------------------------------------------------- main probe
def probe(plan: dict[str, Any], run_id: str | None = None, site_key: str | None = None) -> dict[str, Any]:
    now = time.time()
    paths = resolved_paths(plan, site_key)
    sites = plan.get("sites") or {}
    site = (sites.get(site_key) if site_key else None) or plan.get("site") or {}
    # the Nextflow run belongs to one site: the plan's default `where`, or a site with its own `pipeline:` block
    pipe = dict(plan.get("pipeline") or {}) if (site_key is None or site_key == plan.get("where")) else {}
    pipe.update(site.get("pipeline") or {})
    my_stages = stages_for_site(plan, site_key)
    report: dict[str, Any] = {"v": 1, "project": plan["project"], "at": iso(now), "site": site.get("name") or site_key, "siteKey": site_key, "stages": {}, "unplanned": {}}

    # 1) Nextflow — `trace`/`work`/`log` may be globs (one run directory per cohort: runs/<stage>/<cohort>/trace.txt)
    trace_path = expand_vars(str(pipe.get("trace", "")), paths) if pipe.get("trace") else ""
    trace_files = sorted(glob.glob(trace_path)) if trace_path else []
    rows: list[dict[str, Any]] = []
    for tf in trace_files:
        rows.extend(read_trace(tf))
    procs = summarize_trace(rows) if rows else {}
    work_pat = expand_vars(str(pipe.get("work", "")), paths) if pipe.get("work") else ""
    inflight: list[dict[str, Any]] = []
    for wd in (sorted(glob.glob(work_pat)) if work_pat else []):
        inflight.extend(inflight_tasks(wd))
    log_pat = expand_vars(str(pipe.get("log", "")), paths) if pipe.get("log") else ""
    log_files = sorted(glob.glob(log_pat), key=lambda f: os.path.getmtime(f)) if log_pat else []
    nflog = read_nextflow_log(log_files[-1]) if log_files else {}
    inflight_by_proc: dict[str, int] = {}
    for t in inflight:
        inflight_by_proc[t["process"]] = inflight_by_proc.get(t["process"], 0) + 1
    report["nextflow"] = {"trace": os.path.basename(trace_path) if trace_path else None, "traceFiles": len(trace_files), "tasks": len(rows), "processes": procs,
                          "inflight": inflight[:100], "inflightByProcess": inflight_by_proc, "log": nflog or None}

    # 2) plan stages: markers first, nextflow mapping second, "implied by later stage" last
    groups = load_groups(plan, paths)
    report["cohorts"] = sorted({c for m in groups.values() for c in m.values()}) if groups else []
    mapped_procs: set[str] = set()
    done_at_by: dict[str, list[float]] = {}
    for st in my_stages:
        name = st["name"]; done = st.get("done") or {}
        s: dict[str, Any] = {"name": name, "desc": st.get("desc"), "unit": st["unit"], "after": st.get("after") or [], "runner": st.get("runner") or {}}
        if done.get("kind") == "nextflow":
            pnames = [p for p in (done.get("process") or [])]
            mapped_procs.update(pnames)
            d = sum(procs.get(p, {}).get("done", 0) + procs.get(p, {}).get("cached", 0) for p in pnames)
            f = sum(procs.get(p, {}).get("failed", 0) for p in pnames)
            tags_done = sorted({t for p in pnames for t in procs.get(p, {}).get("tags_done", [])})
            fails = {t: r for p in pnames for t, r in procs.get(p, {}).get("tags_failed", {}).items() if t not in tags_done}
            total = None
            ufile = (st.get("units") or {}).get("file")
            if ufile:
                units = _units(expand_vars(str(ufile), paths)); total = len(units) or None
            elif st["unit"] == "once":
                total = 1
            last = [procs.get(p, {}).get("lastAt") for p in pnames if procs.get(p, {}).get("lastAt")]
            rt = [procs.get(p, {}).get("realtimeS") for p in pnames if procs.get(p, {}).get("realtimeS")]
            s.update(source="nextflow", processes=pnames, total=total, done=len(tags_done) if tags_done else d, failed=fails,
                     running=sum(inflight_by_proc.get(p, 0) for p in pnames), lastAt=max(last) if last else None,
                     taskS=rt[0] if len(rt) == 1 else ({"p50": _pct([x["p50"] for x in rt if x["p50"]], .5)} if rt else None))
            done_at = [r["_complete"] for r in rows if r["_process"] in pnames and r["_status"] == "COMPLETED" and r["_complete"]]
        else:
            m = stage_markers(st, paths, now, groups)
            s.update(source=m.get("kind"), total=m.get("total"), done=m.get("done", 0), failed=m.get("failed", {}), note=m.get("note"))
            if m.get("groups"): s["groups"] = m["groups"]
            done_at = m.get("doneAt", [])
            s["doneIds"] = m.get("doneIds")
            s["lastAt"] = iso(max(done_at)) if done_at else None
            job = (st.get("runner") or {}).get("job")
            s["running"] = 0  # filled from squeue below when the job name matches
            s["_job"] = job; s["_job_sep"] = (st.get("runner") or {}).get("job_sep") or ":"
            # markers say what is done; a Nextflow process (if named) says what is running / failed / how long a task takes
            pnames = [p for p in ((st.get("nextflow") or {}).get("process") or [])]
            mapped_procs.update((st.get("nextflow") or {}).get("aux") or [])      # per-job/per-cohort helpers: known, not counted
            if pnames:
                mapped_procs.update(pnames)
                done_set = set(s.get("doneIds") or []); retrying = {t["tag"] for t in inflight if t["process"] in pnames}
                fails = {t: r for p in pnames for t, r in procs.get(p, {}).get("tags_failed", {}).items() if t not in done_set and t not in retrying}
                s["failed"] = {**(s.get("failed") or {}), **fails}
                s["running"] = sum(inflight_by_proc.get(p, 0) for p in pnames); s["_nf_running"] = True
                rt = [procs.get(p, {}).get("realtimeS") for p in pnames if procs.get(p, {}).get("realtimeS")]
                s["taskS"] = rt[0] if len(rt) == 1 else ({"p50": _pct([x["p50"] for x in rt if x["p50"]], .5)} if rt else None)
                tc = [procs.get(p, {}).get("taskCpu") for p in pnames if procs.get(p, {}).get("taskCpu")]
                s["taskCpu"] = tc[0] if tc else None        # cores a finished task really kept busy vs the cpus it was given
                s["processes"] = pnames
            loadglob = (st.get("runner") or {}).get("load")
            if loadglob:
                s["nodes"] = read_node_loads(expand_vars(str(loadglob), paths), now)
                if s["nodes"]:
                    s["cpuUtil"] = round(sum(n["util"] for n in s["nodes"]) / len(s["nodes"]), 3)
        if st.get("stats"):   # what the finished units look like (one small table per unit, e.g. metaSPAdes N50 / total length / wall time)
            try:
                s["stats"] = unit_stats(st["stats"], paths, groups.get(st["unit"]))
            except Exception as e:  # noqa: BLE001
                s["stats"] = None; s["note"] = (s.get("note") or "") + f" stats: {e}"
        s["rates"] = rates(done_at, now)
        est = (st.get("est") or {}); s["estS"] = est.get("s_per_unit")
        remaining = (s["total"] - s["done"] - len(s.get("failed") or {})) if s.get("total") is not None else None
        s["remaining"] = remaining
        s["eta"] = eta(remaining, done_at, now) if remaining is not None else None
        s["ratio"] = round(s["done"] / s["total"], 4) if s.get("total") else None
        done_at_by[name] = done_at
        report["stages"][name] = s

    # implied-by: a unit done in a later stage counts as done earlier (markers may have been deleted on purpose)
    stages = report["stages"]
    for st in my_stages:
        imp = st.get("implied_by")
        if imp and imp in stages and st["name"] in stages:
            a, b = stages[st["name"]], stages[imp]
            if a.get("doneIds") is not None and b.get("doneIds"):
                merged = set(a["doneIds"]) | set(b["doneIds"]); a["done"] = len(merged); a["doneIds"] = sorted(merged)
                gm = groups.get(st["unit"]) or {}
                if a.get("groups") and gm:
                    for c in a["groups"].values(): c["done"] = 0
                    for u in merged:
                        c = gm.get(u, "_")
                        if c in a["groups"]: a["groups"][c]["done"] += 1
                a["failed"] = {k: v for k, v in (a.get("failed") or {}).items() if k not in merged}
                if a.get("total"):
                    a["remaining"] = a["total"] - a["done"] - len(a["failed"]); a["ratio"] = round(a["done"] / a["total"], 4)
                    a["eta"] = eta(a["remaining"], done_at_by.get(st["name"], []), now)   # the ETA must see the implied completions too
    for s in stages.values():
        if s.get("doneIds") is not None:
            s["doneIds"] = len(s["doneIds"])           # counts only in the report; ids stay local

    # processes seen in the trace but not mapped to any stage → reported as they are
    for pname, p in procs.items():
        if pname not in mapped_procs:
            report["unplanned"][pname] = {"done": p["done"] + p["cached"], "failed": p["failed"], "running": inflight_by_proc.get(pname, 0), "lastAt": p["lastAt"], "taskS": p["realtimeS"]}

    # 3) Slurm
    has_slurm = bool(site.get("slurm_user")) or shutil.which("squeue") is not None
    sq = read_squeue(site.get("slurm_user") or os.environ.get("USER")) if has_slurm else None
    si = read_sinfo(site.get("partitions")) if has_slurm else None
    if sq:
        for s in stages.values():
            job = s.pop("_job", None); sep = s.pop("_job_sep", ":")
            if job:   # the runner's job name, or that name + job_sep + "<cohort>[.<k>]" (03/04/05 name node jobs per BioProject; metaFun's driver uses qc_<cohort>)
                hits = [v for n, v in sq["byName"].items() if n == job or n.startswith(job + sep)]
                if hits:
                    if not s.pop("_nf_running", False):
                        s["running"] = sum(v.get("RUNNING", 0) for v in hits)
                    s["pending"] = sum(v.get("PENDING", 0) for v in hits)
                    s["nodeJobs"] = sum(v.get("RUNNING", 0) for v in hits)
                    byc = {}
                    for n, v in sq["byName"].items():
                        if not n.startswith(job + sep): continue
                        c = n[len(job) + len(sep):].split(".", 1)[0]   # chunk suffix .<k> folds into its cohort
                        d = byc.setdefault(c, {})
                        for k, x in v.items(): d[k] = d.get(k, 0) + x
                    s["jobsByCohort"] = byc or None
                    if not s.get("nodes"):   # no heartbeat files (metaFun's drivers do not write them) → Slurm accounting per running job
                        acc = [j for j in sq["jobs"] if j["state"] == "RUNNING" and j.get("util") is not None and (j["name"] == job or j["name"].startswith(job + sep))]
                        if acc:
                            s["nodes"] = [{"host": j.get("nodelist") or "?", "load1": j["busyCores"], "ncpu": j["cpus"], "util": j["util"], "at": sq["at"], "procs": {"a": None, "b": None},
                                           "chunk": j["name"], "src": "sstat", "job": j["id"], "elapsed": j["time"], "maxRssGB": j.get("maxRssGB")} for j in acc]
                            s["cpuUtil"] = round(sum(j["util"] for j in acc) / len(acc), 3)
    for s in stages.values():
        s.pop("_job", None); s.pop("_job_sep", None); s.pop("_nf_running", None)
    # who is on each node of our partitions, and how hard the node is actually working (load vs cores)
    mine_parts = site.get("partitions") or None; slurm_user = site.get("slurm_user") or os.environ.get("USER")
    nodes = read_node_states(mine_parts) if si else {}
    if nodes:
        allq = read_squeue_all(mine_parts)
        for j in allq:
            for host in expand_hosts(j.get("nodelist") or ""):
                if host in nodes:
                    nodes[host].update(user=j["user"], job=j["name"], since=j["time"], ours=(j["user"] == slurm_user))
    report["cluster"] = {"squeue": sq, "sinfo": si, "nodes": nodes or None,
                         "canSubmit": (any(p["idle"] > 0 for p in si["partitions"].values() if p.get("mine")) if si and si["partitions"] else None)}

    # 4) roll-up
    tot = sum(s["total"] for s in stages.values() if s.get("total")); dn = sum(s["done"] for s in stages.values() if s.get("total"))
    fl = sum(len(s.get("failed") or {}) for s in stages.values())
    running = sum(s.get("running", 0) for s in stages.values()) + sum(n for p, n in inflight_by_proc.items() if p not in mapped_procs)
    last = [s["lastAt"] for s in stages.values() if s.get("lastAt")] + [p["lastAt"] for p in report["unplanned"].values() if p.get("lastAt")]
    report["rollup"] = {"done": dn, "total": tot, "ratio": round(dn / tot, 4) if tot else None, "failed": fl, "running": running,
                        "lastAt": max(last) if last else None, "status": "running" if running else ("idle" if last else "empty")}
    return report


def to_pipeline_state(report: dict[str, Any], run_id: str) -> dict[str, Any]:
    """Shape the viewer/Worker already understand (office-emit's progress.json), with the extra blocks attached."""
    st = {}
    for name, s in report["stages"].items():
        st[name] = {"done": s.get("done", 0), "total": s.get("total"), "unit": s.get("unit"), "failed": len(s.get("failed") or {}),
                    "running": s.get("running", 0), "pending": s.get("pending", 0), "ratio": s.get("ratio"), "eta": s.get("eta"),
                    "rates": s.get("rates"), "lastAt": s.get("lastAt"), "desc": s.get("desc"), "after": s.get("after"),
                    "source": s.get("source"), "note": s.get("note"), "taskS": s.get("taskS"), "updatedAt": report["at"], "groups": s.get("groups"),
                    "nodes": s.get("nodes"), "cpuUtil": s.get("cpuUtil"), "jobsByCohort": s.get("jobsByCohort"), "nodeJobs": s.get("nodeJobs"),
                    "estS": s.get("estS"), "processes": s.get("processes"), "taskCpu": s.get("taskCpu")}
    jobs = {}
    for name, s in report["stages"].items():
        for unit, reason in list((s.get("failed") or {}).items())[:200]:
            jobs[f"{name}:{unit}"] = {"stage": name, "status": "failed", "msg": reason}
    for t in (report.get("nextflow") or {}).get("inflight", [])[:100]:
        jobs[f"{t['process']}:{t['tag']}"] = {"stage": t["process"], "status": "running", "startedAt": t["startedAt"]}
    r = report["rollup"]
    return {"v": 1, "id": run_id, "project": report["project"], "site": report.get("site"), "siteKey": report.get("siteKey"), "startedAt": None, "lastAt": r.get("lastAt") or report["at"],
            "status": r["status"], "stages": st, "jobs": jobs, "notes": [], "counters": {"done": r["done"], "failed": r["failed"]},
            "rollup": r, "cluster": report.get("cluster"), "nextflow": {k: v for k, v in (report.get("nextflow") or {}).items() if k != "inflight"},
            "unplanned": report.get("unplanned"), "probedAt": report["at"], "cohorts": report.get("cohorts") or []}


def deliver(state: dict[str, Any], targets: list[str], token: str | None, project: str,
            plan: dict[str, Any] | None = None, send_plan: bool = False) -> int:
    """Send one probe result. `plan` names the floor's data repo (membership check) and, with send_plan,
    carries the plan itself so stage descriptions show without a separate plan.json push."""
    rc = 0
    repo = (plan or {}).get("repo")
    for t in targets:
        if t.startswith("http"):
            try:
                summary = {"v": 1, "name": project, "emitterAt": iso(time.time()), "sessions": {"total": 0, "active": 0, "latest": None}, "alerts": [],
                           "pipeline": {"run": state["id"], "status": state["status"], "lastAt": state["lastAt"], "done": state["rollup"]["done"], "total": state["rollup"]["total"],
                                        "ratio": state["rollup"]["ratio"], "stages": {k: {"done": v["done"], "total": v["total"], "eta": v.get("eta")} for k, v in state["stages"].items()},
                                        "running": state["rollup"]["running"], "failed": state["rollup"]["failed"], "canSubmit": (state.get("cluster") or {}).get("canSubmit")}}
                if not token:
                    sys.stderr.write("office-probe: OFFICE_TOKEN required for a Worker target\n"); rc = 2; continue
                payload: dict[str, Any] = {"project": project, "pipeline": state, "summary": summary}
                if repo:
                    payload["repo"] = repo                      # the Worker gates the floor by read access to this repo
                if send_plan and plan:
                    payload["plan"] = plan
                post(t, token, payload)
            except Exception as e:  # noqa: BLE001 — keep the loop alive on a login node
                sys.stderr.write(f"office-probe: post failed ({e}); spooling locally\n"); rc = 1
                spool = os.path.join(os.path.expanduser("~"), ".agent-office", "spool"); os.makedirs(spool, exist_ok=True)
                with open(os.path.join(spool, f"{project}.{state['id']}.json"), "w", encoding="utf-8") as f:
                    json.dump(state, f, ensure_ascii=False)
        else:
            store = RunStore(t, project, state["id"]); store.state = state; store.save()
            if send_plan and plan:                              # webhook path picks plan.json up like the Worker does
                with open(os.path.join(t, "plan.json"), "w", encoding="utf-8") as f:
                    json.dump(plan, f, ensure_ascii=False, indent=1)
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="office-probe", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["once", "loop", "show"], help="show = print the report, deliver nothing")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--site", default=os.environ.get("OFFICE_SITE"), help="which plan.sites entry this host is (local, kbds, …); only its stages are probed")
    ap.add_argument("--run", default=os.environ.get("OFFICE_RUN"), help="run id (default: the site name)")
    ap.add_argument("--to", action="append", default=None, help="DATA_DIR and/or Worker URL (repeatable; OFFICE_TO)")
    ap.add_argument("--token", default=os.environ.get("OFFICE_TOKEN"))
    ap.add_argument("--every", type=int, default=300, help="seconds between probes in loop mode")
    a = ap.parse_args(argv)
    plan = load_plan(a.plan)
    if a.site and a.site not in (plan.get("sites") or {}):
        sys.stderr.write(f"office-probe: --site {a.site} is not in plan.sites ({', '.join((plan.get('sites') or {}).keys()) or 'none'})\n"); return 2
    run_id = a.run or a.site or "run"
    targets = a.to or ([os.environ["OFFICE_TO"]] if os.environ.get("OFFICE_TO") else [])
    plan_sent_mtime = None                                      # the plan goes along on the first push and whenever plan.yaml changes
    while True:
        report = probe(plan, run_id, a.site)
        state = to_pipeline_state(report, run_id)
        if a.mode == "show":
            print(json.dumps({k: v for k, v in state.items() if k not in ("jobs",)}, ensure_ascii=False, indent=1)); return 0
        if not targets:
            sys.stderr.write("office-probe: --to DATA_DIR or --to https://…worker URL (or OFFICE_TO)\n"); return 2
        try:
            plan_mtime = os.stat(a.plan).st_mtime
        except OSError:
            plan_mtime = None
        send_plan = plan_mtime != plan_sent_mtime
        if send_plan and plan_sent_mtime is not None:
            try:
                plan = load_plan(a.plan)                            # edited while the loop runs → pick it up
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"office-probe: plan reload failed ({e}); keeping the previous plan\n"); send_plan = False
        rc = deliver(state, targets, a.token, plan["project"], plan, send_plan)
        if send_plan and rc == 0:
            plan_sent_mtime = plan_mtime
        r = report["rollup"]
        sys.stderr.write(f"[probe] {plan['project']}@{a.site or '-'} {report['at']} done {r['done']}/{r['total']} failed {r['failed']} running {r['running']} canSubmit={(report.get('cluster') or {}).get('canSubmit')} rc={rc}\n")
        if a.mode == "once":
            return rc
        time.sleep(max(30, a.every))


if __name__ == "__main__":
    sys.exit(main())
