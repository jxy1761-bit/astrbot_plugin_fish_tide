"""Read confirmed LAN agreements and bind their IDs to local Tide entries."""

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta

from .agreements import deadline, details, plans, save
from .tide import ZONE


def _dated_topic(topic: str, day: date) -> str:
    def resolve(match):
        when = match[0]
        offset = {"今": 0, "明": 1, "后": 2, "大": 3}[when[0]]
        suffix = {"早": "早上", "晚": "晚上", "晨": "早晨"}.get(when[-1], "")
        if suffix and topic[match.end() :].startswith(("上", "晨", "些", "点")):
            suffix = when[-1]
        return f"{day + timedelta(days=offset)}{suffix}"

    return re.sub(r"大后天|后天|[今明][天早晚晨]", resolve, topic)


def _plans(db, thread):
    rows = db.execute(
        """SELECT m.message_id,m.direction,n.body,m.created_at FROM messages m
        JOIN joint_notes n ON n.mid=m.message_id WHERE m.thread_id=? AND m.kind='chat'
        AND m.status IN ('sent','received','received_final') AND m.created_at>?
        ORDER BY m.id""",
        (thread, time.time() - 7 * 86400),
    )
    plans = {}
    for mid, direction, raw, created in rows:
        mine = direction == "out"
        note = json.loads(raw)
        op = note.get("op")
        ref = note.get("ref")
        if op == "offer":
            offered = datetime.fromtimestamp(created, ZONE).date()
            plans[mid] = {
                "topic": _dated_topic(note["topic"], offered),
                "offered": offered,
                "actor": mine == note["self"],
                "mine": mine,
                "action": note["action"],
                "state": "pending",
            }
        elif ref in plans:
            item = plans[ref]
            if op == "agree" and item["mine"] != mine and item["state"] == "pending":
                item["state"] = "agreed"
            if op == "cancel" and item["state"] in ("pending", "agreed"):
                item["state"] = "cancel"
        for key, state in note.get("proof", {}).items():
            if (
                key in plans
                and plans[key]["actor"] == mine
                and plans[key]["state"] in ("agreed", "check")
            ):
                plans[key]["state"] = state
    for key, state in db.execute("SELECT mid,state FROM joint_attempts"):
        if key in plans:
            plans[key]["state"] = state
    return plans


def sync(path, thread, scope, now, config):
    """Synchronize only the explicitly bound thread of an authorized service."""
    from .agreements import peer_database

    lan = peer_database(config)
    if not lan:
        return
    if not thread or not lan.is_file():
        return
    with closing(
        sqlite3.connect(lan.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.35)
    ) as link:
        if not link.execute(
            "SELECT 1 FROM sqlite_master WHERE name='joint_notes'"
        ).fetchone():
            return
        decisions = _plans(link, thread)
        if not decisions:
            return
        pairs = link.execute(
            """SELECT m.message_id,m.created_at,m.text,m.direction,n.body
                FROM messages m JOIN joint_notes n ON n.mid=m.message_id
                WHERE m.thread_id=? AND m.kind='chat' AND m.created_at>?
                AND ((m.direction='in' AND m.status IN ('received','received_final'))
                  OR (m.direction='out' AND m.status='sent')) ORDER BY m.id""",
            (thread, now - 7 * 86400),
        ).fetchall()
    offers = {m: (sent, body, direction) for m, sent, body, direction, _ in pairs}
    private = plans(scope, config["plan_folder"]) if scope else {}
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS tide_links(mid TEXT PRIMARY KEY, life_id TEXT NOT NULL, at REAL NOT NULL)"
        )
        db.execute("DELETE FROM tide_links WHERE at<?", (now - 30 * 86400,))
        for ack, at, answer, direction, raw in pairs:
            note = json.loads(raw)
            mid = note.get("ref")
            decision = decisions.get(mid)
            if note.get("op") != "agree" or not decision or mid not in offers:
                continue
            sent, text, author = offers[mid]
            if author == direction or at < sent:
                continue
            linked = db.execute(
                "SELECT life_id FROM tide_links WHERE mid=?", (mid,)
            ).fetchone()
            if linked:
                if private and decision["state"] == "agreed":
                    current = details(db, linked[0])
                    if current.get("meet") and not current.get("local_review"):
                        matches = [
                            v
                            for v in private.values()
                            if v.get("state") == "open"
                            and v.get("at") == current["meet"]
                            and similar(decision["topic"], v.get("goal", ""))
                        ]
                        if len(matches) == 1:
                            current["local_review"] = matches[0]["id"]
                            save(db, linked[0], current)
                if decision["state"] == "cancel":
                    ids = [
                        r[0]
                        for r in db.execute(
                            "SELECT mid FROM tide_links WHERE life_id=?", (linked[0],)
                        )
                    ]
                    others = [
                        other
                        for other in ids
                        if decisions.get(other, {}).get("state") == "agreed"
                    ]
                    if not others and all(
                        decisions.get(other, {}).get("state") == "cancel"
                        for other in ids
                    ):
                        db.execute(
                            "UPDATE life SET status='取消' WHERE id=? AND status IN ('待定','待复核')",
                            (linked[0],),
                        )
                    elif len(others) == 1:
                        remaining = decisions[others[0]]["topic"]
                        old = details(db, linked[0])
                        if old.get("update") or old.get("joint") != others[0]:
                            old.update(
                                joint=others[0],
                                subject=remaining,
                                merge="已撤销的部分不再提醒",
                            )
                            old.pop("update", None)
                            new_time = deadline(remaining, offers[others[0]][0])
                            if not new_time or new_time != old.get("meet"):
                                old.pop("meet", None)
                                old.pop("local_review", None)
                            save(db, linked[0], old)
                            db.execute(
                                "UPDATE life SET body=? WHERE id=? AND status IN ('待定','待复核')",
                                (remaining, linked[0]),
                            )
                continue
            if decision["state"] != "agreed" or at < now - 86400:
                continue
            topic = decision["topic"]
            when = deadline(topic, sent)
            day = re.search(r"20\d\d-\d\d-\d\d", topic)
            if day:
                try:
                    start = datetime.fromisoformat(day[0]).replace(tzinfo=ZONE)
                except ValueError:
                    continue
                due = (start + timedelta(days=1)).timestamp()
            else:
                due = at + 86400
            if due <= now:
                continue
            # A meeting time is a milestone, not a deadline for all following activities.
            own = text if author == "out" else answer
            candidates = []
            for k, b, created in db.execute(
                """SELECT id,body,created FROM life WHERE kind='串门约定'
                              AND created BETWEEN ? AND ?""",
                (sent - 60, at + 60),
            ):
                item = details(db, k)
                if (
                    item.get("joint") == mid
                    or b == topic
                    or (
                        item.get("answer", "").strip() == own.strip()
                        and abs(created - (sent if author == "out" else at)) < 45
                    )
                ):
                    candidates.append(k)
            folded = False
            if not candidates and day and not decision.get("action"):
                # Group a dated division of work with a unique, jointly confirmed
                # meeting in the same thread. Do not group two independent times.
                related = []
                for pk, body in db.execute(
                    """SELECT id,body FROM life WHERE kind='串门约定' AND status='待定'
                                    AND created BETWEEN ? AND ?""",
                    (at - 900, at),
                ):
                    old = details(db, pk)
                    prev = old.get("joint")
                    if (
                        prev not in offers
                        or not old.get("no_fault")
                        or old.get("check") != "共同安排"
                        or decisions.get(prev, {}).get("action")
                        or old.get("due") != due
                        or day[0] not in body
                        or decisions.get(prev, {}).get("state") != "agreed"
                        or not similar(body, topic)
                    ):
                        continue
                    if bool(old.get("meet")) != bool(sent < when < due):
                        related.append(pk)
                if len(related) == 1:
                    candidates = related
                    folded = True
            if len(candidates) > 1:
                continue
            key = (
                candidates[0]
                if candidates
                else hashlib.sha256(
                    ("joint/" + thread + "/" + mid).encode()
                ).hexdigest()
            )
            info = details(db, key)
            if not candidates:
                db.execute(
                    "INSERT OR IGNORE INTO life VALUES(?,?,?,?,?,?)",
                    (key, "串门约定", topic, at, due + 14 * 86400, "待定"),
                )
                info = {
                    "check": "共同安排",
                    "level": "临时",
                    "no_fault": True,
                    "subject": topic,
                    "due": due,
                    "count_from": at,
                    "basis": "约定当日结束" if day else "共同安排 · 24小时",
                    "origin_scope": scope or "",
                    "category": "其他",
                    "origin": "串门双方确认",
                }
            if folded:
                old_topic = info.get("subject", "")
                info["merge"] = "同一活动的分工和时间分别确认"
                if sent < when < due:
                    info.update(update=old_topic, subject=topic)
                    db.execute("UPDATE life SET body=? WHERE id=?", (topic, key))
                else:
                    info.update(update=topic)
            info.update(joint=mid, ack=ack, joint_at=at, actor="双方")
            if when and sent < when < due:
                info["meet"] = when
                choices = [
                    v
                    for v in private.values()
                    if v.get("state") == "open"
                    and v.get("at") == when
                    and similar(topic, v.get("goal", ""))
                ]
                if len(choices) == 1:
                    info["local_review"] = choices[0]["id"]
            save(db, key, info)
            db.execute("INSERT OR IGNORE INTO tide_links VALUES(?,?,?)", (mid, key, at))


def similar(left, right):
    """Require meaningful shared text in addition to an exact meeting time."""

    def pieces(s):
        s = re.sub(r"[0-9年月日时点\W]", " ", s)
        return {s[i : i + 3] for i in range(len(s) - 2) if " " not in s[i : i + 3]}

    return len(pieces(left) & pieces(right)) >= 2


def covered(db, kind, info, now):
    """Find an existing, confirmed shared entry without exposing private plan text."""
    at = info.get("committed", now)
    topic = info.get("answer", "")
    for k, body, created in db.execute(
        """SELECT id,body,created FROM life WHERE kind='串门约定'
                AND created BETWEEN ? AND ?""",
        (at - 1800, at + 1800),
    ):
        old = details(db, k)
        if not old.get("joint"):
            continue
        if info.get("plan") and old.get("local_review") == info["plan"]:
            return True
        if kind == "串门约定" and (abs(at - created) < 12 or similar(body, topic)):
            if info.get("check") not in ("原文转达", "到达报信", "现场回报") and (
                similar(body, topic) or similar(body, info.get("request", ""))
            ):
                return True
    return False
