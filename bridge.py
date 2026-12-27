"""Review local promises and optionally use authenticated world observations."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta

from . import capacity, integrations
from .agreements import deadline, details, save
from .tide import ZONE


COMPANION_PINS = frozenset(
    {"joy", "mood", "rest", "promises", "together", "diary", "dates", "dreams"}
)
_WORLD_PINS = COMPANION_PINS | {
    "stress",
    "money",
    "talk",
    "drives",
    "lessons",
    "world",
    "gear",
    "labor",
    "audit",
}


def limit(info, kind, body, at, *, legacy=False):
    """Resolve an explicit date or grant a finite review window."""
    if info.get("due") and not legacy:
        return
    if info.get("due", 0) > at:
        info.setdefault("basis", "原约定时间")
        return
    info["count_from"] = at
    raw = info.get("time_text") or ("" if info.get("eta") else body)
    due = 0 if legacy else deadline(raw, at)
    if not due and not legacy:
        rel = re.search(r"(\d{1,3})\s*(分钟|小时|天)(?:之?内|后)", raw)
        if rel and int(rel[1]):
            due = at + int(rel[1]) * {"分钟": 60, "小时": 3600, "天": 86400}[rel[2]]
    if due:
        info.update(due=due, basis="约定原话")
    else:
        hours = 6 if info.get("level") == "临时" else (24 if kind == "串门约定" else 72)
        info.update(
            due=at + hours * 3600,
            basis=("旧记录重新计时" if legacy else "默认时限") + f" · {hours}小时",
        )


def initialize(db, now, *, world_enabled=True):
    """Migrate open entries once, preserving every historical status."""
    if world_enabled:
        db.execute(
            "CREATE TABLE IF NOT EXISTS world_rest(kind TEXT PRIMARY KEY, marker TEXT, stamp REAL)"
        )
    db.execute("CREATE TABLE IF NOT EXISTS tide_bridge(k TEXT PRIMARY KEY, v TEXT)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS tide_receipts(k TEXT PRIMARY KEY,stamp REAL, kind TEXT, fact TEXT,amount INTEGER)"
    )
    if db.execute("select 1 from tide_bridge where k='init'").fetchone():
        return
    for key, kind, body, expires in db.execute(
        "select id,kind,body,expires from life where kind in ('约定','串门约定') and status='待定'"
    ).fetchall():
        info = details(db, key)
        if expires <= now:
            db.execute("update life set status='已过期' where id=?", (key,))
            continue
        limit(info, kind, body, now, legacy=True)
        save(db, key, info)
        db.execute(
            "update life set expires=max(expires,?) where id=?",
            (info["due"] + 14 * 86400, key),
        )
    db.execute("insert or ignore into tide_bridge values('init',?)", (str(now),))


def read(db, k):
    """Read a small checkpoint, never a raw conversation."""
    row = db.execute("select v from tide_bridge where k=?", (k,)).fetchone()
    return json.loads(row[0]) if row else {}


def put(db, k, v):
    """Replace a checkpoint inside the current transaction."""
    db.execute(
        "insert or replace into tide_bridge values(?,?)",
        (k, json.dumps(v, ensure_ascii=False)),
    )


def roster(result):
    """Reject partial, ambiguous or truncated lists and ignore incoming requests."""
    if getattr(result, "isError", True):
        return None
    text = "\n".join(x.text for x in result.content if x.type == "text")
    header = re.match(r"^好友（(\d{1,3})/\d+）：", text)
    if not header:
        return None
    ids = []
    for line in text.splitlines()[1:]:
        if len(ids) == int(header[1]):
            break
        m = re.fullmatch(r"· [^#\n]{1,36}#(\d{1,12}) —— .+", line)
        if not m:
            break
        ids.append(m[1])
    if len(set(ids)) != int(header[1]):
        return None
    return sorted(ids)


def collect(db, ts, kind, fact, n=0, *, receipt=None):
    """Collapse duplicate events into a single dated observation."""
    sig = (
        receipt
        or hashlib.sha256(
            json.dumps([int(ts // 60), kind, fact, n]).encode()
        ).hexdigest()
    )
    db.execute(
        "INSERT INTO tide_receipts VALUES(?,?,?,?,?) ON CONFLICT(k) DO UPDATE "
        "SET stamp=min(tide_receipts.stamp,excluded.stamp) "
        "WHERE tide_receipts.kind='到达' AND excluded.kind='到达' "
        "AND tide_receipts.fact=excluded.fact",
        (sig, ts, kind, fact, n),
    )


@contextmanager
def transaction(path, *, connection=None, read=False):
    """Join a remote edit atomically or open a local dashboard transaction."""
    if connection is not None:
        yield connection
        return
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN" if read else "BEGIN IMMEDIATE")
        yield db


def save_pins(path, keys, *, connection=None, world_enabled=True):
    """Persist only unique dashboard card identifiers valid in this mode."""
    allowed = _WORLD_PINS if world_enabled else COMPANION_PINS
    if (
        not isinstance(keys, list)
        or len(keys) > len(allowed)
        or any(not isinstance(key, str) or key not in allowed for key in keys)
        or len(set(keys)) != len(keys)
    ):
        return False
    with transaction(path, connection=connection) as db:
        put(db, "pinned", {"keys": keys})
    return True


def snapshot(path, now, *, world_enabled=True):
    """Read local layout and confirmed completions before any optional world data."""
    with closing(sqlite3.connect(path)) as db:
        pinned = read(db, "pinned").get("keys", [])
        wins = db.execute(
            "select count(*) from tide_receipts where kind='兑现' and stamp>?",
            (now - 86400,),
        ).fetchone()[0]
        if not world_enabled:
            return {
                "pinned": [key for key in pinned if key in COMPANION_PINS],
                "wins": wins,
            }
        book = read(db, "world")
        book.update(pinned=pinned, wins=wins)
        book["rest"] = read(db, "nap")
        book["pending"] = read(db, "rest_pending")
        book["confirmed"] = read(db, "rest_confirmed")
        friends = read(db, "friends")
        book["friends_at"] = friends.get("at")
        book["friend_count"] = (
            len(friends.get("ids", [])) if book["friends_at"] else None
        )
        book["recent"] = db.execute(
            "select stamp,kind,fact,amount from tide_receipts where kind not like '生活/%' order by stamp desc limit 6"
        ).fetchall()
        return book


def needed(path, now):
    """Throttle only the read-only list operation for open friendship goals."""
    with closing(sqlite3.connect(path)) as db:
        last = read(db, "friends").get("at", 0)
        for (key,) in db.execute(
            "select id from life where kind in ('约定','串门约定') and status='待定'"
        ):
            info = details(db, key)
            if info.get("check") != "新增好友":
                continue
            start = info.get("start", 0)
            if not info.get("baseline_at") or (
                now - last
                >= (60 if 0 < start - now < 900 or info["due"] - now < 900 else 900)
            ):
                return True
    return False


def _observe(db, now, state, items, friends, facts):
    """Ingest only the enabled world's observations in the review transaction."""
    world = read(db, "world")
    last = world.get("at", 0)
    if state:
        if now - last > 180:
            world["gap"] = now
        page = state.get("_tide_page")
        if page and page == world.get("page"):
            items = ()
        world.update(
            at=now,
            events=world.get("events", 0) + len(items),
            page=page or world.get("page"),
        )
        put(db, "world", world)
    from . import social

    social.ingest(db, items, now)
    if state and isinstance(state.get("where"), dict):
        put(
            db,
            "social_scene",
            {"at": now, "place": state["where"].get("kind") or ""},
        )
    previous_roster = read(db, "friends")
    if friends is not None:
        put(db, "friends", {"ids": friends, "at": now})
    for event in items:
        if (
            not isinstance(event, dict)
            or event.get("from")
            or event.get("kind")
            not in (
                "done",
                "arrive",
                "outfit",
            )
        ):
            continue
        tick = str(event.get("t", ""))
        if not tick.isdecimal() or len(tick) != 13:
            continue
        ts = int(tick) / 1000
        if not now - 86400 <= ts <= now:
            continue
        text = str(event.get("text", "")).strip()
        if event["kind"] == "arrive" and re.fullmatch(r"到了[\w· ]{1,28}", text):
            collect(db, ts, "到达", text[2:])
        if event["kind"] == "done":
            facts = (*facts, (ts, text))
            shared_scope = (state or {}).get("_shared_scope")
            if shared_scope and (state or {}).get("_tide_page"):
                from .shared_days import outcome

                category = outcome(text, state.get("_social_kin"))
                if category:
                    collect(db, ts, "生活/" + shared_scope, "·".join(category))

    seen_receipts = set()
    identities = set()
    for record in facts:
        if isinstance(record, dict):
            stamp, tx = record["stamp"], record
        else:
            stamp, text = record
            tx = integrations.parse(text)
        text = tx["text"]
        if stamp > now:
            continue
        if tx["kind"] == "工资":
            end = datetime.fromtimestamp(stamp, ZONE).replace(
                hour=int(tx["end"][:2]),
                minute=int(tx["end"][3:]),
                second=0,
                microsecond=0,
            )
            if end.timestamp() > stamp + 60:
                end -= timedelta(days=1)
            if 0 <= now - end.timestamp() < 86400:
                collect(
                    db,
                    end.timestamp(),
                    "工资",
                    tx["item"] + tx["start"],
                    tx["amount"],
                )
        if tx["kind"] in ("购入", "车费"):
            # Retain the historical key for the first receipt; only independent
            # local dispatch IDs can justify a second identical debit.
            group = (int(stamp // 60), tx["kind"], tx["item"], tx["amount"])
            if tx.get("id") and tx["id"] in identities:
                continue
            if tx.get("id"):
                identities.add(tx["id"])
            token = tx.get("id") if group in seen_receipts else None
            if tx.get("id"):
                seen_receipts.add(group)
            collect(
                db,
                stamp,
                tx["kind"],
                tx["item"] or "交通",
                tx["amount"],
                receipt=token,
            )
        gift = re.fullmatch(r"([\w·-]{1,28})已收下我送的([\w·-]{1,24})。", text)
        if gift:
            collect(db, stamp, "送达", gift[1] + " / " + gift[2])
    if state:
        where = state.get("where") or {}
        outfit = state.get("outfit") or {}
        if (
            where.get("text")
            and where["text"] != world.get("location")
            and where.get("kind") not in ("transit", "road")
            and "路上" not in where["text"]
        ):
            collect(db, now, "到达", where["text"][:48])
        if outfit.get("name") and outfit["name"] != world.get("wear"):
            collect(db, now, "穿戴", outfit["name"][:48])
        world.update(location=where.get("text"), wear=outfit.get("name"))
        put(db, "world", world)
    return world, last, previous_roster


def reconcile(
    path,
    now,
    state=None,
    items=(),
    friends=None,
    facts=(),
    *,
    sources=None,
    world_enabled=True,
):
    """Settle verified outcomes before testing deadlines. Never issue an action."""
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if world_enabled:
            from . import social

            world, last, previous_roster = _observe(
                db, now, state, items, friends, facts
            )
        records = db.execute(
            "select id,kind,body,created from life where status in ('待定','待复核') and kind in ('约定','串门约定') order by created"
        ).fetchall()
        for key, kind, body, created in records:
            info = details(db, key)
            limit(info, kind, body, created)
            due = info["due"]
            # Late ingestion may supply a receipt dated inside the original window.
            if now > due + 7 * 86400:
                info.update(proof="核验期结束，未得到充分证据，免罚归档", exempt=False)
                db.execute("UPDATE life SET status='已过期' WHERE id=?", (key,))
                save(db, key, info)
                continue
            start = max(created, info.get("start", 0))
            check = info.get("check")
            target = info.get("target", "")
            proof = ""
            if (
                world_enabled
                and sources
                and kind == "约定"
                and check in ("选购回报", "现场回报", "到达报信")
            ):
                from .proofs import owner_report

                try:
                    report = owner_report(db, sources, info, start, min(now, due))
                except (OSError, ValueError, TypeError, sqlite3.Error):
                    report = None
                if report and not read(db, "delivery:" + report[0]):
                    proof = report[1]
                    put(db, "delivery:" + report[0], {"at": now})
                    put(db, "used" + report[2], {"at": now})
            if (
                sources
                and not proof
                and (
                    check in ("原文转达", "协商反馈")
                    or (world_enabled and check in ("现场回报", "到达报信"))
                )
            ):
                from .agreements import delivery

                try:
                    match = delivery(
                        db, sources, kind, body, info, start, min(now, due)
                    )
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    sqlite3.Error,
                ):
                    match = None
                if match:
                    marker, note = match
                    if not read(db, "delivery:" + marker):
                        proof = note
                        put(db, "delivery:" + marker, {"at": now})
            if world_enabled and check in social.KINDS:
                kin = state.get("_social_kin", "") if state else ""
                old_ids = (
                    set(previous_roster.get("ids", ()))
                    if not info.get("social_base")
                    else set()
                )
                if not info.get("social_base"):
                    old_ids.update(
                        x[0]
                        for x in db.execute(
                            "SELECT DISTINCT fish FROM social_log WHERE at<? AND kind IN ('in','out')",
                            (start,),
                        )
                    )
                    info["baseline"] = sorted(set(info.get("baseline", ())) | old_ids)
                    info["social_base"] = True
                proof = social.proof(db, info, start, min(now, due), (), [kin])
                if now >= due and not proof:
                    info["partial"] = "双向证据不足或出于安全考虑暂缓，免罚待核。"
            if world_enabled and check == "新增好友" and now >= due and not proof:
                info["partial"] = "未核实加友，保留安全选择，免罚待核。"
            if world_enabled and check == "新增好友" and friends is not None:
                if not info.get("baseline_at") or (now < start and now < due):
                    info.update(baseline=friends, baseline_at=now)
                elif now <= due and now >= start:
                    new = {
                        fid
                        for fid in set(friends)
                        - set(info["baseline"])
                        - set(info.get("exclude", []))
                        if not read(db, "friend:好友名单新增 #" + fid)
                    }
                    if new:
                        proof = "好友名单新增 #" + sorted(new)[0]
            if (
                check == "写日记"
                or (
                    world_enabled
                    and check in ("到达", "到达通知", "穿戴", "购入", "送达")
                )
            ) and target:
                event = "到达" if check == "到达通知" else check
                end = min(now, due)
                if check == "到达通知":
                    end = min(end, info.get("notified", 0))
                hit = db.execute(
                    "SELECT stamp,k FROM tide_receipts r WHERE kind=? AND fact=? "
                    "AND stamp BETWEEN ? AND ? AND NOT EXISTS "
                    "(SELECT 1 FROM tide_bridge b WHERE b.k='used'||r.k) "
                    "ORDER BY stamp LIMIT 1",
                    (event, target, start, end),
                ).fetchone()
                if hit:
                    proof = check + " · " + target
                    put(db, "used" + hit[1], {"at": now})
            if (
                world_enabled
                and check in ("工资", "余额")
                and str(target).isdigit()
                and int(target) > 0
            ):
                value = None
                if check == "工资":
                    value = db.execute(
                        "select coalesce(sum(amount),0) from tide_receipts where kind='工资' and stamp between ? and ?",
                        (start, due),
                    ).fetchone()[0]
                elif state and start <= now <= due:
                    value = state.get("money")
                if type(value) is int:
                    info["observed"] = f"{check} {value} / {target} 贝"
                    if value >= int(target):
                        proof = info["observed"]
            # Partial evidence is neither a completed promise nor proof of neglect.
            if world_enabled and not check and not proof and start <= now:
                hits = db.execute(
                    "SELECT fact FROM tide_receipts WHERE kind='购入' "
                    "AND stamp BETWEEN ? AND ? ORDER BY stamp DESC LIMIT 48",
                    (start, min(now, due)),
                ).fetchall()
                names = list(dict.fromkeys(x[0] for x in hits))
                subject = " ".join(
                    str(x or "") for x in (body, info.get("goal"), info.get("request"))
                )
                if any(
                    (len(n) > 1 and n in subject)
                    or (
                        len(n) == 1
                        and re.search(
                            r"(?:^|[、，和与买带配])"
                            + re.escape(n)
                            + r"(?:[、，。和与一]|$)",
                            subject,
                        )
                    )
                    for n in names
                ):
                    info["partial"] = (
                        "期内购入："
                        + "、".join(names[:10])
                        + "。可能只完成一部分或使用了替代材料，需核实；不重复购买。"
                    )
                    info["observed"] = info["partial"]
            if proof and check == "新增好友":
                marker = "friend:" + proof
                if read(db, marker):
                    proof = ""
                else:
                    put(db, marker, {"at": now})
            if proof:
                info.pop("observed", None)
                info.pop("partial", None)
                info.update(
                    proof=proof
                    + " · "
                    + datetime.fromtimestamp(now, ZONE).strftime("%m-%d %H:%M"),
                    settled=now,
                    exempt=False,
                )
                db.execute("update life set status='完成' where id=?", (key,))
                if not info.get("recovered"):
                    collect(db, now, "兑现", key[:12], 1)
            elif now >= due:
                reason = "已到期，尚无充分凭据确认是否完成"
                if world_enabled:
                    reason = info.get("partial") or "未取得充分证据"
                if world_enabled and (
                    info.get("work_fault")
                    or not last
                    or now - last > 180
                    or world.get("gap", 0) >= due
                ):
                    reason = "观测或执行中断，暂缓判断"
                if capacity.overlap(
                    capacity.windows(db, now), max(start, due - 1800), due
                ):
                    reason = "休息保护，暂缓判断"
                if not info.get("exempt"):
                    info.update(
                        proof=reason
                        + (
                            " · 免罚，继续核对期内凭据"
                            if world_enabled
                            else " · 免罚待复核，可在面板核实，截止后七天仍未核实则免罚归档"
                        ),
                        exempt=True,
                    )
                db.execute(
                    "UPDATE life SET status='待复核' WHERE id=? AND status='待定'",
                    (key,),
                )
            elif not info.get("proof") and world_enabled:
                info["observed"] = {
                    "自主挑选": "只需核实是否看过，不要求购买",
                    "人工": "等待对方直接验收或人工核实，普通称赞不能证明交付",
                    "协商反馈": "等待关联同一轮协商、对方回话与送达记录",
                    "原文转达": "等待同伴原文与实际转达回执",
                    "现场回报": "等待到达、观察和向约定对象送达三项证据",
                    "选购回报": "等待匹配的购入和实际汇报，不重试消费",
                }.get(check, info.get("observed", ""))
            if info != details(db, key):
                save(db, key, info)
        db.execute("delete from tide_receipts where stamp<?", (now - 93 * 86400,))


def adopt(store, state, now):
    """Mirror verified voluntary naps once. Keep temporary chat wakes independent."""
    doing = state.get("doing") or {}
    asleep = (state.get("figure") or {}).get("asleep")
    marker = doing.get("since")
    if type(asleep) is not bool:
        return
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        pending = read(db, "rest_pending")
        if (
            pending
            and (pending["action"] == "sleep") == asleep
            and now >= pending["at"]
        ):
            put(db, "rest_confirmed", dict(**pending, verified=now))
            put(db, "rest_pending", {})
        nap = read(db, "nap")
        if asleep and (not marker or nap.get("marker") == marker):
            return
        if not asleep and not nap.get("active"):
            return
        s = json.loads(
            db.execute("select value from snapshot where id=1").fetchone()[0]
        )
        store._seed(s, db)
        store._advance(s, now)
        plan = s.get("rest_plan", {})
        if not asleep:
            s["rise"] = now
            if plan.get("world") == nap["marker"]:
                s.pop("rest_plan", None)
                s["rise"] = now
                if store._phase(s, now) == "睡眠":
                    s["rest_plan"] = {
                        "start": now,
                        "end": now + 1800,
                        "sleep": False,
                        "at": now,
                    }
            nap.update(active=False, woke=now)
        else:
            try:
                started = datetime.fromisoformat(marker).timestamp()
            except (TypeError, ValueError):
                return
            if started > now + 60 or now - started > 86400:
                return
            if store._phase(s, now) == "睡眠":
                end = (
                    plan["end"]
                    if plan.get("sleep") and plan["end"] > now
                    else store._night(now) + store.span * 60
                )
                reason = "潮汐夜间作息" if not plan.get("sleep") else "潮汐自主选择"
                s["rest_plan"] = {
                    "start": now,
                    "end": end,
                    "sleep": True,
                    "at": now,
                    "world": marker,
                }
            else:
                body = store.body(s)
                text = str((state.get("body") or {}).get("text", ""))
                score = body["need"]
                tired = bool(re.search("很累|精疲力尽|生病|感冒|发烧", text))
                minutes = (
                    90
                    if tired or score >= 75
                    else 60
                    if score >= 60 or "有点累" in text
                    else 30
                )
                near = store._night(now) + 86400 - now < 3600
                end = (
                    store._night(now) + 86400 + store.span * 60
                    if near
                    else max(started + minutes * 60, now + 120)
                )
                reason = f"游戏自主入睡 · 睡眠需求 {score}/100 · " + (
                    "临近夜间作息" if near else f"预计小睡 {minutes} 分钟"
                )
                s["rest_plan"] = {
                    "start": now,
                    "end": end,
                    "sleep": True,
                    "at": now,
                    "world": marker,
                }
            db.execute(
                "insert or replace into world_rest values('observed',?,?)",
                (marker, now),
            )
            nap = {
                "marker": marker,
                "active": True,
                "since": started,
                "end": end,
                "reason": reason,
            }
        put(db, "nap", nap)
        db.execute("update snapshot set value=? where id=1", (json.dumps(s),))


def recent(scope, now, *, path=None):
    """Read confirmed local results only, without loading a tool transcript."""
    if not scope:
        return ()
    return [(r["stamp"], r["text"]) for r in records(scope, now, path=path)]


def ingest(scope, now, items, *, path=None):
    """Persist only verified system receipts, even when an automatic wake is paused."""

    changed = False
    for it in items:
        if (
            not isinstance(it, dict)
            or it.get("from")
            or it.get("kind") not in ("done", "arrive")
        ):
            continue
        raw = str(it.get("t", ""))
        if not raw.isdecimal() or len(raw) != 13:
            continue
        ts = int(raw) / 1000
        if not now - 86400 <= ts <= now:
            continue
        text = str(it.get("text") or "").strip()
        tx = integrations.parse(text)
        if (it["kind"] == "arrive" and re.fullmatch(r"到了[\w ·-]{1,30}", text)) or (
            it["kind"] == "done" and tx["kind"] in ("工资", "购入", "车费")
        ):
            changed |= integrations.record(path, scope, ts, tx)
    return changed


def records(scope, now, *, path=None):
    """Read only the current profile's scoped receipts within one day."""
    return integrations.history(scope, now, days=1, path=path)


def diary_receipt(path, stamp, day):
    """Record a read-back acknowledgement without storing diary contents."""
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        collect(db, stamp, "写日记", day)


async def friends_tool(context, config):
    """Use the guarded list operation only. Never submit a social action."""
    from types import SimpleNamespace

    from astrbot.core.agent.mcp_client import MCPTool
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.runtime import AgentPermissions

    prefix = integrations.world_prefix(config)
    if not prefix or not config.get("world_roster"):
        return None

    tool = (
        context.get_llm_tool_manager().get_full_tool_set().get_tool(prefix + "friends")
    )
    raw = getattr(tool, "_wrapped", None)
    if (
        not isinstance(raw, MCPTool)
        or not tool.active
        or not raw.active
        or raw.mcp_server_name != config["world_mcp_server"].strip()
        or raw.mcp_tool.name != "world_friends"
    ):
        return
    ctx = ContextWrapper(
        context=SimpleNamespace(event=None, permissions=AgentPermissions()),
        tool_call_timeout=12,
    )
    if not callable(
        getattr(tool, "check_permission", None)
    ) or await tool.check_permission(ctx):
        return None
    return roster(await tool.call(ctx, action="list"))
