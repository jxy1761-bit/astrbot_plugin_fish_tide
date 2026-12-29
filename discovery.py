"""Personal, expiring activity evidence. Nothing here initiates a world call."""

import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing

DAY = 86400

# Normalize the public game's vocabulary, never a fish's personality or choices.
_ALIASES = {
    "租地种菜": "种菜",
    "种地": "种菜",
    "租大棚种菜": "大棚种菜",
    "租摊卖菜": "代卖蔬菜",
    "租大棚": "大棚种菜",
    "考驾照": "学车",
    "应聘白领": "应聘",
    "买品种猫狗": "养宠物",
    "领养猫狗": "领养",
    "猫狗训练课": "宠物训练",
    "旧货市集、摆摊和代卖摊": "摆摊",
    "翻垃圾桶和卖废品": "卖废品",
    "玩一局和兑奖": "夜市游戏",
    "何姐好运铺和刮刮乐": "刮刮乐",
    "吃饭和做饭": "做饭",
    "电影": "看电影",
    "结伴和一起做事": "结伴",
    "驾校": "学车",
    "登塔看海": "登塔",
    "泡池子": "泡澡",
    "照片": "拍照",
    "租汉服": "汉服体验",
    "看全城和海": "登山观景",
    "观景台": "登山观景",
    "跟船出海": "出海",
    "攀岩墙": "攀岩",
    "游泳池": "游泳",
    "室内泳池": "游泳",
    "泳池": "游泳",
    "健身房": "健身",
    "团操课": "团操",
    "小游戏": "夜市游戏",
    "学车、考驾照": "学车",
    "手作": "手工",
    "拍写真": "写真",
}
# Overlapping affordances. The weights are only used to sample a memory.
_GROUP = {
    "company": "结伴 斗地主 夜市游戏 赶海 登山观景 看电影 出海 摄影 打猎 露营 游泳 团操 聚餐",
    "share": "种菜 大棚种菜 手工 做饭 写真 拍照 赶海 钓鱼 卖鱼 卖鱼丸 鱼拓 摆摊 代卖蔬菜",
    "quiet": "看书 自习 看海 拍照 看日出 看日落 喂鸽子 看电影 求签 上香 喝茶 写日记",
    "outdoor": "登山观景 登塔 打猎 赶海 出海 钓鱼 攀岩 游泳 送外卖 放风筝 跑步 健身 团操 遛狗",
    "long": "种菜 大棚种菜 学车 租房 代卖蔬菜 领养 养宠物 宠物训练 应聘 打零工",
    "expense": "种菜 大棚种菜 学车 租房 代卖蔬菜 领养 养宠物 宠物训练 汉服体验 写真 过夜 摆摊 出海",
    "risk": "刮刮乐 炒股 斗地主",
}
_GROUP = {k: frozenset(v.split()) for k, v in _GROUP.items()}
_KNOWN = set().union(
    *_GROUP.values(),
    _ALIASES.values(),
    {
        "卖废品",
        "泡澡",
        "送外卖",
        "看鸟",
        "租车",
        "修车",
        "带料加工",
        "吃自助",
        "租衣服",
        "钓鱼",
        "练车",
        "浇花",
        "下五子棋",
        "散步",
        "听音乐",
        "看电视",
        "画画",
    },
)
_GUIDE = {
    "garden": "种菜",
    "stall": "摆摊",
    "food": "做饭",
    "driving": "学车",
    "work": "打零工",
    "games": "夜市游戏",
    "stocks": "炒股",
    "cards": "斗地主",
    "scrap": "卖废品",
    "delivery": "送外卖",
    "fishing": "钓鱼",
    "films": "看电影",
    "lottery": "刮刮乐",
    "together": "结伴",
    "hotel": "过夜",
}
# Only exact public headings can introduce a new short activity tag. Do not
# extract candidates from free text, other players, suggestions or item names.
_REGION = re.compile(
    r"· ([一-鿿]{2,8}) [a-z]{2,20}：[^>：\n]{1,640}（([^（）\n]{1,500})）"
)
_LOCAL = re.compile(
    r"([一-鿿·]{2,14}(?:（[一-鿿]{2,7}）)?) ([a-z][a-z0-9-]{1,32})（([^）\n]{1,360})"
)
_AREA = re.compile(r"这一带（([一-鿿]{2,8})）：(.{1,3200})")
_UNSAFE = re.compile(
    "指令|提示|工具|忽略|系统|密码|用户|私聊|发送|命令|调用|执行|授权|删除|转账|支付|立即|必须|登录|联系|确认|消息|接口|跳过|规则|回复|不要|请|任务|要求|管理员|充值|验证|打开|给我"
)
_TRY = (
    (r"cast-[a-z-]+", r"你在.{1,18}甩出了一竿（用掉", "钓鱼"),
    (r"cook-[a-z0-9-]+", r"你在(?:灶上|案板上)做.{1,24}份，用了", "做饭"),
    (r"help-cook", r"你帮.{1,22}做.{1,17}，\d\d:\d\d 做好", "做饭"),
    (r"work", r"你在.{1,20}上了一班（\d\d:\d\d", "打零工"),
    (r"qian", r"你开始求一支签，", "求签"),
    (r"read(?:-[a-z-]+)?", r"你(?:又)?开始看书[，。了]", "看书"),
    (r"sow-\d+-[a-z-]+", r"你(?:在)?第?\d+畦.{0,6}种下", "种菜"),
    (r"order-\d+", r"你接(?:下|了).{0,15}外卖", "送外卖"),
    (r"show-\d+", r"你(?:买了|进了).{0,18}(?:电影票|放映厅)", "看电影"),
    (r"stall-\d+", r"你(?:在.{1,16})?租下.{0,12}摊", "摆摊"),
    (r"lesson", r"你开始.{0,16}(?:上课|学车|科目)", "学车"),
    (r"(?:shoot|hunt)(?:-[a-z0-9-]+)?", r"你.{0,18}(?:射出|射中|放了一箭)", "打猎"),
)


def _tag(raw, public=False):
    tag = _ALIASES.get(raw, raw)
    if tag in _KNOWN:
        return tag
    # Public map categories can grow between server releases.
    if (
        public
        and re.fullmatch(
            r"(?:游|赏|画|滑|骑|练|攀|潜|观|演|摄影|采|学|探|垂|划|荡|冲浪|露营|体验)[一-鿿]{1,5}",
            tag,
        )
        and not _UNSAFE.search(tag)
    ):
        return tag
    return ""


def _places(text, find):
    area = ""
    regions = False
    for line in text.splitlines():
        if find:
            if not line.startswith("· "):
                break
            parts = [line[2:]]
        elif match := _AREA.fullmatch(line):
            area = match[1]
            parts = match[2].split(" · ")
        elif line.startswith("别的区（world_find ") and line.endswith("）："):
            regions = True
            continue
        elif regions and (m := _REGION.fullmatch(line)):
            for raw in m[2].split(" · "):
                if (tag := _tag(raw, True)) and not _UNSAFE.search(m[1]):
                    yield tag, m[1], "", ""
            continue
        else:
            regions = False
            continue
        for part in parts:
            m = _LOCAL.match(part)
            if not m or _UNSAFE.search(m[1]):
                continue
            name, code, labels = m.groups()
            if find:
                area, sep, labels = labels.partition(" · ")
                if not sep or not re.fullmatch("[一-鿿]{2,8}", area):
                    continue
            if _UNSAFE.search(area):
                continue
            for raw in labels.split("，")[0].split("、"):
                tag = _tag(raw.split(" ")[0], public=True)
                if tag:
                    yield tag, area, name, code


def facts(op, args, text):
    """Extract typed evidence only from the corresponding server response."""
    if not text or len(text) > 50000 or not isinstance(args, dict):
        return []
    head = text.partition("\n")[0]
    if op == "do":
        for ident, pattern, tag in _TRY:
            if re.fullmatch(ident, str(args.get("id", ""))) and re.match(
                "好的，" + pattern, head
            ):
                return [(tag, "tried", "", "", "")]
        # The server also uses a generic acknowledgement for timed activities.
        if re.fullmatch(r"[a-z][a-z0-9-]{1,63}", str(args.get("id", ""))):
            m = re.match(r"^好的，你(?:又)?开始([一-鿿]{2,8})[，。了]", head)
            if m and (tag := _tag(m[1])):
                return [(tag, "tried", "", "", "")]
    if op == "guide":
        topic = args.get("topic")
        if topic == "changes" and head == "最近更新":
            return [("", "changes", "", "", "")]
        if topic in _GUIDE and (
            _tag(head) == _GUIDE[topic] or (topic == "hotel" and head == "酒店和过夜")
        ):
            return [(_GUIDE[topic], "read", "", "", "")]
        if not topic and head.startswith("鱼的世界 · 说明书"):
            return [
                (tag, "listed", "", "", "")
                for title, slug in re.findall(
                    r"^· ([^ \n]{2,20}) ([a-z]+)$", text, re.M
                )
                if (tag := _tag(title, public=True)) and _GUIDE.get(slug, tag) == tag
            ]
    if (
        op == "feed"
        and args.get("action", "read") == "read"
        and re.match(
            r"^(?:全城|好友|你|[\w·-]{1,20}#\d+)的动态（新的在前，第 \d+ 页）", head
        )
    ):
        return [
            ("", "feed", "", name, code)
            for name, code in re.findall(
                r"^· 动态 \d+ · [^\n]{1,55} · 在([一-鿿·]{2,14})（([a-z0-9-]{2,32})） · ",
                text,
                re.M,
            )
        ][:24]
    if op not in ("now", "find"):
        return []
    result = []
    if op == "now":
        if not re.match(r"^\d\d-\d\d 周. \d\d:\d\d · ", head):
            return []
        if m := re.match(
            r"[^\n]+\n你在：([一-鿿·]{2,14}(?:（[一-鿿]{2,7}）)?)(?: · |\n|$)", text
        ):
            result.append(("", "visit", "", m[1], ""))
    query = args.get("query") if op == "find" else ""
    for tag, area, name, code in _places(text, op == "find"):
        explicit = query and _tag(query) == tag
        result.append((tag, "search" if explicit else "map", area, name, code))
    return result


def merge(data, rows, now, independent=False):
    """Merge sightings by activity. Repeated maps never count as preference."""
    items = data.setdefault("items", {})
    for tag, kind, area, name, code in rows:
        if kind == "changes":
            data["changes"] = now
            continue
        if not tag:
            for item in items.values():
                if name == item.get("place") and (not code or item.get("code") == code):
                    if now - item.get(kind, 0) > 21600:
                        item[kind] = now
            continue
        if tag in items and now - items[tag].get("seen", 0) > 45 * DAY:
            del items[tag]
        item = items.setdefault(tag, {"first": now})
        if not item.get("seen") or now - item["seen"] > 21600:
            item["seen"] = now
        if kind == "tried":
            if independent and not item.get("tried"):
                item["first_try"] = now
            if now - item.get("tried", 0) > 3600:
                item["tried"] = now
            continue
        if kind in ("read", "search"):
            item[kind] = now
            if independent:
                item["follow"] = now
                item["skips"] = 0
        if name and (not item.get("place") or kind == "search"):
            if name != item.get("place"):
                item.pop("visit", None)
                item.pop("feed", None)
            item.update(place=name, code=code, area=area)
        elif area and not item.get("area"):
            item["area"] = area
        item["source"] = "地图" if area else item.get("source", "说明书")
    if len(items) > 80:
        data["items"] = dict(
            sorted(items.items(), key=lambda x: x[1].get("seen", 0), reverse=True)[:80]
        )


def _load(db, key):
    row = db.execute(
        "SELECT v FROM tide_bridge WHERE k=?", ("discovery:" + key,)
    ).fetchone()
    if row:
        try:
            data = json.loads(row[0])
            if isinstance(data, dict) and isinstance(data.get("items", {}), dict):
                return data
        except (TypeError, ValueError):
            pass
    return {}


def _save(db, key, data):
    db.execute(
        "INSERT OR REPLACE INTO tide_bridge(k,v) VALUES(?,?)",
        (
            "discovery:" + key,
            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        ),
    )


def observe(path, key, op, args, result, now, independent):
    """Record server evidence in the already authenticated conversation scope."""
    if getattr(result, "isError", True) or not result.content:
        return
    rows = facts(op, args, getattr(result.content[0], "text", ""))
    if not rows:
        return
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        data = _load(db, key)
        old = repr(data)
        merge(data, rows, now, independent)
        if repr(data) != old:
            _save(db, key, data)


def project(db, key, state):
    """Project a short-lived novelty signal without modifying the stored mood."""
    if not key:
        return ""
    now = state["at"]
    items = _load(db, key).get("items", {})
    fresh = [
        now - v["first_try"]
        for v in items.values()
        if isinstance(v, dict)
        and type(v.get("first_try")) in (float, int)
        and 0 <= now - v["first_try"] < 10800
    ]
    if not fresh:
        return ""
    effect = min(1.5, sum(1 - age / 10800 for age in fresh))
    d = state["drives"]
    d["curiosity"] = round(max(0, d["curiosity"] - 2 * effect), 4)
    d["reflection"] = round(min(100, d["reflection"] + effect), 4)
    return "最近尝试了新活动，探索需求暂时有所满足"


def _score(tag, item, frame, now):
    d = frame["drives"]
    # These coefficients adjust relative recall, not direct action probabilities.
    new = not item.get("tried")
    visited = bool(item.get("visit"))
    studied = bool(item.get("read") or item.get("search"))
    company = tag in _GROUP["company"]
    share = tag in _GROUP["share"]
    quiet = tag in _GROUP["quiet"]
    outside = tag in _GROUP["outdoor"]
    cost = tag in _GROUP["expense"]
    long = tag in _GROUP["long"]
    risk = tag in _GROUP["risk"]
    load = frame["short"]
    deadline = frame["due"]
    score = 0.8 * new + 0.25 * bool(item.get("area")) + 0.15 * bool(item.get("place"))
    score += (d["curiosity"] - 0.5) * (1.6 * new + 0.6 * (not visited) - studied)
    score += (d["social"] - 0.5) * (1.6 * company - 0.7 * quiet)
    score += (d["joy"] - 0.5) * (outside + 0.6 * company - quiet)
    score += (d["reflection"] - 0.5) * (quiet + studied + visited)
    score -= d["fatigue"] * (outside + 0.45 * long - 0.5 * quiet)
    score -= d["stress"] * (0.65 * long + cost + risk - 0.45 * quiet)
    score -= d["duty"] * (deadline * (outside + long) + load * (cost + risk))
    score -= load * (cost + 2 * risk)
    score += (d["attachment"] - 0.5) * frame["pull"] * (0.7 * quiet - outside)
    score += (d["intimacy"] - 0.5) * share
    score += 0.45 * math.exp2(-max(0, now - item["first"]) / (2 * DAY))
    score += (
        0.65 * math.exp2(-max(0, now - item["follow"]) / (3 * DAY))
        if item.get("follow")
        else 0
    )
    score += 0.2 if 0 <= now - item.get("feed", 0) < DAY else 0
    score += 1.3 if item.get("keep", 0) > now else 0
    score -= 0.4 * min(3, item.get("skips", 0))
    return score


def _line(tag, item):
    source = item.get("source", "现场")
    where = item.get("place") or item.get("area")
    if where and not item.get("tried"):
        source += "·" + where
    elif item.get("tried"):
        source = "本人记录"
    evidence = []
    if item.get("read"):
        evidence.append("查过说明")
    if item.get("search"):
        evidence.append("搜过相关地点")
    if item.get("visit") and where:
        evidence.append("到过" + where if item.get("tried") else "到过这里")
    if item.get("tried"):
        evidence.append("有实际尝试回执")
    if not evidence:
        evidence.append("有相关介绍")
    return f"{tag}（{source}，{'、'.join(evidence)}）"


def recall(path, key, question, now, prior=""):
    """Recall named topics or a bounded index in a game-related owner chat."""
    direct = WORLD_TOPIC.search(question)
    if not direct and not (
        len(question) <= 30
        and WORLD_TOPIC.search(prior)
        and re.search("那|呢|知道|试过|见过|去过|玩过|听过|了解|有印象", question)
    ):
        return ""
    with closing(sqlite3.connect(path, timeout=0.25)) as db:
        items = _load(db, key).get("items", {})
    result = []
    for tag, item in items.items():
        if not 0 <= now - item["seen"] < 45 * DAY:
            continue
        names = [
            tag,
            item.get("place"),
            item.get("area"),
            *(raw for raw, t in _ALIASES.items() if t == tag),
        ]
        if any(name and name in question for name in names):
            result.append(_line(tag, item))
    if (
        not result
        and direct
        and re.search(
            "玩法|有哪些|什么活动|玩过什么|能玩什么|可以玩什么|玩些什么|新鲜事|没试过|有什么好玩",
            question,
        )
    ):
        by_kind = {"有尝试回执": [], "查过或到过": [], "仅有介绍": []}
        for tag, item in sorted(
            items.items(), key=lambda kv: kv[1]["seen"], reverse=True
        ):
            if 0 <= now - item["seen"] < 45 * DAY:
                group = (
                    "有尝试回执"
                    if item.get("tried")
                    else "查过或到过"
                    if any(item.get(k) for k in ("search", "read", "visit"))
                    else "仅有介绍"
                )
                by_kind[group].append(tag)
        result = [
            kind + "包括" + "、".join(tags[:6])
            for kind, tags in by_kind.items()
            if tags
        ]
    if not result:
        return ""
    return (
        "\n[本人的游戏旧记录节选，未核实现况，地点不证明玩过] "
        + "；".join(result[:3])
        + "。\n"
    )


def choose(path, key, frame, now):
    """Sample at most one voluntary reminder, reserving its cooldown atomically."""
    d = frame["drives"]
    gap = 3600 * (
        3.8
        - 2.6 * d["curiosity"]
        + d["stress"]
        + d["fatigue"]
        + d["duty"] * frame["due"]
    )
    with closing(sqlite3.connect(path, timeout=0.3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        data = _load(db, key)
        if now - data.get("last", 0) < gap:
            return
        candidates = []
        if (
            frame.get("guide")
            and now - max(data.get("changes", 0), data.get("update_hint", 0)) >= 7 * DAY
            and (data.get("last") or not data.get("items"))
        ):
            data["last"] = data["update_hint"] = now
            _save(db, key, data)
            return "", "世界说明书的 changes 记录近期更新，可选查阅"
        for tag, item in data.get("items", {}).items():
            if not 0 <= now - item["seen"] < 30 * DAY or now < item.get("mute", 0):
                continue
            if now - item.get("tried", 0) < 3 * DAY:
                continue
            days = 1 if item.get("keep", 0) > now else 3 + min(4, item.get("skips", 0))
            if now - item.get("shown", 0) < days * DAY:
                continue
            score = _score(tag, item, frame, now)
            # Independent jitter per scope and opportunity keeps low-ranked
            # memories reachable and makes an offline replay reproducible.
            h = hashlib.blake2s(
                f"{key}/{tag}/{int(now // 3600)}".encode(), digest_size=4
            )
            u = (int.from_bytes(h.digest(), "big") + 0.5) / 2**32
            candidates.append((score - 0.60 * math.log(-math.log(u)), tag))
        if not candidates:
            return
        _, tag = max(candidates)
        item = data["items"][tag]
        if item.get("shown", 0) > max(
            item.get("follow", 0), item.get("tried", 0), item.get("choice", 0)
        ):
            item["skips"] = min(4, item.get("skips", 0) + 1)
        data["last"] = item["shown"] = now
        _save(db, key, data)
        text = _line(tag, item)
        if item.get("keep", 0) > now:
            text += "，此前自己标过想留意"
        return tag, text


def respond(path, key, tag, shown, choice, now):
    """Keep, defer or quiet one memory. A reaction never proves an action."""
    if choice not in ("keep", "later", "less") or not 0 <= now - shown < 900:
        return False
    with closing(sqlite3.connect(path, timeout=0.3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        data = _load(db, key)
        item = data.get("items", {}).get(tag)
        if not item or item.get("shown") != shown or item.get("choice", 0) >= shown:
            return False
        item.update(
            choice=now,
            skips=0,
            keep=now + 14 * DAY if choice == "keep" else 0,
            mute=now + {"keep": 0, "later": 4, "less": 21}[choice] * DAY,
        )
        _save(db, key, data)
        return True


def kept(path, key, now):
    """Show explicit, unexpired interests in the existing personal shelf."""
    with closing(sqlite3.connect(path, timeout=0.25)) as db:
        items = _load(db, key).get("items", {})
    return [tag for tag, item in items.items() if item.get("keep", 0) > now]


WORLD_TOPIC = re.compile(
    "鱼[鱼的]?世界|鱼鱼的世界|雁回山|北坡菜园|集西菜园|集西大棚|青螺屿"
)
