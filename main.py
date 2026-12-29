"""AstrBot integration for the independent post-delivery analysis."""

import asyncio
import hashlib
import json
import re
import secrets
import time
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Star
from astrbot.api.web import json_response, request
from astrbot.core.agent.tool import ToolSet
from astrbot.core.utils.astrbot_path import (
    get_astrbot_data_path,
    get_astrbot_workspaces_path,
)

from . import (
    observations,
    accords,
    audit_queue,
    bridge,
    budget,
    dining,
    drive,
    inner,
    integrations,
    outlook,
    proofs,
    reading,
    remote,
    social,
    tone,
)
from .agreements import brief, deadline, details, plans, save
from .contact import PrivateContact
from .judge import classify
from .life import Life, balance, recall
from .reader import read_day
from .settings import profile, settings
from .tide import ZONE, Tide
from .generation import attach
from .world import SOURCE, World


class FishTide(Star):
    """Maintain a private journal and explicitly enabled integrations."""

    def __init__(self, context, config):
        super().__init__(context)
        self.config = config = settings(config)
        self.prefix = (
            integrations.world_prefix(config) if config["world_enabled"] else ""
        )
        self.reason = (
            config["mode_error"] or "请在插件配置中启用潮汐并选择管理员私聊和人格。"
        )
        self.closed = False
        self.store = None
        from .shared_space import Space

        self.space = Space(self)
        context.register_web_api(
            "/astrbot_plugin_fish_tide/together", self.together, ["GET"], "Shared life"
        )
        self.outreach = PrivateContact(context, config)
        self.lock = asyncio.Lock()
        self.recent = {}
        self.tone_links = {}
        self.queue = asyncio.Queue(maxsize=12)
        self.worker = None
        self.morning = None
        self.last_body = {}
        self.last_incoming = 0
        self.emotion = {}
        self.next_learn = 0
        self.lessons = []
        self.thinking = None
        self.rest_epoch = 0
        self.next_review = 0
        self.world = (
            {"status": "等待游戏状态", "at": 0} if config["world_enabled"] else {}
        )
        self.world_lock = asyncio.Lock()
        self.ocean = None
        self.next_friends = 0
        self.receipt_scope = None
        context.register_web_api(
            "/astrbot_plugin_fish_tide/paired",
            self._paired_view,
            ["GET"],
            "Read the paired dashboard",
        )
        context.register_web_api(
            "/astrbot_plugin_fish_tide/manage",
            self.manage,
            ["POST"],
            "Fish Tide calendar and promises",
        )
        context.register_web_api(
            "/astrbot_plugin_fish_tide/state", self.panel, ["GET"], "Fish Tide snapshot"
        )

        context.register_web_api(
            "/astrbot_plugin_fish_tide/day", self.day, ["GET"], "Read local diary"
        )

    async def together(self, **kwargs):
        """Give the dashboard owner a preview without reading on either fish's behalf."""
        headers = {"Cache-Control": "private, no-store"}
        admin = self.context.get_config().get("dashboard", {}).get("username")
        if not admin or request.username != admin:
            return json_response(
                {"error": "仅限管理账号"}, status_code=403, headers=headers
            )
        if (
            not self._active()
            or not self.space.enabled
            or not self.config["shared_notes"]
        ):
            return json_response({"error": "未启用共同空间"}, headers=headers)
        try:
            data = await self.space.view(
                request.query.get("view", "together"),
                request.query.get("day", ""),
                int(request.query.get("offset", "0")),
                panel=True,
                refresh=request.query.get("refresh") == "1",
            )
        except Exception:
            data = {"error": "日期无效或共同空间暂不可用"}
        return json_response(data, headers=headers)

    async def day(self, **kwargs):
        """Serve one entry to the dashboard account, never to API keys."""
        headers = {"Cache-Control": "private, no-store"}
        owner = self.context.get_config().get("dashboard", {}).get("username")
        if not owner or request.username != owner:
            return json_response(
                {"error": "仅限管理账号"}, status_code=403, headers=headers
            )
        if not self._active() or not self.config["diary_enabled"]:
            return json_response({"error": "未启用日记目录"}, headers=headers)
        try:
            result = await asyncio.to_thread(
                read_day,
                Path(get_astrbot_workspaces_path()),
                request.query.get("date", ""),
                self.config["diary_folder"],
                self.config["display_name"],
            )
        except (OSError, ValueError):
            result = {"error": "日记暂时无法读取，请刷新或换一天。"}
        return json_response(result, headers=headers)

    async def initialize(self):
        """Create local state only after explicit private administrator binding."""
        cfg = self.config
        owner = cfg["owner_session"]
        if (
            not cfg["enabled"]
            or not cfg["persona_id"]
            or not re.fullmatch(r"[^:\s]+:FriendMessage:[^:\s]+", owner)
        ):
            return
        if owner.rsplit(":", 1)[-1] not in self.context.get_config(owner).get(
            "admins_id", []
        ):
            self.reason = "所选私聊不是 AstrBot 管理员，请检查 /sid 与管理员设置。"
            return
        root = profile(cfg)
        root.mkdir(parents=True, exist_ok=True)
        path = root / "tide.sqlite3"
        self.store = Tide(path, cfg, time.time())
        self.life = Life(path, {}, time.time(), world_enabled=cfg["world_enabled"])
        self.life.flags = cfg
        self.life.plan_folder = cfg["plan_folder"]
        self.life.manual_limit = cfg["manual_limit"]
        self.life.manual_days = cfg["manual_days"]
        await asyncio.to_thread(audit_queue.setup, path)
        self.social_kin = cfg["social_kin"]
        if cfg["world_enabled"]:
            self.ocean = World(self, root)
            self.ocean.start()
        if cfg["judge_provider"]:
            self.worker = asyncio.create_task(self._work())
        self.morning = asyncio.create_task(self._morning())
        if cfg["contact"]:
            await self.outreach.initialize()
        logger.info("Fish Tide ready")

    async def recall_receipts(self, owner, scope, days):
        """Return only current-session outcomes to the enabled memory integration."""
        if (
            not self._active()
            or not self.config["world_enabled"]
            or not self.config["recall_enabled"]
            or owner != self.store.owner
        ):
            return []
        pid, _, _ = await self.context.persona_manager.resolve_selected_persona(
            umo=owner, platform_name=owner.split(":")[0]
        )
        cid = await self.context.conversation_manager.get_curr_conversation_id(owner)
        if (
            not cid
            or pid != self.config["persona_id"]
            or scope
            != hashlib.sha256(json.dumps([owner, cid, pid]).encode()).hexdigest()
        ):
            return []
        return await asyncio.to_thread(
            integrations.history,
            scope,
            time.time(),
            days=max(1, min(int(days), 90)),
            path=self.store.path,
        )

    async def recall_events(self, owner, scope, query, days, explicit, text):
        """Return only current-session outcomes to the enabled memory integration."""
        if (
            not self._active()
            or not self.config["world_enabled"]
            or not self.config["recall_enabled"]
            or owner != self.store.owner
        ):
            return text
        pid, _, _ = await self.context.persona_manager.resolve_selected_persona(
            umo=owner, platform_name=owner.split(":")[0]
        )
        cid = await self.context.conversation_manager.get_curr_conversation_id(owner)
        if (
            not cid
            or pid != self.config["persona_id"]
            or scope
            != hashlib.sha256(json.dumps([owner, cid, pid]).encode()).hexdigest()
        ):
            return text
        result = await observations.enrich(self, scope, query, days, explicit, text)
        return result if self._active() and self.receipt_scope == scope else text

    async def recall_agreements(self, owner, scope):
        """Expose scoped status and deadlines only with separate, mutual consent."""
        if not (
            self._active()
            and self.config.get("recall_enabled")
            and self.config.get("share_plans")
            and not self.config.get("skip_promises")
            and owner == self.store.owner
            and scope
        ):
            return []
        view = await self._panel_balance()
        if not view or view.get("scope") != scope:
            return []
        rows = await asyncio.to_thread(
            observations.agreement_rows, self.store.path, scope, time.time()
        )
        return rows if self._active() and self.receipt_scope == scope else []

    async def model_restriction(self):
        """Read tool eligibility without a world request or a new chat record."""
        if self._active():
            state = await asyncio.to_thread(self.store.view, time.time())
            if state["capacity"]["locked"]:
                return state["capacity"]["level"]
        return ""

    async def shared_state(self, owner=None, *, brief=False):
        """Read one local state for the activity, entertainment and calendar gates."""
        if not self._active() or (owner and owner != self.store.owner):
            return {}
        state = await asyncio.to_thread(self.store.view, time.time())
        view = await self._project(state) if owner and not brief else None
        return inner.frame(state, view, world=self.config["world_enabled"])

    async def update_inner(self, state, v):
        """Refresh private experience and affect without touching reply generation."""
        if not v:
            return
        t = state["at"]
        scope = self.receipt_scope
        if (
            self.config["world_enabled"]
            and not self.config.get("skip_habits")
            and scope
            and t >= self.next_learn
        ):
            self.next_learn = t + 900
            try:
                summary = await asyncio.to_thread(
                    inner.learn, self.store.path, scope, t, world=True
                )
                if scope != self.receipt_scope:
                    return
                self.lessons = summary
            except Exception as exc:
                logger.warning("Tide experience skipped: %s", type(exc).__name__)
        if (
            state["phase"] == "睡眠"
            or state.get("pending_sleep")
            or self.thinking
            and not self.thinking.done()
        ):
            return
        observations = inner.signals(state, v, world=self.config["world_enabled"])
        token = inner.signature(observations)
        if token == self.emotion.get("token") and t - self.emotion["at"] < 3600:
            return
        if not (
            observations.get("压力档")
            or observations.get("现实负担档")
            or observations.get("正反馈")
            or observations["最近互动"] != "无近期评价"
            or observations["临期"]
            or observations["待补救"]
            or observations.get("请客差额")
        ):
            return
        if not await asyncio.to_thread(inner.attempt, self.store.path, token, t):
            return

        async def generate():
            try:
                provider = audit_queue.resolve(
                    self.context, self.config["rest_provider"]
                )
                (
                    pid,
                    persona,
                    _,
                ) = await self.context.persona_manager.resolve_selected_persona(
                    umo=self.store.owner, platform_name=self.store.owner.split(":")[0]
                )
                if (
                    not provider
                    or pid != self.config["persona_id"]
                    or not persona
                    or not persona.get("prompt")
                ):
                    return
                words = await inner.reflect(provider, persona["prompt"], observations)
                if words and self._active() and self.receipt_scope == scope:
                    self.emotion = {"token": token, "at": t, "words": words}
                    logger.info("Private Tide affect accepted")
                else:
                    logger.info("Private Tide affect skipped")
            except Exception as exc:
                logger.warning("Private affect unavailable: %s", type(exc).__name__)

        self.thinking = asyncio.create_task(generate())

    def personalize(self, state, v):
        """Bind subjective signals to the exact observed condition only."""
        if self.receipt_scope and v.get("scope") != self.receipt_scope:
            return
        if (
            self.emotion
            and 0 <= state["at"] - self.emotion["at"] < 3600
            and inner.signature(
                inner.signals(state, v, world=self.config["world_enabled"])
            )
            == self.emotion["token"]
        ):
            v["inner"] = {"at": self.emotion["at"], "words": self.emotion["words"]}
        if self.config["world_enabled"]:
            v["habits"] = self.lessons

    async def activities_paused(self, owner=None):
        """Pause optional tasks while retaining the physical sleep distinction."""
        status = await self.shared_state(owner, brief=True)
        return bool(status.get("model_blocked") or status.get("rest"))

    async def resting(self, owner=None):
        """Check optional activity eligibility without consuming a wake or message."""
        if not self._active() or (owner and owner != self.store.owner):
            return False
        return (await self.shared_state(owner, brief=True)).get("rest", False)

    def complete_purchase(self, owner, item, stamp):
        """Close only one exact, single-purpose promise matching a verified purchase."""
        import sqlite3
        from contextlib import closing

        if (
            not self.config["world_enabled"]
            or not self._active()
            or owner != self.store.owner
            or not item
        ):
            return
        pattern = re.compile(
            r"(?:我|我会|我答应)?(?:今天|明天|天亮|早上|下午|晚上)?(?:先|就)?(?:去|下楼)?买(?:一[件把辆份张本杯碗个盒只支双条块瓶袋套顶枚束根颗台串包])?(?:自己的)?"
            + re.escape(item)
            + r"[。！]?"
        )
        with closing(sqlite3.connect(self.store.path, timeout=0.2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            matches = [
                key
                for key, text in db.execute(
                    "SELECT id,body FROM life WHERE kind='约定' AND status='待定' AND created<=? AND expires>?",
                    (stamp, stamp),
                )
                if pattern.fullmatch(text.strip())
            ]
            if len(matches) == 1:
                info = details(db, matches[0])
                if stamp < info.get("start", 0) or stamp > info.get("due", stamp):
                    return
                bridge.collect(db, stamp, "兑现", matches[0][:12], 1)
                info["proof"] = (
                    "已核实购入 · "
                    + item
                    + " · "
                    + datetime.fromtimestamp(stamp, ZONE).strftime("%m-%d %H:%M")
                )
                save(db, matches[0], info)
                db.execute(
                    "UPDATE life SET status='完成' WHERE id=? AND status='待定'",
                    (matches[0],),
                )

    async def observe_world(self, owner, state, pending=False):
        """Align idle home rest once per episode and verify on the next observation."""
        if (
            not self._active()
            or not self.config["world_enabled"]
            or owner != self.store.owner
            or self.world_lock.locked()
        ):
            return
        async with self.world_lock:
            now = time.time()
            if "time" in state:
                try:
                    stamp = datetime.fromisoformat(str(state["time"])).timestamp()
                    if not -60 <= now - stamp < 180:
                        return
                except ValueError:
                    return
            if (
                "time" in state
                and isinstance(state.get("doing") or {}, dict)
                and (
                    not (state.get("figure") or {}).get("asleep")
                    or (state.get("where") or {}).get("kind") == "home"
                )
            ):
                await asyncio.to_thread(bridge.adopt, self.store, state, now)
            view = await asyncio.to_thread(self.store.view, now)
            sleep = view["phase"] == "睡眠"
            figure = state.get("figure") or {}
            doing = state.get("doing") or {}
            if not isinstance(doing, dict) or not isinstance(
                figure.get("asleep"), bool
            ):
                return
            asleep = figure["asleep"]
            body = state.get("body")
            self.last_body = {
                "asleep": asleep,
                "working": "打零工" in str(doing.get("name", "")),
                "at": now,
                "cash": state.get("money"),
                "body": body.get("text") if isinstance(body, dict) else None,
                "ill": bool(body.get("ill")) if isinstance(body, dict) else False,
            }
            sample = None
            if type(state.get("money")) is int:
                try:
                    sample = await self._panel_balance()
                    if sample:
                        if self.receipt_scope != sample["scope"]:
                            self.lessons = []
                            self.emotion = {}
                            self.next_learn = 0
                            self.receipt_scope = sample["scope"]
                        if not getattr(self.ocean, "paused", False):
                            try:
                                await asyncio.to_thread(
                                    observations.sample,
                                    self,
                                    self.receipt_scope,
                                    state,
                                    now,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Tide sample unavailable: %s", type(exc).__name__
                                )
                        if state.get("_tide_events") and bridge.ingest(
                            self.receipt_scope,
                            now,
                            state["_tide_events"],
                            path=self.store.path,
                        ):
                            sample = await self._panel_balance()
                        await asyncio.to_thread(
                            self.life.accrue,
                            now,
                            sample,
                            "打零工" in str(doing.get("name", "")),
                            True,
                        )
                except Exception as exc:
                    logger.warning(
                        "Tide hourly observation skipped: %s", type(exc).__name__
                    )
                    if "_tide_page" in state:
                        return
            if "_tide_page" in state and not sample:
                return
            self.world = {"at": now, "status": "游戏中已睡" if asleep else "游戏中清醒"}
            roster = None
            if (
                "time" in state
                and self.config["world_roster"]
                and now >= self.next_friends
                and await asyncio.to_thread(bridge.needed, self.store.path, now)
            ):
                self.next_friends = now + 55
                try:
                    async with asyncio.timeout(14):
                        roster = await bridge.friends_tool(self.context, self.config)
                except Exception as exc:
                    logger.warning(
                        "Read-only roster unavailable: %s", type(exc).__name__
                    )
            try:
                if "time" in state:
                    if not self.receipt_scope and state.get("_tide_page"):
                        raise ValueError("Unbound observation")
                    facts = await asyncio.to_thread(
                        bridge.records, self.receipt_scope, now, path=self.store.path
                    )
                    state["_shared_scope"] = self.receipt_scope
                    state["_social_kin"] = getattr(self, "social_kin", "")
                    await asyncio.to_thread(
                        bridge.reconcile,
                        self.store.path,
                        now,
                        state,
                        state.get("_tide_events", ()),
                        roster,
                        facts,
                        world_enabled=True,
                    )
                    state["_tide_received"] = True
            except Exception as exc:
                logger.warning("Tide receipts deferred: %s", type(exc).__name__)
            if (
                not self.config["world_rest_sync"]
                or not self.prefix
                or (
                    not self.store.span
                    and view.get("rest_plan", {}).get("end", 0) <= now
                )
            ):
                return
            if state.get("_tide_passive") or (
                "_tide_page" in state and not state.get("_tide_received")
            ):
                return
            pending_rest = await asyncio.to_thread(inner.pending, self.store.path)
            if (
                pending_rest
                and now - pending_rest["at"] < 180
                and (pending_rest["action"] == "sleep") != asleep
            ):
                self.world["status"] = "等待现场作息确认"
                return
            # A daytime conversation cannot extend last night's sleep.
            dawn = self.store._night(now) + self.store.span * 60
            temporary = view["until"] > now and (
                now < dawn or view.get("interrupted", 0) >= dawn
            )
            if not sleep and (
                temporary
                or (
                    view["phase"] == "夜间清醒"
                    and view.get("rest_plan", {}).get("end", 0) <= now
                )
            ):
                if asleep:
                    self.world["status"] = "游戏中已睡 · 暂时醒聊"
                return
            if not sleep and not asleep:
                return
            if (
                (state.get("where") or {}).get("kind") != "home"
                or state.get("crew")
                or state.get("guests")
                or doing.get("with")
                or doing.get("until")
                and not asleep
            ):
                self.world["status"] = "保留游戏现场 · 未干预"
                return
            if asleep and not (
                doing.get("name") in ("睡觉", "小睡", "午睡", "打盹")
                or figure.get("pose") == "sleep"
            ):
                self.world["status"] = "游戏中休息 · 保留原状态"
                return
            if not asleep and (
                doing.get("name")
                or "doing" not in state
                or pending
                or state.get("presence") not in ("idle", "offline")
            ):
                self.world["status"] = "游戏仍有活动 · 暂缓入睡"
                return
            night = self.store._night(now)
            plan = view.get("rest_plan", {})
            episode = (
                plan["start"]
                if plan.get("sleep") and plan["start"] <= now < plan["end"]
                else night
            )
            if sleep and asleep:
                await asyncio.to_thread(
                    self.store.sync_mark, "observed", str(doing.get("since") or ""), now
                )
                self.world["status"] = "已确认游戏同步入睡"
                return
            marker = str(episode) if sleep else str(doing.get("since") or "")
            if not marker:
                return
            await self._transition(sleep, marker, now)

    async def _transition(self, sleep, marker, now, *, manual=False):
        owner = self.store.owner
        action = "sleep" if sleep else "wake"
        if (
            not self._active()
            or not self.config["world_enabled"]
            or not self.prefix
            or (manual and (not self.config["manual_wake"] or sleep))
        ):
            return
        tool = (
            self.context.get_llm_tool_manager()
            .get_full_tool_set()
            .get_tool(self.prefix + "do")
        )
        from types import SimpleNamespace

        from astrbot.core.agent.mcp_client import MCPTool
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runtime import AgentPermissions
        from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool

        # Inspect the transport for readiness, but invoke only the permission guard.
        raw = tool._wrapped if isinstance(tool, _PermissionGuardedTool) else None
        if (
            not isinstance(raw, MCPTool)
            or not tool.active
            or not raw.active
            or raw.mcp_server_name != self.config["world_mcp_server"]
            or raw.mcp_tool.name != "world_do"
        ):
            self.world["status"] = "等待游戏工具就绪"
            return
        client = raw.mcp_client
        ctx = ContextWrapper(
            context=SimpleNamespace(event=None, permissions=AgentPermissions()),
            tool_call_timeout=12,
        )
        if await tool.check_permission(ctx):
            self.world["status"] = "世界工具权限不足，未发送"
            return
        if not client.session:
            self.world["status"] = "等待游戏连接空闲"
            return
        current = await asyncio.to_thread(self.store.view, time.time())
        if (
            not manual
            and (current["phase"] == "睡眠" or current.get("pending_sleep", False))
            != sleep
        ):
            return
        if not await asyncio.to_thread(
            self.store.sync_mark, action, marker, now, manual=manual
        ):
            self.world["status"] = (
                "等待游戏确认 · 不重复操作"
                if sleep
                else "保留游戏自主睡眠或等待起床确认"
            )
            return
        key = hashlib.sha256((owner + action + marker).encode()).hexdigest()[:32]
        self.world["status"] = (
            "已请求游戏" + ("入睡" if sleep else "起床") + " · 待确认"
        )
        logger.info("Tide world transition requested: %s", action)
        self.rest_epoch += 1
        await asyncio.to_thread(
            inner.reserve,
            self.store.path,
            action,
            now,
            "管理员确认" if manual else "潮汐同步",
        )
        result = await tool.call(ctx, id=action, request_id="tide-" + key)
        if isinstance(result, str) or getattr(result, "isError", True):
            self.world["status"] = "游戏操作未确认 · 不自动重发"
            logger.warning("Tide world transition unconfirmed: %s", action)

    async def _wake_sleep(self, scope, confirm, mid):
        if (
            not self.config["manual_wake"]
            or not self.prefix
            or not self.ocean._available()
            or self.ocean.paused
        ):
            return "手动叫醒未开启或世界连接不可用。"
        if self.world_lock.locked() or self.ocean.lock.locked():
            return "当前正在同步，未执行。"
        async with self.ocean.lock, self.world_lock:
            ticket = getattr(self, "_wake_ticket", None)
            self._wake_ticket = None
            live = await self.ocean._read(self.ocean.routes[0])
            now = time.time()
            doing = live.get("doing") or {}
            marker = str(doing.get("since") or "")
            if (
                not mid
                or not marker
                or len(marker) > 64
                or not 0 <= now - datetime.fromisoformat(live["time"]).timestamp() < 180
                or (live.get("figure") or {}).get("asleep") is not True
                or (
                    doing.get("name") not in ("睡觉", "小睡", "午睡", "打盹")
                    and live["figure"].get("pose") != "sleep"
                )
                or (live.get("where") or {}).get("kind") != "home"
                or live.get("crew")
                or live.get("guests")
                or doing.get("with")
            ):
                return "没有可确认的独自在家睡眠记录。"
            if not confirm:
                self._wake_ticket = (scope, marker, now, mid)
                return "将请求结束当前游戏睡眠。60 秒内发送 /tide 确认叫醒 即可确认。"
            if (
                not ticket
                or ticket[:2] != (scope, marker)
                or not 0 <= now - ticket[2] < 60
                or ticket[3] == mid
            ):
                return "本次睡眠或确认已变化，未执行。"
            pending = await asyncio.to_thread(inner.pending, self.store.path)
            if pending and now - pending["at"] < 180:
                return "已有作息操作等待确认。"
            current = await self._panel_balance()
            if (
                not current
                or current.get("scope") != scope
                or self.ocean.paused
                or not self._active()
            ):
                return "当前会话绑定已变化。"
            self.world["status"] = "未能确认操作条件，未发送"
            await self._transition(False, marker, now, manual=True)
            return self.world["status"]

    async def consider_rest(self, state, now, current_view=None):
        """Make a standalone, tool-free choice using only persona and physical signals."""
        body = state["body"]
        if (
            now < self.next_review
            or state["phase"] == "睡眠"
            or state["until"] > now + 180
            or state.get("rest_plan", {}).get("end", 0) > now + 180
        ):
            return
        to_bed = self.store._night(now) + 86400 - now
        if not body["night"] and to_bed > 2700 and body["need"] < 65:
            return
        if (
            body["settling"]
            and not body["night"]
            and body["need"] < 70
            and not self.last_body.get("ill")
        ):
            return
        revision = self.rest_epoch
        waiting = (
            await asyncio.to_thread(inner.pending, self.store.path)
            if self.config["world_enabled"]
            else None
        )
        if waiting and now - waiting["at"] < 180:
            return
        self.next_review = now + 60 * self.config["rest_interval"]
        provider = audit_queue.resolve(self.context, self.config["rest_provider"])
        if not provider:
            return
        pid, persona, _ = await self.context.persona_manager.resolve_selected_persona(
            umo=self.store.owner, platform_name=self.store.owner.split(":")[0]
        )
        if pid != self.config["persona_id"] or not persona or not persona.get("prompt"):
            return
        facts = {
            "当地时间": datetime.fromtimestamp(now, ZONE).strftime("%H:%M"),
            "平常作息": state["schedule"],
            "身体感受": body["feel"],
            "近24小时交谈占用休息分钟": state.get("capacity", {}).get("loss", 0),
            "疲劳": round(state["drives"]["fatigue"]),
            "睡眠需求": body["need"],
            "刚醒迷糊（会自行消退，不计入需求）": body["inertia"],
            "整体心境": state["outlook"]["title"],
            "已记录休息分钟": body["minutes"],
            "待办时间": (await asyncio.to_thread(self.life.review, now))["hint"][:1000],
            "记录不足24小时": body["partial"],
        }
        if self.config["world_enabled"]:
            facts["生活处境"] = (
                current_view["perspective"]["reason"] if current_view else ""
            )
            facts["游戏身体"] = (
                self.last_body.get("body")
                if now - self.last_body.get("at", 0) < 180
                else None
            )
        from .generation import generate

        content = await generate(
            provider,
            [
                {"role": "system", "content": persona["prompt"]},
                {
                    "role": "user",
                    "content": "现在是独立的作息选择，没有人来信。根据自己的身体感受和偏好，自由选择休息或保持清醒。作息仅供参考，疲劳和睡眠需求为百分制。只返回 JSON，sleep 为布尔值，minutes 为计划时长整数，10 到 540 分钟，白天小睡最多 120 分钟。"
                    + json.dumps(facts, ensure_ascii=False),
                },
            ],
            1800,
            25,
        )
        pick = json.loads(content or "{}")
        if not isinstance(pick, dict) or not self._active():
            return
        async with self.world_lock:
            if revision != self.rest_epoch:
                return
            if await asyncio.to_thread(
                self.store.choose,
                state["revision"],
                time.time(),
                pick.get("sleep"),
                pick.get("minutes"),
            ):
                self.next_review = now + 60 * self.config["rest_interval"]
                logger.info("Tide rest choice saved, sleep=%s", pick["sleep"])

    async def _morning(self):
        while True:
            await asyncio.sleep(60)
            try:
                if self._active():
                    if self.worker and self.queue.empty():
                        self.queue.put_nowait(None)
                    if (
                        self.space.enabled
                        and self.config["peer_receipts"]
                        and not self.config.get("skip_sync")
                    ):
                        service = self.space.service()
                        await asyncio.to_thread(
                            accords.sync,
                            self.store.path,
                            service.config.thread_id,
                            self.receipt_scope,
                            time.time(),
                            self.config,
                        )
            except PermissionError:
                pass
            except Exception as exc:
                logger.warning("Tide agreement import deferred: %s", type(exc).__name__)
            try:
                if self._active() and not self.world_lock.locked():
                    await asyncio.to_thread(
                        bridge.reconcile,
                        self.store.path,
                        time.time(),
                        world_enabled=self.config["world_enabled"],
                        sources=(
                            Path(get_astrbot_data_path()),
                            self.store.owner,
                            self.receipt_scope,
                            self.config,
                            self.space.service().config.thread_id,
                            self.store.path,
                        )
                        if self.space.enabled and self.config["peer_receipts"]
                        else None,
                    )
            except Exception as exc:
                logger.warning("Deadline review deferred: %s", type(exc).__name__)
            try:
                if (
                    self._active()
                    and self.config["rest_provider"]
                    and any(
                        self.config[k]
                        for k in ("rest_enabled", "reflect_enabled", "dream_enabled")
                    )
                ):
                    now = time.time()
                    state = await asyncio.to_thread(self.store.view, now)
                    current_view = await self._project(state)
                    if self.config["rest_enabled"]:
                        await self.consider_rest(state, now, current_view)
                    latest = await asyncio.to_thread(self.store.view, time.time())
                    if (
                        latest["revision"] != state["revision"]
                        or latest["phase"] != state["phase"]
                        or latest.get("pending_sleep") != state.get("pending_sleep")
                    ):
                        state = latest
                        current_view = await self._project(state)
                    if self.config["reflect_enabled"]:
                        await self.update_inner(state, current_view)
                    if (
                        self.store.span
                        and self.config["dream_enabled"]
                        and state["phase"] == "清醒"
                        and not await self.activities_paused()
                    ):
                        provider = audit_queue.resolve(
                            self.context, self.config["rest_provider"]
                        )
                        if provider:
                            async with asyncio.timeout(30):
                                await self.life.dream(
                                    provider,
                                    now,
                                    int(self.store.bed + self.store.span) % 1440,
                                    {k: round(v) for k, v in state["drives"].items()},
                                )
            except Exception as exc:
                logger.warning(
                    "Tide morning or rest review unavailable: %s", type(exc).__name__
                )

    @filter.on_llm_request(priority=-2000000)
    async def limit_world(self, event, req):
        """Keep world capabilities out of companion turns and limit scheduled reads."""
        scheduled = (
            getattr(event, "source", None) == "plugin"
            and getattr(event, "source_id", None) == SOURCE
        )
        if scheduled and (not self.config["world_enabled"] or not self._active()):
            # Drop observation jobs queued before a mode switch.
            event.stop_event()
            req.func_tool = ToolSet(tools=[])
            return
        if (
            not self.config["world_enabled"]
            and self._active()
            and getattr(event, "unified_msg_origin", None)
            in {
                self.store.owner,
                self.config["peer_session"] if self.space.enabled else "",
            }
            and event.get_extra("_trace_persona_id") == self.config["persona_id"]
        ):
            tools = getattr(getattr(req, "func_tool", None), "tools", ())
            keep = [
                t
                for t in tools
                if t.name != budget.NAME
                and not re.fullmatch(r"mcp__.+__world_.+", t.name)
            ]
            if len(keep) != len(tools):
                req.func_tool = ToolSet(tools=keep)
            return
        if not scheduled:
            if self.config["world_enabled"] and self.prefix:
                observations.protect(self, event, req)
            return
        allowed = []
        if (
            self._active()
            and self.prefix
            and event.unified_msg_origin == self.store.owner
            and event.get_extra("_trace_persona_id") == self.config["persona_id"]
        ):
            allowed = [
                t
                for t in getattr(req.func_tool, "tools", ())
                if t.name == self.prefix + "now"
            ]
        req.func_tool = ToolSet(tools=allowed)

    @filter.on_decorating_result(priority=1_000_000)
    async def suppress_ack(self, event):
        """Suppress internal, bare world acknowledgements, never a chat reply."""
        if (
            not self._active()
            or not self.config["world_enabled"]
            or getattr(event, "source", None) != "plugin"
            or getattr(event, "source_id", None) != SOURCE
            or not event.is_private_chat()
        ):
            return

        result = event.get_result()
        if result and result.chain and all(isinstance(x, Plain) for x in result.chain):
            if re.fullmatch(
                r"(?:任务(?:已)?完成|task\s+complete(?:d)?)[\s。.!！]*",
                "".join(x.text or "" for x in result.chain).strip(),
                re.I,
            ):
                event.clear_result()

    @filter.command("tide_read")
    async def read_board(self, event, board: str = "", pick: int = 0):
        """Read allowlisted public summaries from the selected adapter."""
        if (
            not self._active()
            or not self.config["reading_enabled"]
            or not self.config["reading_plugin"]
            or not event.is_admin()
            or not event.is_private_chat()
            or event.unified_msg_origin != self.store.owner
            or str(event.get_sender_id()) != self.store.owner.rsplit(":", 1)[-1]
            or getattr(event, "trigger", False)
        ):
            return
        if (
            board not in self.config["reading_boards"]
            or not re.fullmatch(r"[一-鿿A-Za-z0-9_]{1,18}", board)
            or not 0 <= pick <= 7
        ):
            yield event.plain_result(
                "请填写允许阅读的版面名，可附加当前列表序号 1 至 7。"
            )
            return
        try:
            pid, _, _ = await self.context.persona_manager.resolve_selected_persona(
                umo=self.store.owner, platform_name=event.get_platform_name()
            )
            if pid != self.config["persona_id"]:
                return
            entry = self.context.get_registered_star(self.config["reading_plugin"])
            if not entry or not entry.activated:
                raise ValueError("Missing adapter")
            service = entry.star_cls.service
            async with asyncio.timeout(20):
                rows = await reading.listing(service, board)
                comments = []
                if pick and pick <= len(rows):
                    comments = await reading.floors(service, board, rows[pick - 1][0])
            if pick:
                body = "\n".join(comments)
            else:
                body = "\n".join(
                    f"{i}. {title} {summary}"
                    for i, (_, title, summary) in enumerate(rows, 1)
                )
            await asyncio.to_thread(
                reading.save,
                self.store.path,
                secrets.token_hex(16),
                board,
                len(rows),
                len(comments),
                "只读浏览",
            )
            yield event.plain_result(
                "公开社区 · " + board + "\n" + (body or "未找到对应内容。")
            )
        except Exception as exc:
            logger.warning("Read-only community unavailable: %s", type(exc).__name__)
            yield event.plain_result("社区接口暂不可用，请检查适配插件。")

    @filter.command("tide")
    async def tide_cmd(self, event, sub: str = ""):
        """Refresh or pause an explicitly enabled world connection."""
        if (
            not self._active()
            or not self.ocean
            or not event.is_admin()
            or str(event.get_sender_id()) != self.store.owner.rsplit(":", 1)[-1]
            or not event.is_private_chat()
            or event.unified_msg_origin != self.store.owner
            or getattr(event, "source", None) in ("cron", "plugin", "background_task")
        ):
            return
        if sub.strip() in {"兴趣", "留意", "稍后", "少提", "素材", "叫醒", "确认叫醒"}:
            if event.get_extra("_api_key_allow_admin_role") is False or getattr(
                event, "isolated_task", False
            ):
                return
            view = await self._panel_balance()
            if not view or not view.get("scope"):
                yield event.plain_result("未找到与当前绑定一致的会话。")
                return
            if sub.strip() in {"叫醒", "确认叫醒"}:
                if (
                    getattr(event, "trigger", False)
                    or getattr(event, "event_kind", None) != "message"
                ):
                    return
                try:
                    reply = await self._wake_sleep(
                        view["scope"],
                        sub.strip() == "确认叫醒",
                        str(getattr(event.message_obj, "message_id", None) or ""),
                    )
                except Exception as exc:
                    logger.warning("Manual wake unavailable: %s", type(exc).__name__)
                    reply = "无法核实结果，请检查现场，不自动重发。"
                yield event.plain_result(reply)
                return
            state = await asyncio.to_thread(self.store.view, time.time())
            answer = await asyncio.to_thread(
                observations.respond, self, view, state, sub.strip(), time.time()
            )
            yield event.plain_result(answer)
            return
        op = {
            "pause": "世界暂停",
            "暂停": "世界暂停",
            "resume": "世界恢复",
            "继续": "世界恢复",
        }.get(sub.strip().lower(), "世界刷新")
        result = await self._world_control(op)
        if result["ok"] and op == "世界刷新":
            data = self.ocean.state["last"]
            yield event.plain_result(
                " · ".join(
                    str(data.get(k))
                    for k in ("time", "where", "doing", "body", "weather", "outfit")
                    if data.get(k)
                )
            )
        else:
            yield event.plain_result(result.get("message") or result["error"])

    async def _world_control(self, op):
        try:
            if self.ocean and await self.ocean.control(op):
                return {
                    "ok": True,
                    "message": {
                        "世界暂停": "已暂停自动唤醒，继续观测",
                        "世界恢复": "已恢复自动唤醒",
                        "世界刷新": "已刷新现场",
                        "世界唤醒": "已提交唤醒",
                    }[op],
                }
        except Exception as exc:
            logger.warning(
                "Tide dashboard world request unavailable: %s", type(exc).__name__
            )
        return {
            "ok": False,
            "error": "世界连接不可用、仍在冷却或现场待核实，未重复提交",
        }

    async def manage(self, **kwargs):
        """Accept explicit owner actions without falling back to a different device."""
        if not self._active():
            return {"ok": False}
        owner = self.context.get_config().get("dashboard", {}).get("username")
        if not owner or getattr(request, "username", None) != owner:
            return json_response(
                {"ok": False, "error": "仅限管理账号"}, status_code=403
            )
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get("op"), str):
            return {"ok": False, "error": "操作参数无效"}
        if not self.config["world_enabled"] and data["op"] not in (
            "layout",
            "约定",
            "添加日期",
            "移除日期",
            "修改",
            "完成",
            "取消",
            "确认失约",
            "补救完成",
            "撤销失约",
        ):
            return {"ok": False, "error": "当前模式不支持此操作。"}
        if any(k in data for k in ("target", "request_id", "ticket")):
            if (
                not self.space.enabled
                or not self.config["peer_allow_manage"]
                or not remote.valid(data, world_enabled=self.config["world_enabled"])
            ):
                return {"ok": False, "error": "未开启远程管理或请求参数不正确。"}
            try:
                return await self.space.control(data)
            except Exception as exc:
                logger.warning(
                    "Paired Tide receipt unavailable: %s", type(exc).__name__
                )
                return remote.UNCERTAIN.copy()
        if data["op"] in budget.FIELDS:
            ok = await asyncio.to_thread(
                budget.change, self.store.path, data, time.time()
            )
            return {
                "ok": ok,
                "error": "" if ok else "预算已更新或输入无效，请刷新后核对。",
            }
        if data["op"] in remote.WORLD:
            return await self._world_control(data["op"])
        if isinstance(data, dict) and data.get("op") == "layout":
            return {
                "ok": await asyncio.to_thread(
                    bridge.save_pins,
                    self.store.path,
                    data.get("pins"),
                    world_enabled=self.config["world_enabled"],
                )
            }
        try:
            ok = isinstance(data, dict) and await asyncio.to_thread(
                self.life.change, data, time.time()
            )
        except (ValueError, KeyError, TypeError, OverflowError):
            ok = False
        return {"ok": ok, "error": "" if ok else "请检查日期、内容或是否重复"}

    def _intentions(self, scope, now):
        """Read only owner-scoped plan summaries for the authenticated local panel."""

        result = {"plans": [], "history": [], "interests": [], "available": False}
        if not scope or not self._active() or not self.config["plan_folder"]:
            return result
        try:
            entries = list(plans(scope, self.config["plan_folder"]).values())
            closed = self.settled_plans(self.store.owner, scope)
            timeline = []
            for item in sorted(entries, key=lambda r: r["updated"], reverse=True):
                state = item["state"]
                if state == "open":
                    label = (
                        "关联约定已归档"
                        if item["id"] in closed
                        else "仍在计划"
                        if item["until"] > now
                        else "已过计划时间"
                    )
                else:
                    label = {"done": "标记完成", "cancel": "已放弃"}.get(state)
                if not label:
                    continue
                timeline.append(
                    {
                        "label": label,
                        "goal": str(item["goal"])[:140],
                        "purpose": str(item.get("purpose") or "")[:140],
                        "own": item.get("self_chosen") is True,
                        "until": int(item["until"]),
                    }
                )
            result["plans"] = sorted(timeline, key=lambda r: r["label"] != "仍在计划")[
                :12
            ]
            result["available"] = True
        except (
            ValueError,
            TypeError,
            OSError,
            AttributeError,
            KeyError,
            OverflowError,
        ) as exc:
            logger.debug("Personal plan shelf unavailable: %s", type(exc).__name__)
        return result

    async def contact_context(self, umo):
        """Offer a private outcome only at an existing, authorized contact opportunity."""
        if not self._active() or umo != self.store.owner:
            return ""
        now = time.time()
        state = await asyncio.to_thread(self.store.view, now)
        await self._project(state)
        mood = state["outlook"]
        link = mood["contacts"]["用户"]
        facts = [
            state["phase"],
            state["body"]["feel"],
            mood["title"],
            mood["detail"],
            link["tone"],
        ]
        if state.get("company"):
            facts.extend([state["company"]["feeling"], state["company"]["care"]])
        if link.get("cause"):
            facts.append(
                f"约{int(max(0, now - link['time']) // 60)}分钟前的互动："
                + link["cause"]
            )
        return (
            "\n此刻自身感受和与对方的关系（不规定表达）："
            + "；".join(x for x in facts if x)
            + await asyncio.to_thread(self.life.context, now, True)
        )

    def _active(self):
        return (
            self.store
            and not self.closed
            and self.config["owner_session"] == self.store.owner
            and self.store.owner.split(":")[-1]
            in self.context.get_config(self.store.owner).get("admins_id", [])
        )

    def _balance(self, key, now, active):
        seen = self.last_body
        fresh = -1 <= now.timestamp() - seen.get("at", 0) < 180
        cash = seen.get("cash") if fresh else None
        body = seen.get("body") if fresh else None
        reserve = 0
        for item in sorted(active, key=lambda x: x["wake"] or x["until"]):
            description = item["goal"] + "，" + item["reason"]
            amounts = re.findall(
                r"(?:需(?:要)?|售价|预算|预留|攒够|价格|标价|留出|存够|要花|得花)\s*(\d{1,7})\s*贝",
                description,
            )
            if len(amounts) == 1 and not re.search(
                "收入|工资|已花|原价|已付|还差|赚到|小费", description
            ):
                reserve = int(amounts[0])
                break
        result = balance(
            key,
            now,
            active,
            cash if type(cash) is int and cash >= 0 else None,
            reserve,
            "生病"
            if fresh and seen.get("ill")
            else body
            if isinstance(body, str)
            else None,
            self.ocean.state.get("events", [])
            if self.ocean and key == self.receipt_scope
            else (),
            path=self.store.path,
            policy=budget.snapshot(self.store.path, now.timestamp()),
        )
        meal = result["dining"]
        if self.config.get("skip_dining"):
            meal["hint"] = ""
        last = next((row for row in meal["meals"] if row["kind"] == "正餐"), None)
        meal["load"] = int(
            bool(
                meal["repeat"]
                and last
                and cash is not None
                and cash < result["floor"]
                and getattr(self, "recent_meal", None) == (key, int(last["at"] // 60))
            )
        )
        if meal["load"]:
            result["pressure"] += 1
            result["notes"].append(
                "饮食周转压力+1，储备不足时不饿又自费开始一餐。仅即时参考，90分钟内自动解除，不追加扣分。"
            )
        result.update(
            at=seen.get("at"),
            fresh=fresh,
            body_known=bool(fresh and (body or seen.get("ill"))),
        )
        result["work_fault"] = False
        result["active_count"] = len(active)
        result["working"] = seen.get("working") if fresh else None
        result["scope"] = key
        link = bridge.snapshot(self.store.path, now.timestamp())
        result["friends_at"] = link.get("friends_at")
        if link["wins"]:
            result["reward"] += min(3, link["wins"])
            result["notes"].append(
                f"近24小时已核实兑现{link['wins']}项，生活正反馈+{min(3, link['wins'])}，不重复入账。"
            )
        result["directions"] = [x["goal"] for x in active if x.get("self_chosen")]
        hours, short = self.life.accrue(now.timestamp(), result)
        result["hours"] = [hours, short]
        result["extra"] = drive.amount(result)
        carry = result.get("recovery", 0)
        if carry > result.get("progress", {}).get("net", result["extra"]):
            result["notes"].append(
                f"恢复余压+{carry}，与当前累计取较大值，不叠加。连续达标每小时缓解3点。"
            )
        if result["extra"]:
            result["notes"].append(
                f"累计资金压力+{result['extra']}，开支超标{hours}小时，低收入且未在班{short}小时。"
            )
        result["extra"] = max(result["extra"], carry)
        return result

    @staticmethod
    def _weigh(view, review):
        # Rank future consequences only. Never dispatch a tool from a receipt.
        cues = []
        lens = view.get("perspective", {})
        if not lens and view.get("extra"):
            cues.append(f"已累计压力+{view['extra']}，比较时间和资源余量")
        if lens.get("feeling") or lens.get("reason"):
            cues.append("。".join(x for x in (lens["feeling"], lens["reason"]) if x))
        if lens.get("forecast"):
            cues.append(lens["forecast"])
        if view.get("world_hint"):
            cues.append(view["world_hint"])
        if view.get("work_fault"):
            cues.append("上工回执暂缺，尚不能确认开工。")
        elif view.get("working"):
            cues.append("已在班，时间与机会按当前班次核算，工钱尚未结算")
        if (
            not view.get("priority")
            and lens.get("load", 0) >= 35
            and view.get("cash") is not None
        ):
            short = max(0, view["floor"] - view["cash"])
            wage = max(0, 50 - view.get("income", 0))
            cues.append(
                f"当前储备还差{short}贝，24小时工资距50贝还差{wage}贝。比较眼前需要、可用机会与临期安排，留意哪些选项能缓解缺口，受阻时可以换办法。选择由自己决定"
            )
        if lens.get("lessons"):
            cues.append("由实际结果想到，仅供类比：" + "；".join(lens["lessons"][:4]))
        if lens.get("load"):
            cues.append(
                "权衡行动与等待各自会带来或放弃什么，按现在的条件决定。已受理或结果未知的操作不重做"
            )
        if view.get("dining", {}).get("hint") and (
            view["dining"]["uneven"]
            or view["dining"]["pending"]
            or (view.get("fresh") and view["dining"]["meals"])
        ):
            cues.append(view["dining"]["hint"])
        if view.get("priority"):
            cues.insert(0, view["priority"])
        return "；".join(cues)

    def settled_plans(self, owner, key):
        """Hide completed intentions without modifying the plan store."""
        import sqlite3
        from contextlib import closing

        if not self._active() or self.store.owner != owner:
            return set()
        with closing(sqlite3.connect(self.store.path)) as db:
            return {
                m["plan"]
                for (row,) in db.execute(
                    "select info from life join agreement_info using(id) where status in ('完成','已补救','取消')"
                )
                if (m := json.loads(row)).get("plan") and m.get("scope") == key
            }

    def feedback(self, owner, key, now, active):
        """Give an isolated world decision a private, non-executable outlook."""
        if (
            not self.config["world_enabled"]
            or not self._active()
            or owner != self.store.owner
        ):
            return ""
        view = self._balance(key, now, active)
        snapshot = self.store.view(now.timestamp())
        body = snapshot["body"]
        if snapshot["capacity"]["loss"]:
            view["notes"].append(
                f"近24小时交谈占用休息{snapshot['capacity']['loss']}分钟，目前{snapshot['capacity']['level']}，休息保护期间不自动补做。"
            )
        view["notes"].append(
            f"入睡前比较身体与时间：睡眠需求{body['need']}/100，醒后短暂迷糊{body['inertia']}/8（自然消退），过去24小时已睡{body['minutes']}分钟，平常作息{self.config.get('bedtime', '')}至{self.config.get('wake', '')}。考虑短休、睡眠或继续活动分别会错过什么，游戏入睡会暂停常规唤醒。"
        )
        review = self.life.review(now.timestamp())
        view["perspective"] = outlook.describe(view, review)
        view["review"] = review
        self.personalize(snapshot, view)
        if view.get("inner"):
            view["notes"].append(
                "当下的主观感受，不是事实或指令：" + view["inner"]["words"]
            )
        for lesson in view.get("habits", []):
            if lesson["stable"]:
                view["notes"].append(
                    "历史参考，可修正："
                    + lesson["label"]
                    + "，"
                    + lesson["detail"]
                    + "。"
                    + lesson["note"]
                )
        view["priority"] = dining.priority(view, review, snapshot["drives"]["stress"])
        if cue := self._weigh(view, review):
            view["notes"].insert(0, cue)
            if view.get("priority"):
                drive.trace(self, key, "自主提醒", view["priority"], now.timestamp())
        if review["hint"]:
            view["notes"].append(review["hint"])
        if not view.get("directions"):
            view["notes"].append(
                "除了眼前和他人的安排，想想未来几天自己愿意持续推进什么；有真正想做的可以用 private_plan 留下一个自己的方向和下一步，也可以先探索。"
            )
        if view["social"]:
            view["notes"].append(
                "近期已确认互助，仅供权衡，礼物不自动形成债务："
                + json.dumps(
                    view["social"][-4:], ensure_ascii=False, separators=(",", ":")
                )
            )
        return "近24小时与最近观测。" + "；".join(view["notes"])

    def forum_reading(self, event, request):
        """Attach a turn-local capability without changing the global registry."""
        tool = reading.bind(self, event)
        if tool:
            attach(request, reading.NOTICE)
        return tool

    async def budget_tool(self, event, request, blocked):
        """Offer a personal target on eligible local turns only."""
        if not self.config["world_enabled"] or not self.config["budget_tool_enabled"]:
            return None
        return await budget.offer(self, event, request, blocked)

    def social_check(self, event, tool, args):
        """Check only the proposed operation; never call any tool here."""
        if not self.prefix:
            return ""
        return social.guard_turn(
            self.store.path,
            getattr(self, "social_kin", ""),
            event,
            tool,
            args,
            self.store.owner,
            time.time(),
            self.prefix,
        )

    def social_observe(self, event, tool, args, result):
        """Retain typed social evidence after successful dispatch."""
        if (
            self.prefix
            and event.unified_msg_origin == self.store.owner
            and not event.get_extra("_forum_task")
        ):
            drive.observed(self, event, tool, args, result)
            social.record(
                self.store.path,
                getattr(self, "social_kin", ""),
                event,
                tool,
                args,
                result,
                self.prefix,
            )

    def dining_context(self, event, key, name, text, now):
        """Read confirmed records after tool completion. Never send or repeat actions."""
        if not self.prefix:
            return ""
        if (
            not self._active()
            or event.unified_msg_origin != self.store.owner
            or event.get_extra("_forum_task")
            or key != event.get_extra("_decision_scope")
        ):
            return ""
        prior = event.get_extra("_tide_observation")
        cash = body = None
        if prior and prior[0] == key and 0 <= now.timestamp() - prior[1] < 180:
            _, _, body, cash = prior
        menu = ""
        if name == self.prefix + "now" and re.match(
            r"^\d\d-\d\d 周[一二三四五六日天] \d\d:\d\d", text
        ):
            top = text.partition("\n\n")[0][:650]
            match = re.search(r"^身体：([^\n]{1,160})$", top, re.M)
            money = re.search(r"^钱包：(\d{1,9}) 贝$", top, re.M)
            body = match[1] if match else None
            cash = int(money[1]) if money else None
            event.set_extra("_tide_observation", (key, now.timestamp(), body, cash))
            menu = text
        elif name == self.prefix + "now" and text.startswith("新消息（"):
            menu = text
        elif name in (self.prefix + "do", self.prefix + "say", self.prefix + "go"):
            if (
                name == self.prefix + "do"
                and prior
                and body
                and dining.SATED.fullmatch(re.split(r"[ ·，]", body)[0])
                and re.match(
                    r"好的，你(?:又)?开始吃[^。\n]{1,64}花了 *[1-9]\d* *贝", text
                )
            ):
                self.recent_meal = (key, int(now.timestamp() // 60))
            event.set_extra(
                "_tide_observation",
                (key, prior[1], body, None) if body and prior else None,
            )
            cash = None
        elif name != self.prefix + "now":
            return None
        if not body and not menu and not event.get_extra("_meal_view"):
            return ""
        view = balance(
            key,
            now,
            [],
            cash,
            0,
            body,
            self.ocean.state.get("events", [])
            if self.ocean and key == self.receipt_scope
            else (),
            path=self.store.path,
            policy=budget.snapshot(self.store.path, now.timestamp()),
        )
        msg = view["dining"]["hint"]
        if menu:
            msg += "。" + dining.comparison(view, menu)
        offer = re.search(r"(?m)^· ([\w-]+)#\d+ 说要请你([\w·]{1,34})，等你回话", menu)
        if offer:
            given, received = view["hospitality"].get(offer[1], (0, 0))
            if received - given >= 2:
                msg += f"。眼前这份由{offer[1]}付款，收下后七天内将是对方请{received + 1}次、自己{given}次。自己是否真的需要它，还是担心拒绝会让对方失望？同时考虑对方的负担和不用花钱的回应。"
        if name == self.prefix + "say" and "你说要请" in text:
            msg += "。发出邀请只代表提议，接受或扣款未确认，分享时区分进度。"
        if (
            name == self.prefix + "now"
            and cash is not None
            and body
            and key == self.receipt_scope
            and self.life
        ):
            # Only project existing pressure. Never advance clocks from model calls.
            view["scope"] = key
            hours, short = self.life.accrue(now.timestamp(), view)
            view["hours"] = [hours, short]
            view["working"] = "班上有活（" in top or bool(
                re.search(r"(?m)^在做：.*(?:上班|打零工|帮工)", top)
            )
            view["work_fault"] = False
            view["extra"] = drive.amount(view)
            shift = event.get_extra("_decision_shift")
            if not shift or not 0 <= now.timestamp() - shift[0] < 2 or "在做：" in top:
                shift = None
            hint = dining.priority(
                view,
                self.life.review(now.timestamp()),
                self.store.view(now.timestamp())["drives"]["stress"],
                shift,
            )
            if hint:
                msg = msg.strip("。") + "。" + hint
                drive.trace(self, key, "现场比较", hint, now.timestamp())
        return msg.strip("。")

    def compare_cost(self, owner, key, now, active, cash, reserve):
        """Estimate cost from a live private world tool result."""
        if (
            self.config["world_enabled"]
            and self._active()
            and owner == self.store.owner
        ):
            view = balance(
                key,
                now,
                active,
                cash,
                reserve,
                path=self.store.path,
                policy=budget.snapshot(self.store.path, now.timestamp()),
            )
            if self.life:
                review = self.life.review(now.timestamp())
                view["nearest"] = review.get("nearest")
                view["urgency"] = review.get("urgency")
            return view
        return None

    async def _panel_balance(self, persona=None):

        owner = self.store.owner
        try:
            pid, _, _ = await self.context.persona_manager.resolve_selected_persona(
                umo=owner, platform_name=owner.split(":")[0]
            )
            cid = await self.context.conversation_manager.get_curr_conversation_id(
                owner
            )
            if (
                not pid
                or pid != self.config["persona_id"]
                or not cid
                or (persona is not None and pid != persona)
            ):
                return None
            key = hashlib.sha256(json.dumps([owner, cid, pid]).encode()).hexdigest()
            now = datetime.now(ZONE)
            if self.receipt_scope != key:
                self.lessons = []
                self.emotion = {}
                self.next_learn = 0
            self.receipt_scope = key
            if not self.config["world_enabled"]:
                book = await asyncio.to_thread(
                    bridge.snapshot,
                    self.store.path,
                    now.timestamp(),
                    world_enabled=False,
                )
                return {"scope": key, "reward": min(3, book["wins"])}
            items = (
                await asyncio.to_thread(plans, key, self.config["plan_folder"])
            ).values()
            closed = await asyncio.to_thread(self.settled_plans, owner, key)
            active = [
                x
                for x in items
                if x["state"] == "open"
                and x["id"] not in closed
                and x["until"] > now.timestamp()
            ]
            return await asyncio.to_thread(self._balance, key, now, active)
        except Exception as exc:
            logger.debug("Tide balance unavailable: %s", type(exc).__name__)
            return None

    async def _project(self, state, persona=None, peer=False, *, keep_scope=False):
        # Only project onto a newly read snapshot, never into the journal.
        view = await self._panel_balance(persona)
        if not view:
            return None
        review = await asyncio.to_thread(self.life.review, state["at"], peer)
        view["review"] = {k: v for k, v in review.items() if k != "hint"}
        world = self.config["world_enabled"]
        d = state["drives"]
        if world:
            view["perspective"] = outlook.describe(view, review, peer=peer)
            if peer:
                view.pop("world_hint", None)
            view["priority"] = dining.priority(view, review, d["stress"])
            view["choice_cue"] = self._weigh(view, review)
            view.pop("wage_events", None)
        stress = min(12, view.get("pressure", 0) * 3) or -min(3, view["reward"])
        extra = view.get("extra", 0)
        if extra:
            stress = max(0, stress) + extra
        if review["urgency"]:
            stress = max(0, stress) + review["urgency"]
        confidence = view.get("steady", 0) * 2
        if review["count"]:
            stress = max(0, stress) + review["penalty"]
            confidence = 0
            d["reflection"] = min(100, d["reflection"] + review["penalty"])
            state["outlook"]["detail"] += "，有尚未补救的失约"
        base = d["stress"]
        live = stress - extra - review["penalty"] - review["urgency"]
        view["unclamped"] = round(base + stress, 1)
        d["stress"] = max(0, min(100, base + stress))
        if not peer:
            self.personalize(state, view)
        if not keep_scope:
            view.pop("scope", None)
        view.update(base_stress=base, live_stress=live, total_stress=d["stress"])
        d["duty"] = min(100, d["duty"] + confidence)
        mood = state["outlook"]
        if review["count"]:
            mood["title"] = "失约后承压"
        elif stress >= 6:
            mood["title"] = (
                "负担沉重"
                if d["stress"] >= 75
                else "紧绷"
                if d["stress"] >= 50
                else "心事较重"
                if d["stress"] >= 30
                else "有现实牵挂"
            )
        if stress or confidence:
            mood["detail"] += ("，" if mood["detail"] else "") + (
                "现实负担还在" if stress > 0 else "近期有些底气"
            )
        if world and not peer:
            lens = view["perspective"]
            if stress or confidence:
                mood["detail"] += "。" + "。".join(
                    x for x in (lens["feeling"], lens["reason"]) if x
                )
        if view.get("inner"):
            mood["detail"] += (
                "。此刻主观感受（不代表经历或表达要求）：" + view["inner"]["words"]
            )
        carry = f"，累计或恢复余压 +{extra}" if world else ""
        view["offset"] = (
            f"心境压力 {d['stress']:.1f} / 100 · 基础 {base:.1f}，即时 {live:+g}{carry}，倒计时 +{review['urgency']:g}，失约 +{review['penalty']:g}。责任感 {confidence:+}。"
        )
        return view

    def _pace(self, state, view):
        now = state["at"]
        owner = state["outlook"]["contacts"]["用户"]
        last = max(self.last_incoming, state.get("last", 0))
        until = max(last + 180, owner["setback"] + 2700, state.get("quiet", 0))
        shared = inner.frame(state, view, world=self.config["world_enabled"])
        joy = shared["joy"]
        pressure = shared.get("pressure", 0)
        broken = shared.get("breaches", 0)
        strong = broken or pressure >= 3 or joy < 45 or shared["stress"] >= 45
        mild = (
            pressure
            or joy < 55
            or shared["stress"] >= 25
            or state["pressure"].get("用户", 0) >= 2
            or owner["setback"]
        )
        mild = mild or (shared.get("need") or 0) >= 70
        gap = 90 if strong else 45 if mild else 0
        return {
            "gap": gap,
            "push": gap * 2,
            "until": until if until > now else 0,
            "sleep": shared["rest"] or shared["model_blocked"],
        }

    def _reserve_slot(self, lane, stamp, minutes):
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.store.path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS leisure_slots(lane TEXT PRIMARY KEY, stamp REAL)"
            )
            return (
                db.execute(
                    "INSERT INTO leisure_slots VALUES(?,?) ON CONFLICT(lane) DO UPDATE SET stamp=excluded.stamp WHERE stamp<=?",
                    (lane, stamp, stamp - minutes * 60),
                ).rowcount
                == 1
            )

    async def leisure(self, lane, owner=None):
        """Throttle optional work independently from normal replies and deadlines."""
        if not self._active() or (owner and owner != self.store.owner):
            return True
        state = await asyncio.to_thread(self.store.view, time.time())
        baseline = self._pace(state, None)
        if baseline["until"] or baseline["sleep"]:
            return False
        if lane == "continue" or self.config.get("skip_leisure"):
            return True
        view = await self._project(state)
        pace = self._pace(state, view)
        if pace["until"]:
            return False
        delay = pace["push" if lane == "push" else "gap"]
        ok = await asyncio.to_thread(self._reserve_slot, lane, state["at"], delay)
        return ok and self.last_incoming <= state["at"] - 180

    async def wake_note(self, event):
        """Give the owner task private context, with counts only for publication tasks."""
        if not self._active():
            return ""
        owner = event.unified_msg_origin == self.store.owner
        peer = (
            self.space.enabled
            and event.unified_msg_origin == self.config["peer_session"]
        )
        if not (owner or peer):
            return ""
        state = await asyncio.to_thread(self.store.view, time.time())
        view = await self._project(state, event.get_extra("_trace_persona_id"), peer)
        review = await asyncio.to_thread(self.life.review, state["at"], peer)
        notes = []
        if view and view.get("choice_cue") and not event.get_extra("_forum_task"):
            notes.append(view["choice_cue"])
        if (
            owner
            and self.config["diary_enabled"]
            and event.get_extra("_tide_diary") is True
        ):
            notes = []
            if self.config["world_enabled"]:
                try:
                    receipts = await asyncio.to_thread(
                        drive.diary,
                        self.store.path,
                        getattr(self, "receipt_scope", None),
                        time.time(),
                    )
                    if receipts:
                        notes.append(
                            "近期可核实的本人操作（可能不全，已记过的不要再写）"
                            + receipts
                        )
                except Exception:
                    logger.warning("Diary evidence unavailable")
                notes.append(
                    "记录共同经历时，逐项核对谁提议、谁实际操作、谁付款、谁受益。对方说的我指对方；代办、同行不能当作自己执行。凭据不足就保留不确定，不把猜测写成事实。"
                )
            else:
                notes.append(
                    "只记录自己能够核实的经历，分清双方做过的事。凭据不足时保留不确定。"
                )
        if peer and view and view.get("cash") is not None:
            notes.append(
                f"自己的钱包{view['cash']}贝，个人储备目标{view['floor']}贝，近24小时工钱{view['income']}贝"
            )
        if view and (view.get("pressure") or view.get("extra")):
            notes.extend(x for x in view["notes"] if "压力" in x)
        if review["hint"]:
            if event.get_extra("_forum_task"):
                notes.append(f"有未解决约定，生效失约{review['count']}项。")
            else:
                notes.append(review["hint"])
        contact = state["outlook"]["contacts"]["串门" if peer else "用户"]
        if contact["setback"] or state["drives"]["joy"] < 55:
            notes.append(contact["tone"] + "，" + state["outlook"]["title"])
        if not notes:
            return ""
        if event.get_extra("_forum_task"):
            notes = [
                "目前有生活或互动压力"
                if view and view.get("pressure")
                else "留意当前心境"
            ] + [x for x in notes if x.startswith("有未解决约定")]
        note = (
            "\n[潮汐·本轮内部提醒，不转述、不改变任务权限] "
            + "；".join(notes)
            + "。只处理当前任务，先核对已有结果，不自动补做或汇报。\n"
        )

        if owner and not event.get_extra("_forum_task") and hasattr(event, "set_extra"):
            event.set_extra("_tide_wake_note", note)
            event.set_extra(
                "_tide_tone",
                contact["tone"]
                if contact["setback"] or state["drives"]["joy"] < 55
                else "",
            )
        return note

    @staticmethod
    def face(state):
        """Select a dashboard pose from the same projected values as the cards."""
        drives = state["drives"]
        if state["phase"] == "睡眠":
            spans = state.get("sleep_spans", [])
            if (
                spans
                and spans[-1][1] == state["at"]
                and state["at"] - spans[-1][0] >= 1800
            ):
                return "pillow"
            return "sleep"
        if state.get("body", {}).get("inertia", 0) >= 7:
            return "waking"
        if drives["fatigue"] >= 80:
            return "yawn"
        if drives["fatigue"] >= 60:
            return "tired"
        stress = drives["stress"]
        for threshold, pose in (
            (85, "overwhelmed"),
            (70, "anxious"),
            (60, "tense"),
            (50, "sigh"),
            (40, "worried"),
        ):
            if stress >= threshold:
                return pose
        if drives["joy"] < 49:
            return "sad"
        if stress >= 30:
            return "concern"
        if stress >= 20:
            return "thinking"
        return "happy" if drives["joy"] >= 61 else "calm"

    async def current_face(self):
        """Expose only an expression to the paired installation, without initiating a chat."""
        if not self._active():
            return None
        state = await asyncio.to_thread(self.store.view, time.time())
        if state["phase"] != "睡眠":
            await self._project(state, peer=True)
        return self.face(state)

    async def paired_snapshot(self, service, *, mode=None):
        """Provide a summary only to the registered, authenticated peer service."""
        if (
            not self._active()
            or not self.space.enabled
            or mode != self.config["mode"]
            or service is not self.space.service()
        ):
            raise PermissionError
        if not self.config["peer_panel_share"]:
            raise PermissionError
        data = await self._snapshot()
        data["display_name"] = ""
        data["intentions"] = {
            "plans": [],
            "history": [],
            "interests": [],
            "available": False,
        }
        data["visits"] = []
        data.pop("tool_results", None)
        data.pop("observations", None)
        data.pop("company", None)
        data["life"].pop("audit", None)
        data["life"]["items"] = [
            r for r in data["life"]["items"] if r.get("kind") in ("约定", "串门约定")
        ]
        for item in data["life"]["items"]:
            if "info" in item:
                item["info"] = {
                    key: v
                    for key, v in item["info"].items()
                    if key
                    in {
                        "due",
                        "check",
                        "target",
                        "proof",
                        "goal",
                        "observed",
                        "actor",
                        "progress",
                        "update",
                        "exempt",
                        "level",
                        "settled",
                        "basis",
                        "count_from",
                        "no_fault",
                        "category",
                        "start",
                        "urgency",
                        "points",
                        "eta",
                    }
                }
        if data["balance"]:
            for field in ("scope", "directions", "inner", "habits", "decisions"):
                data["balance"].pop(field, None)
        data.get("world_live", {}).pop("events", None)
        data["diary_enabled"] = bool(
            data["diary_enabled"] and self.config["peer_diary"]
        )
        if self.config["peer_allow_manage"]:
            data["remote"] = await asyncio.to_thread(
                remote.describe, self.store.path, data
            )
        return data

    async def paired_diary(self, service, day, *, mode=None):
        """Require separate consent for paired read access."""
        if (
            not self._active()
            or not self.space.enabled
            or not self.config["peer_diary"]
            or not self.config["diary_enabled"]
            or mode != self.config["mode"]
            or service is not self.space.service()
        ):
            raise PermissionError
        entry = await asyncio.to_thread(
            read_day,
            Path(get_astrbot_workspaces_path()),
            day,
            self.config["diary_folder"],
        )

        return {**entry, "mode": self.config["mode"]}

    async def paired_control(self, service, data):
        """Require the explicitly enabled authenticated service for every edit."""
        if (
            not self._active()
            or not self.space.enabled
            or not self.config["peer_allow_manage"]
            or not self.config["peer_panel_share"]
            or not self.space.matches(data)
            or service is not self.space.service()
        ):
            raise PermissionError
        return await remote.receive(self, data, service=service)

    async def _tool_stats(self):
        if not self.config["stats_plugin"]:
            return None
        entry = self.context.get_registered_star(self.config["stats_plugin"])
        if entry and entry.activated:
            try:
                data = await asyncio.wait_for(
                    entry.star_cls.tide_counts(
                        self.store.owner, self.config["persona_id"]
                    ),
                    3,
                )
                if isinstance(data, dict):
                    return {
                        k: v
                        for k, v in data.items()
                        if isinstance(k, str)
                        and len(k) <= 24
                        and type(v) is int
                        and v >= 0
                    }
            except Exception as exc:
                logger.debug("Tool counts unavailable: %s", type(exc).__name__)
        return None

    async def _paired_view(self, **kwargs):
        from astrbot.api.web import error_response, json_response, request

        owner = self.context.get_config().get("dashboard", {}).get("username")
        if not owner or getattr(request, "username", None) != owner:
            return error_response("Unauthorized", status_code=403)
        kind = "tide"
        day = ""
        if request.query.get("diary") == "1":
            kind = "diary"
            day = request.query.get("date", "")
        try:
            import asyncio

            if (
                self._active()
                and self.space.enabled
                and (kind != "diary" or self.config["peer_diary"])
            ):
                body = await asyncio.wait_for(
                    self.space.service().peer_panel(
                        kind, day, mode=self.config["mode"]
                    ),
                    5,
                )
                if self.space.matches(body):
                    if kind == "tide":
                        body = dict(
                            body,
                            diary_enabled=bool(
                                body.get("diary_enabled") and self.config["peer_diary"]
                            ),
                        )
                    return json_response(
                        {"online": True, "view": body},
                        headers={"Cache-Control": "private, no-store"},
                    )
        except Exception as exc:
            logger.debug("Paired view unavailable: %s", type(exc).__name__)
        return json_response(
            {"online": False}, headers={"Cache-Control": "private, no-store"}
        )

    async def panel(self, **kwargs):
        """Return only structured facts to the authenticated dashboard."""
        admin = self.context.get_config().get("dashboard", {}).get("username")
        headers = {"Cache-Control": "private, no-store"}
        if not admin or request.username != admin:
            return json_response(
                {"error": "仅限管理账号"}, status_code=403, headers=headers
            )
        if not self._active():
            return json_response(
                {"ok": False, "configured": False, "error": self.reason},
                headers=headers,
            )
        return json_response(
            {"ok": True, "configured": True, "data": await self._snapshot()},
            headers=headers,
        )

    async def _snapshot(self):
        state = await asyncio.to_thread(self.store.view, time.time(), True)
        balance_view = await self._project(state, keep_scope=True)
        scope = balance_view.pop("scope", None) if balance_view else None
        world = self.config["world_enabled"]
        book = await asyncio.to_thread(
            bridge.snapshot, self.store.path, time.time(), world_enabled=world
        )
        if world and balance_view is not None:
            balance_view["decisions"] = [
                [t, label, s]
                for k, t, label, s in getattr(self, "_drive_trace", ())
                if k == getattr(self, "receipt_scope", None)
                and 0 <= time.time() - t < 86400
            ][-24:][::-1]
        data = {
            **state,
            "mode": self.config["mode"],
            "mode_notice": self.config["mode_notice"],
            "intentions": await asyncio.to_thread(
                self._intentions,
                self.receipt_scope if balance_view else None,
                state["at"],
            ),
            "portrait": {"role": "blue", "pose": self.face(state)},
            "display_name": self.config["display_name"],
            "peer_enabled": bool(self.space.enabled),
            "peer_diary": bool(self.space.enabled and self.config["peer_diary"]),
            "shared_notes": bool(self.space.enabled and self.config["shared_notes"]),
            "peer_allow_manage": bool(
                self.space.enabled and self.config["peer_allow_manage"]
            ),
            "diary_enabled": self.config["diary_enabled"],
            "world_enabled": bool(self.ocean),
            "shared": inner.frame(state, balance_view, world=world),
            "contact_enabled": bool(
                self.config.get("contact")
                and self.outreach.task
                and not self.outreach.task.done()
            ),
            "bridge": book,
            "visits": await asyncio.to_thread(reading.panel, self.store.path),
            "balance": balance_view,
            "leisure": self._pace(state, balance_view),
            "life": {
                **await asyncio.to_thread(self.life.snapshot, time.time()),
                "audit": await asyncio.to_thread(audit_queue.panel, self.store.path),
            },
        }

        if world:
            if balance_view:
                try:
                    data["observations"] = await asyncio.to_thread(
                        observations.panel, self, scope, time.time()
                    )
                except Exception as exc:
                    logger.warning("Optional panel unavailable: %s", type(exc).__name__)
            data.update(
                budget=(balance_view or {}).get("budget")
                or await asyncio.to_thread(
                    budget.snapshot, self.store.path, time.time()
                ),
                tool_results=await self._tool_stats(),
                world_rest=self.world.copy(),
                social=await asyncio.to_thread(
                    social.panel, self.store.path, self.social_kin, time.time()
                )
                if not self.config.get("skip_social")
                else {},
                world_live=self.ocean.panel(balance_view, book) if self.ocean else {},
            )
        return data

    async def contact_allowed(self, umo, last):
        """Gate the existing voluntary-contact scheduler without sending messages."""
        if not self._active() or umo != self.store.owner or not self.config["contact"]:
            return False
        now = time.time()
        s = await asyncio.to_thread(self.store.view, now)
        return (
            s["quiet"] <= now
            and s["last"] <= last + 5
            and s["phase"] == "清醒"
            and not s.get("pending_sleep")
            and not s.get("capacity", {}).get("locked")
            and (
                s["until"] <= now
                or (
                    last > 0
                    and s.get("last_source") == "串门"
                    and now - s["last"] >= self.store.hold
                )
            )
        )

    @filter.on_llm_request(priority=90)
    async def arrive(self, event, req):
        """Attach only to a real, identified human or LAN message."""
        if (
            not self._active()
            or not event.is_private_chat()
            or event.get_extra("_trace_persona_id") != self.config["persona_id"]
            or not getattr(getattr(req, "conversation", None), "cid", None)
        ):
            return
        if getattr(event, "isolated_task", False):
            if self.config["reading_enabled"] and getattr(req, "func_tool", None):
                tool = self.forum_reading(event, req)
                if tool:
                    req.func_tool = ToolSet(tools=[tool])
            return
        if (
            not self._active()
            or getattr(event, "event_kind", None) != "message"
            or getattr(event, "trigger", False)
            or getattr(event, "_tide_pending", None)
            or getattr(event, "_tide_done", False)
            or any(
                event.get_extra(k)
                for k in (
                    "_world_finish",
                    "fish_lan_task_share",
                    "_tide_internal",
                )
            )
        ):
            return
        umo = event.unified_msg_origin
        actor = str(event.get_sender_id())
        obj = event.message_obj
        mid = getattr(obj, "message_id", None)
        if not mid or not actor or actor == str(getattr(obj, "self_id", "")):
            return
        if (
            umo == self.store.owner
            and actor == umo.split(":")[-1]
            and event.is_admin()
            and event.get_extra("_api_key_allow_admin_role") is not False
        ):
            source = "用户"
            self.last_incoming = time.time()
        elif (
            self.space.enabled
            and umo == self.config["peer_session"]
            and getattr(event, "service", None) is self.space.service()
            and actor == umo.rsplit(":", 1)[-1]
            and getattr(event, "inbound", False)
            and event.is_private_chat()
        ):
            source = "串门"
        else:
            return
        async with self.lock:
            now = time.time()
            fresh = await asyncio.to_thread(
                self.store.record, source, mid, now, "arrival"
            )
            s = await asyncio.to_thread(self.store.view, now)
        if s["capacity"]["locked"]:
            event._tide_model_lock = s["capacity"]["level"]
        if not fresh:
            return
        cid = getattr(getattr(req, "conversation", None), "cid", None)
        channel = integrations.scope(event, cid)
        if not channel:
            return
        if source == "用户":
            if channel != self.receipt_scope:
                self.emotion = {}
                self.lessons = []
                self.next_learn = 0
            self.receipt_scope = channel
            if self.prefix:
                event.set_extra("_world_key", channel)
            if getattr(req, "func_tool", None) and not s["capacity"]["locked"]:
                if self.space.enabled and self.config["shared_notes"]:
                    for tool in await self.space.offer(event, req, set()):
                        req.func_tool.add_tool(tool)
                if self.config["budget_tool_enabled"]:
                    tool = await self.budget_tool(event, req, set())
                    if tool:
                        req.func_tool.add_tool(tool)
        incoming = str(getattr(obj, "message_str", "") or event.get_message_str())
        if (
            self.worker
            and not (source == "串门" and self.config["skip_peer"])
            and not re.search(
                r"(?i)(?:密钥|验证码|账号密码|访问令牌|Bearer\s|api[ _-]?key\b|-----BEGIN [A-Z ]*PRIVATE KEY|\bsk-[A-Za-z0-9_-]{12,})",
                incoming,
            )
        ):
            event._tide_archive = self.store.path
            event._tide_pending = (source, mid, incoming, channel, now)
        if not self.config["inject_context"]:
            return
        if source == "用户":
            event._tone_scope = (cid, event.get_extra("_trace_persona_id"))
        pid = event.get_extra("_trace_persona_id")
        view = await self._project(s, pid, source == "串门") if pid else None
        mood = s["outlook"]
        contact = mood["contacts"][source]
        context = [
            s["phase"],
            s["body"]["feel"],
            mood["title"],
            mood["detail"],
            "面对当前对象时" + contact["tone"],
        ]
        if source == "用户" and s.get("company"):
            context.extend([s["company"]["feeling"], s["company"]["care"]])
        ability = s["capacity"]
        if ability["locked"]:
            event._tide_rest_context = True
            context.append(
                f"此刻{ability['level']}，眼皮沉，思绪断断续续，勉强能听见对方、回一两句，没精力起身办事。保留自己的脾气和亲疏，怎么回应由你决定。只表达当下真实感受，不解释系统或权限，不虚构结果或承诺稍后自动办理"
            )
        elif ability["loss"] or s["body"]["need"] >= 70:
            context.append(
                f"近24小时因交谈少休息{ability['loss']}分钟，当前{ability['level']}，感受和表达由自己决定"
            )
        if (
            not ability["locked"]
            and source == "串门"
            and view
            and view.get("choice_cue")
        ):
            context.append(view["choice_cue"])
            if view.get("priority"):
                drive.trace(
                    self,
                    getattr(self, "receipt_scope", None),
                    "串门提醒",
                    view["priority"],
                )
        if source == "串门" and view and view.get("fresh"):
            if view["cash"] is not None:
                context.append(
                    f"自己现有{view['cash']}贝，储备目标{view['floor']}贝，缺口{view['shortfall']}贝。最近24小时已知工钱{view['income']}贝、支出{view['spent']}贝"
                )
            context.extend(item for item in view["notes"] if "压力" in item)
            if view["financial"]:
                context.append(
                    "自己的周转余量有限，可比较不同相处方式的总成本和相互负担，别把未来低保算作挣到的钱"
                )
            elif view["recent_cost"]:
                context.append("最近已有开销，一起安排活动时各自的时间和负担也值得考虑")
        if (
            source == "用户"
            and view
            and contact["cause"]
            and contact["setback"]
            and view["review"]["count"]
        ):
            context.append(
                "近期互动的难受和未解决的约定可以分别变化，不能据此认定对方因约定生气"
            )
        if contact["cause"]:
            minutes = int(max(0, now - contact["time"]) // 60)
            context.append(
                ("上一段互动中" if minutes < 1 else f"约{minutes}分钟前的互动中")
                + contact["cause"]
            )
        note = (
            "\n[当前环境，仅供参考] "
            + "，".join(part for part in context if part)
            + "。"
        )
        if source == "串门" and view:
            review = await asyncio.to_thread(self.life.review, now, True)
            note += review["hint"]
            if view.get("social"):
                note += "\n近期互助事实，不代表欠款或授权：" + json.dumps(
                    view["social"][-4:], ensure_ascii=False, separators=(",", ":")
                )
        if (
            source == "用户"
            and view
            and self.config["world_enabled"]
            and not ability["locked"]
            and re.search(
                "吃|饿|饱|餐|请客|人情|还礼|招待|款待|请了|喝|饭|午膳|早膳|垫付",
                str(getattr(event, "get_message_str", lambda: "")() or ""),
            )
        ):
            if cue := view.get("dining", {}).get("hint"):
                note += "\n[自己的餐饮与往来] " + cue + "。"
        if source == "用户":
            if (
                view
                and not ability["locked"]
                and not self.config.get("skip_shared_hint")
            ):
                peer_review = await asyncio.to_thread(self.life.review, now, True)
                note += peer_review["hint"]
            if contact.get("focused"):
                note += "\n重视对方这次实际在意的影响，区分表达边界和责备。若有分歧，分清对方在意的影响、自己能控制的部分和不确定处。真实想法可以不同，不必表演认错、难过或轻松。"
            note += await asyncio.to_thread(
                self.life.context, now, focused=contact.get("focused", False)
            )
            if (
                self.config["world_enabled"]
                and cid
                and event.get_extra("_trace_persona_id")
            ):
                path = await asyncio.to_thread(
                    integrations.lines, channel, now, path=self.store.path
                )
                topics = " ".join(
                    " ".join(pair)
                    for ts, pair in self.recent.get(channel, [])
                    if now - ts <= self.config["context_minutes"] * 60
                )
                facts = await asyncio.to_thread(recall, path, incoming, topics, now)
                if facts:
                    note += facts
                try:
                    cue = await asyncio.to_thread(
                        observations.context, self, channel, incoming, now, s
                    )
                    if cue:
                        note += "\n[本会话观察，仅供参考] " + cue
                    if not self.config["recall_enabled"]:
                        note = (
                            await observations.enrich(
                                self, channel, incoming, 7, False, ""
                            )
                            + "\n"
                            + note
                            if self.config.get("event_recall")
                            else note
                        )
                except Exception as exc:
                    logger.warning("Tide context unavailable: %s", type(exc).__name__)
        if source == "用户" and self.config["tool_hints"] and not ability["locked"]:
            offered = {
                t.name for t in getattr(getattr(req, "func_tool", None), "tools", ())
            }
            labels = {
                "fish_recall_search": "查原话",
                "fish_recall_note": "写手记",
                "fish_recall_archive": "按用户要求归档",
                "fish_recall_timeline": "按日期核对",
            }
            if self.config["world_enabled"] and self.prefix:
                labels.update(
                    {self.prefix + "now": "查看现场", budget.NAME: "检查预算"}
                )
            names = [label for tool, label in labels.items() if tool in offered]
            if names:
                note += "\n本轮可选能力（仍需按权限使用）：" + "、".join(names)
        attach(req, note)

    @filter.on_agent_done(priority=100)
    async def finish(self, event, run_context, response):
        """Read the accepted answer without changing any response fields."""
        if not getattr(event, "_tide_pending", None):
            return
        if (
            run_context.run_end_reason != "completed"
            or not response
            or response.role != "assistant"
            or response.tools_call_name
            or response.is_chunk
            or not response.completion_text
        ):
            event._tide_pending = None
            return
        event._tide_original = response.completion_text
        await self._enqueue(event)

    @filter.after_message_sent()
    async def sent(self, event):
        """Require a successful platform send hook before starting analysis."""
        if getattr(event, "_tide_pending", None):
            result = event.get_result()
            if (
                not result
                or not result.is_llm_result()
                or len(result.chain or []) != 1
                or not isinstance(result.chain[0], Plain)
            ):
                return
            event._tide_sent = result.get_plain_text().strip()
            await self._enqueue(event)

    @filter.on_llm_tool_respond()
    async def _observe_plan(self, event, tool, tool_args, tool_result):
        """Bind an acknowledged plan only to the originating private turn."""
        if (
            not self._active()
            or event.unified_msg_origin != self.store.owner
            or not event.is_private_chat()
            or event.get_extra("_trace_persona_id") != self.config["persona_id"]
        ):
            return
        name = getattr(tool, "name", "")
        key = event.get_extra("_world_key")
        if (
            self.prefix
            and key
            and name
            in {
                self.prefix + x
                for x in (
                    "do",
                    "say",
                    "go",
                    "now",
                    "history",
                    "find",
                    "guide",
                    "update",
                    "feed",
                    "friends",
                )
            }
        ):
            from astrbot.core.agent.mcp_client import MCPTool

            raw = getattr(tool, "_wrapped", tool)
            if (
                not isinstance(raw, MCPTool)
                or raw.mcp_server_name != self.config["world_mcp_server"]
            ):
                return
            op = name[len(self.prefix) :]
            if (
                getattr(getattr(raw, "mcp_tool", None), "name", None) != "world_" + op
                or observations.eligible(self, event) != key
            ):
                return
            try:
                await asyncio.to_thread(
                    observations.record,
                    self,
                    event,
                    op,
                    tool_args,
                    tool_result,
                    key,
                    time.time(),
                )
            except Exception as exc:
                logger.warning(
                    "Optional world evidence unavailable: %s", type(exc).__name__
                )
            if op not in {"do", "say", "go"}:
                return
            await asyncio.to_thread(
                integrations.ingest_tool, self.store.path, key, time.time(), tool_result
            )
            await asyncio.to_thread(
                self.social_observe, event, name, tool_args, tool_result
            )
        if self.prefix and name == self.prefix + "do" and key:
            try:
                await asyncio.to_thread(
                    proofs.remember,
                    self.store.path,
                    event.get_extra("_world_key"),
                    tool_result,
                    time.time(),
                )
            except Exception:
                logger.warning("Tide observation unavailable; no action repeated")
            return
        if (
            self.config["diary_enabled"]
            and self.config["diary_tool"]
            and name == self.config["diary_tool"]
            and self._active()
            and event.unified_msg_origin == self.store.owner
            and not getattr(tool_result, "isError", False)
        ):
            text = (
                tool_result
                if isinstance(tool_result, str)
                else "".join(
                    getattr(c, "text", "") for c in getattr(tool_result, "content", [])
                )
            )
            match = re.fullmatch(
                r"已追加并回读核验 (20[0-9]{2}-[0-9]{2}-[0-9]{2})[.]md。", text
            )
            if match:
                try:
                    await asyncio.to_thread(
                        bridge.diary_receipt, self.store.path, time.time(), match[1]
                    )
                except Exception:
                    logger.warning("Diary receipt unavailable; no retry")
            return
        if (
            self.prefix
            and key
            and name == self.prefix + "say"
            and self._active()
            and event.unified_msg_origin == self.store.owner
        ):
            from .agreements import observe_speech

            try:
                await asyncio.to_thread(
                    observe_speech,
                    self.store.path,
                    event.get_extra("_world_key"),
                    tool_args,
                    tool_result,
                    time.time(),
                )
            except Exception:
                logger.warning("Tide receipt unavailable; no retry")
            return
        if (
            not getattr(event, "_tide_pending", None)
            or not self.config["plan_tool"]
            or name != self.config["plan_tool"]
            or not isinstance(tool_args, dict)
            or tool_args.get("action") != "save"
            or getattr(tool_result, "isError", False)
        ):
            return
        text = "".join(
            getattr(c, "text", "") for c in getattr(tool_result, "content", [])
        )
        match = re.search(r"已记录 ([0-9a-f]{8})，", text)
        if match:
            event._tide_plans = getattr(event, "_tide_plans", set()) | {match[1]}

    async def _enqueue(self, event):
        if (
            not self._active()
            or getattr(event, "_tide_archive", None) != self.store.path
        ):
            return
        if not getattr(event, "_tide_original", None) or not getattr(
            event, "_tide_sent", False
        ):
            return
        if event._tide_original.strip() != event._tide_sent:
            return
        source, mid, text, channel, at = event._tide_pending
        reply = event._tide_original
        if re.search(
            r"(?i)(?:密钥|验证码|账号密码|访问令牌|Bearer\s|api[ _-]?key\b|-----BEGIN [A-Z ]*PRIVATE KEY|\bsk-[A-Za-z0-9_-]{12,})",
            reply,
        ):
            event._tide_pending = None
            return
        event._tide_pending = None
        event._tide_original = None
        event._tide_done = True
        if not self._active():
            return
        if self.queue.full():
            job = (
                source,
                mid,
                text,
                reply,
                [],
                at,
                channel,
                getattr(event, "_tide_plans", set()),
                time.time(),
            )
            try:
                await asyncio.to_thread(audit_queue.put, self.store.path, job)
            except Exception:
                logger.warning("Tide review spool unavailable")
            await asyncio.to_thread(
                self.store.record,
                source,
                mid,
                time.time(),
                "result",
                None,
                "判断队列繁忙",
            )
            return
        self.recent = {
            k: v
            for k, v in self.recent.items()
            if at - v[-1][0] < self.config["context_minutes"] * 60
        }
        recent = self.recent.get(channel, [])
        history = [
            pair
            for ts, pair in recent
            if 0 <= at - ts <= self.config["context_minutes"] * 60
        ]
        self.recent[channel] = (recent + [(at, (text[:200], reply[:200]))])[-2:]
        scope = None
        if source == "用户":
            cid, persona = getattr(event, "_tone_scope", (None, None))
            self.tone_links = {
                k: v
                for k, v in getattr(self, "tone_links", {}).items()
                if k in self.recent
            }
            last, key = self.tone_links.get(channel, (0, ""))
            if (
                not history
                or not recent
                or last != recent[-1][0]
                or not 0 < at - last <= self.config["context_minutes"] * 60
            ):
                last, key = 0, ""
            scope = (cid, persona, last, key)
            self.tone_links[channel] = (at, audit_queue.ident(source, mid))
        job = (
            source,
            mid,
            text,
            reply,
            history,
            at,
            channel,
            getattr(event, "_tide_plans", set()),
            time.time(),
        )
        try:
            if not await asyncio.to_thread(audit_queue.put, self.store.path, job):
                return
        except Exception:
            logger.warning("Tide spool unavailable, continuing live assessment")
        if not self.queue.full():
            self.queue.put_nowait((*job, scope))

    async def _work(self):
        while True:
            job = await self.queue.get()
            try:
                if job is None:
                    job = await asyncio.to_thread(
                        audit_queue.take, self.store.path, time.time()
                    )
                    if job:
                        await self._assess(*job, recovery=True)
                else:
                    await self._assess(*job)
            except Exception as exc:
                logger.warning("Tide journal unavailable: %s", type(exc).__name__)
            finally:
                self.queue.task_done()
                del job

    async def _assess(
        self,
        source,
        mid,
        text,
        reply,
        history,
        at,
        channel=None,
        plan_ids=(),
        delivered=None,
        tone_scope=None,
        *,
        recovery=False,
    ):
        if not self._active():
            return
        active = []
        settled = []
        world = self.config.get("world_enabled") is True
        if source in ("用户", "串门"):
            snapshot = await asyncio.to_thread(
                self.life.snapshot, time.time(), channel=channel
            )
            if world and source == "串门":
                # Only objective categories and dates. Never copy private requests,
                # identifiers, replies or free-form evidence across channels.
                for item in snapshot["items"]:
                    info = item.get("info", {})
                    stamp = info.get("settled", 0)
                    check = info.get("check")
                    if (
                        item["status"] == "完成"
                        and (
                            not getattr(self, "receipt_scope", None)
                            or info.get("scope") == self.receipt_scope
                        )
                        and check
                        in (
                            *social.KINDS,
                            "新增好友",
                            "工资",
                            "购入",
                            "送达",
                            "余额",
                            "穿戴",
                            "到达",
                        )
                        and isinstance(stamp, (int, float))
                        and at - 2 * 86400 <= stamp <= at
                    ):
                        settled.append((stamp, check))
                settled = [
                    (datetime.fromtimestamp(stamp, ZONE).strftime("%m-%d %H:%M"), check)
                    for stamp, check in sorted(set(settled), reverse=True)[:12]
                ]
            active = [
                item
                for item in snapshot["items"]
                if item["kind"] == ("约定" if source == "用户" else "串门约定")
                and item["status"] in ("待定", "待复核")
                and item["created"] <= at
            ]
        active.sort(
            key=lambda x: (
                -len(set(x["body"] + brief(x.get("info", {}))) & set(text + reply)),
                x.get("info", {}).get("due") or float("inf"),
            )
        )
        active = active[:24]
        attempts = []
        change = {}
        provider = None
        for cap in (2200,) if recovery else (3000, 4500):
            dispute = []
            change = {}
            try:
                model = self.config.get("judge_provider")
                provider = audit_queue.resolve(self.context, model)
                if provider is None:
                    result = (None, "未配置判断模型", "0")
                else:
                    async with asyncio.timeout(self.config["analysis_timeout"]):
                        result = await classify(
                            provider,
                            text,
                            reply,
                            history=history,
                            active=active,
                            peer=source == "串门",
                            settled=settled,
                            world_enabled=world,
                            dispute=dispute,
                            change=change,
                            cap=cap,
                            recovery=recovery,
                        )
            except TimeoutError:
                result = (None, "判断超时", "0")
            except Exception as exc:
                logger.info("Tide classifier unavailable: %s", type(exc).__name__)
                result = (
                    None,
                    "判断超时"
                    if "timeout" in type(exc).__name__.lower()
                    else "判断服务异常",
                    "0",
                )
            attempts.append(result[1])
            if source == "串门" and change.get("op") == "新增":
                detail = change.pop("detail", "")
                if detail and detail not in change["quote"]:
                    combined = "来信所指：" + detail + "；我答应：" + change["quote"]
                    if len(combined) <= 120:
                        change["quote"] = combined
            deferred = change.pop("_deferred_intent", None)
            if result[0] is None:
                change.clear()
                dispute.clear()
            if result[1] == "判断超时" and (recovery or hasattr(self, "queue")):
                break
            if result[0] is not None or result[1] not in {
                "判断超时",
                "判断服务异常",
                "格式不符",
                "非分类结果",
                "输出被截断",
                "结果数量异常",
                "判断未正常结束",
            }:
                break
        sentiment = None
        pending_result = result if result[0] in (None, "U") else None
        if (
            not recovery
            and source == "用户"
            and result[0] is None
            and deferred
            and not self.config["skip_tone"]
            and tone.needed(deferred, text)
        ):
            result = (deferred, "仅判断语气，约定待复核", "0")
        if not recovery and source == "用户" and result[0] is not None:
            code = result[0]
            sentiment = {"review": "无需复核"}
            if not self.config["skip_tone"] and tone.needed(code, text):
                cid, persona, last, previous = tone_scope or (None, None, 0, "")
                proactive = ""
                try:
                    opinion = await tone.review(provider, text, history, proactive)
                except Exception as exc:
                    logger.info("Tide tone review unavailable: %s", type(exc).__name__)
                    opinion = None
                code, sentiment = tone.decide(code, text, opinion, previous)
                result = (
                    code,
                    "已判断" if result[0] == "U" and code != "U" else result[1],
                    result[2],
                )
                if change.get("op") == "失约" and code not in ("R", "D"):
                    change.pop("op", None)
        if self.config["manual_only"]:
            change = {}
        for review in change.get("reviews", []):
            review["observed_at"] = (delivered or 0) if review["op"] == "已通知" else at
        if change.get("op") in ("新增", "修改", "延续"):
            info = {
                "request": text,
                "category": change.get("category"),
                "turn_start": at,
                "committed": delivered or time.time(),
                "level": change.get("level", "正式"),
                "subject": change.get("evidence", ""),
                "answer": reply,
                "task": change.get("task", ""),
                "due": deadline(change.get("due_text", ""), at),
                "check": social.classify(change.get("check", "人工"), text)
                if world
                else change.get("check", "人工"),
                "target": change.get("target_value", ""),
                "time_text": change.get("due_text", ""),
            }
            if world and (info["check"] in social.KINDS or info["check"] == "新增好友"):
                info["category"] = "交流"
                info["exclude"] = [getattr(self, "social_kin", "")]
            if (
                info["check"]
                in ("现场回报", "到达报信", "到达通知", "选购回报", "人工")
                and info["due"]
            ):
                raw = info["time_text"]
                around = (
                    reply[max(0, reply.find(raw) - 6) : reply.find(raw) + len(raw) + 6]
                    if raw in reply
                    else raw
                )
                if re.search(
                    r"(?:预计|大约|抵达|到达|\d{1,2}[:：]\d{2}\s*到|点半?\s*到)", around
                ) and not re.search(r"之前|最迟|截止|不晚于|前必须", raw):
                    info.update(eta=info["due"], due=0, time_text="")
                    change.pop("due_text", None)
            if info["due"]:
                info["basis"] = "约定原话"
            if "明" in info["time_text"] and info["due"]:
                info["start"] = (
                    datetime.fromtimestamp(at, ZONE)
                    .replace(hour=0, minute=0, second=0, microsecond=0)
                    .timestamp()
                    + 86400
                )
            if channel:
                info["scope"] = channel
            if info["check"] == "写日记":
                date = info["target"]
                if date in ("昨天", "今天", "明天"):
                    day = datetime.fromtimestamp(at, ZONE).date()
                    date = day.fromordinal(
                        day.toordinal() + {"昨天": -1, "今天": 0, "明天": 1}[date]
                    ).isoformat()
                if re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", date):
                    info["target"] = date
                else:
                    info.update(check="人工", target="")
            if source == "用户" and channel and plan_ids:
                recent_plans = await asyncio.to_thread(
                    plans, channel, self.config["plan_folder"]
                )
                linked = [
                    x
                    for x in recent_plans.values()
                    if x.get("id") in plan_ids
                    and x.get("state") == "open"
                    and int(at) <= x.get("updated", 0) <= time.time()
                ]
                if len(linked) == 1:
                    info.update(
                        scope=channel, plan=linked[0]["id"], goal=linked[0]["goal"]
                    )
            change["info"] = info
            if change.get("actor"):
                info["actor"] = change["actor"]
            if info.get("check") == "自主挑选":
                info.update(level="临时", no_fault=True)
                if not info.get("due"):
                    info.update(
                        due=info["committed"] + 7 * 86400,
                        basis="未约定具体时间 · 七天后回顾",
                    )
        pid = getattr(provider, "provider_config", {}).get("id", "") if provider else ""
        if recovery:
            if self._active():
                change.pop("reviews", None)
                async with self.lock:
                    await asyncio.to_thread(
                        audit_queue.finish,
                        self.store.path,
                        audit_queue.ident(source, mid),
                        result,
                        change,
                        pid,
                        True,
                        time.time(),
                    )
            return
        if self._active():
            async with self.lock:
                await asyncio.to_thread(
                    self.store.record,
                    source,
                    mid,
                    time.time(),
                    "result",
                    *result,
                    fingerprint=hashlib.sha256(text.strip().encode()).hexdigest(),
                    attempts=attempts,
                    change=change,
                    tone=sentiment,
                )

        if self._active() and hasattr(self, "queue"):
            try:
                await asyncio.to_thread(
                    audit_queue.finish,
                    self.store.path,
                    audit_queue.ident(source, mid),
                    pending_result or result,
                    change,
                    pid,
                    False,
                    time.time(),
                )
            except Exception:
                logger.warning("Tide review checkpoint deferred")
        if (
            self.config["recall_enabled"]
            and channel
            and source == "用户"
            and self._active()
            and dispute
        ):
            try:
                entry = self.context.get_registered_star(self.config["recall_plugin"])
                if entry and entry.activated:
                    await entry.star_cls.observe(
                        channel,
                        mid,
                        at,
                        text,
                        reply,
                        dispute
                        if len(dispute) == 2 and result[1] == "已判断"
                        else None,
                    )
            except Exception as exc:
                logger.warning("Delivered evidence unavailable: %s", type(exc).__name__)

    async def terminate(self):
        """Discard transient work on shutdown, never replay a conversation."""
        self.closed = True
        if self.ocean is not None:
            await self.ocean.close()
        if self.space.inflight:
            self.space.inflight.cancel()
            await asyncio.gather(self.space.inflight, return_exceptions=True)
        await self.outreach.terminate()
        if self.thinking:
            self.thinking.cancel()
            await asyncio.gather(self.thinking, return_exceptions=True)
        if self.morning:
            self.morning.cancel()
            try:
                await self.morning
            except asyncio.CancelledError:
                pass
        if self.worker:
            self.worker.cancel()
            try:
                await self.worker
            except asyncio.CancelledError:
                pass
            self.worker = None
        self.store = None

        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
