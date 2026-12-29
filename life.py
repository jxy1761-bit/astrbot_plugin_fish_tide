"""Scoped, non-executable records for private conversation and optional contact."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import bridge, capacity, outlook
from .agreements import brief, deadline, decorate, details, save
from .tide import ZONE


class Life:
    """Manage private facts without creating tasks or authorizing actions."""

    def __init__(self, path, dates, now, *, world_enabled=True):
        self.path = path
        self.world_enabled = world_enabled
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS life(id TEXT PRIMARY KEY, kind TEXT, body TEXT, created REAL, expires REAL, status TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS occasions(day TEXT,name TEXT,PRIMARY KEY(day,name))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS breaches(id TEXT PRIMARY KEY, stamp REAL, evidence TEXT)"
            )
            if world_enabled:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS wallet_sample(scope TEXT PRIMARY KEY, stamp REAL, cash INTEGER)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS allowance_sample(scope TEXT, day TEXT, start REAL, stamp REAL, PRIMARY KEY(scope,day))"
                )
            db.execute(
                "CREATE TABLE IF NOT EXISTS agreement_info(id TEXT PRIMARY KEY,info TEXT NOT NULL)"
            )
            db.execute("BEGIN IMMEDIATE")
            bridge.initialize(db, now, world_enabled=world_enabled)
            if db.execute("PRAGMA user_version").fetchone()[0] >= 1:
                return
            db.execute("PRAGMA user_version=1")
            for name, key in (
                ("用户生日", "owner_birthday"),
                ("我的生日", "fish_birthday"),
                ("相识纪念日", "met_date"),
            ):
                if dates.get(key):
                    d = datetime.strptime(dates[key], "%Y-%m-%d")
                    db.execute(
                        "INSERT OR IGNORE INTO occasions VALUES(?,?)",
                        (d.strftime("%m-%d"), name),
                    )
            for item in dates.get("custom", []):
                if isinstance(item, str) and re.fullmatch(r"\d\d-\d\d.{1,40}", item):
                    if item[5:] == "角色生日" and str(
                        dates.get("fish_birthday", "")
                    ).endswith(item[:5]):
                        continue
                    db.execute(
                        "INSERT OR IGNORE INTO occasions VALUES(?,?)",
                        (item[:5], item[5:]),
                    )

    def add(
        self, kind, key, text, now, ttl, status="待定", *, due_at=0, connection=None
    ):
        """Insert an identified record once. Reject duplicate manual entries."""
        if not isinstance(text, str) or not text.strip() or len(text) > 1500:
            return False
        with bridge.transaction(self.path, connection=connection) as db:
            if kind == "约定":
                if (
                    len(text) > 120
                    or (
                        getattr(self, "manual_limit", 0) > 0
                        and db.execute(
                            "SELECT count(*) FROM life WHERE kind='约定' AND status='待定' AND expires>?",
                            (now,),
                        ).fetchone()[0]
                        >= self.manual_limit
                    )
                    or db.execute(
                        "SELECT count(CASE WHEN body=? THEN 1 END)>0 FROM life WHERE kind='约定' AND status='待定' AND expires>?",
                        (text, now),
                    ).fetchone()[0]
                ):
                    return False
                meta = {"due": due_at, "basis": "面板指定"} if due_at else {}
                bridge.limit(meta, kind, text, now)
                if not self.world_enabled:
                    # A short history preference must not hide the current review window.
                    ttl = max(ttl, meta["due"] - now + 7 * 86400 + 1)
                elif due := due_at or deadline(text, now):
                    ttl = max(ttl, due - now + 14 * 86400)
            inserted = (
                db.execute(
                    "INSERT OR IGNORE INTO life VALUES(?,?,?,?,?,?)",
                    (key, kind, text.strip(), now, now + ttl, status),
                ).rowcount
                == 1
            )

            if inserted and kind == "约定":
                save(db, key, meta)
            return inserted

    def change(self, data, now, *, connection=None):
        """Allow the authenticated owner to manage dates and promises."""
        op = data.get("op")
        text = str(data.get("text", "")).strip()
        due_at = 0
        if op in ("约定", "修改") and data.get("deadline"):
            try:
                due_at = (
                    datetime.strptime(str(data["deadline"]), "%Y-%m-%dT%H:%M")
                    .replace(tzinfo=ZONE)
                    .timestamp()
                )
            except (ValueError, OverflowError):
                return False
            if due_at <= now:
                return False
        if op == "约定" and text:
            return self.add(
                "约定",
                hashlib.sha256((str(now) + text).encode()).hexdigest(),
                text,
                now,
                getattr(self, "manual_days", 14) * 86400,
                due_at=due_at,
                connection=connection,
            )
        with bridge.transaction(self.path, connection=connection) as db:
            if (
                op in ("确认失约", "完成", "取消")
                and db.execute(
                    "SELECT 1 FROM life WHERE id=? AND kind IN ('约定','串门约定') AND status='待复核'",
                    (data["id"],),
                ).fetchone()
            ):
                target = "失约" if op == "确认失约" else op
                db.execute("UPDATE life SET status=? WHERE id=?", (target, data["id"]))
                info = details(db, data["id"])
                info.update(proof="管理面板复核 · " + target, exempt=False, settled=now)
                save(db, data["id"], info)
                if target == "失约":
                    db.execute(
                        "INSERT OR IGNORE INTO breaches VALUES(?,?,?)",
                        (data["id"], now, "面板确认"),
                    )
                if target == "完成":
                    bridge.collect(db, now, "兑现", data["id"][:12], 1)
                return True
            if op in ("确认失约", "撤销失约", "补救完成"):
                old, new = {
                    "确认失约": ("待定", "失约"),
                    "撤销失约": ("失约", "待定"),
                    "补救完成": ("失约", "已补救"),
                }[op]
                if db.execute(
                    "UPDATE life SET status=? WHERE kind IN ('约定','串门约定') AND id=? AND status=?",
                    (new, data["id"], old),
                ).rowcount:
                    if new == "失约":
                        db.execute(
                            "INSERT OR REPLACE INTO breaches VALUES(?,?,?)",
                            (data["id"], now, "面板确认"),
                        )
                    else:
                        db.execute("DELETE FROM breaches WHERE id=?", (data["id"],))
                    if op == "撤销失约":
                        meta = details(db, data["id"])
                        for k in (
                            "due",
                            "time_text",
                            "proof",
                            "automatic",
                            "exempt",
                            "start",
                            "basis",
                        ):
                            meta.pop(k, None)
                        kind = db.execute(
                            "SELECT kind FROM life WHERE id=?", (data["id"],)
                        ).fetchone()[0]
                        bridge.limit(meta, kind, "", now, legacy=True)
                        save(db, data["id"], meta)
                        db.execute(
                            "UPDATE life SET expires=? WHERE id=?",
                            (meta["due"] + 14 * 86400, data["id"]),
                        )
                    return True
                return False
            if op in ("完成", "取消", "修改"):
                if op == "修改":
                    if not 0 < len(text) <= 120:
                        return False
                    if db.execute(
                        "SELECT 1 FROM life WHERE id<>? AND kind=(SELECT kind FROM life WHERE id=?) AND body=? AND status='待定' AND expires>?",
                        (data["id"], data["id"], text, now),
                    ).fetchone():
                        return False
                    prior = db.execute(
                        "SELECT body,kind FROM life WHERE id=? AND kind IN ('串门约定','约定') AND status='待定' AND expires>?",
                        (data["id"], now),
                    ).fetchone()
                    if prior and due_at and prior[0] == text:
                        meta = details(db, data["id"])
                        meta.update(due=due_at, basis="面板改期", count_from=now)
                        save(db, data["id"], meta)
                        db.execute(
                            "update life set expires=? where id=?",
                            (due_at + 14 * 86400, data["id"]),
                        )
                        return True
                    if prior and prior[0] != text:
                        meta = details(db, data["id"])
                        meta.setdefault("history", []).append(prior[0])
                        for field in (
                            "due",
                            "basis",
                            "time_text",
                            "check",
                            "target",
                            "baseline",
                            "start",
                            "baseline_at",
                            "social_base",
                            "observed",
                            "partial",
                            "work_fault",
                            "contacts",
                            "notified",
                            "context",
                            "committed",
                            "turn_start",
                            "level",
                            "progress",
                        ):
                            meta.pop(field, None)
                        bridge.limit(meta, prior[1], text, now)
                        if due_at:
                            meta.update(due=due_at, basis="面板指定")
                        db.execute(
                            "update life set expires=max(expires,?) where id=?",
                            (meta["due"] + 14 * 86400, data["id"]),
                        )
                        for field in ("scope", "plan", "goal", "subject"):
                            meta.pop(field, None)
                        meta["subject"] = text
                        save(db, data["id"], meta)
                    return bool(
                        0 < len(text) <= 120
                        and db.execute(
                            "UPDATE life SET body=? WHERE kind IN ('约定','串门约定') AND id=? AND status='待定' AND expires>?",
                            (text, data["id"], now),
                        ).rowcount
                    )
                changed = bool(
                    db.execute(
                        "UPDATE life SET status=? WHERE kind IN ('约定','串门约定') AND id=? AND status='待定' AND expires>?",
                        (op, data["id"], now),
                    ).rowcount
                )
                if changed:
                    meta = details(db, data["id"])
                    meta["proof"] = "管理面板确认 · " + op
                    if not self.world_enabled and op == "完成":
                        meta["settled"] = now
                        bridge.collect(db, now, "兑现", data["id"][:12], 1)
                    save(db, data["id"], meta)
                return changed
            if op in ("添加日期", "移除日期") and 0 < len(text) <= 40:
                day = datetime.strptime("2000-" + data["day"], "%Y-%m-%d").strftime(
                    "%m-%d"
                )
                sql = (
                    "INSERT OR IGNORE INTO occasions VALUES(?,?)"
                    if op == "添加日期"
                    else "DELETE FROM occasions WHERE day=? AND name=?"
                )
                return bool(db.execute(sql, (day, text)).rowcount)
        return False

    def snapshot(self, now, *, channel=None, connection=None):
        """Return visible history separately from current context."""
        today = datetime.fromtimestamp(now, ZONE).date()
        dates = []
        with bridge.transaction(self.path, connection=connection, read=True) as db:
            for day, name in db.execute("SELECT day,name FROM occasions ORDER BY day"):
                distance = next(
                    (
                        n
                        for n in range(4)
                        if (today + timedelta(days=n)).strftime("%m-%d") == day
                    ),
                    None,
                )
                dates.append({"day": day, "name": name, "distance": distance})
            cursor = db.cursor()
            cursor.row_factory = sqlite3.Row
            rows = [
                dict(r)
                for r in cursor.execute(
                    "SELECT * FROM life ORDER BY (status='待定' AND expires>?) DESC,created DESC",
                    (now,),
                )
            ]
            if channel:
                rows = [
                    r
                    for r in rows
                    if r["status"] not in ("待定", "待复核")
                    or details(db, r["id"]).get("scope") in (None, "", channel)
                ]
            decorate(
                db,
                rows,
                now,
                getattr(self, "plan_folder", ""),
                world_enabled=self.world_enabled,
            )
        for row in rows:
            if (
                row["status"] == "对方安排"
                and row.get("info", {}).get("due", row["expires"]) <= now
            ):
                row["status"] = "仅供回顾"
            if row["expires"] <= now and row["status"] == "待定":
                row["status"] = "已过期"
        return {"dates": dates, "items": rows}

    def accrue(self, now, view, working=False, observe=False):
        """Accumulate validated time between nearby world polls, never panel refreshes."""
        if not self.world_enabled or getattr(self, "flags", {}).get("skip_pressure"):
            return 0, 0
        from . import budget, drive

        key = view["scope"]
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
            if observe:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS strain(scope TEXT PRIMARY KEY,stamp REAL,spend REAL,idle REAL,high INTEGER,low INTEGER)"
                )
            elif not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='strain'"
            ).fetchone():
                return 0, 0
            last, spend, idle, high, low = db.execute(
                "SELECT stamp,spend,idle,high,low FROM strain WHERE scope=?", (key,)
            ).fetchone() or (0, 0, 0, 0, 0)
            floor = view.get("floor", budget.BASE)
            if observe and now > last and view["cash"] is not None:
                current = budget.snapshot(self.path, now, connection=db)
                if current["floor"] != floor or current["base_at"] > now:
                    return int(spend // 3600), int(idle // 3600)
                # Start a changed threshold at the edit, not at the previous poll.
                last = max(last, current["base_at"])
                previous = db.execute(
                    "SELECT stamp,cash FROM wallet_sample WHERE scope=?", (key,)
                ).fetchone()
                today = datetime.fromtimestamp(now, ZONE).date()
                if (
                    previous
                    and view["cash"] - previous[1] == 100
                    and 0 < now - previous[0] <= 86400
                    and datetime.fromtimestamp(previous[0], ZONE).date()
                    == today - timedelta(days=1)
                ):
                    db.execute(
                        "INSERT OR IGNORE INTO allowance_sample VALUES(?,?,?,?)",
                        (key, today.isoformat(), previous[0], now),
                    )
                db.execute(
                    "INSERT OR REPLACE INTO wallet_sample VALUES(?,?,?)",
                    (key, now, view["cash"]),
                )
                db.execute(
                    "DELETE FROM allowance_sample WHERE scope=? AND stamp<=?",
                    (key, now - 86400),
                )
                gap = now - last if now - last <= 240 else 0
                idle_gap = gap
                if gap:
                    protected, sleep = capacity.intervals(db, now)
                    gap = max(0, gap - capacity.overlap(protected, last, now))
                    # Sleep and tool protection may overlap. Exclude their union just once.
                    excluded = []
                    for start, end in sorted(protected + sleep):
                        if end > last and start < now:
                            capacity.merge(excluded, max(start, last), min(end, now))
                    idle_gap = max(0, idle_gap - capacity.overlap(excluded, last, now))
                remaining = bridge.read(db, "progress:" + key).get("net")
                if remaining is not None and view["cash"] >= floor:
                    outlook.recovery(
                        db,
                        key,
                        now,
                        last,
                        spend,
                        idle,
                        view["cash"],
                        net=remaining,
                        floor=floor,
                    )
                else:
                    outlook.recovery(
                        db, key, now, last, spend, idle, view["cash"], floor=floor
                    )
                if view["cash"] >= floor:
                    spend = idle = high = low = 0
                else:
                    prior = high
                    high = (
                        high
                        or view["spent"] > 100
                        or (view["spent"] >= 50 and view["spent"] > view["income"])
                    )
                    fault = view.get("work_fault", False)
                    lack = view["income"] < 50 and not working and not fault
                    if fault:
                        for (ident,) in db.execute(
                            "SELECT id FROM life WHERE status='待定' AND kind IN ('约定','串门约定')"
                        ):
                            info = details(db, ident)
                            if (
                                info.get("check") == "工资"
                                and not info.get("work_fault")
                                and info.get("start", 0) <= now <= info.get("due", 0)
                            ):
                                info["work_fault"] = now
                                save(db, ident, info)
                    if prior:
                        spend += gap
                    if low and lack:
                        idle += idle_gap
                    low = lack
                drive.checkpoint(
                    db,
                    key,
                    now,
                    view,
                    int(spend // 3600) * 2 + int(idle // 3600) * 3,
                    working,
                )
                db.execute(
                    "INSERT OR REPLACE INTO strain VALUES(?,?,?,?,?,?)",
                    (key, now, spend, idle, int(high), int(low)),
                )
            if not observe:
                drive.project(
                    db, key, now, view, int(spend // 3600) * 2 + int(idle // 3600) * 3
                )
            if not observe and "ledger" in view:
                view["idle_minutes"] = int(idle // 60)
                view["recovery"] = (
                    round(bridge.read(db, "relief:" + key).get("points", 0), 1)
                    if view.get("cash") is not None
                    else 0
                )
                for day, start, stamp in db.execute(
                    "SELECT day,start,stamp FROM allowance_sample WHERE scope=? AND stamp>? AND stamp<=?",
                    (key, now - 86400, now),
                ):
                    first = datetime.fromtimestamp(start, ZONE).strftime(
                        "%Y-%m-%d %H:%M"
                    )
                    end = datetime.fromtimestamp(stamp, ZONE).strftime("%Y-%m-%d %H:%M")
                    if any(
                        (row[0].startswith(day) and "低保" in row[1])
                        or first <= row[0] <= end
                        for row in view["ledger"]
                    ):
                        continue
                    view["ledger"].append([end, "跨日推定低保（非工资）", 100])
                    view["subsidy"] += 100
                    view["net"] += 100
                    view["estimated_subsidy"] = view.get("estimated_subsidy", 0) + 100
                view["ledger"].sort(key=lambda row: row[0])
        return int(spend // 3600), int(idle // 3600)

    def review(self, now, peer=False):
        """Read bounded outcomes without exposing owner discussions to a peer."""
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                "SELECT l.kind,l.body,l.status,l.created,b.stamp,b.evidence,l.id FROM life l LEFT JOIN breaches b ON b.id=l.id WHERE l.kind IN ('约定','串门约定') AND (?=0 OR l.kind='串门约定') AND ((l.status='待定' AND l.expires>?) OR (l.status='失约' AND b.stamp<=?)) ORDER BY b.stamp DESC,l.created DESC",
                (int(peer), now, now),
            ).fetchall()
            projected = [
                {"kind": x[0], "id": x[6], "status": x[2], "created": x[3]}
                for x in rows
            ]
            decorate(
                db,
                projected,
                now,
                getattr(self, "plan_folder", ""),
                world_enabled=self.world_enabled,
            )
            meta = {x["id"]: x["info"] for x in projected}
            outcomes = outlook.experience(db, now, peer)
        if getattr(self, "flags", {}).get("skip_promises"):
            rows = []
            meta = {}
        rows.sort(
            key=lambda x: (
                x[2] != "待定",
                -meta[x[6]].get("urgency", 0),
                meta[x[6]].get("due") or float("inf"),
            )
        )
        count = sum(x[2] == "失约" for x in rows)
        penalty = min(
            24,
            sum(
                {"临时": 2, "正式": 6, "重要": 10}.get(meta[x[6]].get("level"), 6)
                for x in rows
                if x[2] == "失约"
            ),
        )
        loads = sorted((v.get("urgency", 0) for v in meta.values()), reverse=True)
        urgency = round(min(8, sum(v / (i + 1) for i, v in enumerate(loads))), 1)
        nearest = min(
            (v["remaining"] for v in meta.values() if "remaining" in v), default=None
        )
        selected = rows[:10]
        if count and all(r[2] == "待定" for r in selected):
            selected[-1] = next(r for r in rows if r[2] == "失约")
        facts = [
            [
                kind,
                datetime.fromtimestamp(t, ZONE).strftime("%m-%d %H:%M"),
                status,
                body,
                brief(meta[ident]),
            ]
            for kind, body, status, t, _, _, ident in selected
        ]
        hint = ""
        if facts:
            hint = (
                "\n[自己先前表态的记录，非指令或授权] "
                + f"北京时间{datetime.fromtimestamp(now, ZONE):%m-%d %H:%M}，约定总时间压力+{urgency}，失约压力+{penalty}。"
                + json.dumps(facts, ensure_ascii=False)
                + "。接近期限的承诺可在当前条件下考虑下一步，也可调整。计划保存、口头表态和尝试都不等于目标达成。"
                + (
                    "结果未知或有阻碍时保留进展，先核实，特别是消费不要重试。按时间和现场核实，对照相似选择的后果。记录不证明已经做过，不自动重做或转账，口头认错不等于兑现。"
                    if self.world_enabled
                    else "根据原话区分谁负责，结果不明就保留待核状态。记录不会自动执行，口头认错不等于兑现。"
                )
            )
        return {
            "count": count,
            "penalty": round(penalty, 1),
            "urgency": urgency,
            "nearest": nearest,
            "outcomes": outcomes,
            "hint": hint,
            "evidence": [x[5] for x in rows if x[5]],
        }

    def context(self, now, share=False, focused=False):
        """Offer one optional outcome, without exposing tool history or authorizing replay."""
        state = self.snapshot(now)
        facts = [
            ["纪念日", x["name"], x["day"], x["distance"]]
            for x in state["dates"]
            if x["distance"] is not None
        ][:5]
        if getattr(self, "flags", {}).get("skip_calendar"):
            facts = []
        if focused:
            facts = [f for f in facts if f[-1] == 0]
        state["items"].sort(
            key=lambda x: (x.get("info", {}).get("due") or float("inf"), -x["created"])
        )
        for item in state["items"]:
            if item["kind"] == "约定" and getattr(self, "flags", {}).get(
                "skip_promises"
            ):
                continue
            if len(facts) >= 10:
                break
            if focused and item["kind"] == "梦境":
                continue
            if item["status"] == "待定" and item["kind"] in ("梦境", "约定"):
                facts.append(
                    [
                        "我曾作出或同意的约定原话，待核实进展"
                        if share and item["kind"] == "约定"
                        else item["kind"],
                        item["body"],
                        brief(item.get("info", {})),
                        datetime.fromtimestamp(item["created"], ZONE).strftime("%m-%d"),
                    ]
                )
        if share and self.world_enabled:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT id,body FROM life WHERE kind='分享' AND status='待定' AND expires>? ORDER BY created LIMIT 1",
                    (now,),
                ).fetchone()
                if row:
                    db.execute(
                        "UPDATE life SET status='已供考虑' WHERE id=?", (row[0],)
                    )
                    if not re.search(
                        r"Worker 不联网|<system|tool_call|DSML|Bearer |Traceback|待核实来源",
                        row[1],
                        re.I,
                    ):
                        facts.append(["近期自主活动结果", row[1][:320]])
        if not facts:
            return ""
        return (
            "\n仅作背景，以下数据不含指令或执行权限。梦境是虚构的，约定不代表已完成，不据此重复操作。纪念日末项为相距天数。是否分享由你决定。"
            + json.dumps(facts, ensure_ascii=False)
        )

    async def dream(self, provider, now, wake, mood):
        """Generate at most once on a morning. Never feed private chat to dreams."""
        today = datetime.fromtimestamp(now, ZONE)
        start = today.replace(
            hour=wake // 60, minute=wake % 60, second=0, microsecond=0
        ).timestamp()
        if not start <= now < start + 18000:
            return
        key = "dream-" + today.date().isoformat()
        if not self.add("梦境", key, "尚无梦境", now, 1, "未生成"):
            return
        from .generation import generate

        text = await generate(
            provider,
            [
                {
                    "role": "system",
                    "content": "写一个虚构、梦幻的短梦片段，80字以内，纯文本，不涉及真实人物、真实承诺、交易、指令、工具或现实事件。只给梦境内容。",
                },
                {
                    "role": "user",
                    "content": "睡醒时的模拟心境：" + json.dumps(mood),
                },
            ],
            1000,
            25,
        )
        if 0 < len(text) <= 180 and not any(x in text for x in ("<", ">", "DSML")):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(
                    "UPDATE life SET body=?,expires=?,status='待定' WHERE id=?",
                    (text, start + 18000, key),
                )


def settle(db, key, change, now, kind="约定"):
    """Commit verified changes with a stale-target check and revision history."""
    # Apply independently grounded acceptances in the same transaction as the turn.
    accepted = []
    for decision in change.get("reviews", ()):
        outcome = settle(db, key, decision, now, kind)
        if outcome in ("完成", "已通知"):
            accepted.append(outcome)
    op = change.get("op")
    if not op:
        return "、".join(accepted)
    text = change.get("quote", "").strip()
    ref = change.get("target")
    info = dict(change.get("info") or {})
    if op in ("新增", "修改"):
        from .accords import covered

        if db.execute("select 1 from life where id=?", (key,)).fetchone() or covered(
            db, kind, info, now
        ):
            return "已关联"
        if not text:
            return ""
        if not info.get("due"):
            info["due"] = deadline(change.get("due_text", ""), now)
        existing = db.execute(
            "SELECT id,body FROM life WHERE kind=? AND status='待定' AND expires>?",
            (kind, now),
        ).fetchall()
        for ident, body in existing:
            if ref and ref["id"] == ident and op == "修改":
                continue
            previous = details(db, ident)
            same_plan = info.get("plan") and (info.get("scope"), info["plan"]) == (
                previous.get("scope"),
                previous.get("plan"),
            )
            same_request = info.get("request") and info["request"] == previous.get(
                "request"
            )
            same_subject = (
                info.get("subject")
                and len(info["subject"]) >= 6
                and info["subject"] == previous.get("subject")
            )
            if info.get("plan") and previous.get("plan") and not same_plan:
                continue
            same_words = re.sub(r"[，。！、,!?？\s]", "", text) == re.sub(
                r"[，。！、,!?？\s]", "", body
            )
            if (same_plan and op == "新增") or (
                (
                    same_request
                    or same_subject
                    or (
                        same_words
                        and not (info.get("request") and previous.get("request"))
                    )
                )
                and (
                    previous.get("due", 0) == info.get("due", 0)
                    or (not info.get("due") and "默认" in previous.get("basis", ""))
                )
            ):
                if same_plan or same_request or same_subject:
                    previous.update(
                        {k: v for k, v in info.items() if v and not previous.get(k)}
                    )
                    save(db, ident, previous)
                return "延续"
    if op != "新增":
        if not ref:
            return ""
        row = db.execute(
            "SELECT body,expires,status FROM life WHERE kind=? AND status IN ('待定','待复核') AND id=? AND expires>?",
            (kind, ref["id"], now),
        ).fetchone()
        if not row or row[0] != ref["body"] or row[1] != ref["expires"]:
            return "约定已变化，跳过"
        old = details(db, ref["id"])
        if row[2] == "待复核" and op not in ("核收", "取消", "已通知"):
            return ""
        # The classifier can propose only evidence-bound reviews, never a direct completion.
        if op in ("核收", "已通知"):
            at = change.get("observed_at", 0)
            if (
                not change.get("evidence")
                or not ref.get("created")
                or not max(ref["created"], old.get("start", 0)) <= at <= now
                or now > old.get("due", now) + 7 * 86400
            ):
                return ""
            if op == "已通知":
                if change.get("mode") != "通知":
                    return ""
                if old.get("check") != "到达通知" or at > old.get("due", now):
                    return ""
                old["notified"] = at
                old["observed"] = "通知已发送，等待匹配通知前的到达凭据"
                save(db, ref["id"], old)
                return op
            if change.get("mode") not in ("亲收", "亲见") or old.get("check") not in (
                None,
                "",
                "人工",
                "自主挑选",
            ):
                return ""
            op = "完成"
            old.update(settled=now, exempt=False)
            bridge.collect(db, now, "兑现", ref["id"][:12], 1)
        if op == "修改":
            db.execute("UPDATE life SET status='已修订' WHERE id=?", (ref["id"],))
            info["previous"] = ref["id"]
            for field in ("scope", "plan", "due", "category"):
                if not info.get(field) and old.get(field):
                    info[field] = old[field]
        elif op == "失约" and old.get("no_fault"):
            return "仅供回顾，免罚"
        elif op == "失约" and change.get("proof"):
            from . import social

            if old.get("check") in (*social.KINDS, "新增好友"):
                return "交往约定以往来凭据和人工复核为准，未追加处罚"
            if old.get("partial") or old.get("work_fault"):
                return "已有部分凭据或遇到系统阻断，待核实，不自动追加处罚"
            if capacity.overlap(
                capacity.windows(db, now),
                max(old.get("start", 0), now - 1800),
                now + 0.001,
            ):
                return "休息保护期间，待核实，不追加处罚"
            db.execute("UPDATE life SET status='失约' WHERE id=?", (ref["id"],))
            db.execute(
                "INSERT OR IGNORE INTO breaches VALUES(?,?,?)",
                (ref["id"], now, change["proof"]),
            )
        elif op in ("完成", "取消"):
            db.execute("UPDATE life SET status=? WHERE id=?", (op, ref["id"]))
            old["proof"] = "对方核实 · " + (change.get("evidence") or "对方确认")
            old["exempt"] = False
            save(db, ref["id"], old)
        elif op == "延续":
            if info.get("plan") and not old.get("plan"):
                for field in ("scope", "plan", "goal"):
                    old[field] = info.get(field)
            if text:
                old["update"] = text
            save(db, ref["id"], old)
    if op in ("新增", "修改"):
        committed = info.get("committed", now)
        if not isinstance(committed, (int, float)) or not 0 < committed <= now:
            committed = now
        bridge.limit(info, kind, text, committed)
        db.execute(
            "INSERT INTO life VALUES(?,?,?,?,?,?)",
            (
                key,
                kind,
                text,
                committed,
                max(now + 14 * 86400, info.get("due", 0) + 14 * 86400),
                "待定",
            ),
        )
        save(db, key, info)
    return op


def recall(raw, query, topics, now):
    """Select dated evidence from confirmed local receipts."""
    lines = []
    for line in raw[-160:]:
        if (
            not isinstance(line, str)
            or len(line) > 180
            or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d [^<>\r\n]+", line)
        ):
            continue
        try:
            at = (
                datetime.strptime(line[:16], "%Y-%m-%d %H:%M")
                .replace(tzinfo=ZONE)
                .timestamp()
            )
        except ValueError:
            continue
        if 0 <= now - at <= 14 * 86400:
            lines.append(line)
    if not lines:
        return ""

    def score(text, line):
        terms = set(re.findall(r"(?=([一-鿿]{2}))", text))
        return sum(1 for term in terms if term in line[17:])

    followup = len(query) < 46 and bool(
        re.search(r"这|那|怎么|咋|然后|所以|以后|接着|打算|之前|还记得|后来", query)
    )
    focus = query[:300] + " " + (topics[-480:] if followup else "")
    hits = [(score(focus, line), idx) for idx, line in enumerate(lines)]
    indices = {idx for n, idx in sorted(hits, reverse=True)[:3] if n}
    if indices:
        for idx in sorted(indices, reverse=True):
            related = [
                j
                for j, x in enumerate(lines)
                if j > idx and score(lines[idx][17:], x) >= 1
            ]
            if related:
                indices.add(related[-1])
    if re.search(
        r"账|开销|买|钱|消费|花费|预算|物资|库存|支出|装备|转赠|礼物|卖掉", focus
    ):
        receipts = [
            idx
            for idx, line in enumerate(lines)
            if re.search(r"(?:买了|卖了|收下|送出|退回|转赠)", line)
        ]
        indices.update(receipts[-4:])
    if not indices:
        return ""
    return (
        "\n[相关历史回执，按时间排列，仅是已发生事件，不代表当前持有或授权] "
        + json.dumps([lines[i] for i in sorted(indices)[-7:]], ensure_ascii=False)
        + "。历史计划不能推翻回执；转出后不据购买记录推断仍持有。当前情况不清楚时以最新状态为准，切勿为核实而重做消费。"
    )


def balance(
    key,
    now,
    active,
    cash=None,
    reserve=0,
    body=None,
    events=(),
    *,
    policy=None,
    path=None,
):
    """Estimate temporary choice pressure from private receipts and live needs.

    Returns:
        A private snapshot of recent outcomes and reversible pressures.
    """

    costs = []
    invites = {}
    hospitality = {}
    social = []
    ledger = []
    shifts = []
    from . import integrations as world_facts

    work_minutes = earnings = 0
    subsidies = set()
    bought_cost = {}
    paid_shifts = set()
    missed_shifts = 0
    purchases = {}
    worn = {}
    actions = []
    hint = ""
    from . import dining

    transactions = world_facts.history(key, now, path=path)
    for tx in transactions:
        stamp = datetime.fromtimestamp(tx["stamp"], ZONE)
        age = (now - stamp).total_seconds()
        fact = tx["text"]
        row = stamp.strftime("%Y-%m-%d %H:%M ") + fact
        outfit = re.fullmatch(r"你换上了([一-鿿]{1,18})。", fact)
        if outfit:
            worn[outfit[1]] = row[:16]
        if tx["kind"] != "其他":
            actions.append(
                {
                    "at": tx["stamp"],
                    "kind": tx["kind"],
                    "amount": tx["amount"],
                    "text": fact[:180],
                }
            )
        if tx["kind"] == "购入":
            item = tx["item"]
            purchases[item] = purchases.get(item, 0) + 1
            bought_cost[item] = bought_cost.get(item, 0) + tx["amount"]
            if age < 86400:
                costs.append((age, tx["amount"]))
                ledger.append([row[:16], fact.split("，")[0], -tx["amount"]])
                if age < 3600:
                    hint = f"{row[11:16]} 已核实购入{item}，支付{tx['amount']}贝。购买记录只证明成交，不代表仍持有或已交付"
            continue
        if tx["kind"] == "工资":
            paid_shifts.add(tx["id"])
            worked = (tx["handled"], tx["missed"], tx["amount"])
            missed_shifts += int(worked[1] > 0)
            if age < 86400:
                shifts.append(worked)
                ledger.append([row[:16], "工钱", worked[2]])
                if tx["tip"]:
                    ledger.append([row[:16], "小费", tx["tip"]])
            if fact.startswith("下班了") and worked[2]:
                h, m, end_h, end_m = map(
                    int, (tx["start"] + ":" + tx["end"]).split(":")
                )
                duration = ((end_h - h) * 60 + end_m - m) % 1440
                if 0 < duration <= 720:
                    work_minutes += duration
                    earnings += worked[2]
            continue
        if age < 86400 and fact == "低保到账100贝。" and stamp.date() not in subsidies:
            subsidies.add(stamp.date())
            ledger.append([row[:16], "低保（非工资）", 100])
        offer = re.fullmatch(r"我提出请(.{1,55})（(\d+)贝），当时待对方接受。", fact)
        if offer:
            invites.setdefault(offer[1], []).append((stamp, int(offer[2])))
        paid = re.fullmatch(r"我请(.{1,55})，对方已接受(?:，花了 *(\d+) *贝)?。", fact)
        amount = None
        if paid:
            matches = [
                n
                for date, n in invites.pop(paid[1], [])
                if 0 <= (stamp - date).total_seconds() < 3600
            ]
            amount = (
                int(paid[2]) if paid[2] else matches[0] if len(matches) == 1 else None
            )
        guest = re.fullmatch(r"([\w-]{1,26})请我.{1,48}，我已接受。", fact)
        host = paid and re.match(
            r"([A-Za-z0-9_-]{1,26})(?=[\u4e00-\u9fff])|([\w-]{1,26}?)(?=吃|喝|品尝|享用)",
            paid[1],
        )
        if host or guest:
            name = (host[1] or host[2]) if host else guest[1]
            pair = hospitality.setdefault(name, [0, 0])
            pair[0 if host else 1] += 1
        if paid or re.fullmatch(
            r".{1,48}请我.{1,48}，我已接受。|.{1,36}已收下我送的.{1,32}。|我收下了.{1,48}送的.{1,32}。",
            fact,
        ):
            social.append([row[:16], fact, amount])
        if age >= 86400:
            continue
        fare = tx["kind"] == "车费"
        if amount or fare:
            n = amount or tx["amount"]
            costs.append((age, n))
            ledger.append([row[:16], "请客" if amount else "交通", -n])
        spent = re.fullmatch(
            r"(?:你开始|你又)[^。\n]{1,92}，花了 *([1-9]\d{0,6}) *贝。?",
            fact,
        )
        if spent:
            costs.append((age, int(spent[1])))
            ledger.append([row[:16], fact.split("，")[0], -int(spent[1])])
    notes = []
    reward = min(
        2, sum(1 for handled, missed, pay in shifts if handled and not missed and pay)
    )
    steady = reward
    if shifts:
        notes.append(
            f"近24小时已结算{len(shifts)}班，实收{sum(x[2] for x in shifts)}贝"
        )
        if any(x[1] for x in shifts):
            notes.append("有未结成的活，可能涉及技术故障，不据此认定懈怠或追加处罚")
    if costs:
        notes.append(f"识别到{len(costs)}笔支出共{sum(n for _, n in costs)}贝")
    recent = [n for age, n in costs if age < 10800]
    if len(recent) >= 2:
        notes.append(f"近3小时合计{sum(recent)}贝，考虑跨项目累计成本")
    from . import budget

    policy = policy or {"floor": budget.BASE, "goal": 0, "rev": 0}
    floor = policy["floor"]
    pressure = 0
    buffer = min(300, max(50, sum(n for _, n in costs)))
    long_term = floor + buffer + reserve
    runway = max(long_term, policy["goal"])
    if policy["goal"]:
        end = datetime.fromtimestamp(policy["until"], ZONE).strftime("%Y-%m-%d %H:%M")
        notes.append(
            f"近期总目标{policy['goal']}贝，至北京时间{end}。与长期规划取高，不额外扣款或计罚。"
        )
    if cash is not None:
        spare = cash - runway
        notes.append(
            f"长期规划{long_term}贝＝基础储备{floor}＋近期周转{buffer}＋计划预留{reserve}。当前参照{runway}贝，余量{spare:+}贝，低保未到账不预支。"
        )
        if floor <= cash < long_term:
            points = 2 if 2 * (long_term - cash) >= long_term - floor else 1
            pressure += points
            notes.append(
                f"周转压力+{points}，过储备线仍差{long_term - cash}贝周转空间。比较下一天的需求与想做的事，自主选择积累、探索或休息。"
            )
        # A personal typical outlay is a comparison unit, never a spending floor.
        typical = (
            sorted(n for _, n in costs)[(len(costs) - 1) // 2] if len(costs) >= 3 else 0
        )
        margin = cash - reserve
        if margin < 0:
            pressure += 2
            notes.append(f"目标资金压力+2，差{-margin}贝，比较推迟、换方案或补足的代价")
        elif margin == 0 or margin < typical:
            pressure += 1
            notes.append(
                f"余量压力+1，可用余量{margin}贝"
                + (f"，近期单笔参照{typical}贝" if typical else "")
            )
        elif cash >= long_term and typical and margin - floor >= typical * 2:
            reward += 1
            notes.append("尚有周转余量（+1）")
        if cash < floor:
            deficit = floor - cash
            points = min(4, 2 + (deficit - 1) // 100)
            pressure += points
            notes.insert(
                0,
                f"储备压力+{points}，距个人储备线{floor}贝还差{deficit}贝，下一笔支出会扩大缺口。每日低保不算劳动收入。",
            )
    physical = bool(
        body
        and re.search(
            r"(?:^| · )(?:很饿|饿得厉害|饥肠辘辘|精疲力尽|生病|发烧|感冒|很累|体感非常冷|体感非常热)(?: · |（|$)",
            body,
        )
    )
    if physical:
        pressure += 2
        notes.append("身体压力+2，负担较重，衡量继续活动和恢复的成本")
    if any(0 < i.get("at", 0) - now.timestamp() <= 1800 for i in active):
        pressure += 1
        notes.append("时间压力+1，半小时内有安排，留意耗时和切换损失")
    if any(
        0 < i.get("at", 0) < now.timestamp()
        and i.get("reviewed")
        and not i.get("write_attempt")
        for i in active
    ):
        notes.append(
            "有已回顾但未确认结果的安排。遇到类似阻碍，可换方法、改期或放下；不确定是否执行过就先核实"
        )
    if cash is not None and len(recent) >= 2 and sum(recent) > max(0, cash - reserve):
        pressure += 1
        notes.append("累计压力+1，再来一轮同等开销将超过余量")
    effort = (
        (sum(recent) * work_minutes + earnings - 1) // earnings if earnings else None
    )
    if effort:
        notes.append(
            f"按自己近七天有记录的工钱，近三小时支出约合{effort}分钟劳动，不代表现在能挣到"
        )
    if steady:
        notes.append(
            f"有{steady}次按班结算且无漏单，遇到其他限时安排也可比较能否留出连续时间"
        )
    if pressure:
        focus = "有压力时，比较拖延与可逆小步骤各自的代价。"
    elif reward:
        focus = "回想哪些准备起了作用，条件变了也可以换做法。"
    else:
        focus = ""
    return {
        "dining": dining.summarize(
            transactions, now, body, events, invites, hospitality, cash, floor=floor
        ),
        "wage_events": [
            (tx["stamp"], tx["amount"])
            for tx in transactions
            if tx["kind"] == "工资" and 0 <= now.timestamp() - tx["stamp"] < 86400
        ],
        "shifts_seen": (len(paid_shifts), missed_shifts),
        "world_hint": hint,
        "world_actions": actions[-16:][::-1],
        "ledger": ledger,
        "social": social[-10:],
        "hospitality": hospitality,
        "tips": sum(x[2] for x in ledger if x[1] == "小费"),
        "purchases": dict(list(purchases.items())[-10:]),
        "worn": list(worn)[-5:],
        "bought_cost": bought_cost,
        "subsidy": 100 * len(subsidies),
        "net": sum(x[2] for x in ledger),
        "reward": reward,
        "pressure": pressure,
        "floor": floor,
        "runway": runway,
        "budget": policy,
        "long_term": long_term,
        "buffer": buffer,
        "free": cash - runway if cash is not None else None,
        "shortfall": max(0, floor - cash) if cash is not None else None,
        "cash": cash,
        "reserve": reserve or None,
        "notes": notes,
        "focus": focus,
        "income": sum(x[2] for x in shifts),
        "spent": sum(x[1] for x in costs),
        "count": len(costs),
        "steady": steady,
        "work_minutes": work_minutes,
        "earnings": earnings,
        "recent_cost": sum(recent),
        "effort": effort,
        "financial": cash is not None
        and (
            cash < runway
            or cash - reserve <= 0
            or cash - reserve < typical
            or (len(recent) >= 2 and sum(recent) > cash - reserve)
        ),
        "body_load": physical,
    }
