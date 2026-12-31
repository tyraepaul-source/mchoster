"""SQLite storage. One file, WAL mode, schema created idempotently."""
import sqlite3

import config as site_cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL COLLATE NOCASE,
    email TEXT DEFAULT '',
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',          -- user | admin | superadmin
    perms TEXT NOT NULL DEFAULT '[]',           -- JSON list, admins only
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_login TEXT
);
CREATE TABLE IF NOT EXISTS user_groups (         -- see groups.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL COLLATE NOCASE,
    limits TEXT NOT NULL,                        -- JSON, see limits.py
    denied TEXT NOT NULL DEFAULT '[]',           -- JSON list of config.ACTIONS
    sharing INTEGER NOT NULL DEFAULT 1,          -- members see each other and can share servers
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS hosters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 24423,
    token TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'offline',     -- live | beta | offline
    notes TEXT DEFAULT '',
    last_seen TEXT,
    last_capacity TEXT,                          -- JSON snapshot
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    preset TEXT NOT NULL,                        -- vanilla|paper|folia|forge|neoforge|fabric|modpack|bedrock
    version TEXT NOT NULL DEFAULT '1.21.1',
    loader TEXT DEFAULT '',                     -- for modpack
    loader_version TEXT DEFAULT '',
    vcpus INTEGER NOT NULL,
    ram_gb INTEGER NOT NULL,
    disk_gb INTEGER NOT NULL,
    price_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'usd',
    enabled INTEGER NOT NULL DEFAULT 1,
    hoster_ids TEXT NOT NULL DEFAULT '[]',      -- JSON list of viable hosters
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    listing_id INTEGER REFERENCES listings(id),
    status TEXT NOT NULL DEFAULT 'pending_payment',
    -- pending_payment | paid | provisioning | active | failed | cancelled | ended
    -- reserved: the server was deleted, its room is kept until the month is over
    stripe_session_id TEXT,
    amount_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    hoster_id INTEGER NOT NULL REFERENCES hosters(id),
    hoster_server_id TEXT,
    listing_id INTEGER,
    name TEXT NOT NULL,
    preset TEXT NOT NULL,
    version TEXT NOT NULL,
    loader TEXT DEFAULT '',
    loader_version TEXT DEFAULT '',
    vcpus INTEGER NOT NULL,
    ram_gb INTEGER NOT NULL,
    disk_gb INTEGER NOT NULL,
    host_port INTEGER,
    online_mode INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'provisioning',
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS server_shares (       -- with single members of its owner's group
    server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (server_id, user_id)
);
CREATE TABLE IF NOT EXISTS routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                          -- http | redirect | java | bedrock
    host TEXT NOT NULL,                          -- name, *.name, or * for everything else
    path TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL,
    port INTEGER,                                -- bedrock: the public UDP port
    options TEXT NOT NULL DEFAULT '{}',          -- JSON
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS imports (             -- servers brought along as a .zip, see imports.py
    id TEXT PRIMARY KEY,                         -- the file is in site-data/imports
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    at REAL NOT NULL,
    found TEXT NOT NULL DEFAULT ''               -- JSON, what is in it
);
CREATE TABLE IF NOT EXISTS webhooks (            -- see webhooks.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    whole INTEGER NOT NULL DEFAULT 0,            -- for the whole site, made by an admin
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                          -- discord | slack | teams | json
    url TEXT NOT NULL,
    events TEXT NOT NULL,                        -- JSON list
    servers TEXT NOT NULL DEFAULT '[]',          -- JSON list of ids, [] = all they may use
    message TEXT NOT NULL DEFAULT '',
    secret TEXT NOT NULL,                        -- signs what is sent as JSON
    enabled INTEGER NOT NULL DEFAULT 1,
    at REAL NOT NULL DEFAULT 0,                  -- last tried
    error TEXT NOT NULL DEFAULT '',
    fails INTEGER NOT NULL DEFAULT 0             -- in a row
);
CREATE TABLE IF NOT EXISTS mod_pairs (           -- the same mod in both places, see mods.py
    modrinth TEXT NOT NULL,
    curseforge TEXT NOT NULL,
    PRIMARY KEY (modrinth, curseforge)
);
CREATE TABLE IF NOT EXISTS certificates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    names TEXT NOT NULL,                         -- JSON list; files are in site-data/certs
    expires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS backups (             -- the ones on this machine, see backups.py
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    at INTEGER NOT NULL,
    kind TEXT NOT NULL                           -- auto | manual
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (datetime('now')),
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT DEFAULT ''
);
"""


# Columns added after the first release: (table, column, definition).
MIGRATIONS = [
    ("hosters", "public_host", "TEXT NOT NULL DEFAULT ''"),   # address players join on
    ("listings", "modpack", "TEXT NOT NULL DEFAULT ''"),      # JSON, preset=modpack
    ("listings", "per_user", "INTEGER NOT NULL DEFAULT 1"),   # 0 = no limit
    ("listings", "archived", "INTEGER NOT NULL DEFAULT 0"),
    ("listings", "kinds", "TEXT NOT NULL DEFAULT ''"),        # JSON list, preset=any: what they can choose, see kinds.py
    ("orders", "config", "TEXT NOT NULL DEFAULT '{}'"),       # what the customer chose
    ("orders", "note", "TEXT NOT NULL DEFAULT ''"),
    ("orders", "server_id", "INTEGER"),
    # Paid every month, see subscriptions.py:
    ("orders", "monthly", "INTEGER NOT NULL DEFAULT 0"),
    ("orders", "subscription", "TEXT NOT NULL DEFAULT ''"),   # Stripe's id; '' = paid by hand
    ("orders", "sub_state", "TEXT NOT NULL DEFAULT ''"),      # Stripe's word for how it stands
    ("orders", "sub_checked", "REAL NOT NULL DEFAULT 0"),
    ("orders", "sub_error", "TEXT NOT NULL DEFAULT ''"),
    ("orders", "ending", "INTEGER NOT NULL DEFAULT 0"),       # cancelled, but paid until then
    ("orders", "paid_until", "REAL NOT NULL DEFAULT 0"),
    ("orders", "paused", "INTEGER NOT NULL DEFAULT 0"),       # 1, or 2 if the server was running
    ("orders", "hold", "TEXT NOT NULL DEFAULT ''"),           # JSON, the room kept for it, see holds.py
    ("listings", "recommended", "INTEGER NOT NULL DEFAULT 0"),
    ("servers", "modpack", "TEXT NOT NULL DEFAULT ''"),
    ("servers", "random_id", "TEXT NOT NULL DEFAULT ''"),
    ("servers", "join_host", "TEXT NOT NULL DEFAULT ''"),     # its own address, if any
    ("servers", "own_name", "TEXT NOT NULL DEFAULT ''"),      # the first part of it, chosen by its owner, see names.py
    ("servers", "hosts", "TEXT NOT NULL DEFAULT ''"),         # JSON, addresses that an admin gave it
    ("users", "naming", "TEXT NOT NULL DEFAULT ''"),          # JSON, who names their servers' addresses
    ("user_groups", "naming", "TEXT NOT NULL DEFAULT ''"),
    ("listings", "naming", "TEXT NOT NULL DEFAULT ''"),
    ("listings", "sizes", "TEXT NOT NULL DEFAULT ''"),        # JSON, customers pick the size: see sizes.py
    ("servers", "web_page", "TEXT NOT NULL DEFAULT ''"),      # domain/path of its public page
    ("servers", "page_cfg", "TEXT NOT NULL DEFAULT ''"),      # JSON, what that page shows, see pages.py
    ("servers", "import", "TEXT NOT NULL DEFAULT ''"),        # the file its hoster is still waiting for
    ("servers", "unlocked", "INTEGER NOT NULL DEFAULT 0"),    # its owner may change managed files
    ("users", "limits", "TEXT NOT NULL DEFAULT ''"),          # JSON, see limits.py
    ("users", "denied", "TEXT NOT NULL DEFAULT '[]'"),        # JSON list of config.ACTIONS they can't do
    ("imports", "source", "TEXT NOT NULL DEFAULT ''"),        # JSON, the server whose backup it is
    ("users", "look", "TEXT NOT NULL DEFAULT ''"),            # JSON, their own colours, see theme.py
    ("users", "group_id", "INTEGER NOT NULL DEFAULT 0"),      # see groups.py
    ("servers", "asleep", "TEXT NOT NULL DEFAULT ''"),        # deep sleep; who can wake it: owner | admin
    ("servers", "mods_from", "TEXT NOT NULL DEFAULT ''"),     # modrinth | curseforge, '' = as its pack says, see mods.py
    ("servers", "shared", "INTEGER NOT NULL DEFAULT 0"),      # everyone in its owner's group may use it
    # On a copy only, see copies.py:
    ("servers", "copy_of", "INTEGER NOT NULL DEFAULT 0"),     # the server it follows
    ("servers", "copy_kind", "TEXT NOT NULL DEFAULT ''"),     # '' (independent) | shallow | live
    ("servers", "copy_step", "TEXT NOT NULL DEFAULT ''"),     # sync | drop | switch | start | failover
    ("servers", "copy_run", "INTEGER NOT NULL DEFAULT 0"),    # was running when the switch began
    ("servers", "copy_error", "TEXT NOT NULL DEFAULT ''"),
    ("servers", "synced_at", "REAL NOT NULL DEFAULT 0"),
    # How many backups are kept: 0 = none, -1 = no limit. See backups.py.
    ("listings", "backups", "INTEGER NOT NULL DEFAULT 2"),    # on the server
    ("listings", "site_backups", "INTEGER NOT NULL DEFAULT 0"),   # on this machine
    ("servers", "backups", "INTEGER NOT NULL DEFAULT 2"),
    ("servers", "site_backups", "INTEGER NOT NULL DEFAULT 0"),
    ("servers", "backup_cfg", "TEXT NOT NULL DEFAULT ''"),    # JSON, the owner's choices
    ("servers", "backup_dir", "TEXT NOT NULL DEFAULT ''"),    # '' = the folder from the settings
    ("servers", "backup_at", "REAL NOT NULL DEFAULT 0"),
    ("servers", "backup_mark", "TEXT NOT NULL DEFAULT ''"),   # the hoster's sign for "nothing happened since"
    ("servers", "backup_error", "TEXT NOT NULL DEFAULT ''"),
]


def connect() -> sqlite3.Connection:
    site_cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(site_cfg.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema():
    conn = connect()
    with conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        for table, column, definition in MIGRATIONS:
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    conn.close()
    site_cfg.DB_PATH.chmod(0o600)  # holds hoster control tokens


def all(sql: str, *args) -> list[sqlite3.Row]:
    conn = connect()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def one(sql: str, *args) -> sqlite3.Row | None:
    rows = all(sql, *args)
    return rows[0] if rows else None


def run(sql: str, *args) -> sqlite3.Cursor:
    """Execute and commit. Use .lastrowid / .rowcount on the result."""
    conn = connect()
    try:
        with conn:
            return conn.execute(sql, args)
    finally:
        conn.close()


def together(*statements):
    """Several (sql, *args) as one change: all of them or none."""
    conn = connect()
    try:
        with conn:
            for sql, *args in statements:
                conn.execute(sql, args)
    finally:
        conn.close()


def audit(actor: str, action: str, detail: str = ""):
    run("INSERT INTO audit_log (actor, action, detail) VALUES (?,?,?)", actor, action, detail)
