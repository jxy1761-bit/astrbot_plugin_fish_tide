"""Bounded private signals. No message text, action dispatch, or model-authored facts."""

import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import datetime

from . import bridge
from .tide import ZONE


def pending(path):
    """Read the durable handoff shared by the two sleep entry points."""
    with closing(sqlite3.connect(path)) as db:
        return bridge.read(db, "rest_pending")


def reserve(path, action, at, source):
    """Hold a transition through a restart until the world reports its state."""
    with closing(sqlite3.connect(path)) as db, db:
        bridge.put(db, "rest_pending", {"action": action, "at": at, "source": source})


def learn(path, scope, now, *, world=False):
    """Fold dated outcomes into daily counters. Replaying a day replaces its counts."""
    if not world or not scope:
        return []
    from .integrations import lines

    rows = lines(scope, now, path=path)
    if not isinstance(rows, list):
        return []
    days = {}
    shifts = set()
    expenses = {}
    for row in rows[-6000:]:
        if not isinstance(row, str) or len(row) > 300:
            continue
        try:
            t = (
                datetime.strptime(row[:16], "%Y-%m-%d %H:%M")
                .replace(tzinfo=ZONE)
                .timestamp()
            )
        except ValueError:
            continue
        if not 0 <= now - t < 90 * 86400:
            continue
        m = re.fullmatch(
            r"(?:下班了|提前走了)：在([\w ·-]{1,30})打零工（(\d\d:\d\d–\d\d:\d\d)），处理了 (\d+) 件活、没顾上 (\d+) 件，拿到 (\d+) 贝工钱[^\n]{0,96}",
            row[17:],
        )
        buy = re.fullmatch(
            r"(?:你)?买了\s*\d+\s*[件把辆份张本杯碗个盒只支双条块瓶袋套顶枚束根颗台串包]\s*([\w·-]{1,24})，花了\s*(\d+)\s*贝。?",
            row[17:],
        )
        if buy:
            expenses.setdefault(row[:10], {})[row] = (buy[1], int(buy[2]))
        if not m or not int(m[5]):
            continue
        ident = (row[:10], m[1], m[2])
        if ident in shifts:
            continue
        shifts.add(ident)
        score = days.setdefault(row[:10], {}).setdefault("shift", [0, 0])
        score[int(int(m[4]) > 0)] += 1
    for day, rows_by_id in expenses.items():
        items = {}
        for name, price in rows_by_id.values():
            items.setdefault(name, []).append(price)
        counts = [0, 0]
        for prices in items.values():
            if sum(prices) >= 15:
                counts[int(len(prices) > 1)] += 1
        if sum(counts):
            days.setdefault(day, {})["repeat"] = counts
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("begin immediate")
        tag = "habits:" + scope
        old = bridge.read(db, tag)
        for stamp, status in db.execute(
            """select coalesce(json_extract(a.info,'$.settled'),b.stamp),l.status from life l join agreement_info a on l.id=a.id left join breaches b on b.id=l.id where l.kind='约定' and (l.status='完成' and json_extract(a.info,'$.settled') is not null or l.status='失约' and b.stamp is not null)"""
        ):
            if not 0 <= now - stamp < 90 * 86400:
                continue
            day = datetime.fromtimestamp(stamp, ZONE).date().isoformat()
            days.setdefault(day, {}).setdefault("deadline", [0, 0])[
                int(status == "失约")
            ] += 1
        today = datetime.fromtimestamp(now, ZONE).date()
        recent = {}
        for day in set(days) | set(old):
            age = (today - datetime.fromisoformat(day).date()).days
            if 0 <= age < 90:
                counts = days.get(day, {}).copy()
                for category in ("shift", "repeat"):
                    if category not in counts and category in old.get(day, {}):
                        counts[category] = old[day][category]
                if counts:
                    recent[day] = counts
        if recent != old:
            bridge.put(db, tag, recent)
    lessons = []
    for k, label, success, failure in [
        ("repeat", "同日同名采购（合计至少15贝）", "单笔", "多笔"),
        ("shift", "有结算的班次", "处理完整", "漏单"),
        ("deadline", "有结果的限时约定", "按回执兑现", "失约未补救"),
    ]:
        counts = [
            ((today - datetime.fromisoformat(day).date()).days, pair[k])
            for day, pair in recent.items()
            if k in pair
        ]
        n = sum(sum(pair) for age, pair in counts)
        if not n:
            continue
        pos, neg = [
            sum(pair[i] * math.exp2(-age / 30) for age, pair in counts) for i in (0, 1)
        ]
        ratio = pos / (pos + neg)
        stable = len(counts) >= 3 and pos + neg >= 4
        if not stable:
            note = "样本还少，暂不推断习惯"
        elif k == "repeat":
            note = (
                "同日多次添置并不多见"
                if ratio >= 0.8
                else "同日多次添置并不少见，库存、消耗和赠送情况可帮助区分补充与重复"
            )
        elif ratio >= 0.8:
            note = "过往多数处理完整，本次仍需看时间余量"
        elif ratio <= 0.5:
            note = "以往多次没能按时处理完，再遇限时安排可比较并行和留出余量的代价"
        else:
            note = "结果有好有坏，先看本次可用时间和干扰"
        lessons.append(
            {
                "label": label,
                "days": len(counts),
                "total": n,
                "weighted": round(ratio * 100),
                "note": note,
                "stable": stable,
                "detail": f"{success}{sum(x[0] for _, x in counts)}次，{failure}{sum(x[1] for _, x in counts)}次",
            }
        )
    return lessons


WORDS = "平静 放松 轻快 欢喜 安稳 满足 踏实 宽慰 放心 自豪 期待 好奇 惊喜 感动 感激 亲近 想念 牵挂 犹豫 矛盾 犯难 不好意思 局促 忐忑 担忧 心疼 着急 失落 委屈 挫败 难过 低落 不甘 懊恼 内疚 遗憾 心虚 烦闷 疲惫 困倦 无奈 紧张 不安 茫然 失望 压抑 孤单 惋惜 敏感 坦然 释然 笃定 振奋 雀跃 温暖 惆怅 羞涩 踌躇".split()
LEVEL = ["一点", "有些", "明显", "强烈"]


def signals(state, v, *, world=False):
    """Quantize live inputs. The model receives neither transcripts nor operational IDs."""
    body = state["body"]
    link = state["outlook"]["contacts"]["用户"]
    review = v["review"]
    values = {
        "开心档": int(state["drives"]["joy"] // 20),
        "睡眠需求档": int(body["need"] // 25),
        "中断": min(3, body["breaks"]),
        "休息损失分钟": state.get("capacity", {}).get("loss", 0) // 15 * 15,
        "精力状态": state.get("capacity", {}).get("level", "未知"),
        "最近互动": link["cause"] or "无近期评价",
        "待补救": min(3, review["count"]),
        "临期": review["nearest"] is not None and review["nearest"] <= 60,
    }
    if not world:
        values["压力档"] = int(state["drives"]["stress"] // 20)
        return values
    values.update(
        {
            "储备": "未知"
            if v["cash"] is None
            else "未达"
            if v["shortfall"]
            else "周转不足"
            if v["free"] < 0
            else "有余量",
            "现实负担档": min(5, int(v["perspective"]["load"] // 10)),
            "正反馈": min(3, v["reward"]),
            "请客差额": max(
                [-3, min(3, sum(a - b for a, b in v["hospitality"].values()))]
            ),
        }
    )
    return values


def signature(values):
    """Invalidate stale interpretations when the underlying facts change."""
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def interpret(text):
    """Accept only affect words and degrees. Free-form stories cannot enter context."""
    try:
        obj = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return ""
    if not isinstance(obj, list) or not 1 <= len(obj) <= 3:
        return ""
    out = []
    for x in obj:
        if (
            not isinstance(x, list)
            or len(x) != 2
            or x[0] not in WORDS
            or x[1] not in LEVEL
            or any(a.endswith(x[0]) for a in out)
        ):
            return ""
        out.append(x[1] + x[0])
    return "、".join(out)


async def reflect(provider, persona, values):
    """Request a private affect vector, without tools, history or assistant replies."""
    from .generation import generate

    load = "现实负担档" if "现实负担档" in values else "压力档"
    content = await generate(
        provider,
        [
            {"role": "system", "content": persona},
            {
                "role": "user",
                "content": f"此刻无人来信。依你自己的个性体会当下，允许并存或矛盾。只看下列结构化观测，不推测经历，不做决定，不说台词。开心档0至5，{load}0至5，睡眠需求档0至4，越大越高。"
                + ("请客差额正值表示自己请得多。" if "请客差额" in values else "")
                + "只输出JSON二维数组，按主次选1到3组，每组是[感受词,程度词]。感受可选"
                + "、".join(WORDS)
                + "。程度可选"
                + "、".join(LEVEL)
                + "。观测："
                + json.dumps(values, ensure_ascii=False),
            },
        ],
        2400,
        30,
    )
    return interpret(content or "[]")


def attempt(path, token, now):
    """Suppress retries across restarts and unchanged emotional episodes."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("begin immediate")
        old = bridge.read(db, "feeling_attempt")
        if now - old.get("at", 0) < (3600 if old.get("token") == token else 600):
            return False
        bridge.put(db, "feeling_attempt", {"token": token, "at": now})
        return True


def frame(state, view, *, world=False):
    """Produce a compact status without chats, user identifiers or tool arguments."""
    b = state.get("body", {})
    out = {
        "at": state["at"],
        "rest": state["phase"] == "睡眠" or state.get("pending_sleep", False),
        "model_blocked": state.get("capacity", {}).get("locked", False),
        "attention": state.get("capacity", {}).get("attention"),
        "need": b.get("need"),
        "inertia": b.get("inertia"),
        "joy": state["drives"]["joy"],
        "stress": state["drives"]["stress"],
        "fatigue": state["drives"].get("fatigue"),
        "interruptions": b.get("breaks"),
    }
    if view:
        review = view.get("review", {})
        out.update(
            nearest=review.get("nearest"),
            breaches=review.get("count", 0),
            urgency=review.get("urgency", 0),
            pressure=review.get("urgency", 0),
        )
        if not world:
            return out
        out.update(
            cash=view.get("cash") if view.get("fresh") else None,
            wages=view.get("income"),
            spent=view.get("spent"),
            friends_at=view.get("friends_at"),
            work=view.get("working"),
            world_at=view.get("at"),
            fresh=view.get("fresh", False),
            body_known=view.get("body_known", False),
            plans=view.get("active_count"),
            reserve=view.get("floor"),
            pressure=view.get("pressure", 0)
            + view.get("extra", 0)
            + review.get("urgency", 0),
        )
    return out
