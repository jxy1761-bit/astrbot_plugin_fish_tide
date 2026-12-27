"""Check that companion agreements use only local and explicitly paired evidence."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from astrbot_plugin_fish_tide import bridge, judge
from astrbot_plugin_fish_tide.life import Life, settle
from astrbot_plugin_fish_tide.tide import ZONE


class Classifier:
    """A local text-only response with a captured prompt."""

    def __init__(self, **decision):
        self.decision = {
            "意图": "普通交谈",
            "评价依据": "其他",
            "把握": "高",
            "联系": "不变",
            "约定": "",
            "操作": "无",
            "编号": 0,
            **decision,
        }

    async def text_chat(self, **kwargs):
        self.prompt = kwargs["system_prompt"] + kwargs["prompt"]
        return SimpleNamespace(
            role="assistant",
            is_chunk=False,
            tools_call_name=[],
            completion_text=json.dumps(self.decision),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", (False, True))
async def test_companion_classifier_excludes_world_choices_and_false_routes(recovery):
    reply = "我会整理笔记"
    for extra in ({"核验类型": "工资"}, {"交付路径": "现场回报"}, {"行动类别": "物品"}):
        model = Classifier(
            执行人="收信者",
            操作="新增",
            约定=reply,
            约定性质="正式",
            新增事项原话="整理笔记",
            具体对象="笔记",
            **extra,
        )
        change = {}
        code, _, _ = await judge.classify(
            model,
            "明天把笔记给我",
            reply,
            peer=True,
            recovery=recovery,
            change=change,
            active=[{"body": "读书", "info": {"check": "余额", "target": "旧钱包"}}],
            settled=[("今天", "穿戴")],
            world_enabled=False,
        )
        assert not any(
            word in model.prompt
            for word in (
                "工资",
                "余额",
                "旧钱包",
                "穿戴",
                "现场回报",
                "购入",
                "好友",
                "物品",
                "挑选",
            )
        )
        assert code is None and not change


@pytest.mark.asyncio
async def test_expired_promise_can_be_confirmed_in_conversation(tmp_path):
    path = tmp_path / "tide.sqlite3"
    now = 1700000000
    life = Life(path, {}, now, world_enabled=False)
    reply = "我会给你写读书笔记"
    model = Classifier(执行人="收信者", 操作="新增", 约定=reply, 约定性质="正式")
    change = {}
    await judge.classify(
        model, "我想看看读书笔记", reply, change=change, world_enabled=False
    )
    assert not any(
        term in model.prompt for term in ("新增好友", "工资", "购入", "到达通知")
    )
    change["info"] = {"due": now + 100, "check": "人工", "level": change["level"]}
    with bridge.transaction(path) as db:
        assert settle(db, "book", change, now) == "新增"
    review = life.review(now + 90)
    assert review["urgency"] > 0 and "消费" not in review["hint"]
    bridge.reconcile(path, now + 101, world_enabled=False)
    pending = life.snapshot(now + 102)["items"]
    assert pending[0]["status"] == "待复核"
    assert pending[0]["info"]["exempt"]
    assert "观测" not in pending[0]["info"]["proof"]
    assert life.review(now + 102)["urgency"] == life.review(now + 102)["penalty"] == 0

    invented = Classifier(操作="延续", 编号=1, 约定="我已经送到")
    refused = {}
    await judge.classify(
        invented,
        "有进展吗",
        "我还在整理",
        active=pending,
        change=refused,
        world_enabled=False,
    )
    assert not refused

    evidence = "昨天的读书笔记我收到了"
    model = Classifier(验收=[[1, "亲收", evidence]])
    change = {}
    await judge.classify(
        model,
        evidence,
        "谢谢你告诉我",
        active=pending,
        change=change,
        world_enabled=False,
    )
    change["reviews"][0]["observed_at"] = now + 103
    with bridge.transaction(path) as db:
        assert settle(db, "receipt", change, now + 104) == "完成"
    assert life.snapshot(now + 105)["items"][0]["status"] == "完成"


def test_companion_evidence_and_dashboard_stay_local(tmp_path):
    path = tmp_path / "tide.sqlite3"
    now = 1700000000
    life = Life(path, {}, now, world_enabled=False)
    day = datetime.fromtimestamp(now, ZONE).date().isoformat()
    with bridge.transaction(path) as db:
        for key in ("a", "b"):
            settle(
                db,
                key,
                {
                    "op": "新增",
                    "quote": "写日记" + key,
                    "info": {"check": "写日记", "target": day, "due": now + 90},
                },
                now,
            )
    bridge.diary_receipt(path, now + 20, day)
    bridge.reconcile(
        path, now + 100, state={"money": 100}, friends=["1"], world_enabled=False
    )
    assert sorted(item["status"] for item in life.snapshot(now + 101)["items"]) == [
        "完成",
        "待复核",
    ]
    with bridge.transaction(path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
        assert (
            not {"social_log", "world_rest", "wallet_sample", "allowance_sample"}
            & tables
        )
        assert not bridge.read(db, "world") and not bridge.read(db, "friends")
    assert bridge.save_pins(path, ["promises"], world_enabled=False)
    assert not bridge.save_pins(path, ["money"], world_enabled=False)
    assert bridge.snapshot(path, now + 102, world_enabled=False) == {
        "pinned": ["promises"],
        "wins": 1,
    }
    bridge.reconcile(path, now + 8 * 86400, world_enabled=False)
    assert {item["status"] for item in life.snapshot(now + 8 * 86400)["items"]} == {
        "完成",
        "已过期",
    }


@pytest.mark.asyncio
async def test_explicit_world_still_requires_actual_observation(tmp_path):
    path = tmp_path / "tide.sqlite3"
    now = 1700000000
    life = Life(path, {}, now, world_enabled=True)
    reply = "我会存到120贝"
    model = Classifier(
        执行人="收信者",
        操作="新增",
        约定=reply,
        约定性质="正式",
        核验类型="余额",
        核验对象="120",
    )
    change = {}
    await judge.classify(model, "存到120贝", reply, change=change, world_enabled=True)
    assert "工资" in model.prompt and change["check"] == "余额"
    change["info"] = {
        "check": change["check"],
        "target": change["target_value"],
        "due": now + 60,
    }
    with bridge.transaction(path) as db:
        assert settle(db, "money", change, now) == "新增"
    bridge.reconcile(path, now + 5, state={"money": 120}, world_enabled=False)
    assert life.snapshot(now + 5)["items"][0]["status"] == "待定"
    bridge.reconcile(path, now + 6, state={"money": 120}, world_enabled=True)
    assert life.snapshot(now + 6)["items"][0]["status"] == "完成"


def test_short_retention_keeps_manual_review_available(tmp_path):
    path = tmp_path / "tide.sqlite3"
    now = 1700000000
    life = Life(path, {}, now, world_enabled=False)
    life.manual_days = 1
    assert life.change({"op": "约定", "text": "写好读书笔记"}, now)
    item = life.snapshot(now + 2 * 86400)["items"][0]
    assert item["status"] == "待定"
    due = item["info"]["due"]
    bridge.reconcile(path, due + 1, world_enabled=False)
    assert life.snapshot(due + 86400)["items"][0]["status"] == "待复核"
    assert life.change({"op": "完成", "id": item["id"]}, due + 86400)
    assert bridge.snapshot(path, due + 86400, world_enabled=False)["wins"] == 1


def test_missing_world_permission_does_not_interrupt_deadline_review(tmp_path):
    path = tmp_path / "tide.sqlite3"
    now = 1700000000
    life = Life(path, {}, now, world_enabled=True)
    with bridge.transaction(path) as db:
        settle(
            db,
            "report",
            {
                "op": "新增",
                "quote": "到门口告诉你",
                "info": {"check": "到达报信", "target": "门口", "due": now + 60},
            },
            now,
        )
    sources = (tmp_path, "owner", None, {"peer_receipts": True}, "thread", path)
    bridge.reconcile(path, now + 61, sources=sources, world_enabled=True)
    assert life.snapshot(now + 62)["items"][0]["status"] == "待复核"
