"""Device-local reserve policy and voluntary, temporary savings targets."""

import asyncio
import sqlite3
import time
from contextlib import closing, nullcontext
from datetime import datetime

from astrbot.core.agent.tool import FunctionTool

from . import bridge
from .tide import ZONE

BASE = 300
MAX = 9_999_999
NAME = "tide_budget"
KEY = "wallet_budget_v1"
FIELDS = {
    "调整储备": {"amount", "revision"},
    "近期目标": {"amount", "days", "label", "revision"},
    "结束目标": {"revision"},
}


def snapshot(path, now, *, connection=None):
    """Return the current policy without writing on reads, including after expiry."""
    with (
        nullcontext(connection)
        if connection is not None
        else closing(sqlite3.connect(path))
    ) as db:
        item = bridge.read(db, KEY)
    if item.get("until", 0) <= now:
        item = {k: v for k, v in item.items() if k in ("floor", "rev", "base_at")}
    return dict(
        {
            "floor": BASE,
            "rev": 0,
            "goal": 0,
            "until": 0,
            "label": "",
            "source": "",
            "days": 0,
            "base_at": 0,
        },
        **item,
    )


def change(path, data, now, *, personal=False, connection=None):
    """Update the local plan at an expected revision, with no game or score writes."""
    op = data.get("op")
    if (
        op not in FIELDS
        or set(data) != {"op"} | FIELDS[op]
        or (personal and op == "调整储备")
    ):
        return False
    for field in FIELDS[op] - {"label"}:
        value = data[field]
        if (
            not isinstance(value, str)
            or not 1 <= len(value) <= 12
            or not value.isascii()
            or not value.isdecimal()
        ):
            return False
    amount = int(data.get("amount", "0"))
    if not 0 <= amount <= MAX:
        return False
    if op == "近期目标":
        label = data["label"]
        if (
            not amount
            or not 1 <= int(data["days"]) <= 365
            or not isinstance(label, str)
            or len(label) > 32
            or not label.isprintable()
        ):
            return False
    with (
        (
            nullcontext(connection)
            if connection is not None
            else closing(sqlite3.connect(path))
        ) as db,
        nullcontext() if connection is not None else db,
    ):
        if connection is None:
            db.execute("BEGIN IMMEDIATE")
        item = snapshot(path, now, connection=db)
        if item["rev"] != int(data["revision"]):
            return False
        if op == "调整储备":
            if item["floor"] == amount:
                return True
            item.update(floor=amount, base_at=now)
        elif op == "结束目标":
            if not item["goal"]:
                return False
            item.update(goal=0, days=0, until=0, label="", source="")
        else:
            days = int(data["days"])
            item.update(
                goal=amount,
                days=days,
                until=now + days * 86400,
                label=label.strip(),
                source="自己" if personal else "面板",
            )
        item["rev"] += 1
        bridge.put(db, KEY, item)
        return True


def summary(policy):
    """Describe a target without turning user-supplied labels into instructions."""
    lead = f"基础储备{policy['floor']}贝"
    if not policy["goal"]:
        return lead + "，暂无个人近期目标。"
    end = datetime.fromtimestamp(policy["until"], ZONE).strftime("%Y-%m-%d %H:%M")
    return (
        lead + f"，近期希望钱包合计达到{policy['goal']}贝，至北京时间{end}。"
        "和长期规划取较高值，不重复相加。"
    )


async def offer(tide, event, request, blocked):
    """Bind a local planning tool to one eligible owner or autonomous turn."""
    if (
        NAME in blocked
        or not tide._active()
        or not request.func_tool
        or request.func_tool.get_tool(NAME)
        or event.get_extra("fish_lan")
        or getattr(event, "_tide_model_lock", None)
        or not tide.space.permits(event, shared=False)
    ):
        return None
    store = tide.store
    start = await asyncio.to_thread(snapshot, store.path, time.time())
    changed = False

    async def use(caller, action="read", amount=None, days=None, label=""):
        nonlocal changed
        if (
            caller is not event
            or tide.store is not store
            or not tide._active()
            or event.get_extra("_tide_budget_bound") is not tool
            or event.get_extra("fish_lan")
            or getattr(event, "_tide_model_lock", None)
            or not tide.space.permits(event, shared=False)
        ):
            return "此处不能调整预算。"
        current = await asyncio.to_thread(snapshot, store.path, time.time())
        if action == "read":
            view = await tide._panel_balance()
            detail = ""
            if view and view.get("budget") == current:
                detail = (
                    f"长期参考{view['long_term']}贝，含周转{view['buffer']}贝和"
                    f"计划预留{view.get('reserve') or 0}贝。当前目标{view['runway']}贝。"
                )
                if view.get("fresh") and view.get("cash") is not None:
                    detail += f"已观测钱包{view['cash']}贝。"
            return summary(current) + detail
        if action not in ("set", "clear"):
            return "只支持读取、设定和结束。"
        if changed or current["rev"] != start["rev"]:
            return "本轮已修改或预算有更新，未覆盖。" + summary(current)
        data = {"revision": str(start["rev"]), "op": "结束目标"}
        if action == "set":
            if (
                type(amount) is not int
                or not 1 <= amount <= MAX
                or type(days) is not int
                or not 1 <= days <= 365
                or not isinstance(label, str)
                or len(label) > 32
                or not label.isprintable()
            ):
                return "请用正整数指定钱包总目标和有效天数（1 到 365 天）。"
            if (current["goal"], current["days"], current["label"]) == (
                amount,
                days,
                label.strip(),
            ):
                return "已是这项目标，未重新计时。" + summary(current)
            data.update(op="近期目标", amount=str(amount), days=str(days), label=label)
        elif amount is not None or days is not None or label:
            return "结束目标不需要金额或期限。"
        changed = True
        ok = await asyncio.to_thread(
            change, store.path, data, time.time(), personal=True
        )
        latest = await asyncio.to_thread(snapshot, store.path, time.time())
        return (
            "已更新自己的预算计划，钱包没有变动。"
            if ok
            else "没有变更，请以现有计划为准。"
        ) + summary(latest)

    tool = FunctionTool(
        name=NAME,
        handler=use,
        handler_module_path=__name__,
        description="只管理自己近期希望攒到的总余额，read 查看，set 制定或调整，clear 提前结束。与长期规划取高，不改基础储备、不转账。",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["read", "set", "clear"]},
                "amount": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX,
                    "description": "set 时填钱包总目标（贝）",
                },
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 365,
                    "description": "set 时填有效天数",
                },
                "label": {
                    "type": "string",
                    "maxLength": 32,
                    "description": "可选用途，供面板查看",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    )
    event.set_extra("_tide_budget_bound", tool)
    if getattr(event, "isolated_task", False):
        request.system_prompt = (
            (request.system_prompt or "")
            + "\n"
            + summary(start)
            + "有自己的近期开销打算时可用 tide_budget 调整近期总目标，随时可结束，是否设定由自己决定。\n"
        )
    return tool
