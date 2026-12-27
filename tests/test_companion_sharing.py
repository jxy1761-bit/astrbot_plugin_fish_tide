"""Mode isolation for optional pair services and private model calls."""

import time
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from astrbot_plugin_fish_tide import bridge, budget, contact, inner, remote
from astrbot_plugin_fish_tide.life import Life
from astrbot_plugin_fish_tide.shared_days import calendar, project
from astrbot_plugin_fish_tide.shared_space import Space


def _node(path, node, peer, world=False):
    owner = "demo:FriendMessage:admin"
    service = NS(
        config=NS(
            node_id=node,
            peer_node_id=peer,
            owner_umo=owner,
            thread_id="test",
            token=True,
        )
    )

    async def persona(**kwargs):
        return "local", {"prompt": "普通私聊"}, False

    async def current(umo):
        return "conversation"

    host = NS(
        get_platform_inst=lambda _: NS(meta=lambda: NS(name="demo")),
        persona_manager=NS(resolve_selected_persona=persona),
        conversation_manager=NS(get_curr_conversation_id=current),
        get_registered_star=lambda _: NS(activated=True, star_cls=NS(service=service)),
    )
    tide = NS(
        _active=lambda: True,
        context=host,
        ocean=None,
        config=dict(
            owner_session=owner,
            persona_id="local",
            shared_notes=True,
            mode="外部世界" if world else "纯陪伴",
            world_enabled=world,
            peer_enabled=True,
            peer_plugin="pair",
            local_node=node,
            peer_node=peer,
            peer_session="demo:FriendMessage:peer",
            peer_allow_manage=True,
            peer_panel_share=True,
        ),
        store=NS(path=path, owner=owner),
    )
    tide.space = Space(tide)
    return tide, service


@pytest.mark.asyncio
async def test_pair_shares_text_but_rejects_unverified_or_world_activity(tmp_path):
    left, link = _node(tmp_path / "left.db", "a", "b")
    right, other = _node(tmp_path / "right.db", "b", "a")

    async def pull(query):
        return await right.space.serve(other, query)

    link.peer_life = pull
    _, _, source = await right.space.binding()
    source.publish("create", text="今天想听雨。")
    rows = (await left.space.view())["rows"]
    assert rows[0]["body"] == "今天想听雨。" and "ref" not in rows[0]
    _, scope, book = await left.space.binding()
    with pytest.raises(ValueError):
        book.publish("create", text="附活动", ref="a" * 32)
    with pytest.raises(PermissionError):
        project(left, scope, book.role, "")
    with pytest.raises(ValueError):
        await left.space.view("peer")
    flags = {"_trace_persona_id": "local"}
    event = NS(
        is_private_chat=lambda: True,
        unified_msg_origin=left.store.owner,
        get_sender_id=lambda: "admin",
        get_extra=flags.get,
        set_extra=flags.__setitem__,
    )
    request = NS(func_tool=NS(get_tool=lambda _: None), system_prompt="")
    read, write = await left.space.offer(event, request, set())
    if left.space.inflight:
        await left.space.inflight
    assert read.parameters["properties"]["view"]["enum"] == ["together", "unread"]
    assert "ref" not in write.parameters["properties"]
    assert "今天想听雨。" in await read.handler(event)
    assert "_external_world_turn" not in flags
    query = {"cursor": [0, ""], "day": "", "offset": 0}
    for invalid in [
        query,
        dict(query, mode="外部世界"),
        dict(query, mode="纯陪伴", day=calendar("")[0]),
    ]:
        with pytest.raises(PermissionError):
            await right.space.serve(other, invalid)
    delta = source.export([0, ""])
    with pytest.raises(ValueError):
        book.merge(dict(delta, mode="外部世界"))
    with pytest.raises(ValueError):
        book.merge(dict(delta, timeline={"rows": []}))
    delta["changes"][0]["ref"] = "a" * 32
    with pytest.raises(ValueError):
        book.merge(delta)
    assert book.cursor()[0] == 1

    # Switching modes must not expose a prior stream even if a database is reused.
    right.config.update(mode="外部世界", world_enabled=True)
    world_query = dict(query, mode="外部世界", day=calendar("")[0])
    data = await right.space.serve(other, world_query)
    assert data["changes"] == [] and data["timeline"]["rows"] == []
    assert await left.space.pull() is None


@pytest.mark.asyncio
async def test_remote_edits_require_agreed_mode_and_visible_controls(tmp_path):
    path = tmp_path / "journal.db"
    tide, service = _node(path, "a", "b")
    now = time.time()
    tide.life = Life(path, {}, now, world_enabled=False)
    view = {
        "mode": "纯陪伴",
        "life": tide.life.snapshot(now),
        "bridge": bridge.snapshot(path, now, world_enabled=False),
    }
    data = dict(
        target="peer",
        op="layout",
        pins=["joy"],
        ticket=remote.describe(path, view)["ticket"],
        request_id="c" * 32,
    )
    for invalid in [
        data,
        dict(data, mode="外部世界"),
        dict(data, mode="纯陪伴", pins=["money"]),
        dict(
            {k: v for k, v in data.items() if k != "pins"}, mode="纯陪伴", op="世界唤醒"
        ),
        dict(
            {k: v for k, v in data.items() if k != "pins"},
            mode="纯陪伴",
            op="调整储备",
            amount="5",
            revision="0",
        ),
    ]:
        assert not (await remote.receive(tide, invalid, service=service))["ok"]
    assert not tide.space.matches({"mode": "纯陪伴", "world_enabled": True})
    assert not tide.space.matches({"mode": "纯陪伴", "world_live": {"events": []}})
    response = {}

    async def peer_panel(kind, day, *, mode):
        return response

    sent = []

    async def dispatch(payload):
        sent.append(payload)
        return await remote.receive(tide, payload, service=service)

    service.peer_panel = peer_panel
    service.peer_tide_control = dispatch
    assert not (await tide.space.control(data))["ok"]
    response["mode"] = "外部世界"
    assert not (await tide.space.control(data))["ok"]
    assert not sent
    response["mode"] = "纯陪伴"
    assert (await tide.space.control(data))["ok"]
    assert len(sent) == 1 and sent[0]["mode"] == "纯陪伴"
    assert bridge.snapshot(path, now, world_enabled=False)["pinned"] == ["joy"]


@pytest.mark.asyncio
async def test_world_budget_requires_world_ticket_even_on_same_path(tmp_path):
    path = tmp_path / "world.db"
    tide, service = _node(path, "a", "b", world=True)
    now = time.time()
    tide.life = Life(path, {}, now, world_enabled=True)
    view = dict(
        mode="纯陪伴",
        life=tide.life.snapshot(now),
        bridge=bridge.snapshot(path, now),
        world_live={},
    )
    request = dict(
        target="peer",
        mode="外部世界",
        op="调整储备",
        amount="420",
        revision="0",
        request_id="b" * 32,
        ticket=remote.describe(path, view)["ticket"],
    )
    assert not (await remote.receive(tide, request, service=service))["ok"]
    view["mode"] = "外部世界"
    request["ticket"] = remote.describe(path, view)["ticket"]
    assert (await remote.receive(tide, request, service=service))["ok"]
    assert budget.snapshot(path, now)["floor"] == 420


@pytest.mark.asyncio
async def test_private_model_context_has_no_implicit_world(tmp_path):
    state = dict(
        at=time.time(),
        phase="清醒",
        drives={"joy": 65, "stress": 42},
        body={"need": 30, "breaks": 0},
        outlook={"contacts": {"用户": {"cause": "收到肯定"}}},
    )
    view = dict(
        review={"count": 0, "nearest": None},
        cash=10,
        shortfall=5,
        hospitality={"a": (1, 0)},
        reward=2,
        perspective={"load": 15},
        fresh=True,
    )
    values = inner.signals(state, view)
    assert values["最近互动"] == "收到肯定"
    assert not {"请客差额", "储备", "正反馈", "现实负担档"}.intersection(values)
    assert "cash" not in inner.frame(state, view)
    assert inner.frame(state, view, world=True)["cash"] == 10
    assert inner.signals(state, view, world=True)["请客差额"] == 1
    assert inner.learn(tmp_path / "unused.db", "test", time.time()) == []
    assert not (tmp_path / "unused.db").exists()

    async def text_chat(**kwargs):
        assert "请客" not in kwargs["prompt"]
        return NS(
            role="assistant",
            tools_call_name=[],
            is_chunk=False,
            completion_text='[["放松","有些"]]',
        )

    assert (
        await inner.reflect(NS(text_chat=text_chat), "普通私聊", values) == "有些放松"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("world", [False, True])
async def test_contact_keeps_only_mode_specific_prompts(tmp_path, monkeypatch, world):
    tide, _ = _node(tmp_path / "local.db", "a", "b", world)
    calls = []

    async def text_chat(**kwargs):
        calls.append(kwargs)
        return NS(
            role="assistant", tools_call_name=[], is_chunk=False, completion_text="SKIP"
        )

    async def eligible(*_):
        return True

    async def background(*_):
        return "心情不错"

    now = datetime.now(contact.ZONE)
    tide.config.update(
        contact_start=(now - timedelta(minutes=5)).strftime("%H:%M"),
        contact_end=(now + timedelta(minutes=5)).strftime("%H:%M"),
        contact_gap=15,
        contact_limit=2,
        contact_provider="local",
    )
    tide.contact_allowed = eligible
    tide.contact_context = background
    tide.context.get_config = lambda _: {"admins_id": ["admin"]}
    tide.context.get_registered_star = lambda _: NS(activated=True, star_cls=tide)
    tide.context.get_provider_by_id = lambda _: NS(text_chat=text_chat)
    monkeypatch.setattr(contact, "get_astrbot_data_path", lambda: str(tmp_path))
    monkeypatch.setattr(
        contact, "_clock", lambda *_: ("chat", 1, time.time() - 3600, 0)
    )
    monkeypatch.setattr(contact, "_background", lambda *_: "此前有一段私聊。")
    task = contact.PrivateContact(tide.context, tide.config)
    assert await task._tick() == "silent"
    assert await task._tick() == "considered"
    assert len(calls) == 1 and "心情不错" in calls[0]["prompt"]
    for field in ["prompt", "system_prompt"]:
        assert ("游戏" in calls[0][field]) is world
