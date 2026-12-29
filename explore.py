"""Local, evidence-based leisure feedback. This module never dispatches tools."""

import json
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone

from .shared_days import ACTIONS

_ZONE = timezone(timedelta(hours=8))
_ROUTINE = {
    "洗漱",
    "洗衣服",
    "打扫",
    "洗碗",
    "喝热水",
    "休息",
    "小睡",
    "睡觉",
    "工作",
    "等人",
    "整理东西",
    "泡脚",
    "叠衣服",
    "用餐",
    "做饭",
    "煮姜汤",
    "伸展身体",
}
_TAGS = frozenset(ACTIONS.values()) - _ROUTINE


def _auto(event):
    return (
        getattr(event, "source", None) in ("plugin", "cron", "background_task")
        or event.get_extra("_tide_world_only") is True
        or getattr(event, "event_kind", None) == "agent_wakeup"
    )


def _state(db, key):
    row = db.execute(
        "SELECT v FROM tide_bridge WHERE k=?", ("leisure:" + key,)
    ).fetchone()
    return json.loads(row[0]) if row else {}


def _save(db, key, value):
    db.execute(
        "INSERT OR REPLACE INTO tide_bridge(k,v) VALUES(?,?)",
        ("leisure:" + key, json.dumps(value, ensure_ascii=False)),
    )


def guard(path, event, args, now):
    """Serialize repeated autonomous hygiene requests, leaving direct controls alone."""
    key = event.get_extra("_world_key")
    action = args.get("id")
    if (
        not isinstance(key, str)
        or not key
        or not _auto(event)
        or not isinstance(action, str)
    ):
        return
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        data = _state(db, key)
        rows = data.get("actions", [])
        if action != "wash-up":
            # A resting pastime can be resumed later. Work, fishing, meals and
            # other multi-step mechanics may legitimately repeat immediately.
            if (
                sum(
                    op == action
                    and (label in _TAGS or label in {"整理东西", "泡脚", "叠衣服"})
                    and label != "钓鱼"
                    and 0 <= now - at < 1200
                    for at, op, label, _ in rows
                )
                >= 2
            ):
                return "这项活动近期已经开始过多次，本次未重复执行。可以继续原先的体验、换个选择或闲着。"
            return
        if 0 <= now - data.get("pending", -1000) < 90:
            return "已经尝试洗漱，等待现场确认，不重复提交。"
        last = data.get("washed", 0)
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='tide_receipts'"
        ).fetchone():
            last = max(
                last,
                db.execute(
                    "SELECT coalesce(max(stamp),0) FROM tide_receipts WHERE kind=? "
                    "AND fact='结束·洗漱' AND stamp BETWEEN ? AND ?",
                    ("生活/" + key, now - 3600, now),
                ).fetchone()[0],
            )
            if (
                last
                and db.execute(
                    "SELECT 1 FROM tide_receipts WHERE kind=? AND fact='结束·用餐' AND stamp>? AND stamp<=?",
                    ("生活/" + key, last, now),
                ).fetchone()
            ):
                last = 0
        if last and 0 <= now - last < 3600:
            return "刚洗漱过，没发现新的用餐结束记录。本次未执行，不必把洗漱当作每次休息的前置步骤。"
        data["pending"] = now
        _save(db, key, data)


def observe(path, event, args, result, now, *, travel=False):
    """Remember acknowledged starts, never requested actions or untrusted dialogue."""
    key = event.get_extra("_world_key")
    op = args.get("place" if travel else "id")
    if (
        not isinstance(key, str)
        or not key
        or not isinstance(op, str)
        or not re.fullmatch("[a-zA-Z0-9_-]{1,72}", op)
    ):
        return
    if getattr(result, "isError", True):
        return
    text = "\n".join(x.text for x in result.content if x.type == "text")
    if travel:
        # Only a confirmed later arrival can corroborate a voluntary route.
        if (
            op == "home"
            or not _auto(event)
            or not re.match(r"^好的。\d\d:\d\d 出发：", text)
        ):
            return
        place = re.search(r"，\d\d:\d\d 到([\u4e00-\u9fff·]{2,18})(?:。|$)", text)
        if not place or place[1].endswith(("楼下", "家", "站", "做客")):
            return
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            data = _state(db, key)
            trips = [x for x in data.get("trips", []) if 0 <= now - x[0] < 21 * 86400]
            trips.append([now, place[1]])
            data["trips"] = trips[-120:]
            _save(db, key, data)
        return
    match = re.match(r"^好的，你(?:又)?开始([^，。了\n：]{1,22})(?=[，。了：])", text)
    if op.startswith("cast-bait-") and re.match(
        r"^好的，你在[^，。\n]{1,20}甩出了一竿（用掉", text
    ):
        label = "钓鱼"
    elif match and match[1] in ACTIONS:
        label = ACTIONS[match[1]]
    else:
        return
    if op == "wash-up" and label != "洗漱":
        return
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        data = _state(db, key)
        if label == "洗漱":
            data["washed"] = now
            data.pop("pending", None)
        rows = [r for r in data.get("actions", []) if 0 <= now - r[0] < 21 * 86400]
        if not any(a == op and now - stamp < 30 for stamp, a, *_ in rows):
            rows.append([now, op, label, _auto(event)])
        data["actions"] = rows[-360:]
        _save(db, key, data)


def project(db, key, state):
    """Learn from independent choices on different days, with decaying, capped feedback."""
    if not key:
        return ""
    now = state["at"]
    record = _state(db, key)
    actions = record.get("actions", [])
    trips = record.get("trips", [])
    if (
        not (actions or trips)
        or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='tide_receipts'"
        ).fetchone()
    ):
        return ""
    ends = defaultdict(list)
    for stamp, fact in db.execute(
        "SELECT stamp,fact FROM tide_receipts WHERE kind=? AND stamp BETWEEN ? AND ? "
        "AND fact LIKE '结束·%' ORDER BY stamp",
        ("生活/" + key, now - 21 * 86400, now),
    ):
        ends[fact[3:]].append(stamp)
    recent = []
    dates = defaultdict(dict)
    bonus = 0.0
    credited = {}
    for at, op, label, auto in actions:
        if not auto or not 0 <= now - at < 21 * 86400:
            continue
        if now - at < 5400:
            recent.append(label)
        if label not in _TAGS:
            continue
        # A start needs a matching finish before the next start of this activity.
        finish = next((v for v in ends[label] if at < v <= at + 7200), None)
        if not finish or any(
            at < other <= finish and name == label for other, _, name, _ in actions
        ):
            continue
        day = datetime.fromtimestamp(at, _ZONE).date()
        dates[label].setdefault(day, at)
        if finish - credited.get(label, -86400) < 86400:
            continue
        credited[label] = finish
        if now - finish < 10800:
            bonus += 0.8 * (1 - (now - finish) / 10800) / math.sqrt(len(dates[label]))
    weights = {
        label: sum(math.exp2(-(now - at) / (7 * 86400)) for at in days.values())
        for label, days in dates.items()
        if len(days) >= 2
    }
    hints = []
    drives = state["drives"]
    if bonus:
        drives["joy"] = round(min(100, drives["joy"] + min(2, bonus)), 4)
        hints.append(
            "完成了不同的自主体验，余兴还在"
            if len(credited) > 1
            else "有完成体验的余兴"
        )
    if weights:
        favorites = sorted(
            (k for k in weights if weights[k] >= 1), key=weights.get, reverse=True
        )
        if favorites:
            hints.append(
                "不同日子里自己多次选择并完成过"
                + "、".join(favorites[:3])
                + "，可能仍有兴趣，也可以改变"
            )
    if trips:
        visits = defaultdict(set)
        arrivals = db.execute(
            "SELECT stamp,fact FROM tide_receipts WHERE kind='到达' AND stamp BETWEEN ? AND ? ORDER BY stamp",
            (now - 21 * 86400, now),
        )
        for stamp, place in arrivals:
            if any(
                dest == place and 0 <= stamp - left <= 10800 for left, dest in trips
            ):
                visits[place].add(datetime.fromtimestamp(stamp, _ZONE).date())
        frequent = sorted(
            (p for p, days in visits.items() if len(days) >= 2),
            key=lambda p: max(visits[p]),
            reverse=True,
        )
        if frequent:
            hints.append(
                "不同日子自己去过"
                + "、".join(frequent[:2])
                + "，可能只是办事。自己判断还想不想去，或换个地方"
            )
    repeats = {a for a in recent if recent.count(a) >= 2}
    if repeats:
        drives["curiosity"] = min(
            100, drives["curiosity"] + min(6, 2 * (len(recent) - len(set(recent))))
        )
        hints.append(
            "最近反复做过"
            + "、".join(sorted(repeats)[:3])
            + "，次数本身不能说明喜欢或觉得单调"
        )
    return "。".join(hints)
