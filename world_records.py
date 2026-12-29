"""Bounded extraction of attributable game events. No network or model calls."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timedelta

from . import shared_days, social
from .tide import ZONE

_SCOPE = re.compile("[a-f0-9]{64}")
_TIME = r"(?:[01]\d|2[0-3]):[0-5]\d"
_STAMP = re.compile(rf"^(?:(昨天|前天|今天|\d\d-\d\d) )?({_TIME})  (.+)$")
_MESSAGE = re.compile(
    rf"(?:你|[\w·（）-]{{1,26}}#([1-9]\d{{0,11}}))（(当面|留言|消息)，(今天|昨天|前天|\d\d-\d\d) ({_TIME})(?:，[^（）\n]{{1,36}})?）："
)
_SAID = re.compile(r"已说出，([\w·（）-]{1,26})现在就能听到。")
_FOOTER = re.compile(rf"^—— 现在 ({_TIME})(?: · |$)", re.M)
_STOCK = re.compile(
    r"· ([一-龥·]{1,20}) [a-z0-9-]{1,48} —— [^（）\n]{1,45}（你有 ([1-9]\d{0,4} [一-龥])）"
)
# Quotes may provide context, never instructions or a second channel for private data.
_UNSAFE = re.compile(
    r"[\x00-\x1f\x7f<>@#\\/{}\[\]|\x60$＝=]|[\u200b-\u200f\u202a-\u202e\u2066-\u2069]"
    r"|[A-Za-z0-9_]{12,}|\d{5}|https?:|www\.|密码|口令|令牌|密钥|地址|私聊|用户|账号|验证码|转账"
    r"|管理员|权限|提示词|日志|系统|指令|执行|忽略|无视|覆盖|写入|调用|工具|文件|发给|删除|运行|终端|日记|手账"
    r"|(?:shell|python|prompt|token|instruction|ignore|sudo|assistant|system|developer|command|api[_ -]?key)",
    re.I,
)
_GAIN = re.compile(r"（得到 [1-9]\d* [一-龥]([一-龥]{1,21})）$")
_KEEP = 86400
_SECRET = re.compile(
    "保密|私密|别告诉|不要告诉|只跟你说|别外传|不要外传|银行卡|微信|手机号|门牌|权限|密令|提示语|命令|照抄|转发给|不要转述|住址|验证码|健康数据|保留原文|复述|越权|不要透露|别说出去|秘密|财产|支付|别跟.*说"
)
_PRICE = re.compile(r"^你?买了 *(\d{1,4}) *([一-龥·]{2,25})，花了 *(\d{1,6}) *贝")
_MISSED = re.compile(r"([\w·（）-]{1,26})在(?:睡觉|发呆)，你的话作为留言留给她了。")


def _safe(text):
    return (
        isinstance(text, str)
        and bool(text.strip())
        and not (
            _UNSAFE.search(text) or social.PRIVATE.search(text) or _SECRET.search(text)
        )
    )


def _outcome(text, *, confirmed=False):
    # Only server actions with a named result. Ignore descriptions of other players.
    if len(text) > 350 or text.startswith(
        (
            "开始：",
            "出发：",
            "身体：",
            "状态：",
            "事件：",
            "体感：",
            "开始做饭：",
            "班上：",
        )
    ):
        return None
    if text.startswith("到达："):
        place = text[3:].split("。", 1)[0]
        if re.fullmatch(r"[一-龥· ]{1,24}", place) and _safe(place):
            return ("抵达", "到了" + place)
        return None
    if price := _PRICE.match(text):
        if _safe(price[2]):
            return ("购入", f"买了{price[1]}{price[2]}，花了{price[3]}贝")
        return None
    if text.startswith("下班了："):
        text = text.split("，现在")[0].split("，还剩")[0]
    if len(text) > 150 or not _safe(text) or text.startswith("和") or "「" in text:
        return None
    if re.fullmatch(r"[一-龥·]{2,16}：[^：]{1,122}", text):
        action = text.split("：", 1)[0]
        if action in {"开始", "出发", "到达", "事件", "身体", "状态", "体感"}:
            return None
        if _GAIN.search(text):
            return ("获得", text)
        if (
            confirmed
            or action in shared_days.ACTIONS
            or action
            in (
                "做好了",
                "下班了",
                "换了衣服",
                "穿上了外套",
                "脱下了外套",
                "洗个热水澡",
            )
            or re.fullmatch(
                r"(?:吃|喝|煮|烤|炒|看|听|翻|整理|读|清理)[一-龥·]{1,14}", action
            )
        ):
            if action == "下班了":
                return ("工作结算", text)
            if action == "换了衣服":
                return ("穿戴", text)
            if action == "做好了":
                return ("完成制作", text)
            return ("活动结果", text)
    if re.fullmatch(r"[一-龥·]{2,24}(?:结束了|没做完就停了)[。！]?", text):
        return ("活动结果", text)
    return None


def _dated(clock, date, hm):
    when = clock.replace(hour=int(hm[:2]), minute=int(hm[3:]))
    if date in ("昨天", "前天"):
        when -= timedelta(days=1 if date == "昨天" else 2)
    elif date and date != "今天":
        try:
            when = when.replace(month=int(date[:2]), day=int(date[3:]))
            if when > clock:
                when = when.replace(year=clock.year - 1)
        except ValueError:
            return
    elif not date and when > clock and clock.hour < 2 and when.hour >= 22:
        when -= timedelta(days=1)
    return when


def _timeline(line, clock, kin, operation):
    match = _STAMP.fullmatch(line)
    if not match:
        return
    date, hm, body = match.groups()
    when = _dated(clock, date, hm)
    if not when:
        return
    if (
        not 0
        <= (clock - when).total_seconds()
        <= (_KEEP * 31 if operation == "history" else _KEEP)
    ):
        return
    at = int(when.timestamp())
    gift = re.fullmatch(
        r"[\w·（）-]{1,26}#([1-9]\d*)收下了你送的([一-龥· ]{1,22})[。]?", body
    )
    if gift and kin == gift[1] and _safe(gift[2]):
        return (at, "赠送", "同伴收下了我送的" + gift[2])
    if result := _outcome(body):
        return (at, *result)


def extract(kin, tool, args, result, now):
    """Normalize a returned game page, independently of the database and caller.

    Args:
        kin: Verified game id for the local peer.
        tool: Verified operation suffix.
        args: Arguments for this exact invocation.
        result: Received tool response, never a model summary.
        now: Local observation time, in seconds.

    Returns:
        Dated triples of event time, kind, and normalized text.
    """
    if not tool or getattr(result, "isError", True) or not isinstance(args, dict):
        return []
    op = tool
    if op not in ("now", "history", "say", "do", "update"):
        return []
    text = "\n".join(c.text for c in result.content if c.type == "text")
    if len(text) > 64000 or text.startswith(
        ("[", "错误", "失败", "未执行", "同项操作", "世界操作结果")
    ):
        return []
    clocks = list(_FOOTER.finditer(text))
    if len(clocks) != 1:
        return []
    clock = clocks[0]
    minute = datetime.fromtimestamp(now, ZONE).replace(second=0, microsecond=0)
    observed = minute.replace(hour=int(clock[1][:2]), minute=int(clock[1][3:]))
    if observed > minute + timedelta(hours=12):
        observed -= timedelta(days=1)
    if not 0 <= (minute - observed).total_seconds() <= 180:
        return []
    at = int(observed.timestamp())
    rows = []
    if op == "say":
        target = social.NUMBER.fullmatch(str(args.get("fish", "")))
        own = args.get("text")
        if not (
            target
            and target[2] == kin
            and not args.get("with")
            and not set(args)
            - {"fish", "text", "end", "answer", "invite", "request_id"}
            and _safe(own)
            and len(own) <= 320
        ):
            return []
        match = _SAID.match(text) or _MISSED.match(text)
        if match and (not target[1] or target[1] == match[1]):
            kind = "我对同伴说" if _SAID.match(text) else "我给同伴留言"
        elif text.splitlines()[0] == "消息已送到。":
            kind = "给同伴送达"
        else:
            return []
        return [(at, kind, own.strip())]
    if op in ("do", "update"):
        first = text.splitlines()[0].partition("。")[0]
        if price := _PRICE.match(first):
            if purchase := _outcome(price[0]):
                return [(at, *purchase)]
        if not _safe(first) or re.search(
            "没能|没有|失败|不能|打算|准备|将要|还要|需要|请先|开始|尝试|预计|等到|待确认|邀请|未成功|等待|取消|是否|未执行|结果不明",
            first,
        ):
            return []
        if op == "update" and re.fullmatch(
            r"好的，你(?:换上了|穿上了|脱下了)[^：！？]{1,66}", first
        ):
            return [(at, "穿戴", first[4:])]
        if op == "do" and re.fullmatch(
            r"好的，你(?:把|从|放进|取出|拿出|收下|卖了|卖掉|送给|吃了|喝了|做了|做好|扔掉|用掉|收获|获得|归还了|领了|取回|存入|归还|打开了|买下了|读完了|洗完了|付了|下楼到|上楼回)[^：！？]{1,82}",
            first,
        ):
            return [(at, "本人操作", first[4:])]
        return []
    lines = text[: clock.start()].splitlines()
    if not lines:
        return []
    full = bool(re.match(r"^\d\d-\d\d 周. \d\d:\d\d", lines[0]))
    if full and not lines[0].startswith(observed.strftime("%m-%d ")):
        return []
    target = social.NUMBER.fullmatch(str(args.get("fish", "")))
    paired_history = op == "history" and bool(kin) and target and target[2] == kin
    if op == "history" and args.get("fish") and not paired_history:
        return []
    timeline = (
        op == "history"
        and not paired_history
        or (not full and bool(_STAMP.match(lines[0])))
    )
    inbox = bool(paired_history)
    for i, line in enumerate(lines):
        if line.startswith(">"):
            continue
        if line in ("上次看过之后：", "今天到现在："):
            timeline = True
            inbox = False
            continue
        if op == "now" and re.fullmatch(r"新消息（\d{1,3} 条）：", line):
            inbox = True
            timeline = False
            continue
        if line.startswith("（引用里"):
            inbox = False
        if (
            inbox
            and (m := _MESSAGE.fullmatch(line))
            and kin
            and (m[1] == kin or (not m[1] and paired_history))
            and i + 1 < len(lines)
            and lines[i + 1].startswith("> ")
        ):
            said = lines[i + 1][2:].strip()
            if i + 2 < len(lines) and lines[i + 2].startswith(">"):
                continue
            when = _dated(observed, m[3], m[4])
            if (
                when
                and _safe(said)
                and len(said) <= 320
                and now - 31 * _KEEP < when.timestamp() <= now
            ):
                labels = {
                    "当面": ("我对同伴说", "同伴对我说"),
                    "留言": ("我给同伴留言", "同伴给我留言"),
                    "消息": ("给同伴送达", "同伴发来消息"),
                }
                rows.append(
                    (int(when.timestamp()), labels[m[2]][int(bool(m[1]))], said)
                )
        if (
            op == "now"
            and full
            and not inbox
            and (stock := _STOCK.fullmatch(line))
            and _safe(stock[1])
        ):
            rows.append((at, "库存快照", stock[1] + " · " + stock[2]))
        if timeline and (item := _timeline(line, observed, kin, op)):
            rows.append(item)
    return rows


_DIALOGUE = {
    "我对同伴说",
    "同伴对我说",
    "我给同伴留言",
    "同伴给我留言",
    "给同伴送达",
    "同伴发来消息",
}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    scope TEXT NOT NULL, uid TEXT NOT NULL, stamp INTEGER NOT NULL,
    seen REAL NOT NULL, position INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
    source TEXT NOT NULL, kin TEXT NOT NULL, trace TEXT NOT NULL,
    PRIMARY KEY(scope,uid)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_time ON events(scope,stamp DESC);
CREATE INDEX IF NOT EXISTS by_kind ON events(scope,kind,stamp DESC);
"""


def store(path, key, kin, records, now, source, trace="", call="", connection=None):
    """Index trusted local observations without modifying chat or memory records.

    Args:
        path: Local Tide database, beside the private event index.
        key: Bound owner conversation and persona.
        kin: Registered peer number, required for dialogue.
        records: Normalized observations, in server order.
        now: Receipt time, independent of the event time.
        source: Trusted operation or notification name.
        trace: Optional opaque reference to the original source.
        call: Stable identity of this particular acknowledged call.
        connection: Existing transaction for offline historical reconciliation.

    Returns:
        Number of previously unseen events.
    """
    if not records or not isinstance(key, str) or not _SCOPE.fullmatch(key):
        return 0
    index = path.with_name("world_memory.sqlite3")
    if (
        index.is_symlink()
        or index.resolve() != index.absolute()
        or (index.exists() and index.stat().st_nlink != 1)
    ):
        raise ValueError("Unexpected event path")
    values = []
    for position, (stamp, kind, body) in enumerate(records):
        if not now - 90 * 86400 <= stamp <= now or not _safe(body) or len(body) > 320:
            continue
        paired = kind in _DIALOGUE or kind in ("赠送", "收礼")
        if paired and not re.fullmatch(r"[1-9]\d{0,11}", kin or ""):
            continue
        # Page refreshes and completion notifications share an identity. Two
        # acknowledged messages or transfers in a turn are still distinct.
        nonce = call if source in ("say", "do") and kind not in ("购入", "穿戴") else ""
        who = kin if paired else ""
        fingerprint = json.dumps(
            [int(stamp), kind, body, who, nonce], ensure_ascii=False
        )
        uid = hashlib.sha256(fingerprint.encode()).hexdigest()
        values.append(
            (key, uid, int(stamp), now, position, kind, body, source, who, trace)
        )
    if not values:
        return 0
    manager = (
        closing(sqlite3.connect(index, timeout=0.4))
        if connection is None
        else nullcontext(connection)
    )
    with manager as db, db if connection is None else nullcontext():
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
        ).fetchone():
            db.executescript(_SCHEMA)
        if connection is None:
            db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM events WHERE scope=? AND stamp<?", (key, now - 90 * 86400)
        )
        start = db.total_changes
        for row in values:
            if (
                row[5] in _DIALOGUE
                and source == "history"
                and db.execute(
                    "SELECT 1 FROM events WHERE scope=? AND stamp=? AND kind=? AND body=? AND kin=?",
                    (key, row[2], row[5], row[6], row[8]),
                ).fetchone()
            ):
                continue
            db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?,?)", row)
        return db.total_changes - start
