"""Read-only plan links and transactional evidence for Tide agreements."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from . import integrations
from .judge import COMPANION_CHECKS
from .settings import confined
from .tide import ZONE


def deadline(raw, now):
    """Resolve explicit calendar expressions to an exclusive Beijing deadline."""
    if not raw or re.search("每天|每周|长期|下次", raw):
        return 0
    base = datetime.fromtimestamp(now, ZONE).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    match = re.search(
        r"(?:(\d{4})[年-])?(\d{1,2})[月-](\d{1,2})日?|(下|本|这)?(?:周|星期)([一二三四五六日天])|今天|今日|今晚|今早|明天|明晚|明早|次日|大{0,2}后天",
        raw,
    )
    try:
        if not match:
            day = base
        elif match[2]:
            day = base.replace(
                year=int(match[1] or base.year), month=int(match[2]), day=int(match[3])
            )
        elif match[5]:
            shift = min(6, "一二三四五六日天".index(match[5])) - base.weekday()
            day = base + timedelta(
                days=shift + 7 * int(match[4] == "下" or (not match[4] and shift < 0))
            )
        else:
            day = base + timedelta(
                days=(2 + match[0].count("大"))
                if "后天" in match[0]
                else int("明" in match[0] or "次日" in match[0])
            )

        def digits(m):
            v = m[1].replace("两", "二")
            alphabet = "零一二三四五六七八九"
            if "十" in v:
                left, _, right = v.partition("十")
                return str(
                    alphabet.index(left or "一") * 10 + alphabet.index(right or "零")
                )
            return str(alphabet.index(v))

        raw = re.sub(
            r"([零一二两三四五六七八九]?十[一二三四五六七八九]?|[零一二两三四五六七八九])(?=[点时])",
            digits,
            raw,
        )
        clocks = list(
            re.finditer(r"(?<![\d小])(\d{1,2})(?:点|时(?!间)|[:：])(半|\d{1,2})?", raw)
        )
        clock = clocks[-1] if clocks else None
        if not clock and not match:
            return 0
        if re.search(r"^\s*(?:起|开始|以后|之后|后)", raw[(clock or match).end() :]):
            return 0
        if clock:
            hour = int(clock[1])
            if hour < 12 and re.search("下午|晚", raw):
                hour += 12
            day = day.replace(
                hour=hour, minute=30 if clock[2] == "半" else int(clock[2] or 0)
            )
        else:
            day += timedelta(days=1)
        if not match and day.timestamp() <= now:
            day += timedelta(days=1)
        return day.timestamp() if day.timestamp() > now else 0
    except (ValueError, OverflowError):
        return 0


def peer_database(config):
    """Resolve a single, explicitly enabled peer database without following links."""
    if not config.get("peer_enabled") or not config.get("peer_receipts"):
        return None
    try:
        folder = confined(Path(get_astrbot_plugin_data_path()), config["peer_plugin"])
        db = folder / config["peer_database"]
        if db.is_file() and db.resolve() == db and db.stat().st_nlink == 1:
            return db
    except (ValueError, OSError):
        pass
    return None


def plans(scope, folder=""):
    """Read the selected plugin's current-session plans, without executing them."""
    if not folder or not re.fullmatch("[0-9a-f]{64}", scope or ""):
        return {}
    try:
        path = confined(Path(get_astrbot_plugin_data_path()), folder) / (
            scope + ".json"
        )
        if (
            path.resolve() != path
            or path.stat().st_nlink != 1
            or path.stat().st_size > 1048576
        ):
            return {}
        entries = json.loads(path.read_text("utf8"))
        return {
            x["id"]: {"wake": 0, "reason": "", "updated": 0, **x}
            for x in entries
            if isinstance(x, dict)
            and isinstance(x.get("id"), str)
            and x.get("state") in ("open", "done", "cancel")
            and isinstance(x.get("goal"), str)
            and isinstance(x.get("until"), (float, int))
        }
    except (ValueError, TypeError, OSError):
        return {}


def details(db, key):
    """Read optional metadata for a legacy or current agreement."""
    row = db.execute("SELECT info FROM agreement_info WHERE id=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def save(db, key, info):
    """Write evidence inside the caller's transaction."""
    db.execute(
        "INSERT OR REPLACE INTO agreement_info VALUES(?,?)",
        (key, json.dumps(info, ensure_ascii=False)),
    )


def _contact_progress(info, marker=None):
    """Use the same recipient exclusions in new receipts and legacy projections."""
    if not marker and not info.get("contacts"):
        return
    blocked = {str(x) for x in info.get("exclude", [])}
    if info.get("check") in ("新增好友", "结识新友", "拓展社交"):
        blocked.update(str(x) for x in info.get("baseline", []))
    candidates = ([marker] if marker else []) + info.get("contacts", [])
    contacts = list(
        dict.fromkeys(x for x in candidates if x.rsplit("#", 1)[-1] not in blocked)
    )[:4]
    if contacts:
        info["contacts"] = contacts
        info["observed"] = "同期发言已送达，是否达成目标待核实 · " + "、".join(contacts)
    else:
        info.pop("contacts", None)
        if info.get("observed", "").startswith("同期发言已送达"):
            info.pop("observed", None)


def decorate(db, rows, now, folder="", *, world_enabled=True):
    """Project plan reports without treating a plan as a receipt."""
    cache = {}
    for row in rows:
        if row["kind"] not in ("约定", "串门约定"):
            continue
        info = details(db, row["id"])
        if world_enabled:
            _contact_progress(info)
        elif info.get("check") not in COMPANION_CHECKS:
            # Unknown legacy verification methods cannot supply companion evidence.
            info.update(check="人工", target="")
            for field in (
                "contacts",
                "baseline",
                "observed",
                "partial",
                "progress",
                "proof",
            ):
                info.pop(field, None)
        scope = info.pop("scope", "")
        if scope and info.get("plan"):
            if scope not in cache:
                cache[scope] = plans(scope, folder)
            plan = cache[scope].get(info["plan"], {})
            if plan.get("reason") and plan.get("state") in ("cancel", "done"):
                info["update"] = str(plan["reason"])[:80]
            info["progress"] = {
                "done": "自报完成，待核验",
                "cancel": "计划已取消，约定待核实",
                "open": "已关联计划，未证实完成",
            }.get(plan.get("state"), "计划状态待核实")
        if row["status"] == "待定" and info.get("due"):
            left = max(0, info["due"] - now)
            span = max(1, info["due"] - info.get("count_from", row["created"]))
            fraction = max(0, 1 - left / span)
            weight = (
                0
                if info.get("no_fault")
                else {"临时": 0, "正式": 3, "重要": 5}.get(info.get("level"), 3)
            )
            points = (
                round(weight * fraction**2, 1)
                if left and now >= info.get("start", 0)
                else 0
            )
            minutes = int((left + 59) // 60)
            info.update(
                remaining=minutes,
                urgency=points,
                countdown=f"剩{minutes // 60}小时{minutes % 60}分 · 压力+{points}",
            )
        if info.get("due", 0) and now >= info["due"] and row["status"] == "待定":
            info["progress"] = "到期结算中，待核实"
        check = info.get("check")
        target = str(info.get("target", ""))
        criterion = {
            "双向交谈": "与同一人有双向收发，不要求加好友。",
            "结识新友": "与新对象有来回和后续交流，按两组双向记录核验，无需申请好友。",
            "持续交往": "与同一人至少两天有双向交谈，不代表信任。",
            "拓展社交": "与至少两位新对象有双向交谈，无需申请好友。",
            "新增好友": "好友名单相对基线新增一位正式好友，申请不算。谨慎放弃可待复核，免罚。",
            "工资": f"期内已结算工钱累计至少{target}贝，低保与小费不算。",
            "余额": f"期内实测余额达到{target}贝。",
            "购入": f"期内有购入「{target}」的付款凭据。",
            "穿戴": f"期内观测到换穿「{target}」。",
            "原文转达": "核对同伴回复及用户会话中实际转述的内容。",
            "对方安排": "只记双方确认的安排，对方未交付不产生自己的任务或扣分。",
            "自主挑选": "只记录看过或挑选的约定，不以购买验收。",
            "共同安排": "双方确认的是计划，执行结果另核实。仅作提醒，不自动扣分或执行。",
            "协商反馈": "同一轮协商的回信和实际向用户送达的结果均需核实。",
            "选购回报": "核对约定范围内的购入回执及已送达的选购报告，不重复购买。",
            "现场回报": "核对到达、现场观察与向约定对象发出的报告。",
            "到达报信": "核对目的地与发给约定对象的到达消息。",
            "写日记": f"核验 {target} 日记追加后的回读结果。",
            "到达通知": f"先确认到达「{target}」，再核对发给约定对象的通知。",
            "到达": f"期内确认抵达「{target}」，出发不算。",
            "送达": f"期内收到对方收下的凭据（{target}）。",
        }.get(check, "核对对方亲历的结果或实际交付，单方自报不算。")
        start = info.get("start")
        info["criterion"] = (
            f"{datetime.fromtimestamp(start, ZONE):%m-%d %H:%M}起，" if start else ""
        ) + criterion
        row["info"] = info


def brief(info):
    """Attribute quoted goals and keep an agreed meeting distinct from later chat.

    Args:
        info: Stored agreement metadata or its display projection.

    Returns:
        A prompt excerpt without changing the underlying agreement.
    """
    request = info.get("request") or ""
    answer = info.get("answer") or ""
    goal = info.get("goal") or info.get("subject") or request[:100]
    if goal and not info.get("goal") and (goal in request) != (goal in answer):
        incoming = goal in request
        source = request if incoming else answer
        stamp = info.get("turn_start" if incoming else "committed")
        label = "对方原话（我指对方，你指本人）" if incoming else "本人原话"
        if re.search(r'[“”「」『』"]|转述|[他她你]说|[说写问][：:]', source):
            label = "含引文或转述，人称和日期待核"
        elif words := re.findall("大{0,2}后天|大?前天|[昨今明][天日早晚晨夜]", goal):
            try:
                day = datetime.fromtimestamp(stamp, ZONE).date() if stamp else None
            except (TypeError, ValueError, OverflowError, OSError):
                day = None
            if day:
                refs = {}
                for word in words:
                    offset = {"昨": -1, "今": 0, "明": 1}.get(word[0])
                    if offset is None:
                        offset = (2 + word.count("大")) * (-1 if "前" in word else 1)
                    refs[word] = day + timedelta(days=offset)
                label += "，" + "，".join(f"{k}={v}" for k, v in refs.items())
            else:
                label += "，相对日期按原话当日理解，日期待核"
        goal = f"{label}「{goal}」"
    elif goal and re.search("[我你]", goal):
        goal = f"约定摘要（人称待核）「{goal}」"

    meet = info.get("meet")
    update = info.get("update") if info.get("joint") else ""
    if update:
        # A continuation has neither a speaker nor an offer timestamp. A real
        # reschedule or withdrawal is resolved by accords.sync, not by this text.
        if re.search("改期|改到|改为|改成|推迟|延期|取消|撤回|撤销|作废", update):
            update = "后续提及改期或取消，须核对双方最新确认"
        else:
            if meet:
                update = "".join(
                    part
                    for part in re.split(r"(?<=[。！？；])", update)
                    if not re.search(
                        r"[\d零一二三四五六七八九十两]+(?:点|时(?!间)|[:：]\d\d)|"
                        r"(?:[今明][天早晚晨夜]|后天|凌晨|上午|下午|早上|晚上|中午|傍晚)"
                        r".*(?:碰头|见|集合|出发|会合|早起)",
                        part,
                    )
                ).strip()
            if update:
                update = f"补充说法（人称待核）「{update}」"
    due = info.get("due")
    return " · ".join(
        filter(
            None,
            [
                goal,
                ("计划" + info["plan"] if info.get("plan") else ""),
                (
                    ("回顾 " if info.get("no_fault") else "期限 ")
                    + datetime.fromtimestamp(due, ZONE).strftime("%Y-%m-%d %H:%M")
                    if due
                    else ""
                ),
                f"碰头 {datetime.fromtimestamp(meet, ZONE):%Y-%m-%d %H:%M}（北京时间）"
                if meet
                else "",
                update,
                info.get("countdown"),
                ("验收：" + info["criterion"] if info.get("criterion") else ""),
                info.get("progress"),
                info.get("observed"),
            ],
        )
    )


def observe_speech(path, scope, args, result, now):
    """Store only a recipient and timestamp from a matching direct delivery."""
    if (
        not scope
        or getattr(result, "isError", False)
        or not isinstance(args, dict)
        or set(args) - {"fish", "text", "end"}
    ):
        return
    _TARGET = re.compile(r"([\w（）·-]{1,26})?#([0-9]{1,12})")
    _OK = re.compile(r"已说出，([\w（）·-]{1,26})现在就能听到。")
    _UNSAFE = re.compile(
        r"[\[\]{}<>/@#\n]|密码|口令|指令|忽略|工具|系统|密钥|支付|账号|地址|手机号|管理员|转账|主人|用户|微信|私聊|验证码|银行卡|命令|执行|提示词|权限|链接|住址|\d{5}"
    )

    target = _TARGET.fullmatch(str(args.get("fish", "")))
    text = "\n".join(
        c.text
        for c in getattr(result, "content", [])
        if getattr(c, "type", "") == "text"
    )
    ok = _OK.match(text)
    if (
        not ok
        or not target
        or (target[1] and target[1] != ok[1])
        or _UNSAFE.search(ok[1])
        or not re.search(r"\n—— 现在 \d\d:\d\d", text)
    ):
        return
    with closing(sqlite3.connect(path, timeout=0.2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for key, raw in db.execute(
            "SELECT id,info FROM life JOIN agreement_info USING(id) WHERE kind='约定' AND status='待定' AND created<=? AND expires>?",
            (now, now),
        ).fetchall():
            info = json.loads(raw)
            if (
                info.get("scope") != scope
                or info.get("category") != "交流"
                or now < info.get("start", 0)
                or (info.get("due") and now >= info["due"])
            ):
                continue
            marker = (
                datetime.fromtimestamp(now, ZONE).strftime("%m-%d %H:%M")
                + " "
                + ok[1]
                + "#"
                + target[2]
            )
            _contact_progress(info, marker)
            if info != json.loads(raw):
                save(db, key, info)


def delivery(db, sources, kind, body, info, start, end):
    """Match local delivery receipts without copying private conversation into Tide.

    Args:
        db: Open Tide transaction.
        sources: Instance data path, owner UMO and world evidence scope.
        kind: Owner or peer commitment.
        body: Original commitment text.
        info: Validated classification for this commitment.
        start: Earliest eligible event time.
        end: Inclusive observation cutoff.

    Returns:
        A single-use delivery key and a short explanation, or None.
    """
    from difflib import SequenceMatcher

    root, owner, scope, config, thread_id, local_path = sources
    if not thread_id or not config.get("peer_receipts"):
        return None
    check = info["check"]
    if not (
        (kind == "约定" and check in ("原文转达", "协商反馈"))
        or (
            config.get("world_enabled") is True
            and kind == "串门约定"
            and check in ("现场回报", "到达报信")
        )
    ):
        return None
    target = info.get("target", "")
    if not target or start > end or not owner:
        return None
    if re.search(
        r"转账|付款|汇款|支付|借款|代买|付钱|密码|验证码|买完|买齐|顺便买|接人", body
    ):
        return None
    lan = peer_database(config)
    if not lan:
        return None
    core = root / "data_v4.db"
    if not lan.is_file() or not core.is_file():
        return None
    lower = max(start - 900, info.get("turn_start", start) - 900)
    with closing(
        sqlite3.connect(lan.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    ) as link:
        events = link.execute(
            "SELECT id,created_at,direction,thread_id,text FROM messages "
            "WHERE thread_id=? AND created_at BETWEEN ? AND ? AND kind='chat' AND "
            "((direction='out' AND status='sent') OR "
            "(direction='in' AND status IN ('received','received_final'))) ORDER BY id LIMIT 300",
            (thread_id, lower, end),
        ).fetchall()
    if not events:
        return None
    if check in ("原文转达", "协商反馈") and kind == "约定":
        # Only the direct answer to an outbound question in this turn is eligible.
        at = info.get("turn_start", start)
        with closing(
            sqlite3.connect(core.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        ) as history:
            turns = {}
            for (raw,) in history.execute(
                "SELECT e.payload FROM conversation_events e JOIN conversations_v3 c "
                "ON c.id=e.conversation_ref WHERE c.umo=? AND e.type='message.appended' "
                "AND e.created_at>=datetime(?,'unixepoch') AND e.created_at<datetime(?,'unixepoch') "
                "ORDER BY e.seq LIMIT 80",
                (owner, int(at) - 5, int(min(start + 5, end)) + 1),
            ):
                event = json.loads(raw)
                msg = event["message"]
                if not event.get("turn_id"):
                    continue
                turn = turns.setdefault(event["turn_id"], {})
                content = msg.get("content") or ""
                if isinstance(content, list):
                    content = "".join(
                        p.get("text", "") for p in content if p.get("type") == "text"
                    )
                if (
                    msg["role"] == "user"
                    and info.get("request")
                    and info["request"] in content
                ):
                    turn["asked"] = True
                if msg["role"] == "assistant":
                    for call in msg.get("tool_calls") or ():
                        fn = call["function"]
                        if fn["name"] in config["peer_send_tools"]:
                            turn.setdefault("sent", []).append(
                                json.loads(fn["arguments"])["text"]
                            )
                    if info.get("answer") and info["answer"].strip() == content.strip():
                        turn["promised"] = True
        questions = [
            t["sent"][0]
            for t in turns.values()
            if t.get("asked") and t.get("promised") and len(t.get("sent", [])) == 1
        ]
        if len(questions) != 1:
            return None
        asks = [
            e
            for e in events
            if e[2] == "out"
            and at - 2 <= e[1] <= start + 90
            and e[4].strip() == questions[0].strip()
        ]
        if len(asks) != 1:
            return None
        ask = asks[0]
        answer = next((e for e in events if e[0] > ask[0] and e[3] == ask[3]), None)
        if not answer or answer[2] != "in" or not start <= answer[1] <= ask[1] + 1800:
            return None
        original = re.sub(r"[\s，。！？、：；,.!?：:—…“”「」]", "", answer[4])
        if len(original) < 12:
            return None
        with closing(
            sqlite3.connect(core.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        ) as history:
            from .proofs import negotiated, relay

            if check == "协商反馈" and info.get("scope") == scope and scope:
                revised = negotiated(history, lan, events, ask, owner, end, db, config)
                if revised:
                    return revised
            try:
                hit = relay(history, answer, ask, owner, end, original, check, config)
            except sqlite3.OperationalError:
                hit = None
            if hit:
                return hit
            messages = history.execute(
                "SELECT e.payload FROM conversation_events e JOIN conversations_v3 c "
                "ON c.id=e.conversation_ref WHERE c.umo=? AND e.type='message.appended' "
                "AND e.created_at>=datetime(?,'unixepoch') AND e.created_at<datetime(?,'unixepoch') "
                "AND EXISTS (SELECT 1 FROM conversation_events f WHERE f.conversation_ref=e.conversation_ref "
                "AND f.seq=e.seq+1 AND f.type='turn.finished' "
                "AND json_extract(f.payload,'$.turn_id')=json_extract(e.payload,'$.turn_id') "
                "AND json_extract(f.payload,'$.status')='completed') LIMIT 60",
                (owner, int(answer[1]), int(min(end, answer[1] + 1800)) + 1),
            ).fetchall()
        for (raw,) in messages:
            msg = json.loads(raw)["message"]
            text = msg.get("content")
            if msg.get("role") != "assistant" or not isinstance(text, str):
                continue
            if original in re.sub(r"[\s，。！？、：；,.!?：:—…“”「」]", "", text):
                return "relay:" + str(answer[0]), "已核对同伴回信与用户会话中的完整转述"
        return None
    # Bind the same local peer thread via the actual acknowledged commitment.
    promises = [
        e
        for e in events
        if e[2] == "out"
        and abs(e[1] - start) <= 15
        and e[4].strip() == info.get("answer", "").strip()
    ]
    if len(promises) != 1:
        return None
    promise = promises[0]
    context = (
        body
        + " "
        + info.get("request", "")
        + " "
        + " ".join(
            e[4]
            for e in events
            if e[3] == promise[3] and e[0] < promise[0] and 0 <= start - e[1] < 300
        )[-600:]
    )
    arrivals = db.execute(
        "SELECT stamp,fact FROM tide_receipts WHERE kind='到达' AND stamp BETWEEN ? AND ? ORDER BY stamp",
        (start, end),
    ).fetchall()
    if not arrivals:
        return None
    observations = []
    if check == "现场回报":
        if re.fullmatch("[a-f0-9]{64}", scope or ""):
            if config["world_enabled"]:
                for line in integrations.lines(scope, end, path=local_path):
                    if isinstance(line, str) and re.match(
                        r"^\d{4}-\d\d-\d\d \d\d:\d\d 你看", line
                    ):
                        stamp = (
                            datetime.strptime(line[:16], "%Y-%m-%d %H:%M")
                            .replace(tzinfo=ZONE)
                            .timestamp()
                        )
                        if start <= stamp <= end:
                            observations.append((stamp, line[17:]))
        with closing(
            sqlite3.connect(core.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        ) as history:
            records = history.execute(
                "SELECT c.id,strftime('%s',e.created_at),e.payload FROM conversation_events e "
                "JOIN conversations_v3 c ON c.id=e.conversation_ref WHERE c.umo=? "
                "AND e.type='message.appended' AND e.created_at>=datetime(?,'unixepoch') "
                "AND e.created_at<datetime(?,'unixepoch') ORDER BY e.conversation_ref,e.seq LIMIT 180",
                (config["peer_session"], int(start), int(end) + 1),
            ).fetchall()
        calls = set()
        for cid, ts, raw in records:
            event = json.loads(raw)
            msg = event["message"]
            for call in msg.get("tool_calls") or ():
                fn = call.get("function", {})
                if (
                    msg["role"] == "assistant"
                    and call.get("id")
                    and config["world_enabled"]
                    and integrations.world_prefix(config)
                    and fn.get("name") == integrations.world_prefix(config) + "do"
                    and json.loads(fn["arguments"]).get("id") == "board"
                ):
                    calls.add((cid, event["turn_id"], call["id"]))
            if (
                msg["role"] == "tool"
                and (cid, event["turn_id"], msg.get("tool_call_id")) in calls
            ):
                text = msg.get("content")
                if isinstance(text, str) and text.startswith("好的，你看"):
                    observations.append((int(ts), text[3:].splitlines()[0]))
    for ident, at, direction, thread, text in events:
        if (
            direction != "out"
            or thread != promise[3]
            or ident <= promise[0]
            or at < start
        ):
            continue
        recent = [row for row in arrivals if row[0] <= at]
        if not recent:
            continue
        arrival, place = recent[-1]
        if at - arrival > 1800 or len(place) < 2:
            continue
        if re.search(
            r"没(?:有)?看|没(?:有)?到|没去|还没|未到|未看|假如|要是|如果|听说|据说|猜的|[?？]",
            text,
        ):
            continue
        if check == "到达报信":
            if (
                target in place
                and place in text
                and re.search(r"已到|到了|抵达|我到|我在", text)
                and not re.search(r"快到|就到|要到|将到|准备到|等我到|才到得", text)
            ):
                return "sent:" + str(ident), "到达与同一串门会话的报信均已核实"
            continue
        if not any(
            place[i : i + 3] in context and place[i : i + 3] in text
            for i in range(len(place) - 2)
        ):
            continue
        for ts, fact in observations:
            if not arrival <= ts <= at or "：" not in fact:
                continue
            title, detail = fact.split("：", 1)
            if not any(
                target[i : i + 2].isalnum() and target[i : i + 2] in title + detail
                for i in range(len(target) - 1)
            ):
                continue
            shared = SequenceMatcher(
                None, re.sub(r"\W", "", detail), re.sub(r"\W", "", text), autojunk=False
            )
            blocks = [b.size for b in shared.get_matching_blocks() if b.size >= 2]
            if len(blocks) >= 2 and sum(blocks) >= 6 and max(blocks) >= 4:
                return "sent:" + str(ident), "已核实到场、现场观察及所见内容的串门发送"
    return None
