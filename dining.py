"""Reconstruct individual meals from trusted Tide observations without writing a second ledger."""

import re
from datetime import datetime, timedelta

ITEM = r"[\w·]{1,34}"
START = re.compile(r"^你(?:又)?(?:开始)?((?:吃|喝|加|点一)" + ITEM + r")(?:，|。|$)")
GUEST = re.compile(r"^([\w-]{1,26})请我((?:吃|喝|加|点一)" + ITEM + r")，我已接受。$")
END = re.compile(r"([0-2]\d:[0-5]\d) (?:结束|吃完|喝完)")
LIGHT = re.compile(r"蛋$|酸奶|甜点|水果|点心|曲奇|蛋糕|零食|饼干|冰淇淋|糖果|冰棍")
FULL = re.compile(r"饭|面条|碗面|粉|水饺|饺子|套餐|便当|粥|馄饨|盖浇|汉堡|包子")
SATED = re.compile(
    r"^(?:没感到饿|不觉得饿|不饿|没有饥饿感|没觉得饿|还不饿|不太饿|没感觉饿|没有感到饿|饱了|很饱|吃饱了|撑了|吃撑了|饱着)$"
)


def summarize(rows, now, body, events, invites, pairs, cash, *, floor=None):
    """Group add-ons, link end receipts, and separate personal intake from hosting."""
    cutoff = now.timestamp()
    meals = []
    recent_activity = 0
    for tx in rows:
        at = tx["stamp"]
        if not 0 <= cutoff - at < 86400:
            continue
        fact = tx["text"]
        if cutoff - at < 7200 and (
            tx["kind"] == "工资" or re.match(r"^到了.{1,30}$", fact)
        ):
            recent_activity += 1
        guest = GUEST.fullmatch(fact)
        start = START.match(fact)
        if not guest and not start:
            continue
        item = guest[2] if guest else start[1]
        if item.startswith(("吃完", "喝完", "加班", "加入")):
            continue
        if item.startswith("加") and not re.search("吃|喝|尝|加一", fact):
            continue
        at_dt = datetime.fromtimestamp(at, now.tzinfo)
        end = END.search(fact)
        planned = None
        if end and int(end[1][:2]) < 24:
            finish = at_dt.replace(
                hour=int(end[1][:2]), minute=int(end[1][-2:]), second=0, microsecond=0
            )
            if finish < at_dt.replace(second=0, microsecond=0):
                finish += timedelta(days=1)
            if 0 <= finish.timestamp() - at <= 10800:
                planned = finish.timestamp()
        extra = item.startswith("加")
        if extra and "接着" in fact and meals:
            prev = meals[-1]
            if (
                prev["item"] in fact
                and at - prev["at"] < 3600
                and (not prev["planned"] or prev["planned"] >= at)
            ):
                prev["extras"].append(item)
                prev["planned"] = planned or prev["planned"]
                continue
        kind = (
            "饮品"
            if item.startswith("喝")
            else "小食"
            if extra or LIGHT.search(item)
            else "正餐"
            if FULL.search(item) or (planned and planned - at >= 600)
            else "其他进食"
        )
        meals.append(
            {
                "at": at,
                "item": item,
                "kind": kind,
                "planned": planned,
                "done": None,
                "paid": not guest and bool(re.search(r"花了 *[1-9]\d* *贝", fact)),
                "guest": bool(guest),
                "extras": [],
            }
        )
    for e in events:
        if (
            e.get("src") != "world"
            or e.get("kind") != "done"
            or e.get("from")
            or not isinstance(e.get("t"), (int, float))
        ):
            continue
        stamp = e["t"] / 1000 if e["t"] > 1e11 else e["t"]
        if not 0 <= cutoff - stamp < 86400:
            continue
        label = (
            re.sub(r"^\d\d:\d\d\s+", "", str(e.get("text", "")))
            .split("：")[0]
            .split("，")[0]
            .removesuffix("结束了")
        )
        for meal in reversed(meals):
            if meal["item"] == label and 0 <= stamp - meal["at"] < 10800:
                if not meal["planned"] or abs(stamp - meal["planned"]) <= 120:
                    meal["done"] = stamp
                break
    main = [x for x in meals if x["kind"] == "正餐"]
    last = main[-1] if main else None
    hunger = re.split(r"[ ·，]", body or "")[0]
    if not SATED.fullmatch(hunger) and not re.fullmatch(
        r"[\u4e00-\u9fff]{0,7}饿[了得厉害慌]{0,4}", hunger
    ):
        hunger = ""
    notes = []
    if hunger:
        notes.append("当前" + hunger)
    if last and cutoff - last["at"] < 8 * 3600:
        since = int((cutoff - (last["done"] or last["at"])) // 60)
        notes.append(
            last["item"]
            + ("已结束约" if last["done"] else "开始于约")
            + str(since)
            + "分钟前"
            + ("，结束未确认" if not last["done"] else "")
        )
        if recent_activity:
            notes.append(
                f"两小时内有{recent_activity}条到达或下工记录，不能据此推断消耗"
            )
    if meals and meals[-1] != last and cutoff - meals[-1]["at"] < 14400:
        notes.append(
            str(int((cutoff - meals[-1]["at"]) // 60))
            + "分钟前开始"
            + meals[-1]["item"]
            + "（"
            + meals[-1]["kind"]
            + "）"
        )
    if (
        SATED.fullmatch(hunger)
        and last
        and cutoff - last["at"] < 8 * 3600
        and since < 240
    ):
        notes.append(
            "没有明确饥饿需求。想见面与需要再吃一顿是不同的事，结合胃口、活动和其他打算取舍"
        )
    elif hunger and not SATED.fullmatch(hunger):
        notes.append("以此刻身体需要为准，过去吃过不妨碍正常进食")
    pending = [
        {"item": label, "cost": n, "at": d.timestamp()}
        for label, group in invites.items()
        for d, n in group
        if 0 <= cutoff - d.timestamp() < 3600
    ]
    if pending:
        notes.append(
            "未确认的提议："
            + "、".join(x["item"] for x in pending[-2:])
            + "，可能已失效，不当成已请或欠账，先核对，不重复下单"
        )
    uneven = []
    for person, (give, take) in sorted(
        pairs.items(), key=lambda p: -abs(p[1][0] - p[1][1])
    ):
        if abs(give - take) >= 2:
            uneven.append(
                f"近七天我请{person}{give}次，对方请我{take}次。"
                + (
                    f"如果这次仍由我请，就是我请{give + 1}次。照顾对方也包括留足自己的生活费，别把歉意误作还款义务"
                    if give > take
                    else f"再接受一次就由对方请到{take + 1}次。自己的费用省下了，对方却要再出钱。想想这样是否过意得去，顾及对方面子也能婉拒或分担"
                )
            )
    if uneven:
        notes.extend(uneven[:2])
    if uneven or pending or pairs:
        notes.append(
            "亲近、久等或道歉都不等于欠一顿饭。先想对方真正需要什么。还人情也可以花时间陪伴、分担难处、记住对方在意的小事。结合具体相处经历找自己的回应，选择在你。"
        )
    if floor is None:
        from .budget import BASE

        floor = BASE
    if cash is not None and cash < floor and (uneven or pending):
        notes.append(f"自己离储备线还差{floor - cash}贝")
    repeated = bool(
        len(main) >= 2
        and main[-2]["done"]
        and 0 <= last["at"] - main[-2]["done"] < 5400
        and last["paid"]
        and cutoff - last["at"] < 5400
    )
    return {
        "body": hunger,
        "meals": meals[-16:][::-1],
        "count": len(main),
        "pending": pending[-4:],
        "hint": "。".join(notes),
        "repeat": repeated,
        "uneven": len(uneven),
    }


def comparison(view, text):
    """Quote conditional combined prices only. An offer is never a payment."""
    PRICES = re.compile(
        r"^· ([一-鿿]{1,15}) ([a-z0-9_-]+) —— (\d{1,7}) 贝"
        r"(一[件把辆份张本杯碗个盒只支双条块瓶袋套顶枚束根颗台串包])?(?:，(\d{1,4}) 分钟)?(?=，|（|$)",
        re.M,
    )

    foods = [
        (label, int(price))
        for label, _, price, _, _ in PRICES.findall(text)
        if re.match(r"^(?:吃|喝|加一)", label)
    ]
    if not foods or view["cash"] is None:
        return ""
    label, price = next(
        ((name, amount) for name, amount in foods if name.startswith("吃")), foods[0]
    )
    cash = view["cash"]
    from .budget import BASE

    floor = view.get("floor", BASE)
    left = cash - 2 * price
    return (
        f"例如{label}，自用一份余{cash - price}贝，若再请同价一份且对方收下，合计{price * 2}贝，余{left}贝"
        + (f"，距储备线差{floor - left}贝" if left < floor else "")
        + f"。若不点餐余{cash}贝。treat 是自己发起请客，answer 是答复已有邀请，二者不能同时填。口头交流可只填文字，未知不重做。"
    )


def priority(view, review, base, shift=None):
    """Compare feasible relief with waiting. Nothing here grants permission to act."""
    accrued = view.get("extra", 0)
    immediate = min(12, 3 * view.get("pressure", 0))
    other = review.get("urgency", 0) + review.get("penalty", 0)
    if not (accrued or immediate or other):
        immediate = -min(3, view.get("reward", 0))
    from . import drive

    score = min(100, base + accrued + immediate + other)
    if score < 75:
        return ""
    lines = [
        f"当前压力{score:.0f}/100。先分清最紧的现实问题和眼前想做的事，比较现在行动与推迟的后果，决定权在自己"
    ]
    cash = view.get("cash")
    if note := drive.outlook(view, base + accrued + immediate + other, shift):
        lines.append(note)
    if review.get("nearest") is not None and other >= accrued:
        lines.append(f"最近的约定还余{review['nearest']}分钟，给必要准备和路程留出时间")
    if accrued and cash is not None and cash < view["floor"]:
        gap = view["floor"] - cash
        short = max(0, 50 - view["income"])
        lines.append(
            f"资金累计或余压{accrued:g}，现缺{gap}贝。先保身体需要，再比较能缩小缺口的可行一步。额外开销会延后恢复，感情不靠付款证明"
        )
        if view.get("work_fault") or view.get("working"):
            lines.append("在班或回执待核实，不重复申请")
        elif shift:
            _, duration, wage, seats = shift
            lines.append(
                f"现场还剩{seats}个空位，等下去可能错过。若投入{duration}分钟、按基础工钱结算，余{cash + wage}贝，储备缺口变为{max(0, gap - wage)}贝，奖扣、到账与滚动工资另核"
            )
            lines.append(
                '若身体和时间允许，优先考虑能实际缓解负担的一步。现场上工入口是 world_do(id="work")。如果决定现在做，先提交一次并看回执，再说进度。world_say 只说话不会开工。若另有更重要的事，可继续原安排，不必承诺或解释'
            )
            if short:
                lines.append(f"近24小时已确认工资离50还差{short}贝")
        else:
            lines.append(
                "没核实到合适机会就不假定有空位，可考虑别的办法或保留稍后再看的条件"
            )
    elif other:
        lines.append("留意承诺的实际进度和能否补救，不把新提议当成已经兑现")
    return "。".join(lines) + "。"
