#!/usr/bin/env python3
"""Initialize the site database and create the initial superadmin.

Credentials come from SITE_ADMIN_USER / SITE_ADMIN_PASS (set by
./mchoster-site after prompting). If the database already has users, this
is a no-op, so re-running ./mchoster-site never resets anything.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auth
import db

db.init_schema()
if "--check" in sys.argv:  # exit 0 when an admin already exists
    raise SystemExit(0 if db.one("SELECT 1 FROM users WHERE role='superadmin'") else 1)
if db.one("SELECT 1 FROM users WHERE role='superadmin'"):
    print("[site] an admin already exists - leaving the database alone")
    raise SystemExit(0)

username = os.environ.get("SITE_ADMIN_USER", "").strip()
password = os.environ.get("SITE_ADMIN_PASS", "")
if not auth.USERNAME.fullmatch(username) or len(password) < 8:
    sys.exit("[site] username must be 3-32 letters, digits, . _ or -; password 8+ characters")
db.run("INSERT INTO users (username, password_hash, role, perms) VALUES (?,?,'superadmin','[]')",
       username, auth.hash_password(password))
print(f"[site] created admin '{username}'")
