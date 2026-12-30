"""Groups: regular users who share what they were given.

A group has limits (see limits.py) and things its members can't do, just like an account.
What it may use is used up by all its members together. A user is in one group at most,
and admins are in none. Members can share servers with each other, unless `sharing` is off.
"""
import json

import db


class GroupError(RuntimeError):
    pass


def get(group_id):
    return db.one("SELECT * FROM user_groups WHERE id=?", group_id) if group_id else None


def of(user):
    return get(user["group_id"]) if user["role"] == "user" else None


def every() -> list:
    return db.all("SELECT * FROM user_groups ORDER BY name COLLATE NOCASE")


def members(group_id) -> list:
    return db.all("SELECT * FROM users WHERE group_id=? AND role='user' ORDER BY username COLLATE NOCASE", group_id)


def moving(user_id, group_id) -> list[tuple]:
    """The changes that put somebody in a group, or in none (0). What they shared was shared
    with the old group, so that ends."""
    return [("UPDATE servers SET shared=0 WHERE user_id=? AND NOT EXISTS "
             "(SELECT 1 FROM users WHERE id=? AND group_id=?)", user_id, user_id, group_id),
            ("UPDATE users SET group_id=? WHERE id=? AND role='user'", group_id, user_id)]


def save(group_id, name, limits, denied, sharing, member_ids) -> int:
    name = " ".join(name.split())
    if not name or len(name) > 40:
        raise GroupError("Enter a name of up to 40 characters.")
    if db.one("SELECT 1 FROM user_groups WHERE name=? AND id!=?", name, group_id or 0):
        raise GroupError("There is already a group with that name.")
    values = (name, limits, json.dumps(denied), int(sharing))
    if group_id:
        db.run("UPDATE user_groups SET name=?, limits=?, denied=?, sharing=? WHERE id=?", *values, group_id)
    else:
        group_id = db.run("INSERT INTO user_groups (name, limits, denied, sharing) VALUES (?,?,?,?)", *values).lastrowid
    before = {m["id"] for m in members(group_id)}
    db.together(*(change for uid in before - member_ids for change in moving(uid, 0)),
                *(change for uid in member_ids - before for change in moving(uid, group_id)))
    return group_id


def delete(group_id):
    db.together(*(change for m in members(group_id) for change in moving(m["id"], 0)),
                ("DELETE FROM user_groups WHERE id=?", group_id))
