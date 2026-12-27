"""Narrow evidence checks for delivered reports. All external inputs are read-only."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from difflib import SequenceMatcher


def remember(path, scope, result, now):
    """Retain a bounded server observation for an outstanding owner report."""
    if not scope or getattr(result, "isError", False):
        return
    text = (
        result
        if isinstance(result, str)
        else "".join(getattr(c, "text", "") for c in getattr(result, "content", ()))
    )
    if not text.startswith("好的，你看"):
        return
    text = text.split("—— 现在")[0][:600].strip()
    with closing(sqlite3.connect(path, timeout=0.5)) as db, db:
        if not db.execute(
            """SELECT 1 FROM life JOIN agreement_info USING(id)
           WHERE kind='约定' AND status='待定' AND json_extract(info,'$.check')='现场回报'
           AND json_extract(info,'$.scope')=?""",
            (scope,),
        ).fetchone():
            return
        db.execute(
            "CREATE TABLE IF NOT EXISTS tide_sights(k TEXT PRIMARY KEY, scope TEXT, at REAL, body TEXT)"
        )
        db.execute("DELETE FROM tide_sights WHERE at<?", (now - 86400,))
        db.execute(
            "INSERT OR IGNORE INTO tide_sights VALUES(?,?,?,?)",
            (
                hashlib.sha256(f"{scope}/{int(now // 60)}/{text}".encode()).hexdigest(),
                scope,
                now,
                text,
            ),
        )


def _clean(text):
    return re.sub(r"[\W_]+", "", text)


def _overlap(original, report):
    matches = [
        i.size
        for i in SequenceMatcher(
            None, _clean(original), _clean(report), autojunk=False
        ).get_matching_blocks()
        if i.size >= 2
    ]
    return bool(matches and max(matches) >= 4 and sum(matches) >= 9)


def owner_report(db, sources, info, start, end):
    """Require a server-side outcome AND its delivery in the bound private session."""
    root, owner, scope, config, thread_id, local_path = sources
    if not config.get("peer_receipts") or config.get("world_enabled") is not True:
        return None
    target = info.get("target", "")
    if (
        not owner
        or not target
        or not scope
        or info.get("scope") != scope
        or start > end
    ):
        return
    check = info["check"]
    if check == "到达报信":
        events = db.execute(
            """SELECT k,stamp,fact FROM tide_receipts WHERE kind='到达'
            AND fact=? AND stamp BETWEEN ? AND ? AND NOT EXISTS
            (SELECT 1 FROM tide_bridge WHERE k='used'||tide_receipts.k)""",
            (target, start, end),
        ).fetchall()
    elif check == "选购回报":
        events = db.execute(
            """SELECT k,stamp,fact FROM tide_receipts WHERE kind='购入'
            AND stamp BETWEEN ? AND ? AND amount>0 AND NOT EXISTS
            (SELECT 1 FROM tide_bridge WHERE k='used'||tide_receipts.k)""",
            (start, end),
        ).fetchall()
    elif (
        check == "现场回报"
        and db.execute(
            "select 1 from sqlite_master where name='tide_sights'"
        ).fetchone()
    ):
        events = db.execute(
            """SELECT k,at,body FROM tide_sights WHERE scope=? AND at BETWEEN ? AND ?
            AND EXISTS(SELECT 1 FROM tide_receipts r WHERE kind='到达' AND r.stamp BETWEEN ? AND tide_sights.at)
            AND NOT EXISTS(SELECT 1 FROM tide_bridge WHERE k='used'||tide_sights.k)""",
            (scope, start, end, start),
        ).fetchall()
    else:
        return
    if not events:
        return
    with closing(
        sqlite3.connect(
            (root / "data_v4.db").resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=0.25,
        )
    ) as h:
        # Background message.appended here is generated only for a delivered owner share.
        reports = h.execute(
            """SELECT e.event_id,strftime('%s',e.created_at),json_extract(e.payload,'$.message.content')
         FROM conversation_events e JOIN conversations_v3 c ON c.id=e.conversation_ref
         JOIN conversation_events f ON f.conversation_ref=e.conversation_ref AND f.seq=e.seq+1
         JOIN conversation_events s ON s.conversation_ref=e.conversation_ref AND s.seq=e.seq-1
         WHERE c.umo=? AND e.created_at>=datetime(?,'unixepoch') AND e.created_at<datetime(?,'unixepoch')
         AND e.type='message.appended' AND json_extract(e.payload,'$.message.role')='assistant'
         AND s.type='turn.started' AND json_extract(s.payload,'$.trigger.source_id')='astrbot_plugin_fish_tide'
         AND json_extract(s.payload,'$.trigger.umo')=c.umo
         AND f.type='turn.finished' AND json_extract(f.payload,'$.status')='completed'
         AND json_extract(e.payload,'$.turn_id')=json_extract(f.payload,'$.turn_id') ORDER BY e.created_at LIMIT 120""",
            (owner, int(start), int(end) + 1),
        ).fetchall()
    for receipt, stamp, original in events:
        for eid, sent, text in reports:
            if (
                not isinstance(text, str)
                or not 0 <= int(sent) - int(stamp) <= 1800
                or db.execute(
                    "SELECT 1 FROM tide_bridge WHERE k=?",
                    ("delivery:report:" + str(eid),),
                ).fetchone()
            ):
                continue
            if check == "现场回报":
                clauses = [p for p in re.split(r"[。！？\n]", text) if target in p]
                if not clauses or any(
                    re.search(
                        "没能|没看|没到|没去|还未|尚未|打算|听说|如果|可能|不确定|没找到|没读|没见",
                        p,
                    )
                    for p in clauses
                ):
                    continue
            elif re.search(
                "没能|没去|没看|没买|没到|打算|听说|准备买|还未|尚未|假如|可能是|如果|没挑|没付|买错|取消|退货|退款",
                text,
            ):
                continue
            if check == "到达报信":
                if target not in text or not re.search(
                    "到了|到达|抵达|已到|到.+了", text
                ):
                    continue
                reason = "核实到达与私聊送达 · " + target
            elif check == "选购回报":
                # A category name alone is not a product match. Only allow an open
                # choice within a specified store, or an exact product anchor.
                at_store = db.execute(
                    "SELECT fact FROM tide_receipts WHERE kind='到达' AND stamp BETWEEN ? AND ? ORDER BY stamp DESC LIMIT 1",
                    (start, stamp),
                ).fetchone()
                if not (target in original or (at_store and target == at_store[0])):
                    continue
                product = _clean(original)
                statement = _clean(text)
                match = SequenceMatcher(None, product, statement, autojunk=False)
                if not (
                    (len(product) >= 2 and product in statement)
                    or (
                        len(product) >= 5
                        and product[-3:] in statement
                        and product[:2] in statement
                        and sum(b.size for b in match.get_matching_blocks())
                        == len(product)
                    )
                ):
                    continue
                reason = "核实购入和私聊回报 · " + original
            else:
                if (
                    target not in original
                    or target not in text
                    or not _overlap(original.split("。", 1)[-1], text)
                ):
                    continue
                reason = "核实到达、观察和私聊回报 · " + target
            return "report:" + str(eid), reason, receipt


def relay(h, answer, ask, owner, end, original, check, config, *, confirmed=None):
    """Check a completed LAN-to-owner tool response tied to the same received reply."""
    rows = h.execute(
        """SELECT e.conversation_ref,e.payload,e.event_id,e.created_at
       FROM conversation_events e JOIN conversations_v3 c ON c.id=e.conversation_ref
       WHERE c.umo=? AND e.type='message.appended'
       AND e.created_at>=datetime(?,'unixepoch') AND e.created_at<datetime(?,'unixepoch')
       ORDER BY e.conversation_ref,e.seq LIMIT 160""",
        (
            config["peer_session"],
            int(answer[1]) - 2,
            int(min(end, answer[1] + 1800)) + 1,
        ),
    ).fetchall()
    matched = set()
    calls = {}
    for cid, raw, eid, created in rows:
        item = json.loads(raw)
        turn = (cid, item.get("turn_id"))
        msg = item["message"]
        text = msg.get("content")
        if not turn[1]:
            continue
        if isinstance(text, list):
            text = "".join(
                p.get("text", "")
                for p in text
                if isinstance(p, dict) and p.get("type") == "text"
            )
        if (
            msg.get("role") == "user"
            and isinstance(text, str)
            and _clean(original) in _clean(text.split("<system_reminder>")[0])
        ):
            matched.add(turn)
        if turn not in matched:
            continue
        if msg.get("role") == "assistant":
            for call in msg.get("tool_calls") or ():
                f = call.get("function", {})
                if (
                    not config["peer_report_tool"]
                    or f.get("name") != config["peer_report_tool"]
                    or not call.get("id")
                ):
                    continue
                statement = json.loads(f["arguments"]).get("text", "")
                if not statement or re.search(
                    "还没回复|没回|没说|没定|未定|猜测|打算问|还在等", statement
                ):
                    continue
                valid = _clean(original) in _clean(statement)
                if check == "协商反馈":
                    # Match the proposed time plus a topic, never a generic acknowledgement.
                    clocks = set(
                        re.findall(
                            r"(?:上午|下午|晚上)?[零一二两三四五六七八九十0-9]{1,3}(?:点半?|[:：]\d\d)",
                            answer[4],
                        )
                    )
                    valid = valid or (
                        any(len(x) >= 4 and x in statement for x in clocks)
                        and _overlap(answer[4], statement)
                        and not re.search(
                            "不行|改期|改到|取消|没定|不去|别来|不可以|不方便|[?？]",
                            answer[4] + statement,
                        )
                    )
                if confirmed:
                    clock, topic = confirmed
                    # A proposal needs later approval. A question alone never closes the task.
                    valid = clock in statement and any(
                        topic[j : j + 3] in statement
                        for j in range(len(topic) - 2)
                        if re.fullmatch("[\u4e00-\u9fff]{3}", topic[j : j + 3])
                        and topic[j : j + 3] not in clock
                    )
                    if valid:
                        turns = h.execute(
                            """select json_extract(e.payload,'$.message.content') from conversation_events e
                            join conversations_v3 c on c.id=e.conversation_ref where c.umo=? and e.created_at>=?
                            and e.created_at<datetime(?,'unixepoch') and e.type='message.appended'
                            and json_extract(e.payload,'$.message.role')='user' order by e.created_at limit 1""",
                            (owner, created, int(end) + 1),
                        ).fetchone()
                        if not turns or not turns[0]:
                            continue
                        approval = turns[0]
                        if approval.startswith("["):
                            approval = "".join(
                                x.get("text", "")
                                for x in json.loads(approval)
                                if x.get("type") == "text"
                            )
                        approval = approval.split("<system_reminder>")[0].strip()
                        valid = bool(
                            re.fullmatch(
                                r"(?:就|行|好|那就)?(?:上午|下午|晚上)?"
                                + re.escape(clock[2:])
                                + r"(?:行|可以|定了|好|没问题)(?:[，,。！! ]*(?:(?:我)?(?:批|同意|确认|批准|通过)了?|就这样|没问题|就这么定了))?[。！! ]*",
                                approval,
                            )
                        )
                        if clock[:2] not in approval and re.search(
                            "上午|下午|晚上", approval
                        ):
                            valid = False
                if valid:
                    calls[turn, call["id"]] = eid
        if (
            msg.get("role") == "tool"
            and (turn, msg.get("tool_call_id")) in calls
            and isinstance(text, str)
            and text.startswith(("已经发到用户私聊", "已经发到主人私聊"))
        ):
            return "relay:" + str(answer[0]), "核实同一轮同伴回信和私聊送达"


def negotiated(h, lan, events, ask, owner, end, db, config):
    """Match a revised time only after peer agreement, tool delivery and owner confirmation."""
    from .agreements import deadline

    if len(events) > 300:
        return
    indexed = {e[0]: e for e in events if e[3] == ask[3] and e[0] > ask[0]}
    with closing(
        sqlite3.connect(lan.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    ) as link:
        if not link.execute(
            "select 1 from sqlite_master where name='joint_notes'"
        ).fetchone():
            return
        notes = link.execute(
            """select m.id,m.message_id,n.body from messages m join joint_notes n on n.mid=m.message_id
            where m.thread_id=? and m.id>? and m.created_at<=? order by m.id limit 90""",
            (ask[3], ask[0], end),
        ).fetchall()
    notes = [(i, m, json.loads(r)) for i, m, r in notes if i in indexed]
    candidates = []
    for i, m, note in notes:
        answer = indexed[i]
        if answer[2] != "in" or note.get("op") != "offer" or answer[1] - ask[1] > 1800:
            continue
        topic = note.get("topic", "")
        # Require the proposal to refer to concrete text in the initiating LAN request.
        anchors = {v for v in re.findall("[\u4e00-\u9fff]{2,}", topic)}
        common = {
            v[j : j + 2]
            for v in anchors
            for j in range(len(v) - 1)
            if v[j : j + 2] in ask[4]
        } - set("明天 今天 后天 晚上 上午 下午 时候 门口 一起 明早".split())
        if len(common) < 2:
            continue
        edges = [
            (indexed[j][2], n["op"]) for j, _, n in notes if j > i and n.get("ref") == m
        ]
        if edges != [("out", "agree")]:
            continue
        clocks = re.findall(
            r"(?:上午|下午|晚上)[零一二两三四五六七八九十0-9]{1,3}(?:点半?|[:：]\d\d)",
            topic,
        )
        if (
            len(clocks) != 1
            or clocks[0] not in answer[4]
            or not deadline(topic, answer[1])
        ):
            continue
        candidates.append((answer, topic, clocks[0]))
    if len(candidates) != 1:
        return
    answer, topic, clock = candidates[0]
    hit = relay(
        h,
        answer,
        ask,
        owner,
        end,
        _clean(answer[4]),
        "协商反馈",
        config,
        confirmed=(clock, topic),
    )
    if (
        hit
        and not db.execute(
            "select 1 from tide_bridge where k=?", ("delivery:" + hit[0],)
        ).fetchone()
    ):
        return hit
