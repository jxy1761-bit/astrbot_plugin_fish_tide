"""Guard the optional network boundaries and scoped local receipts."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from astrbot_plugin_fish_tide import bridge, integrations, remote
from astrbot_plugin_fish_tide.life import Life
from astrbot_plugin_fish_tide.shared_space import Space
from astrbot_plugin_fish_tide.world import World, endpoints


def test_viewer_requires_explicit_routes_and_credentials(tmp_path):
    cfg = {
        "world_enabled": True,
        "world_state_path": "status/current",
        "world_notify_path": "updates",
    }
    for origin in ("", "http://example.invalid", "https://@example.invalid"):
        with pytest.raises(ValueError):
            endpoints(dict(cfg, world_base_url=origin))
    cfg["world_base_url"] = "https://example.invalid/api/"
    for route in ("", "//other.invalid", "../state", "state?key=x"):
        with pytest.raises(ValueError):
            endpoints(dict(cfg, world_state_path=route))
    assert endpoints(cfg)[0] == "https://example.invalid/api/status/current"
    tide = SimpleNamespace(
        config=cfg, store=SimpleNamespace(owner="bound"), _active=lambda: True
    )
    world = World(tide, tmp_path)
    world.start()
    assert not world.active and world.session is None and not list(tmp_path.iterdir())


def test_verified_receipts_do_not_cross_scopes_or_count_twice(tmp_path):
    path = tmp_path / "tide.sqlite3"
    key = "a" * 64
    now = time.time()
    stamp = int(now * 1000)
    event = {"kind": "done", "t": stamp, "text": "买了1本书，花了7贝。"}
    assert not bridge.ingest(key, now, [dict(event, **{"from": "visitor"})], path=path)
    assert not path.exists()
    assert bridge.ingest(key, now, [event], path=path)
    assert not bridge.ingest(key, now, [event], path=path)
    assert [r["amount"] for r in bridge.records(key, now, path=path)] == [7]
    assert integrations.history("b" * 64, now, path=path) == []


def test_remote_edits_require_current_service_and_are_idempotent(tmp_path):
    path = tmp_path / "tide.sqlite3"
    now = time.time()
    life = Life(path, {}, now, world_enabled=False)
    service = object()
    tide = SimpleNamespace(
        config={"peer_allow_manage": False, "mode": "纯陪伴", "world_enabled": False},
        _active=lambda: True,
        space=SimpleNamespace(enabled=True, service=lambda: service),
        store=SimpleNamespace(path=path),
        life=life,
        ocean=None,
    )
    view = {
        "life": life.snapshot(now),
        "bridge": bridge.snapshot(path, now, world_enabled=False),
        "mode": "纯陪伴",
    }
    payload = {
        "mode": "纯陪伴",
        "op": "约定",
        "target": "peer",
        "text": "看书",
        "deadline": "",
        "request_id": "a" * 32,
        "ticket": remote.describe(path, view)["ticket"],
    }
    assert not asyncio.run(remote.receive(tide, payload, service=service))["ok"]
    tide.config["peer_allow_manage"] = True
    assert not asyncio.run(remote.receive(tide, payload, service=service))["ok"]
    tide.config["peer_panel_share"] = True
    assert not asyncio.run(remote.receive(tide, payload, service=object()))["ok"]
    other_ticket = remote.describe(tmp_path / "other.sqlite3", view)["ticket"]
    assert not asyncio.run(
        remote.receive(tide, dict(payload, ticket=other_ticket), service=service)
    )["ok"]
    assert not life.snapshot(now)["items"]
    assert asyncio.run(remote.receive(tide, payload, service=service))["ok"]
    assert asyncio.run(remote.receive(tide, payload, service=service))["duplicate"]
    assert not asyncio.run(
        remote.receive(tide, dict(payload, text="散步"), service=service)
    )["ok"]
    assert [r["body"] for r in life.snapshot(time.time())["items"]] == ["看书"]


def test_pair_rejects_mismatched_service_and_disabled_sharing():
    cfg = {
        "peer_enabled": True,
        "peer_plugin": "adapter",
        "peer_session": "test:FriendMessage:peer",
        "local_node": "a",
        "peer_node": "b",
        "persona_id": "persona",
    }
    service = SimpleNamespace(
        config=SimpleNamespace(
            node_id="a",
            peer_node_id="b",
            owner_umo="mismatch",
            token=True,
            thread_id="test",
        )
    )
    plugin = SimpleNamespace(activated=True, star_cls=SimpleNamespace(service=service))
    tide = SimpleNamespace(
        config=cfg,
        store=SimpleNamespace(owner="owner"),
        _active=lambda: True,
        context=SimpleNamespace(get_registered_star=lambda name: plugin),
    )
    space = Space(tide)
    with pytest.raises(PermissionError):
        space.service()
    service.config.owner_umo = "owner"
    assert space.service() is service
    with pytest.raises(PermissionError):
        asyncio.run(space.binding())


def test_wake_requires_separate_output_consent_even_for_manual_requests(tmp_path):
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    queue = asyncio.Queue()
    cfg = {
        "world_enabled": True,
        "world_auto_wake": True,
        "world_mcp_server": "sample",
        "world_gap_min": 1,
        "world_day_max": 3,
        "persona_id": "sample",
    }

    async def persona(**kwargs):
        return "sample", None, None

    async def restriction():
        return False

    platform = SimpleNamespace(meta=lambda: PlatformMetadata("demo", "test", "demo"))
    tool = SimpleNamespace(
        active=True,
        _wrapped=SimpleNamespace(
            active=True,
            mcp_server_name="sample",
            mcp_tool=SimpleNamespace(name="world_now"),
        ),
    )
    context = SimpleNamespace(
        get_platform_inst=lambda name: platform,
        persona_manager=SimpleNamespace(resolve_selected_persona=persona),
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_full_tool_set=lambda: SimpleNamespace(get_tool=lambda name: tool)
        ),
        get_event_queue=lambda: queue,
    )
    tide = SimpleNamespace(
        config=cfg,
        context=context,
        store=SimpleNamespace(owner="demo:FriendMessage:actor"),
        _active=lambda: True,
        model_restriction=restriction,
    )
    world = World(tide, tmp_path)
    world.active = True
    now = time.time()
    world.state.update(at=now, last={"asleep": False}, news=["external text"])
    assert not asyncio.run(world._schedule(now))
    cfg["world_wake_output"] = False
    assert not asyncio.run(world.control("世界唤醒"))
    assert queue.empty() and world.state["count"] == 0
    cfg["world_wake_output"] = True
    assert asyncio.run(world.control("世界唤醒"))
    event = queue.get_nowait()
    assert event.source == "plugin" and event.role == "member"
    assert event.get_extra("enable_streaming") is False
    assert "external text" not in event.get_message_str()
