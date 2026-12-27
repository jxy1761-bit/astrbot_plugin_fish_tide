"""Append-only, paired Tide notes with per-version local read state."""

import re
import sqlite3
import time
from contextlib import closing, contextmanager

from .shared_days import calendar, digest

OPS = ("create", "add", "reply", "edit", "withdraw")
FIELDS = "seq,id,author,day,at,op,thread,target,root,body,ref".split(",")
HEX = re.compile("[a-f0-9]{32}")


class Book:
    """Each side is the sole authority for its own ordered stream."""

    def __init__(self, path, space, role, *, mode):
        if mode not in ("纯陪伴", "外部世界"):
            raise ValueError("Unsupported sharing mode")
        self.mode = mode
        # Only explicit world mode may reuse the v1.0 mixed stream key.
        self.space = space if mode == "外部世界" else digest(space, mode)
        self.path, self.role = path, role
        self.peer = {"a": "b", "b": "a"}[role]

    @contextmanager
    def _open(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=0.6)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS tide_shared(
                space TEXT,seq INTEGER,id TEXT,author TEXT,day TEXT,at INTEGER,
                op TEXT,thread TEXT,target TEXT,root TEXT,body TEXT,ref TEXT,
                seen INTEGER DEFAULT 0,notified INTEGER DEFAULT 0,
                PRIMARY KEY(space,id), UNIQUE(space,author,seq))""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS shared_day ON tide_shared(space,day,at)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS shared_root ON tide_shared(space,root,seq)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS shared_inbox ON tide_shared(space,author,notified) WHERE seen=0"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS shared_thread ON tide_shared(space,thread,author)"
            )
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _last(self, db, role):
        row = db.execute(
            "SELECT seq,id FROM tide_shared WHERE space=? AND author=? ORDER BY seq DESC LIMIT 1",
            (self.space, role),
        ).fetchone()
        return list(row) if row else [0, ""]

    def cursor(self):
        """Return the last durably stored foreign checkpoint."""
        with self._open() as db:
            return self._last(db, self.peer)

    def _insert(self, db, r):
        db.execute(
            "INSERT INTO tide_shared(space,"
            + ",".join(FIELDS)
            + ") VALUES(?, "
            + ",".join("?" for _ in FIELDS)
            + ")",
            (self.space, *(r[k] for k in FIELDS)),
        )

    def publish(self, op, day="", text="", target="", ref=""):
        """Commit one attributed contribution; identical retries return its ID."""
        if op not in OPS or not all(
            isinstance(v, str) for v in (day, text, target, ref)
        ):
            raise ValueError("参数无效")
        if bool(target) != (op != "create") or (target and not HEX.fullmatch(target)):
            raise ValueError("请指定正确的记录编号")
        day = calendar(day)[0] if op == "create" or day else ""
        text = text.strip()
        if (
            (op == "withdraw") != (not text)
            or len(text) > 360
            or (ref and not HEX.fullmatch(ref))
            or (ref and (op == "withdraw" or self.mode == "纯陪伴"))
        ):
            raise ValueError("正文或引用不符合要求")
        if re.search(
            r"[\x00-\x08\x0b-\x1f]|(?:https?://|file://|[A-Za-z]:[\\/]|<\s*(?:system|tool|think)\b|<｜DSML｜)",
            text,
            re.I,
        ):
            raise ValueError("请只分享简短的生活文字")
        with self._open(True) as db:
            prior = None
            if target:
                prior = db.execute(
                    "SELECT * FROM tide_shared WHERE space=? AND id=?",
                    (self.space, target),
                ).fetchone()
                if not prior or (day and day != prior["day"]):
                    raise ValueError("请先查看同日原记录")
                day = prior["day"]
            key = digest(self.space, self.role, op, day, text, target, ref)
            if db.execute(
                "SELECT 1 FROM tide_shared WHERE space=? AND id=?", (self.space, key)
            ).fetchone():
                return {"id": key, "duplicate": True}
            root = key
            if prior:
                latest = db.execute(
                    "SELECT * FROM tide_shared WHERE space=? AND root=? ORDER BY seq DESC LIMIT 1",
                    (self.space, prior["root"]),
                ).fetchone()
                if latest["id"] != target or latest["op"] == "withdraw":
                    raise ValueError("原文已更新或撤回，请重新查看")
                if op in ("edit", "withdraw"):
                    if prior["author"] != self.role:
                        raise ValueError("只能更改自己的文字")
                    root = prior["root"]
                    if op == "edit" and prior["body"] == text and prior["ref"] == ref:
                        return {"id": target, "duplicate": True}
            row = {
                "seq": self._last(db, self.role)[0] + 1,
                "id": key,
                "author": self.role,
                "day": day,
                "at": int(time.time()),
                "op": op,
                "thread": prior["thread"] if prior else key,
                "target": target,
                "root": root,
                "body": text,
                "ref": ref,
            }
            self._insert(db, row)
            return {"id": key, "day": day, "author": self.role, "duplicate": False}

    def export(self, cursor):
        """Export only this node's authored prefix. Never reflect peer material."""
        if (
            not isinstance(cursor, list)
            or len(cursor) != 2
            or type(cursor[0]) is not int
            or not isinstance(cursor[1], str)
            or (not HEX.fullmatch(cursor[1]) if cursor[0] else bool(cursor[1]))
            or not 0 <= cursor[0] < 2**53
        ):
            raise ValueError("Bad cursor")
        with self._open() as db:
            db.execute("BEGIN")
            if (
                cursor[0]
                and not db.execute(
                    "SELECT 1 FROM tide_shared WHERE space=? AND author=? AND seq=? AND id=?",
                    (self.space, self.role, *cursor),
                ).fetchone()
            ):
                raise ValueError("Checkpoint mismatch")
            rows = db.execute(
                """SELECT s.*,EXISTS(SELECT 1 FROM tide_shared x WHERE x.space=s.space AND x.root=s.root AND x.op='withdraw') AS hidden
              FROM tide_shared s WHERE space=? AND author=? AND seq>? ORDER BY seq LIMIT 41""",
                (self.space, self.role, cursor[0]),
            ).fetchall()
            return {
                "mode": self.mode,
                "more": len(rows) > 40,
                "changes": [
                    {
                        k: ("" if r["hidden"] and k in ("body", "ref") else r[k])
                        for k in FIELDS
                    }
                    for r in rows[:40]
                ],
            }

    def merge(self, packet):
        """Validate one authenticated delta atomically, rejecting forks and gaps."""
        if (
            not isinstance(packet, dict)
            or packet.get("mode") != self.mode
            or type(packet.get("more")) is not bool
            or ("timeline" in packet and self.mode == "纯陪伴")
        ):
            raise ValueError("Invalid sharing mode")
        rows = packet.get("changes")
        if not isinstance(rows, list) or len(rows) > 40:
            raise ValueError("Invalid delta")
        with self._open(True) as db:
            seq = self._last(db, self.peer)[0]
            for r in rows:
                if (
                    not isinstance(r, dict)
                    or set(r) != set(FIELDS)
                    or r["op"] not in OPS
                    or (r["ref"] and self.mode == "纯陪伴")
                    or r["author"] != self.peer
                    or any(
                        type(r[k]) is not int or not 0 < r[k] < 2**53
                        for k in ("seq", "at")
                    )
                    or any(
                        not isinstance(r[k], str) or len(r[k]) > 360
                        for k in FIELDS
                        if k not in ("seq", "at")
                    )
                    or any(not HEX.fullmatch(r[k]) for k in ("id", "root", "thread"))
                    or any(r[k] and not HEX.fullmatch(r[k]) for k in ("ref", "target"))
                    or re.search(
                        r"[\x00-\x08\x0b-\x1f]|(?:https?://|file://|[A-Za-z]:[\\/]|<\s*(?:system|tool|think)\b|<｜DSML｜)",
                        r["body"],
                        re.I,
                    )
                    or not r["day"]
                    or not calendar(r["day"])
                ):
                    raise ValueError("Invalid origin")
                if r["seq"] <= seq:
                    if not db.execute(
                        "SELECT 1 FROM tide_shared WHERE space=? AND author=? AND seq=? AND id=?",
                        (self.space, self.peer, r["seq"], r["id"]),
                    ).fetchone():
                        raise ValueError("Forked stream")
                    continue
                if r["seq"] != seq + 1:
                    raise ValueError("Missing version")
                if r["op"] in ("edit", "withdraw"):
                    base = db.execute(
                        "SELECT * FROM tide_shared WHERE space=? AND author=? AND root=? ORDER BY seq DESC LIMIT 1",
                        (self.space, self.peer, r["root"]),
                    ).fetchone()
                    if (
                        not base
                        or base["op"] == "withdraw"
                        or any(base[k] != r[k] for k in ("thread", "day"))
                        or base["id"] != r["target"]
                    ):
                        raise ValueError("Invalid edit")
                elif r["root"] != r["id"] or (
                    r["op"] == "create" and (r["thread"] != r["id"] or r["target"])
                ):
                    raise ValueError("Invalid thread")
                elif (
                    r["op"] != "create"
                    and not db.execute(
                        "SELECT 1 FROM tide_shared WHERE space=? AND id=? AND thread=? AND day=?",
                        (self.space, r["target"], r["thread"], r["day"]),
                    ).fetchone()
                ):
                    raise ValueError("Missing parent")
                self._insert(db, r)
                if r["op"] == "withdraw":
                    db.execute(
                        "UPDATE tide_shared SET body='',ref='' WHERE space=? AND author=? AND root=?",
                        (self.space, self.peer, r["root"]),
                    )
                seq += 1

    def _unread(self, db, notify=False):
        return db.execute(
            """SELECT s.id FROM tide_shared s WHERE s.space=? AND s.author=? AND seen=0 AND s.body!=''
          AND (?=0 OR notified=0) AND NOT EXISTS(SELECT 1 FROM tide_shared t WHERE t.space=s.space AND t.root=s.root AND t.seq>s.seq)""",
            (self.space, self.peer, int(notify)),
        ).fetchall()

    def notice(self):
        """Offer a count once, independent of actual viewing."""
        with self._open(True) as db:
            ids = self._unread(db, True)
            db.executemany(
                "UPDATE tide_shared SET notified=1 WHERE space=? AND id=?",
                [(self.space, r[0]) for r in ids],
            )
            return len(ids)

    def seen(self, ids):
        """Mark only exact versions presented to this local character."""
        with self._open(True) as db:
            db.executemany(
                "UPDATE tide_shared SET seen=1 WHERE space=? AND author=? AND id=?",
                [(self.space, self.peer, k) for k in ids],
            )

    def page(self, day, offset=0, unread=False, history=False):
        """Show current versions with authorship, including the original reply target."""
        with self._open() as db:
            db.execute("BEGIN")
            pending = {r[0] for r in self._unread(db)}
            entries = db.execute(
                """SELECT s.*,a.op AS original,a.target AS parent,a.at AS created
             FROM tide_shared s JOIN tide_shared a ON a.space=s.space AND a.id=s.root
             WHERE s.space=? AND ((?=0 AND s.day=?) OR (?=1 AND s.author=? AND s.seen=0))
               AND s.body!='' AND NOT EXISTS(
                SELECT 1 FROM tide_shared t WHERE t.space=s.space AND t.root=s.root AND t.seq>s.seq)
             ORDER BY s.at DESC,CASE WHEN a.op='create' THEN 0 ELSE 1 END,s.seq DESC,s.id DESC""",
                (self.space, int(unread), day, int(unread), self.peer),
            ).fetchall()
            authors = {}
            for r in entries:
                if r["original"] != "reply":
                    authors.setdefault(r["thread"], set()).add(r["author"])
            if unread:
                entries = [r for r in entries if r["id"] in pending]
            rows = []
            for r in entries[offset : offset + 8]:
                item = {k: r[k] for k in (*FIELDS, "original", "parent", "created")}
                item.update(
                    unread=r["id"] in pending,
                    joint=(
                        len(authors.get(r["thread"], ())) == 2
                        if not unread
                        else db.execute(
                            """SELECT count(DISTINCT s.author) FROM tide_shared s JOIN tide_shared a ON a.space=s.space AND a.id=s.root
                              WHERE s.space=? AND s.thread=? AND s.body!='' AND a.op!='reply'
                              AND NOT EXISTS (SELECT 1 FROM tide_shared t WHERE t.space=s.space AND t.root=s.root AND t.seq>s.seq)""",
                            (self.space, r["thread"]),
                        ).fetchone()[0]
                        == 2
                    ),
                )
                if history:
                    title = db.execute(
                        "SELECT author,body FROM tide_shared WHERE space=? AND root=? ORDER BY seq DESC LIMIT 1",
                        (self.space, r["thread"]),
                    ).fetchone()
                    item["subject"] = (
                        title["body"][:32]
                        if title and title["body"]
                        else "发起人已撤回原文"
                    )
                    if r["parent"]:
                        parent = db.execute(
                            "SELECT author FROM tide_shared WHERE space=? AND id=?",
                            (self.space, r["parent"]),
                        ).fetchone()
                        item["to"] = parent["author"] if parent else ""
                if history and r["op"] == "edit":
                    item["versions"] = [
                        dict(v)
                        for v in db.execute(
                            "SELECT id,at,body,ref FROM tide_shared WHERE space=? AND root=? AND seq<? ORDER BY seq DESC",
                            (self.space, r["root"], r["seq"]),
                        )
                    ]
                rows.append(item)
            return {
                "rows": rows,
                "total": len(entries),
                "unread": len(pending),
                "next": offset + 8 if offset + 8 < len(entries) else None,
            }
