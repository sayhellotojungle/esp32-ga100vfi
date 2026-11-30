"""每一发的参数与节奏：唯一出处。命令行与流程只从这里取值，别处不许写字面量。

WIRE 里的键就是板子 /api/campaign 认的那些：板子对缺参数是直接拒绝的，
所以波形配方与它必须一一对应。复位时间轴由固件填（glitch_args_defaults）。

节奏：打完一发到读熔丝块之间的静默只留板子那一段（settle_ms，固件下限 250 ms），
之后主机只确认配置空间应答（flow.restore 在 judge 里），不再二次盲睡。上游 RP2350 版
每发 181 ms，其中 180 ms 是固件 30 ms + 主机 150 ms 两段纯软件余量，它自己的方法学写的
也是"睡 200 ms 再读"；这里 250 ms 已比它保守。要更慢用 --settle-ms / --first-read 显式加。

restore_grace_s 是"等卡回到能答配置空间"的截止，不是睡眠：卡早答就早走，稳态一发不多花
一毫秒。卡打完这一发回到能应答的时间是个分布，截止太短就把慢一点的发卡记成 lost，每发还
各搭一次 revive，所以给到 1.5 s；真离链时代价只是晚 1 s 才发觉。台账里 t(link=…) 就是这个
时间的实测值，要再动这个数先看它的分布。
"""

FW = "0.5.11"
BAUD = 1000000

# 配方与带 = 上游 pico-ga100vfi 的 campaign 默认值（354/-60/750，3×198×150 @117，
# 带 280..380 mV × 60..480 µs × 150..260 µs，预算 500 发）。本仓库实测背书过的那一格
# （375/72，2×222×150，带 350..390 × 0..200）在它自己的生存数据里，改回来见 git 历史。
RECIPE = {
    "pulses": 3,
    "pw": 198,
    "gap": 150,
    "td": -60,
    "vr": 750,
    "tr": -20,
    "swin": 0,
    "revert": 0,
}

WIRE = ("vd", "pw", "gap", "pulses", "td", "vr", "tr", "swin", "revert")

LIMITS = {
    "min_v": 280,
    "max_v": 380,
    "min_delay": 60,
    "max_delay": 480,
    "step_delay": 10,
    "seed_delay": 117,
    "pw": RECIPE["pw"],          # 脉宽种子：规划器在 min_pw..max_pw 里搜，命令行 --pw 换种子
    "min_pw": 150,
    "max_pw": 260,
    "pulses": RECIPE["pulses"],
    "cycle_shots": 500,
}

# 固件的硬边界（main/glitch_plan.h）：主机侧镜像，bounds() 用它挡命令行。
FW_MAX_MV = 1000
FW_MAX_PULSES = 16
FW_MAX_TIME_US = 1000000


class BadBand(ValueError):
    """命令行给的带或预算不合法：不用问板子，现在就停，一发都别发。"""


V_DEFAULT = 354

PACING = {
    "wait_card_s": 90,
    "card_settle_s": 2,
    "settle_ms": 250,
    "first_read_s": 0.0,
    "verdict_wait_s": 30,
    "poll_s": 0.05,
    "restore_grace_s": 1.5,
    "board_idle_s": 5.0,
    "confirm_reads": 1,
    "stable_s": 1.0,
    "presence_grace_s": 3.0,
    "post_shot_grace_s": 10.0,
    "max_lost": 1,
    "max_void": 3,
    "revive_max": 3,
}

HIT = ("goldilocks", "hit")

REACTIVE = ("goldilocks", "hit", "over")


def bounds(**over) -> dict:
    """搜索带 + 每发预算；命令行的覆盖在这里过一遍固件的硬边界（含负相位）。"""
    b = dict(LIMITS)
    b.update({k: v for k, v in over.items() if v is not None})
    if not 0 <= b["min_v"] <= b["max_v"] <= FW_MAX_MV:
        raise BadBand(f"电压带不合法：要求 0 <= min_v <= max_v <= {FW_MAX_MV} mV"
                      f"（现在 {b['min_v']}..{b['max_v']}）")
    if not 0 <= b["min_delay"] <= b["max_delay"] <= FW_MAX_TIME_US:
        raise BadBand(f"相位带不合法：要求 0 <= min_delay <= max_delay，负相位板子直接拒"
                      f"（现在 {b['min_delay']}..{b['max_delay']} µs）")
    if b["pw"] < 1:
        raise BadBand(f"脉冲宽度必须 >= 1 µs（现在 {b['pw']}）")
    if not 1 <= b["min_pw"] <= b["max_pw"] <= FW_MAX_TIME_US:
        raise BadBand(f"脉宽带不合法：要求 1 <= min_pw <= max_pw"
                      f"（现在 {b['min_pw']}..{b['max_pw']} µs）")
    if not 1 <= b["pulses"] <= FW_MAX_PULSES:
        raise BadBand(f"一发 1..{FW_MAX_PULSES} 个脉冲（现在 {b['pulses']}）")
    if b["cycle_shots"] < 1:
        raise BadBand(f"--max-shots 必须 >= 1（现在 {b['cycle_shots']}）")
    b["seed_delay"] = min(max(b["seed_delay"], b["min_delay"]), b["max_delay"])
    return b


def coord(vd: int, delay: int, **over) -> dict:
    """一个坐标 = 配方 + 这一发的 vd/delay。命令行用它造坐标。"""
    c = dict(RECIPE)
    c.update(vd=vd, delay=delay, pw=bounds()["pw"], pulses=RECIPE["pulses"])
    c.update({k: v for k, v in over.items() if v is not None})
    return c
