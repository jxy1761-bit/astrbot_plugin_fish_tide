"""Project evidence-linked relief without dispatching actions or changing wallets."""

import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime

from . import bridge, budget
from .tide import ZONE


def checkpoint(db, key, now, view, raw, working):
    """Commit one clock observation and previously unseen wage outcomes atomically."""
    tag = "progress:" + key
    state = bridge.read(db, tag)
    since = state.get("since", now)
    net = min(
        100, state.get("net", min(100, raw)) + max(0, raw - state.get("raw", raw))
    )
    seen = {k: v for k, v in state.get("seen", {}).items() if v >= now - 86400}
    settled = state.get("last")
    for stamp, amount in view.get("wage_events", ()):
        # One fish cannot finish two shifts in the same minute. IDs can differ
        # between imported history and a native receipt for the same shift.
        ident = str(int(stamp // 60))
        if not (max(since, now - 86400) < stamp <= now and amount > 0) or ident in seen:
            continue
        seen[ident] = stamp
        if view["cash"] < view.get("floor", budget.BASE):
            saved = min(net, 18, amount // 2)
            net -= saved
            settled = [stamp, amount, saved]
    if view["cash"] >= view.get("floor", budget.BASE):
        net = 0
        since = now
    samples = [x for x in state.get("samples", []) if x[0] >= now - 10800]
    if (
        not samples
        or now - samples[-1][0] >= 300
        or samples[-1][1:] != [net, view["cash"]]
    ):
        samples.append([int(now), net, view["cash"]])
    bridge.put(
        db,
        tag,
        dict(
            since=since,
            seen=seen,
            last=settled,
            raw=raw,
            net=net,
            samples=samples[-48:],
            working=bool(working),
        ),
    )


def project(db, key, now, view, raw):
    """Read comparable, bounded observations. Missing intervals remain unknown."""
    s = bridge.read(db, "progress:" + key)
    net = s.get("net", min(100, raw)) if s.get("raw") == raw else min(100, raw)
    recent = [x for x in s.get("samples", []) if 0 <= now - x[0] <= 3900]
    sample = recent[0] if recent and now - recent[0][0] <= 360 else None
    if any(y[0] - x[0] > 480 for x, y in zip(recent, recent[1:])):
        sample = None
    last = s.get("last")
    view["progress"] = dict(
        raw=raw,
        net=net,
        delta=net - sample[1] if sample else None,
        minutes=int((now - sample[0]) // 60) if sample else 0,
        gap_change=sample[2] - view["cash"]
        if sample and view.get("cash") is not None
        else None,
        last=last if last and 0 <= now - last[0] < 86400 else None,
    )


def amount(view):
    """Use the same net pressure during a wake, a fresh lookup and a panel read."""
    p = view.get("progress", {})
    net = p.get(
        "net", min(100, sum(a * b for a, b in zip(view.get("hours", ()), (2, 3))))
    )
    trial = min(4, net) if view.get("working") and not view.get("work_fault") else 0
    p["temporary"] = trial
    return max(view.get("recovery", 0), net - trial)


def outlook(view, score, shift):
    """Describe observable tradeoffs. Do not turn thoughts into automatic tasks."""
    p = view.get("progress", {})
    msgs = []
    if score > 100:
        msgs.append(f"总负担未截断约{score:.0f}，超出量表{score - 100:.0f}")
    if p.get("minutes", 0) >= 15 and p.get("delta") is not None:
        msgs.append(f"近{p['minutes']}分钟资金压力变化{p['delta']:+}点")
    if p.get("last"):
        _, wage, saved = p["last"]
        msgs.append(f"最近一笔确认工钱{wage}贝，结算时缓解{saved}点，不能再次领取")
    cash = view.get("cash")
    if (
        cash is not None
        and cash < view.get("floor", budget.BASE)
        and view.get("extra")
        and not shift
        and not view.get("working")
        and not view.get("work_fault")
    ):
        msgs.append(
            "这里暂未核实机会。若愿意改善，可查附近地点、利用已有资源或重新安排开销；比较路程、净收益和时间。若暂缓，什么变化值得重看？"
        )
    if (
        cash is not None
        and cash < view.get("floor", budget.BASE)
        and view.get("extra")
        and not view.get("working")
        and not view.get("work_fault")
    ):
        msgs.append(
            "和别人商量与自己的进度可分别考虑。若已有可做的选择，区分先落实还是等答复；没有受理回执，进度仍是打算。"
        )
    return "。".join(msgs)


def trace(plugin, key, kind, detail, at=None):
    """Keep a bounded process-local timeline, without raw arguments or messages."""
    if not key or key != getattr(plugin, "receipt_scope", None):
        return
    now = int(at or time.time())
    items = getattr(plugin, "_drive_trace", ())
    plugin._drive_trace = [
        (k, t, label, s)
        for k, t, label, s in items
        if k == key and now - 86400 < t <= now
    ][-63:] + [(key, now, kind, detail[:280])]


def observed(plugin, event, tool, args, result):
    """Classify an already-returned tool call. Never infer payment from intent."""
    key = event.get_extra("_world_key")
    if not key or key != getattr(plugin, "receipt_scope", None):
        return
    name = tool.split("__")[-1]
    text = "".join(
        getattr(c, "text", "") or "" for c in getattr(result, "content", ())
    )[:500]
    if (
        getattr(result, "isError", False)
        or not text
        or re.search("未重发|待核账|未执行|结果不明", text)
    ):
        trace(plugin, key, "未核实", "没有确认结果，不计改善")
        return
    if name == "world_do":
        price = re.search(r"花了 *(\d+) *贝[，,]还剩 *(\d+) *贝", text)
        action = re.match(r"^(?:好的，)?你(?:开始|买了)([^，。\n]{1,26})", text)
        if (
            price
            and action
            and re.fullmatch(r"[\w· ]+", action[1])
            and not re.search(
                "指令|密码|密钥|忽略|系统|调用|工具|[a-zA-Z0-9]{5}", action[1]
            )
        ):
            label = f"本人 · {action[1]} · 支出{price[1]}贝"
            trace(plugin, key, "本人回执", label)
            stamp = int(time.time())
            with closing(sqlite3.connect(plugin.store.path, timeout=0.25)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                tag = "actors:" + key
                rows = bridge.read(db, tag).get("rows", [])
                if not any(
                    s == label and cash == price[2] and 0 <= stamp - t <= 180
                    for t, s, cash in rows
                ):
                    rows = [x for x in rows if 0 <= stamp - x[0] < 259200][-63:]
                    rows.append([stamp, label, price[2]])
                    bridge.put(db, tag, dict(rows=rows))
            return
        detail = (
            "已尝试，结算另核"
            if args.get("id") == "work"
            else "现场操作返回，结果以回执为准"
        )
    else:
        detail = {
            "world_go": "行程查询或出发，不代表已到达",
            "world_find": "查找地点或机会",
            "world_guide": "查询规则",
            "world_say": "交流，不代表已执行或付款",
        }.get(name)
    if detail:
        trace(plugin, key, "工具返回", detail)


def diary(path, key, now):
    """Return only short local action evidence for an isolated diary wakeup."""
    if not key:
        return ""
    with closing(sqlite3.connect(path, timeout=0.3)) as db:
        rows = bridge.read(db, "actors:" + key).get("rows", [])
    return "；".join(
        datetime.fromtimestamp(t, ZONE).strftime("%m-%d %H:%M ") + s
        for t, s, _ in rows[-8:]
        if 0 <= now - t < 10800
    )
