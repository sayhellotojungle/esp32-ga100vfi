"""每次触发的参数与节奏：唯一出处。命令行与流程只从这里取值，别处不许写字面量。

WIRE 里的键就是板子 /api/campaign 认的那些：板子对缺参数是直接拒绝的，
所以波形配方与它必须一一对应。复位时间轴由固件填（glitch_args_defaults）。

搜索默认整带均匀散布（strategy="scatter"）：命中是逐次独立的小概率事件，"这个坐标打了
几次都没反应"不构成"这一带不行"的证据，所以带内收窄（边界探索、夹逼）取样的是一条
不承载信息的轴。默认带就是那条能反复用的命令的带：整带均匀散布，只要求不越出安全带。
带内收窄（adaptive 规划器）留着，`--strategy adaptive` 才用。

节奏：打完一次到读熔丝块之间的静默只留板子那一段（settle_ms，固件下限 250 ms），
之后主机只确认配置空间应答（flow.restore 在 judge 里），不再二次盲睡。上游 RP2350 版
每次 181 ms，其中 180 ms 是固件 30 ms + 主机 150 ms 两段纯软件余量，它自己的方法学写的
也是"睡 200 ms 再读"；这里 250 ms 已比它保守。要更慢用 --settle-ms / --first-read 显式加。

restore_grace_s 是"等卡回到能答配置空间"的截止，不是睡眠：卡早答就早走，稳态一次不多等
一毫秒。卡打完这一次回到能应答的时间是个分布，截止太短就把慢一点的卡记成 lost，每次还
各搭一次 revive，所以给到 1.5 s；真离链时代价只是晚 1 s 才发觉。台账里 t(link=…) 就是这个
时间的实测值，要再动这个数先看它的分布。

自愈（recover/dead_s）：卡离链、熔丝控制器毒态（0xBADFxxxx / device id 0x2080）、窗口内
宏停摆，都只是"这一次没读到"，不是"这条命令该结束"。流程一轮一轮地恢复（按住 PEX_RST 再
释放，只读配置空间确认），直到判决机累计 dead_s 秒读不回设备才退出。判据是"能否读回
设备"，不是"是否出现过毒态"：毒态经复位回到 10de:20c2 即继续搜索。
"""

FW = "0.5.11"
BAUD = 1000000

# 配方 = 一次触发里几个什么样的脉冲（上游 pico-ga100vfi 的 3×198×150 @117，vr=750）。
# 它是配方、不带坐标；vd/delay 是每卡要寻的东西，见 LIMITS 与 strategy。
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

# 默认带 = 推荐的那一条命令的带：`ga100vfi search` 就该等于
#   ga100vfi search --pulses 3 --pw 198 --min-v 280 --max-v 380 \
#                   --min-delay 10 --max-delay 480 --max-shots 1000
# 只要卡不死机，这一套参数可以一直反复用；带越宽，每一次越不需要上一次的结论。
LIMITS = {
    "min_v": 280,
    "max_v": 380,
    "min_delay": 10,
    "max_delay": 480,
    "step_delay": 10,          # 散布的相位格点；10 µs 比 latch 窗粗、比整张网格细
    "seed_delay": 117,         # 上游那个坐标：shot 的默认相位，也是 adaptive 的种子
    "pw": RECIPE["pw"],        # 脉宽种子：命令行 --pw 换种子并把它钉住
    "min_pw": RECIPE["pw"],    # 脉宽带默认收成一条线：想让它换脉宽就显式给 --min-pw/--max-pw
    "max_pw": RECIPE["pw"],
    "pulses": RECIPE["pulses"],
    "cycle_shots": 1000,       # 一个电源周期里的次数上限（打满即退出）
    "strategy": "scatter",     # scatter=整带均匀散布（默认）；adaptive=带内收窄，同样的带要多打几次
}

STRATEGIES = ("scatter", "adaptive")

# 固件的硬边界（main/glitch_plan.h）：主机侧镜像，bounds() 用它挡命令行。
FW_MAX_MV = 1000
FW_MAX_PULSES = 16
FW_MAX_TIME_US = 1000000


class BadBand(ValueError):
    """命令行给的带或次数上限不合法：不用问板子，现在就停，一次都别打。"""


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
    # 自愈的时限与档位：判据是"判决机读不回设备的累计时长"，与出现几次毒态无关。
    "recover": True,
    "dead_s": 180,             # 累计读不回设备的上限：到点认定无法恢复，退出并提示断电
    "recover_hold_s": 2,       # 第一轮按住 PEX_RST 几秒
    "recover_hold_max_s": 5,   # 越按越狠：毒态要 5 s 才清得掉
    "recover_wait_s": 6,       # 每轮按完等回链的截止（截止不是睡眠，回来就早走）
    "revive_max": 3,           # 一轮里按几次复位（每次都给 recover_wait_s 的截止）
    "max_void": 3,
    "max_lost": 8,             # 连续 lost（每次之间自愈都成功）：每次都使卡短暂离链，不是概率问题
}

HIT = ("goldilocks", "hit")


def bounds(**over) -> dict:
    """搜索带 + 次数上限；命令行的覆盖在这里过一遍固件的硬边界（含负相位）。"""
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
    if over.get("pw") is not None and over.get("min_pw") is None and over.get("max_pw") is None:
        # 只给 --pw 就是把脉宽钉住：没显式给脉宽带，规划器不许偷偷替你换脉宽。
        b["min_pw"] = b["max_pw"] = b["pw"]
    if not 1 <= b["min_pw"] <= b["max_pw"] <= FW_MAX_TIME_US:
        raise BadBand(f"脉宽带不合法：要求 1 <= min_pw <= max_pw"
                      f"（现在 {b['min_pw']}..{b['max_pw']} µs）")
    if not 1 <= b["pulses"] <= FW_MAX_PULSES:
        raise BadBand(f"一次触发 1..{FW_MAX_PULSES} 个脉冲（现在 {b['pulses']}）")
    if b["cycle_shots"] < 1:
        raise BadBand(f"--max-shots 必须 >= 1（现在 {b['cycle_shots']}）")
    if b["strategy"] not in STRATEGIES:
        raise BadBand(f"策略只有 {'/'.join(STRATEGIES)}（现在 {b['strategy']}）")
    b["seed_delay"] = min(max(b["seed_delay"], b["min_delay"]), b["max_delay"])
    return b


def coord(vd: int, delay: int, **over) -> dict:
    """一个坐标 = 配方 + 这一次的 vd/delay。命令行用它造坐标。"""
    c = dict(RECIPE)
    c.update(vd=vd, delay=delay, pw=bounds()["pw"], pulses=RECIPE["pulses"])
    c.update({k: v for k, v in over.items() if v is not None})
    return c
