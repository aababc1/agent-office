// Idempotent schema catch-up, run once per isolate on the first request.
// `wrangler d1 migrations apply` is still the proper way; this exists so a dashboard-only deploy
// (no wrangler on the person's machine) does not need a console round-trip for every new column.
// Every statement is safe to re-run: CREATE IF NOT EXISTS, and ALTER ADD COLUMN whose "duplicate column" error is swallowed.
const STEPS = [
  `CREATE TABLE IF NOT EXISTS docs (project TEXT NOT NULL, path TEXT NOT NULL, size INTEGER, by TEXT, sha TEXT, updated_at TEXT, PRIMARY KEY (project, path))`,
  `ALTER TABLE projects ADD COLUMN plan_json TEXT`,
  `ALTER TABLE projects ADD COLUMN docs_json TEXT`,
  `ALTER TABLE projects ADD COLUMN drive_json TEXT`,
  `ALTER TABLE projects ADD COLUMN discussion_at TEXT`,
  `ALTER TABLE projects ADD COLUMN discussion_last TEXT`,
  `ALTER TABLE members_cache ADD COLUMN role TEXT`,
  `CREATE TABLE IF NOT EXISTS google_accounts (project TEXT PRIMARY KEY, login TEXT NOT NULL, email TEXT, refresh_token TEXT NOT NULL, access_token TEXT, expires_at INTEGER, scope TEXT, updated_at TEXT)`,
  `CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)`,
  `CREATE TABLE IF NOT EXISTS push_subs (id TEXT PRIMARY KEY, login TEXT NOT NULL, endpoint TEXT NOT NULL, p256dh TEXT NOT NULL, auth TEXT NOT NULL, ua TEXT, created_at TEXT, last_ok TEXT, fails INTEGER DEFAULT 0)`,
  `CREATE INDEX IF NOT EXISTS push_subs_login ON push_subs(login)`,
  `CREATE TABLE IF NOT EXISTS push_prefs (login TEXT NOT NULL, project TEXT NOT NULL, kinds_json TEXT NOT NULL, updated_at TEXT, PRIMARY KEY (login, project))`,
  `CREATE TABLE IF NOT EXISTS notify_state (project TEXT NOT NULL, key TEXT NOT NULL, value TEXT, PRIMARY KEY (project, key))`,
  `CREATE TABLE IF NOT EXISTS notify_log (id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, kind TEXT, title TEXT, body TEXT, sent INTEGER, at TEXT)`,
  // one-time (2026-12): people who already had 노드 비었음 on get the new 사용 가능 노드 reminder too; the marker keeps a later untick
  `UPDATE push_prefs SET kinds_json = REPLACE(kinds_json, '"node_free"', '"node_free","avail_nodes"') WHERE kinds_json LIKE '%"node_free"%' AND kinds_json NOT LIKE '%"avail_nodes"%' AND NOT EXISTS (SELECT 1 FROM settings WHERE key='mig:avail_nodes')`,
  `INSERT OR IGNORE INTO settings(key, value) VALUES('mig:avail_nodes', '1')`,
];
let done = null;
export function ensureSchema(env) {
  if (!done) done = (async () => {
    for (const sql of STEPS) {
      try { await env.DB.prepare(sql).run(); }
      catch (e) { if (!/duplicate column|already exists|no such table/i.test(e.message || "")) { done = null; throw e; } }   // no such table = 0001 not applied yet; diag says so
    }
  })();
  return done;
}
