"""Read-only projections for the dashboard and the next decision."""

from . import bridge


def experience(db, now, peer):
    """Compare verified recent outcomes. Never interpret a missing response as a loss."""
    rows = db.execute(
        """SELECT l.status, count(*) FROM life l JOIN agreement_info a ON a.id=l.id
        WHERE l.kind IN ('约定','串门约定') AND (?=0 OR l.kind='串门约定')
        AND (l.status='完成' AND json_extract(a.info,'$.settled') BETWEEN ? AND ?
        OR l.status='失约' AND l.id IN (SELECT id FROM breaches WHERE stamp BETWEEN ? AND ?))
        GROUP BY l.status""",
        (int(peer), now - 30 * 86400, now, now - 30 * 86400, now),
    ).fetchall()
    return dict(rows)


def describe(v, review, *, peer=False):
    """Separate observation, hypothetical future, and lessons from settled evidence."""
    cash = v.get("cash")
    pressure = (
        v["extra"] + review["penalty"] + review["urgency"] + min(12, 3 * v["pressure"])
    )
    risks = []
    lessons = []
    forecast = ""
    if cash is not None:
        if cash < v["floor"]:
            risks.append(f"距基本储备还差{v['shortfall']}贝，临时有需要时可调动的钱少")
        elif v["free"] < 0:
            risks.append(f"基本储备已够，距离当前规划还差{-v['free']}贝")
        if v["spent"]:
            net = cash - v["spent"]
            forecast = (
                f"现有{cash}贝。假设未来24小时重复已见的{v['spent']}贝支出且没有收入，"
                + (f"会剩{net}贝" if net >= 0 else f"还缺{-net}贝才能支付")
                + "。若另有100贝低保到账，"
                + (f"会剩{net + 100}贝" if net >= -100 else f"仍差{-net - 100}贝")
                + "。仅推演，未记账。"
            )
        if v["earnings"] and v["free"] < 0:
            minutes = (-v["free"] * v["work_minutes"] + v["earnings"] - 1) // v[
                "earnings"
            ]
            lessons.append(
                f"按自己近7天结算的{v['work_minutes']}分钟、{v['earnings']}贝工钱，补齐规划差额约合{minutes}分钟劳动，机会与报酬可能不同"
            )
    if cash is not None and v.get("recovery") and cash >= v["floor"]:
        risks.append("储备刚恢复，过去的紧张正逐渐缓解")
    if v.get("body_load"):
        risks.append("身体不舒服，体力也有成本")
    if review["count"]:
        risks.append(f"有{review['count']}项失约尚未补救，心情缓过来后现实影响仍在")
    if review["nearest"] is not None and review["nearest"] <= 180:
        risks.append(f"最近期限只剩{review['nearest']}分钟，路程和等待会挤占余量")
    if v["extra"] and cash is not None and cash < v["floor"]:
        risks.append("缺口持续了一段时间")
    if review.get("nearest") is not None and review["nearest"] <= 180:
        room = review["nearest"] - 30
        forecast += (
            " 若再等30分钟，最近期限"
            + (f"还剩{room}分钟" if room > 0 else "将到达或已超过")
            + "，尚未扣除执行所需时间。"
        )
    if v["income"] > 0 and not peer:
        lessons.append(
            f"过去24小时自己的劳动已经带来{v['income']}贝，"
            + (
                f"比同期已知支出多{v['income'] - v['spent']}贝"
                if v["income"] >= v["spent"]
                else f"与已知支出还差{v['spent'] - v['income']}贝"
            )
            + "，低保另算"
        )
    total, missed = v.get("shifts_seen", (0, 0))
    if total >= 2:
        lessons.append(
            f"近7天{total}班有{missed}班漏单，"
            + (
                "并行安排可能分散精力，过去的原因未必适用于这次"
                if missed
                else "这些班次都处理完了，过去留出的时间可作参照"
            )
        )
    repetitions = [
        f"{name}×{n}笔合计{v['bought_cost'][name]}贝"
        for name, n in v.get("purchases", {}).items()
        if n > 1 and v["bought_cost"][name] >= v["floor"] / 20
    ]
    if repetitions:
        lessons.append(
            "近7天同名购入多次（"
            + "、".join(repetitions[:3])
            + "），消耗或送出也可能合理，添置耐用品时现有库存比购买印象更可靠"
        )
    closed = review.get("outcomes", {})
    if closed.get("完成"):
        lessons.append(
            f"近30天有{closed['完成']}项靠实际结果兑现，曾经有办法把计划变成结果"
        )
    if closed.get("失约", 0) >= 2:
        lessons.insert(
            0,
            f"近30天仍有{closed['失约']}项失约，重新估计所需时间比照搬上次的预期更可靠",
        )
    feeling = (
        "余地很少，几件事可能相互挤压"
        if pressure >= 60
        else "负担持续占着心思，拖延的代价明显"
        if pressure >= 35
        else "有些不踏实，选择的余地在变小"
        if pressure >= 20
        else "有所挂念，仍有调整空间"
        if pressure >= 8
        else "略有牵挂"
        if pressure
        else "眼下还有余地"
        if cash is not None
        else ""
    )
    if (
        cash is not None
        and v.get("recovery")
        and cash >= v["floor"]
        and v["free"] >= 0
        and not review["count"]
    ):
        feeling = "之前的紧张在松动，手头渐渐有了余地"
    if not risks and not pressure and v.get("reward"):
        feeling = "努力已有回报，心里多了些底气"
    return {
        "feeling": feeling,
        "reason": "；".join(risks[:5]),
        "forecast": forecast,
        "lessons": lessons,
        "load": round(pressure, 1),
    }


def recovery(db, key, now, last, spend, idle, cash, *, net=None, floor=None):
    """Carry a bounded residual only during stable, observed financial recovery."""
    tag = "relief:" + key
    previous = bridge.read(db, tag)
    remaining = previous.get("points", 0)
    if floor is None:
        from .budget import BASE

        floor = BASE
    if cash >= floor:
        if net > 0 if net is not None else spend >= 3600 or idle >= 3600:
            remaining = max(
                remaining,
                min(
                    12,
                    (net if net is not None else spend // 3600 * 2 + idle // 3600 * 3)
                    / 2,
                ),
            )
        elif 0 < now - last <= 240:
            remaining = max(0, remaining - (now - last) / 1200)
    if remaining != previous.get("points", 0):
        bridge.put(db, tag, {"points": remaining})
