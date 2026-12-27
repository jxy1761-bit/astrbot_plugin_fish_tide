"""Public defaults, delivery boundaries and explicit sharing permissions."""

import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace as NS

import pytest
from astrbot.api.web import bind_request_context
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot_plugin_fish_tide import bridge, capacity, integrations
from astrbot_plugin_fish_tide.contact import _clock
from astrbot_plugin_fish_tide.main import FishTide
from astrbot_plugin_fish_tide.reader import read_day
from astrbot_plugin_fish_tide.world import World

OWNER = "demo:FriendMessage:owner"
BOUND = dict(enabled=True, owner_session=OWNER, persona_id="local")


class Host:
    """Expose a single authorized private chat without any platform transport."""

    def __init__(self):
        self.persona_manager = self.conversation_manager = self
        self.service = NS(
            config=NS(
                owner_umo=OWNER,
                node_id="a",
                peer_node_id="b",
                thread_id="demo",
                token=True,
            )
        )
        self.calls = []

    def register_web_api(self, *args):
        pass

    def get_config(self, *args):
        return {"admins_id": ["owner"], "dashboard": {"username": "operator"}}

    def get_provider_by_id(self, name):
        assert name == "chosen"
        return self

    def get_registered_star(self, name):
        assert name == "link"
        return NS(activated=True, star_cls=NS(service=self.service))

    async def get_curr_conversation_id(self, owner):
        return "conversation"

    async def resolve_selected_persona(self, **kwargs):
        return "local", {}, False

    async def text_chat(self, **kwargs):
        assert not kwargs["func_tool"] and not kwargs["contexts"]
        self.calls.append(kwargs["prompt"])
        return LLMResponse(
            role="assistant",
            completion_text=json.dumps(
                dict(
                    意图="普通交谈",
                    评价依据="其他",
                    把握="高",
                    联系="不变",
                    约定="",
                    操作="无",
                    编号=0,
                )
            ),
        )


@pytest.mark.asyncio
async def test_defaults_and_invalid_bindings_are_inert(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    for cfg in (
        {},
        {"binding": {**BOUND, "enabled": False}},
        {"binding": {**BOUND, "owner_session": "demo:GroupMessage:owner"}},
        {"binding": {**BOUND, "owner_session": "demo:FriendMessage:other"}},
        {"binding": {**BOUND, "mode": "外部世界"}},
    ):
        plugin = FishTide(Host(), cfg)
        await plugin.initialize()
        assert not any(
            (
                plugin.store,
                plugin.worker,
                plugin.morning,
                plugin.outreach.task,
                plugin.ocean,
            )
        )
        with bind_request_context(NS(username=None, query={})):
            assert (await plugin.panel()).status_code == 403
        with bind_request_context(NS(username="operator", query={})):
            assert not json.loads((await plugin.panel()).body)["configured"]
        await plugin.terminate()
    assert not list(tmp_path.rglob("*.sqlite3"))


@pytest.mark.asyncio
async def test_only_matching_private_delivery_is_analyzed(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    host = Host()
    plugin = FishTide(
        host,
        {
            "binding": dict(**BOUND, inject_context=True),
            "analysis": {"judge_provider": "chosen"},
            "mood": {"base_joy": 64},
            "outreach": {"contact": True},
            "world": {"world_enabled": True},
        },
    )
    await plugin.initialize()
    try:
        assert plugin.outreach.task is None and plugin.ocean is None
        for mid, body in enumerate(["不同的文字", "分段", "完整回复"]):
            result = MessageEventResult(
                result_content_type=ResultContentType.LLM_RESULT
            ).message(body)
            if mid == 1:
                result.message("含有另一段")
            event = NS(
                unified_msg_origin=OWNER,
                event_kind="message",
                is_private_chat=lambda: True,
                is_admin=lambda: True,
                get_extra=lambda k: "local" if k == "_trace_persona_id" else None,
                get_sender_id=lambda: "owner",
                get_result=lambda: result,
                message_obj=NS(message_id=str(mid), message_str="一起去看海"),
            )
            req = ProviderRequest(conversation=NS(cid="chat"))
            await plugin.arrive(event, req)
            assert not req.system_prompt
            assert req.extra_user_content_parts[-1]._no_save
            assert "当前环境" in req.extra_user_content_parts[-1].text
            text = result.get_plain_text().strip() if mid == 1 else "完整回复"
            await plugin.sent(event)
            await plugin.finish(
                event,
                NS(run_end_reason="completed"),
                LLMResponse(role="assistant", completion_text=text),
            )
            await plugin.sent(event)
            await plugin.queue.join()
            assert len(host.calls) == int(mid == 2)
        snapshot = await plugin._snapshot()
        assert snapshot["balance"] and snapshot["drives"]["joy"] == pytest.approx(
            64, abs=0.05
        )
        assert snapshot["life"]["audit"]["total"] == 1
        assert OWNER not in json.dumps(snapshot)
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_sharing_excludes_private_context(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    host = Host()
    plugin = FishTide(
        host,
        {
            "binding": dict(**BOUND, display_name="local-only"),
            "pairing": {
                "peer_enabled": True,
                "peer_plugin": "link",
                "peer_session": "demo:FriendMessage:b",
                "local_node": "a",
                "peer_node": "b",
            },
        },
    )
    await plugin.initialize()
    try:
        with pytest.raises(PermissionError):
            await plugin.paired_snapshot(host.service, mode="纯陪伴")
        plugin.config["peer_panel_share"] = True
        assert plugin.life.change({"op": "约定", "text": "去看海"}, time.time())
        with closing(sqlite3.connect(plugin.store.path)) as db, db:
            db.execute(
                "UPDATE agreement_info SET info=json_set(info,'$.answer','private-answer','$.request','private-request')"
            )
        view = await plugin.paired_snapshot(host.service, mode="纯陪伴")
        assert view["life"]["items"] and "scope" not in view["balance"]
        assert not any(
            k in json.dumps(view)
            for k in ("private-answer", "private-request", "local-only")
        )
        with pytest.raises(PermissionError):
            await plugin.paired_diary(host.service, "", mode="纯陪伴")
    finally:
        await plugin.terminate()


def test_diary_requires_confined_path_and_calendar_date(tmp_path):
    root = tmp_path / "workspace"
    folder = root / "demo"
    folder.mkdir(parents=True)
    for day in ("2000-01-01", "2000-02-31", "note"):
        (folder / (day + ".md")).write_text("text", encoding="utf8")
    assert read_day(root, "", "demo")["dates"] == ["2000-01-01"]
    with pytest.raises(ValueError):
        read_day(root, "", "../workspace/demo")
    with pytest.raises(ValueError):
        read_day(root, "", str(folder))


def test_automated_turn_cannot_reset_do_not_disturb(tmp_path):
    with closing(sqlite3.connect(tmp_path / "data_v4.db")) as db, db:
        db.executescript("""CREATE TABLE conversations_v3(id,umo,conversation_id,persona_id);
            CREATE TABLE conversation_events(conversation_ref,event_id,seq,created_at,type,payload);""")
        db.execute("INSERT INTO conversations_v3 VALUES(1,?,'chat','local')", (OWNER,))
        for i, (kind, text) in enumerate(
            [("agent", "请先别联系我"), ("plugin", "查看世界"), ("cron", "记日记")]
        ):
            trigger = {"trigger": {"kind": kind, "umo": OWNER}}
            msg = {"turn_id": str(i), "message": {"role": "user", "content": text}}
            db.execute(
                "INSERT INTO conversation_events VALUES(1,?,?,'2000-01-01','turn.started',?)",
                (str(i), i * 2, json.dumps(trigger)),
            )
            db.execute(
                "INSERT INTO conversation_events VALUES(1,NULL,?,'2000-01-01','message.appended',?)",
                (i * 2 + 1, json.dumps(msg)),
            )
    assert _clock(tmp_path, OWNER, "chat", "local") is None


def test_peer_effect_uses_configured_window_and_hourly_limit(tmp_path):
    from astrbot_plugin_fish_tide.settings import settings
    from astrbot_plugin_fish_tide.tide import Tide

    cfg = settings(
        {
            "binding": BOUND,
            "mood": {
                "peer_effect": 40,
                "peer_after_setback": 15,
                "peer_setback_minutes": 5,
                "peer_hour_limit": 30,
            },
        }
    )
    start = time.time()
    store = Tide(tmp_path / "test.sqlite3", cfg, start)

    def apply(source, at, code):
        message = str(at)
        store.record(source, message, start + at, "arrival")
        store.record(source, message, start + at, "result", code)
        return store.view(start + at, history=True)["events"][0]

    apply("用户", 0, "D")
    first = apply("串门", 120, "P")
    assert (first["peer_factor"], first["relief"]) == (0.15, 0.15)
    second = apply("串门", 720, "C")
    assert (second["peer_factor"], second["relief"]) == (0.4, 0.15)
    assert apply("串门", 1200, "F")["relief"] == 0
    assert apply("串门", 4400, "P")["relief"] == 0.30


@pytest.mark.asyncio
async def test_partial_schedule_only_disables_fixed_sleep(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    plugin = FishTide(Host(), {"binding": BOUND, "schedule": {"wake": "06:15"}})
    await plugin.initialize()
    try:
        state = await plugin._snapshot()
        assert state["mode"] == "纯陪伴" and state["schedule"] == "未设置"
        assert "固定作息" in state["mode_notice"]
        assert plugin.life.change({"op": "约定", "text": "一起读书"}, time.time())
        with closing(sqlite3.connect(plugin.store.path)) as db:
            assert capacity.windows(db, time.time() + 7200) == []
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_switch_never_reads_world_archive_even_with_old_flags(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setattr(World, "start", lambda self: None)
    config = {
        "binding": dict(BOUND, mode="外部世界"),
        "world": dict(
            world_enabled=True,
            world_base_url="https://example.invalid",
            world_api_key="demo",
            world_state_path="state",
            world_notify_path="feed",
            world_mcp_server="sample",
            world_auto_wake=True,
            world_wake_output=True,
        ),
        "tools": {"budget_tool_enabled": True},
        "journal": {
            "diary_enabled": True,
            "diary_folder": "world-notes",
            "plan_folder": "world-plans",
        },
        "memory": {"recall_enabled": True, "recall_plugin": "link"},
    }
    host = Host()
    world = FishTide(host, config)
    await world.initialize()
    try:
        assert world.life.change({"op": "约定", "text": "旧档案约定"}, time.time())
        state = await world._snapshot()
        assert state["mode"] == "外部世界" and "budget" in state
        path = world.store.path
        scope = world.receipt_scope
        row = integrations.parse("买了1支彩色铅笔，花了4贝。")
        assert integrations.record(path, scope, time.time() - 60, row)
        assert await world.recall_receipts(OWNER, scope, 7)
    finally:
        await world.terminate()
    original = path.read_bytes()
    del config["binding"]["mode"]
    local = FishTide(host, config)
    await local.initialize()
    try:
        assert local.store.path != path and not local.prefix and not local.ocean
        assert not any(
            local.config[k]
            for k in (
                "world_api_key",
                "world_auto_wake",
                "budget_tool_enabled",
                "diary_folder",
                "plan_folder",
            )
        )
        assert not await local.recall_receipts(OWNER, scope, 7)
        assert not await local.budget_tool(None, None, set())
        with closing(sqlite3.connect(local.store.path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO tide_bridge VALUES(?,?)",
                ("rest_pending", json.dumps(dict(action="sleep", at=time.time()))),
            )
        state = await local._snapshot()
        assert not state["pending_sleep"] and state["mode"] == "纯陪伴"
        assert not {"budget", "social", "world_live", "world_rest"}.intersection(state)
        assert not {"extra", "cash", "dining", "decisions"}.intersection(
            state["balance"]
        )
        assert state["balance"]["total_stress"] == state["balance"]["base_stress"]
        assert "旧档案约定" not in json.dumps(state, ensure_ascii=False)
        assert set(state["bridge"]) == {"pinned", "wins"}
        assert local.life.change({"op": "约定", "text": "一起画画"}, time.time())
        for op in ("世界唤醒", "调整储备"):

            async def body(default=None, action=op):
                return {"op": action}

            with bind_request_context(NS(username="operator", json=body)):
                assert not (await local.manage())["ok"]
        assert not bridge.save_pins(local.store.path, ["budget"], world_enabled=False)
    finally:
        await local.terminate()
    assert path.read_bytes() == original
    config["binding"]["mode"] = "外部世界"
    restored = FishTide(host, config)
    await restored.initialize()
    try:
        data = json.dumps(await restored._snapshot(), ensure_ascii=False)
        assert (
            restored.store.path == path
            and "旧档案约定" in data
            and "一起画画" not in data
        )
        assert await restored.recall_receipts(OWNER, scope, 7)
    finally:
        await restored.terminate()
