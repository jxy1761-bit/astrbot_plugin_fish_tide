"""Read-only projection of local game records. Never export source text."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, time

from .integrations import history
from .tide import ZONE

NAMES = {"local": "本端", "peer": "对端"}
# Trusted game verbs map to public categories. No unmatched text leaves the source.
ACTIONS = {
    "看窗外": "看窗外",
    "听广播": "听广播",
    "看书": "看书",
    "伸展一下身体": "伸展身体",
    "泡杯茶慢慢喝": "泡茶",
    "倒杯热水喝": "喝热水",
    "打扫": "打扫",
    "洗碗": "洗碗",
    "打个盹": "小睡",
    "休息": "休息",
    "在单元门口等人": "等人",
    "洗脸刷牙": "洗漱",
    "煮一碗姜汤喝": "煮姜汤",
    "散步": "散步",
    "钓鱼": "钓鱼",
    "睡觉": "睡觉",
    "洗衣服": "洗衣服",
    "画画": "画画",
    "打零工": "工作",
    "听音乐": "听音乐",
    "看电视": "看电视",
    "写字": "写字",
    "看电影": "看电影",
    "浇花": "浇花",
    "下五子棋": "下五子棋",
}
PUBLIC = (
    "超市",
    "市场",
    "公园",
    "图书馆",
    "面馆",
    "咖啡馆",
    "餐厅",
    "广场",
    "车站",
    "商场",
    "书店",
    "海滩",
    "电影院",
    "博物馆",
    "便利店",
    "学校",
    "风景区",
    "药房",
    "餐馆",
    "码头",
    "乐园",
)


def calendar(day):
    """Validate a Beijing day and return its canonical date and epoch."""
    today = datetime.now(ZONE).date()
    chosen = date.fromisoformat(day) if day else today
    if chosen > today or (day and chosen.isoformat() != day):
        raise ValueError("Invalid calendar day")
    return chosen.isoformat(), datetime.combine(chosen, time(), ZONE).timestamp()


def digest(*items):
    """Return a stable opaque reference to canonical public identifiers."""
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:32]


def _action(text):
    token = re.split(r"[了，。：（]", text, maxsplit=1)[0]
    if token in ACTIONS:
        return ACTIONS[token]
    if re.fullmatch(r"吃[\u4e00-\u9fff]{1,12}", token):
        return "用餐"
    if re.fullmatch(r"(?:煮|做|烤|炒)[\u4e00-\u9fff]{1,12}", token):
        return "做饭"


def _activity(msg, kind, done=False):
    if any(
        s in msg
        for s in (
            "未确认",
            "失败",
            "不能",
            "打算",
            "计划",
            "预计",
            "尚未",
            "想要",
            "准备去",
            "待对方",
            "没能",
            "未成功",
        )
    ):
        return
    if done:
        if msg.endswith("没做完就停了"):
            tag = _action(msg.removesuffix("没做完就停了"))
            return ("中止", tag) if tag else None
        if msg.startswith("和"):
            return
        if "结束了" in msg or "：" in msg:
            tag = _action(msg.split("结束了")[0])
            if tag:
                return "结束", tag
        return
    if kind in ("工资", "购入", "车费"):
        return "回执", {"工资": "工资结算", "购入": "购物", "车费": "支付车费"}[kind]
    if msg.startswith("到了"):
        for place in PUBLIC:
            if msg.endswith(place):
                return "到达", place
        if msg == "到了家":
            return "到达", "回家"
    if msg.startswith("你上楼回到了家。"):
        return "到达", "回家"
    if re.fullmatch(r"你(?:穿上|脱下)了[\w· ]{1,24}(?:，装进包里)?。", msg):
        return "行动", "换装"
    if re.fullmatch(r"我收下了[\w#]+送的[\w ]+。", msg):
        return "回执", "收到礼物"
    if re.fullmatch(r"[\w#]+已收下我送的[\w ]+。", msg):
        return "回执", "送出的礼物已被签收"
    if re.fullmatch(r"你(?:又)?倒杯热水喝[：。].*", msg):
        return "行动", "喝热水"
    m = re.match(r"^你(?:一边[\w ]{1,14}一边|又开始|开始|又)([^，。：]+)[，。]", msg)
    if m and (tag := _action(m[1])):
        return "开始", tag


def outcome(text, kin):
    """Reduce a game completion event to a neutral category at source."""
    if kin and re.fullmatch(r"[0-9]+", str(kin)):
        peer = re.escape(str(kin))
        if re.fullmatch(
            r"[\w·-]{1,28}#" + peer + r"吃了你做的[\u4e00-\u9fff]{1,20}。?", text
        ):
            return ("回执", "同伴吃了我做的餐食")
        match = re.fullmatch(
            r"和[\w·-]{1,28}#"
            + peer
            + r"一起([\u4e00-\u9fff]{1,20})（\d\d:\d\d[–—-]\d\d:\d\d）[。]?",
            text,
        )
        if match and match[1] in ACTIONS:
            return ("回执", "和同伴一起" + ACTIONS[match[1]])
    return _activity(text, "其他", True)


def project(store, scope, role, day):
    """Select one calendar day; no diary, conversation or raw text fallback."""
    if store.config.get("world_enabled") is not True:
        raise PermissionError
    day, start = calendar(day)
    # history() uses (lower, upper]. Use one second of overlap and filter precisely.
    end = start + 86400
    rows = history(scope, end, days=1 + 1 / 86400, path=store.store.path)
    events = {}
    now = datetime.now(ZONE).timestamp()

    def include(ts, pair, source):
        if not pair or not start <= ts < end or ts > now:
            return
        phase, label = pair
        key = digest(scope, role, int(ts // 60), phase, label)
        events[key] = {
            "id": key,
            "actor": role,
            "at": int(ts),
            "phase": phase,
            "activity": label,
            "source": source,
        }

    for r in rows:
        include(r["stamp"], _activity(r["text"], r["kind"]), "本机经历")
    # Receipts retain only scoped, reduced observations when the raw queue rolls over.
    path = store.store.path
    if path.is_file():
        with closing(
            sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25
            )
        ) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tide_receipts'"
            ).fetchone():
                for ts, category in db.execute(
                    "SELECT stamp,fact FROM tide_receipts WHERE kind=? AND stamp>=? AND stamp<?",
                    ("生活/" + scope, start, end),
                ):
                    if isinstance(category, str) and category.count("·") == 1:
                        phase, tag = category.split("·", 1)
                        if phase in ("中止", "结束", "回执") and tag in {
                            *ACTIONS.values(),
                            "用餐",
                            "做饭",
                            "同伴吃了我做的餐食",
                            *("和同伴一起" + a for a in ACTIONS.values()),
                        }:
                            include(ts, (phase, tag), "世界回执")
    # Never infer a conversation from the profile-wide notification cache.
    return sorted(events.values(), key=lambda x: (x["at"], x["id"]))
