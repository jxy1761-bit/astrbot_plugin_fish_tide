"""Verify authorization and storage boundaries with a synthetic world service."""

import sqlite3
import time
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace as NS

import pytest
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool
from astrbot_plugin_fish_tide import (
    conversation,
    discovery,
    integrations,
    observations,
    world_records,
)
from astrbot_plugin_fish_tide.life import Life
from astrbot_plugin_fish_tide.settings import settings
from astrbot_plugin_fish_tide.tide import ZONE, BASE

KEY = "a" * 64
OTHER = "b" * 64


def world(tmp_path):
    config = settings({})
    config.update(
        world_enabled=True,
        world_mcp_server="local",
        persona_id="local",
        event_diary=True,
        event_recall=True,
        repeat_guard=True,
        block_give=True,
        restrict_visitors=True,
    )
    path = tmp_path / "tide.sqlite3"
    Life(path, {}, time.time())
    return NS(
        store=NS(path=path, owner="demo:FriendMessage:owner"),
        _active=lambda: True,
        prefix=integrations.world_prefix(config),
        receipt_scope=KEY,
        config=config,
        social_kin="17",
    )


def result(body, now):
    clock = datetime.fromtimestamp(now, ZONE).strftime("%H:%M")
    return NS(
        content=[NS(type="text", text=body + "\n—— 现在 " + clock)], isError=False
    )


def test_record_replay_scope_and_dialogue_consent(tmp_path):
    host = world(tmp_path)
    now = time.time()
    path = host.store.path
    buy = result("你买了1把雨伞，花了12贝。", now)
    args = {"id": "buy-umbrella"}
    for _ in range(2):
        observations.record(host, NS(), "do", args, buy, KEY, now)
    assert "雨伞" in observations.panel(host, KEY, now)["materials"]
    assert "雨伞" in observations.retrieve(
        host, KEY, "今天游戏里买了什么？", 7, True, ""
    )
    assert not observations.retrieve(host, OTHER, "今天游戏里买了什么？", 7, True, "")
    buy.isError = True
    assert not world_records.extract("17", "do", args, buy, now)
    with closing(sqlite3.connect(path.with_name("world_memory.sqlite3"))) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone() == (1,)
    say = result("消息已送到。", now)
    args = {"fish": "同伴#17", "text": "周末一起看海吧"}
    observations.record(host, NS(), "say", args, say, KEY, now)
    assert "看海" not in observations.panel(host, KEY, now)["materials"]
    host.config["event_dialogue"] = True
    observations.record(host, NS(), "say", args, say, KEY, now)
    assert "看海" in observations.panel(host, KEY, now)["materials"]
    host.social_kin = "18"
    assert "看海" not in observations.panel(host, KEY, now)["materials"]
    host.social_kin = "17"
    host.config["event_dialogue"] = False
    assert "看海" not in observations.panel(host, KEY, now)["materials"]
    host.config = settings({"world": host.config})
    assert not host.config["event_recall"] and not host.config["event_diary"]
    assert observations.panel(host, KEY, now) == {}
    assert (
        observations.retrieve(host, KEY, "今天游戏里买了什么？", 7, True, "original")
        == "original"
    )


@pytest.mark.asyncio
async def test_tool_permissions_repeats_and_scope_change(tmp_path):
    from mcp.types import Tool

    host = world(tmp_path)
    calls = []

    async def invoke(**args):
        calls.append(args)
        return "ok"

    denied = True

    async def permission(*args):
        return "denied" if denied else None

    raw = MCPTool(
        Tool(name="world_do", inputSchema={"type": "object"}),
        NS(call_tool_with_reconnect=invoke),
        "local",
    )
    original = _PermissionGuardedTool(raw, NS(_check_tool_permission=permission))
    event = NS(
        unified_msg_origin=host.store.owner,
        is_private_chat=lambda: True,
        is_admin=lambda: True,
        get_sender_id=lambda: "owner",
        get_extra={"_trace_persona_id": "local", "_world_key": KEY}.get,
    )
    ctx = NS(tool_call_timeout=5, context=NS(event=event))
    req = NS(func_tool=ToolSet(tools=[original]))
    observations.protect(host, event, req)
    tool = req.func_tool.tools[0]
    assert tool is not original
    assert await tool.call(ctx, id="buy-boots") == "denied"
    denied = False
    assert await tool.call(ctx, id="buy-boots") == "ok"
    assert "重复" in await tool.call(ctx, id="buy-boots")
    assert "未执行" in await tool.call(ctx, id="open-15")
    assert observations.command_guard(host.config, event, "say", {"give": "gift"}, "17")
    assert not observations.command_guard(
        host.config, event, "say", {"text": "早上好"}, "17"
    )
    host.receipt_scope = OTHER
    assert "未执行" in await tool.call(ctx, id="open-17")
    assert len(calls) == 1


def test_interests_and_spaced_samples(tmp_path):
    host = world(tmp_path)
    host.config.update(learn_routine=True, learn_interests=True)
    now = time.time()
    data = {}
    discovery.merge(data, [("钓鱼", "read", "", "", "")], now)
    with closing(sqlite3.connect(host.store.path)) as db, db:
        discovery._save(db, KEY, data)
    view = {"scope": KEY}
    state = {"drives": BASE}
    assert "留意" in observations.respond(host, view, state, "兴趣", now)
    assert "更新" in observations.respond(host, view, state, "留意", now + 10)
    assert discovery.kept(host.store.path, KEY, now + 11) == ["钓鱼"]
    assert discovery.kept(host.store.path, OTHER, now + 11) == []
    assert not discovery.respond(host.store.path, KEY, "钓鱼", now, "less", now + 12)
    now = datetime.fromtimestamp(now, ZONE).replace(hour=11, minute=0).timestamp()
    for dt in (0, 150, 300, 310):
        snapshot = {
            "time": datetime.fromtimestamp(now + dt, ZONE).isoformat(),
            "where": {"text": "家"},
            "outfit": {"name": "外套"},
            "body": {"text": "体感正合适（室内 20°C） · 精神不错"},
        }
        observations.sample(host, KEY, snapshot, now + dt)
    assert len(observations.panel(host, KEY, now + 310)["samples"]) == 1
    assert "samples" not in observations.panel(host, OTHER, now + 310)


def test_only_a_verified_single_closing_envelope_is_delayed():
    st = {"news": [], "last_wake": 100}
    msg = {"kind": "message", "from": "同伴#17", "text": "同伴#17给你发了一条消息"}
    conversation.queue(st, [msg], "17", 60, 160, ("17", 105))
    assert st["dialogue"]["until"] > 160
    st["news"].append("notice")
    conversation.queue(st, [msg], "17", 60, 165)
    assert not st["dialogue"]["until"]
    conversation.queue(st, [{"kind": "doorbell"}], "17", 60, 170)
    assert "dialogue" not in st


def test_company_counts_delivered_minutes_without_changing_base(tmp_path):
    from astrbot_plugin_fish_tide import audit_queue
    from astrbot_plugin_fish_tide.tide import Tide

    now = time.time()
    cfg = settings(
        {
            "binding": {"owner_session": "demo:FriendMessage:owner"},
            "mood": {"company": True},
        }
    )
    path = tmp_path / "tide.sqlite3"
    store = Tide(path, cfg, now - 86400)
    audit_queue.setup(path)
    for i in range(3):
        at = now - 600 + i * 150
        assert store.record("用户", i + 1, at, "arrival")
        assert store.record("用户", i + 1, at + 2, "result", "N", "已判断")
    before = store.view(now)["company"]
    with closing(sqlite3.connect(path)) as db, db:
        baseline = db.execute("SELECT value FROM snapshot").fetchone()
        for i in range(3):
            at = now - 600 + i * 150
            db.execute(
                "INSERT INTO tide_inbox (k,source,status,stamp) VALUES(?,?,?,?)",
                (audit_queue.ident("用户", i + 1), "用户", "已判断", at + 1),
            )
    projected = store.view(now)
    assert projected["company"]["pull"] < before["pull"]
    assert projected["company"] == store.view(now)["company"]
    with closing(sqlite3.connect(path)) as db:
        assert baseline == db.execute("SELECT value FROM snapshot").fetchone()


@pytest.mark.asyncio
async def test_manual_wake_requires_fresh_matching_home_episode(tmp_path):
    import asyncio
    from astrbot_plugin_fish_tide.main import FishTide

    host = world(tmp_path)
    host.config["manual_wake"] = True
    host.world_lock = asyncio.Lock()
    host.world = {}
    live = {
        "figure": {"asleep": True},
        "doing": {"name": "午睡", "since": "first"},
        "where": {"kind": "home"},
        "time": datetime.now(ZONE).isoformat(),
    }

    async def state(_):
        return live

    host.ocean = NS(
        lock=asyncio.Lock(),
        _available=lambda: True,
        paused=False,
        routes=["local"],
        _read=state,
    )

    async def balance():
        return {"scope": KEY}

    host._panel_balance = balance
    requests = []

    async def transition(sleep, marker, now, *, manual):
        requests.append((sleep, marker, manual))

    host._transition = transition

    async def command(confirm, mid):
        return await FishTide._wake_sleep(host, KEY, confirm, mid)

    await command(True, "1")
    await command(False, "2")
    live["doing"]["since"] = "second"
    await command(True, "3")
    await command(False, "4")
    await command(True, "4")
    assert requests == []
    await command(False, "5")
    await command(True, "6")
    await command(True, "7")
    assert requests == [(False, "second", True)]
