"""Optional, conversation-scoped public adapters for authenticated world observations."""

import asyncio
from contextlib import closing
from types import SimpleNamespace
import re
import sqlite3
import time

from astrbot.api import logger
from astrbot.core.agent.tool import ToolSet

from . import (
    conversation,
    diary_evidence,
    discovery,
    explore,
    routine,
    world_memory,
    world_records,
)


def eligible(host, event):
    """Return the verified turn scope without inferring a recipient from tool arguments."""
    if not (
        host._active()
        and host.config["world_enabled"]
        and host.prefix
        and event.unified_msg_origin == host.store.owner
        and event.is_private_chat()
        and event.is_admin()
        and str(event.get_sender_id()) == host.store.owner.rsplit(":", 1)[-1]
        and event.get_extra("_api_key_allow_admin_role") is not False
        and event.get_extra("_trace_persona_id") == host.config["persona_id"]
        and not getattr(event, "isolated_task", False)
    ):
        return ""
    key = event.get_extra("_world_key")
    return key if key and key == host.receipt_scope else ""


def command_guard(config, event, op, args, kin):
    """Reserve just one attempt for a purchase or a treat during this turn."""
    token = None
    if op == "do":
        action = str(args.get("id", ""))
        if (
            config.get("restrict_visitors")
            and action.startswith("open-")
            and (not kin or action != "open-" + kin)
        ):
            return "当前仅允许给已核验的同伴开门，本次未执行。"
        if action.startswith("buy-") or action in getattr(event, "_tide_bought", ()):
            token = ("buy", action)
    if op == "say":
        if any(
            args.get(key) and config.get("block_" + key)
            for key in ("treat", "give", "invite")
        ):
            return "该类世界操作已关闭，未执行。"
        if args.get("treat"):
            token = (
                "treat",
                str(args.get("fish", "")).rsplit("#", 1)[-1],
                str(args["treat"]),
            )
    if token and config.get("repeat_guard"):
        if not hasattr(event, "_tide_submitted"):
            event._tide_submitted = set()
        if (
            token in event._tide_submitted
            or op == "do"
            and action in getattr(event, "_tide_bought", ())
        ):
            return "本轮已有同项请求，请核实实际结果，不重复提交。"
        event._tide_submitted.add(token)
    return ""


def protect(host, event, req):
    """Wrap only this request's configured MCP tools, retaining the host permission path."""
    from astrbot.core.agent.mcp_client import MCPTool
    from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool

    cfg = host.config
    if not any(
        cfg.get(k)
        for k in (
            "restrict_visitors",
            "repeat_guard",
            "block_give",
            "block_invite",
            "block_treat",
            "activity_guard",
        )
    ):
        return
    if not getattr(req, "func_tool", None) or not eligible(host, event):
        return

    class Checked(_PermissionGuardedTool):
        async def call(self, context, **kwargs):
            if context.context.event is not event or not eligible(host, event):
                return "会话绑定已改变，未执行。"
            error = await self.check_permission(context)
            if error is not None:
                return error
            op = self.name[len(host.prefix) :]
            error = command_guard(cfg, event, op, kwargs, host.social_kin)
            if not error and op == "do" and cfg.get("activity_guard"):
                error = await asyncio.to_thread(
                    explore.guard, host.store.path, event, kwargs, time.time()
                )
            if error:
                return error
            return await self._wrapped.call(context, **kwargs)

    updated = []
    for tool in req.func_tool.tools:
        if tool.name in {host.prefix + "do", host.prefix + "say"}:
            raw = getattr(tool, "_wrapped", None)
            if (
                type(tool) is not _PermissionGuardedTool
                or not isinstance(raw, MCPTool)
                or raw.mcp_server_name != cfg["world_mcp_server"]
                or raw.mcp_tool.name != "world_" + tool.name[len(host.prefix) :]
            ):
                continue
            tool = Checked(raw, tool._mgr)
        updated.append(tool)
    req.func_tool = ToolSet(tools=updated)


def record(host, event, op, args, result, key, now):
    """Process only successful returns from an authenticated tool call."""
    if not key or getattr(result, "isError", True) or not isinstance(args, dict):
        return
    cfg = host.config
    if cfg.get("repeat_guard") and op == "do":
        text = next((c.text for c in result.content if c.type == "text"), "")
        if re.match(r"^你(?:在「[^」\n]{1,60}」)?买了\s*\d", text) and args.get("id"):
            event._tide_bought = set(getattr(event, "_tide_bought", ())) | {
                str(args["id"])
            }
    if cfg.get("merge_notices") and op == "say":
        host.dialogue_end = conversation.closing_turn(
            host.social_kin, args, result, now
        )
    if cfg.get("learn_interests") and op in {"now", "find", "guide", "do", "feed"}:
        discovery.observe(
            host.store.path, key, op, args, result, now, explore._auto(event)
        )
    if (cfg.get("learn_interests") or cfg.get("activity_guard")) and op in {"do", "go"}:
        explore.observe(host.store.path, event, args, result, now, travel=op == "go")
    if cfg.get("event_diary") or cfg.get("event_recall"):
        # Never ingest conversations without a separate grant.
        kin = host.social_kin if cfg.get("event_dialogue") else ""
        diary_evidence.observe(
            host.store.path,
            key,
            kin,
            op,
            args,
            result,
            now,
            diary=cfg["event_diary"],
            recall=cfg["event_recall"],
        )


def sample(host, key, state, now):
    """Sample only an existing fresh observation. Do not issue any additional tool calls."""
    from .world import project

    cfg = host.config
    if not cfg["world_enabled"] or not key:
        return
    if cfg["learn_routine"]:
        if not hasattr(host, "observations"):
            host.observations = routine.Observations()
        note = host.observations.sample(host.store.path, key, project(state), now)
        host.body_hint = (key, now, note)
    if (cfg["event_diary"] or cfg["event_recall"]) and state.get("_tide_events"):
        diary_evidence.notifications(
            host.store.path,
            key,
            now,
            state["_tide_events"],
            diary=cfg["event_diary"],
            recall=cfg["event_recall"],
        )


def context(host, key, query, now, state):
    """Prepare suggestions from verified personal observations only."""
    cfg = host.config
    if not cfg["world_enabled"] or not key or key != host.receipt_scope:
        return ""
    lines = []
    if cfg["learn_routine"]:
        scope, at, note = getattr(host, "body_hint", ("", 0, ""))
        if key == scope and 0 <= now - at < 180 and note:
            lines.append(note)
    if cfg["learn_interests"]:
        with closing(
            sqlite3.connect(
                host.store.path.as_uri() + "?mode=ro", uri=True, timeout=0.3
            )
        ) as db:
            for hint in [
                discovery.project(db, key, state),
                explore.project(db, key, state),
            ]:
                if hint:
                    lines.append(hint)
        lines.append(discovery.recall(host.store.path, key, query, now))
    return "\n".join(x for x in lines if x)[:850]


def panel(host, key, now):
    """Project the local-only diary, activity and interest summaries."""
    cfg = host.config
    data = {}
    if not key or not cfg["world_enabled"]:
        return data
    if cfg["event_diary"]:
        data["materials"] = diary_evidence.material(
            host.store.path,
            key,
            now,
            kin=host.social_kin if host.config.get("event_dialogue") else "",
        )
    if cfg["learn_interests"]:
        with closing(
            sqlite3.connect(
                host.store.path.as_uri() + "?mode=ro", uri=True, timeout=0.25
            )
        ) as db:
            items = discovery._load(db, key).get("items", {})
        data["interests"] = [
            {
                "tag": tag,
                "evidence": discovery._line(tag, row),
                "at": row["seen"],
                "kept": row.get("keep", 0) > now,
                "muted": row.get("mute", 0) > now,
            }
            for tag, row in sorted(
                items.items(), key=lambda pair: pair[1]["seen"], reverse=True
            )
            if 0 <= now - row["seen"] < 45 * 86400
        ][:20]
    if cfg["learn_routine"]:
        obj = getattr(host, "observations", None)
        if obj and obj.scope == key:
            from datetime import date

            data["samples"] = [
                f"{date.fromordinal(day)} · {scene} {degrees}°C · {action or '休息'} · {wear} · "
                + ("偏冷", "适宜", "偏热")[before + 1]
                + " → "
                + ("偏冷", "适宜", "偏热")[after + 1]
                for day, scene, degrees, action, wear, before, after, *_ in reversed(
                    obj.rows[-10:]
                )
            ]
    return data


def retrieve(host, key, query, days, explicit, text):
    """Return bounded scoped event context and avoid counting a receipt twice."""
    cfg = host.config
    if (
        not cfg.get("world_enabled")
        or not cfg.get("event_recall")
        or not host._active()
    ):
        return text
    bundle = SimpleNamespace(
        folder=host.store.path.parent,
        names=("自己", "同伴"),
        kin=host.social_kin if cfg.get("event_dialogue") else "",
        days=max(1, min(days, 90)),
    )
    pick = world_memory.Selection()
    hits = world_memory.recall(
        bundle,
        key,
        query[:600],
        time.time(),
        world_records._safe,
        explicit,
        selection=pick,
    )
    if not hits:
        return text
    return hits + "\n" + world_memory.merge(text, pick, query)


async def enrich(host, key, query, days, explicit, text):
    """Use the bound session only and ignore stale results after reload."""
    if not host.config.get("event_recall") or not host.config["world_enabled"]:
        return text
    try:
        result = await asyncio.to_thread(
            retrieve, host, key, query, days, explicit, text
        )
        return (
            result
            if host._active()
            and host.config["world_enabled"]
            and host.config["event_recall"]
            else text
        )
    except Exception as exc:
        logger.warning("World memory unavailable: %s", type(exc).__name__)
        return text


def respond(host, view, state, action, now):
    """Present a bounded local cue and accept feedback only for the same recent cue."""
    key = view.get("scope")
    if (
        not host._active()
        or not host.config["world_enabled"]
        or key != host.receipt_scope
    ):
        return "当前绑定不可用。"
    if action == "素材":
        if not host.config.get("event_diary"):
            return "尚未授权收集日记素材。"
        return (
            diary_evidence.material(
                host.store.path,
                key,
                now,
                kin=host.social_kin if host.config.get("event_dialogue") else "",
            )
            or "暂无可核验的近期素材。"
        )
    if not host.config.get("learn_interests"):
        return "尚未开启兴趣观察。"
    if action == "兴趣":
        frame = {
            "drives": {k: max(0, min(1, v / 100)) for k, v in state["drives"].items()},
            "due": float(bool(view.get("overdue"))),
            "short": float(bool(view.get("shortfall"))),
            "pull": float(bool(view.get("priority"))),
        }
        choice = discovery.choose(host.store.path, key, frame, now)
        if not choice:
            kept = discovery.kept(host.store.path, key, now)
            return "已留意：" + "、".join(kept) if kept else "目前没有新的兴趣提示。"
        tag, text = choice
        host.interest_cue = (key, tag, now)
        return text + "\n15 分钟内可用 /tide 留意、/tide 稍后 或 /tide 少提。"
    scope, tag, shown = getattr(host, "interest_cue", (None, None, 0))
    if scope != key or not discovery.respond(
        host.store.path,
        key,
        tag,
        shown,
        {"留意": "keep", "稍后": "later", "少提": "less"}[action],
        now,
    ):
        return "当前会话没有可回应的近期兴趣提示。"
    return "已更新本会话的偏好。"


def agreement_rows(path, scope, now):
    """Return only dated agreements explicitly bound to the requested conversation."""
    import json
    from datetime import datetime
    from .tide import ZONE

    result = []
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)
    ) as db:
        for kind, body, stamp, expires, status, raw in db.execute(
            """
            SELECT l.kind,l.body,l.created,l.expires,l.status,a.info
            FROM life l JOIN agreement_info a ON l.id=a.id
            WHERE l.kind IN ('约定','串门约定') AND l.created BETWEEN ? AND ?
            AND json_valid(a.info) AND
            (json_extract(a.info,'$.scope')=? OR json_extract(a.info,'$.origin_scope')=?)
            ORDER BY l.created DESC LIMIT 12""",
            (now - 90 * 86400, now, scope, scope),
        ):
            info = json.loads(raw)
            if (
                (info.get("scope") or info.get("origin_scope")) != scope
                or not isinstance(body, str)
                or len(body) > 200
            ):
                continue
            if kind == "串门约定" and not (info.get("joint") and info.get("ack")):
                continue
            due = info.get("due")
            if status == "待定" and expires <= now:
                status = "已过期"
            result.append(
                dict(
                    kind=kind,
                    body=body,
                    at=datetime.fromtimestamp(stamp, ZONE).strftime("%Y-%m-%d %H:%M"),
                    status=status,
                    deadline=datetime.fromtimestamp(due, ZONE).strftime(
                        "%Y-%m-%d %H:%M"
                    )
                    if type(due) in (int, float) and 0 < due < 4_102_444_800
                    else "未定",
                )
            )
    return result
