"""核心自动化流程：闸门 → 开火 → 判决 → 记账 →（读不回就）自愈。

红线在这里的落点：
  * 判决只由插着卡的主机给出；FUSECTRL 非 IDLE 立即停读，不再读第二次 BAR0。
  * 每次开 BAR0 之前先看配置空间答不答 10de（bar0.py 的闸门）。
  * 命中（hit/goldilocks）= 当发停止开火，不补发。
  * 停火先于交判决：判决一交回板子就打下一发，所以要让这一发是最后一发就先 `op=stop`。

自愈（Recoverer）把"卡离链 / 熔丝控制器毒态 / 窗口内宏停摆"都按**这一发没读到**处理，
不视为"这条命令该结束"：收尾战役 → 按住 PEX_RST 再释放 → 只读配置空间确认它回到 10de:20c2。
判据是"判决机累计多久读不回设备"（cfg["dead_s"]），与出现几次毒态无关：复位后回得来就
继续，无法恢复才退出；退出提示只有一条 —— 整机断电 ≥30 s。

同一坐标连打几发时走一次战役（burst）：板子自己走第 2..N 发，判决仍逐发交回，
所以逐发判据一条不少，节省的只是战役建立与 HTTP 往返。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime

from . import policy
from .adaptive import compass_verdict
from .bar0 import Bar0, Bar0Unavailable, device_ids, ensure_memory_enable, restore
from .board import Board, BoardError
from .classify import (BOARD_WORD, FUSECTRL, UNREADABLE, FuseControllerStop, Verdict,
                       attempt_outcome, classify, require_usable_ctrl)

HEALTHY_DEVICE_ID = 0x20C2
HEALTHY_IDS = (0x10DE, HEALTHY_DEVICE_ID)

# 台账里 t(...) 的分段顺序：等判决窗口 → 等卡回链 → 读判据 → 交回判决 → 这一发总时长
TIMING = ("await", "link", "read", "post", "total")

# 这些判决词意味着"这一发是这一轮的最后一发"：交判决之前先 op=stop，否则板子立刻自己打下一发
TERMINAL = ("void", "lost")


def now() -> str:
    """台账时间戳，毫秒：算逐发间隔要用它减 t(total) 才知道主机自己占了多少。"""
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


class Stop(RuntimeError):
    """闸门或红线要求停止开火：消息里写明下一步做什么。"""


@dataclass
class Result:
    vd: int
    delay: int
    pw: int
    pulses: int
    word: str
    outcome: str = ""
    note: str = ""
    regs: dict = field(default_factory=dict)
    ms: dict = field(default_factory=dict)

    def line(self) -> str:
        """台账一行：时间、坐标、判据寄存器、分段计时、判决词、备注。"""
        parts = [now(), f"vd={self.vd}", f"delay={self.delay}", f"pw={self.pw}",
                 f"p={self.pulses}"]
        parts += [f"{k}=0x{v:08x}" for k, v in sorted(self.regs.items())]
        if self.ms:
            parts.append("t(" + " ".join(f"{k}={self.ms[k]}" for k in TIMING
                                         if k in self.ms) + ")")
        parts.append(f"-> {self.word}")
        return " ".join(parts) + (f"  {self.note}" if self.note else "")


@dataclass
class Burst:
    """规划器/命令行给的"这一发"：同一坐标连打 times 发就走一次战役。"""

    coord: dict
    times: int = 1


def _lap(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def on_bus(bdf: str) -> bool:
    return device_ids(bdf) is not None


def config_id(bdf: str):
    return device_ids(bdf)


def healthy(bdf: str) -> bool:
    """配置空间答 10de:20c2 = 卡活着且熔丝控制器没毒化。不开 BAR0 就能知道。"""
    return config_id(bdf) == HEALTHY_IDS


def _seen(bdf: str) -> str:
    ids = config_id(bdf)
    if ids is None:
        return "不在总线上"
    if ids == HEALTHY_IDS:
        return "10de:20c2"
    if ids[0] == 0x10DE:
        return f"10de:{ids[1]:#06x}（毒态指纹）"
    return f"{ids[0]:#06x}:{ids[1]:#06x}"


class Recoverer:
    """设备读不回时的一轮一轮救援：按住 PEX_RST 再释放，只读配置空间确认。

    预算是**累计读不回设备的时长**（`dead_s`）：每次恢复成功就清零。所以"出现过一次毒态"
    不构成退出理由，"打 200 发每次都短暂离链又恢复"也不构成 —— 只有长时间反复读不回
    设备才算无法恢复，此时需要的是断电 ≥30 s，不是一条新命令。
    """

    def __init__(self, board: Board, bdf: str, cfg: dict):
        self.board, self.bdf, self.cfg = board, bdf, cfg
        self.dead_at: float | None = None
        self.rounds = 0

    def left_s(self) -> float:
        if self.dead_at is None:
            return float(self.cfg["dead_s"])
        return self.dead_at + self.cfg["dead_s"] - time.monotonic()

    def spent(self) -> bool:
        return self.dead_at is not None and self.left_s() <= 0

    def _lost(self) -> None:
        self.dead_at = self.dead_at or time.monotonic()

    def _back(self) -> None:
        self.dead_at, self.rounds = None, 0

    def ensure(self, grace_s: float = 0.0) -> None:
        """要开火了，卡必须先以 10de:20c2 待在总线上；预算花光才 Stop。

        `grace_s` 是纯等待的那一段（刚上电时 link 训练与 POST 本来就要时间）；纯等待
        结束才动复位，因为复位会打断一次本来就要成功的训练。
        """
        if healthy(self.bdf):
            self._back()
            return
        self._lost()
        if grace_s > 0 and self._wait(grace_s):
            return
        if not self.cfg.get("recover", True):
            raise Stop(self._dead("（--no-recover：这一轮没让它自愈）"))
        while not self.spent():
            hold = (self.cfg["recover_hold_s"] if self.rounds < 2
                    else self.cfg["recover_hold_max_s"])
            self.rounds += 1
            print(f"     {_seen(self.bdf)}：读不回设备 → 按住 PEX_RST {hold:g} s 再释放"
                  f"（第 {self.rounds} 轮，剩余预算 {max(0.0, self.left_s()):.0f} s）",
                  flush=True)
            if revive(self.board, self.bdf, dict(self.cfg, recover_hold_s=hold)):
                self._back()
                print("     已恢复（10de:20c2）：继续", flush=True)
                return
        raise Stop(self._dead())

    def _wait(self, grace_s: float) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < grace_s:
            if healthy(self.bdf):
                self._back()
                return True
            time.sleep(1)
        return False

    def _dead(self, why: str = "") -> str:
        return (f"{self.bdf} 在 {self.cfg['dead_s']:.0f} s 里反复读不回设备（现在"
                f"{_seen(self.bdf)}）{why}：这不是坐标问题，别换坐标。整机断电 ≥30 s"
                " 再上电（重启判决机走 POST，拉的是同一根线），然后重跑同一条命令："
                "状态在台账里，发数不重付。")


def revive(board: Board, bdf: str, cfg: dict) -> bool:
    """一次恢复：由板子按住 PEX_RST 再释放，等它回链。不碰电压、不 rescan（rescan 使整机挂死过）。

    只读配置空间：毒态下每一次 BAR0 读都可能把上游挂死，而 device id 足够判它清没清。
    `recover_wait_s` 是截止不是睡眠 —— 卡早回就早走。
    """
    for _ in range(cfg["revive_max"]):
        board.reset(cfg["recover_hold_s"])
        deadline = time.monotonic() + cfg["recover_wait_s"]
        while time.monotonic() < deadline:
            if healthy(bdf):
                return True
            time.sleep(cfg["poll_s"])
    return False


def wait_card(board: Board, bdf: str, timeout: float, rec: Recoverer | None = None) -> None:
    """开火前等卡以 10de:20c2 待在 PCIe 上：判据是配置空间应答。

    `timeout` 是白等窗口（刚上电时它本来就要时间），到点转入自愈。以前那种中途复位一次
    然后继续等满 90 s 的写法，在真离链时只是延后发现问题。
    """
    (rec or Recoverer(board, bdf, dict(policy.PACING))).ensure(timeout)


def preflight(board: Board, bdf: str, fw: str, baud: int, wait_card_s: float,
              cfg: dict | None = None, rec: Recoverer | None = None) -> dict:
    """发前闸门。配置类的不一致一发都不发就停；设备类的问题转入自愈。"""
    cfg = cfg or dict(policy.PACING)
    rec = rec or Recoverer(board, bdf, cfg)
    st = board.status()
    build = str((st.get("net") or {}).get("build", ""))
    if fw != "any" and build.split()[0:1] != [fw]:
        raise Stop(f"板子自报固件 = {build or '<无 build 字段>'}，期望 {fw}。先刷到本次构建再开火"
                   "（python -m ga100vfi flash --board …）；确认无误可加 --expect-fw any。")
    got = int((st.get("board") or {}).get("baud", 0) or 0)
    if baud != 0 and got != baud:
        raise Stop(f"板子实际 I2C 速率 = {got} Hz，期望 {baud} Hz。配方几何按 1 MHz 标定，"
                   "降级速率下每一发的沿宽与配方不可比：查上拉/线长/接线（--expect-baud 0 可放行）。")
    c = st.get("campaign") or {}
    if c.get("running"):
        # 上一发被打断在判决之前：闸门可以自己收尾，不要求先手动执行 stop
        print(f"     上一轮未收尾（phase={c.get('phase')} awaiting_verdict="
              f"{bool(c.get('awaiting_verdict'))}）→ op=stop 收尾", flush=True)
        board.stop()
        _wait_idle(board, cfg)
    wait_card(board, bdf, wait_card_s, rec)
    if ensure_memory_enable(bdf) is None:
        raise Stop(f"{bdf} 配置空间不可达（卡不在总线上）：整机断电 ≥30 s 再上电，"
                   "然后重跑这条命令。")
    time.sleep(cfg["card_settle_s"])
    return st


def _await(board: Board, bdf: str, nack0: int, cfg: dict):
    """等这一发进入待判决。返回 token、None（不用判决的发）或 'absent'。"""
    t0 = time.monotonic()
    absent_since = None
    beat = 0.0
    while time.monotonic() - t0 < cfg["verdict_wait_s"]:
        c = board.campaign_state()
        if time.monotonic() - beat >= 1.0:
            beat = time.monotonic()
            board.heartbeat({"state": "waiting" if c.get("awaiting_verdict") else "firing",
                             "phase": c.get("phase"), "tries": c.get("tries")})
        if c.get("awaiting_verdict") and isinstance(c.get("session"), int) \
                and isinstance(c.get("attempt"), int):
            return c["session"], c["attempt"]
        if int(c.get("nack") or 0) > nack0:
            return None
        if not c.get("running") and time.monotonic() - t0 > 3:
            return None
        if on_bus(bdf):
            absent_since = None
        else:
            absent_since = absent_since or time.monotonic()
            grace = cfg["post_shot_grace_s"] if c.get("running") else cfg["presence_grace_s"]
            if time.monotonic() - absent_since > grace:
                return "absent"
        time.sleep(cfg["poll_s"])
    return "absent"


def read_state(bdf: str, confirm_reads: int = 1, stable_s: float = 1.0) -> Verdict:
    """打开 BAR0 读一次判决。红线 1：先问 FUSECTRL，非 IDLE 直接抛。"""
    with Bar0(bdf) as bar:
        require_usable_ctrl(bar.rd32(FUSECTRL))
        if bar.rd32(0) == UNREADABLE:
            raise Bar0Unavailable("BAR0 读回全 1（窗口没解码或卡已离链）")
        v = classify(bar)
    if confirm_reads >= 2 and v.dsov != 0xFFFFFFFF:
        time.sleep(stable_s)
        with Bar0(bdf) as bar:
            require_usable_ctrl(bar.rd32(FUSECTRL))
            v2 = classify(bar)
        if (v2.dsov == 0) != (v.dsov == 0) or (v2.crc_status == 0x55) != (v.crc_status == 0x55):
            v = v2 if v2.dsov == 0 else v
    return v


def judge(board: Board, bdf: str, token, cfg: dict, coord: dict,
          ms: dict | None = None) -> Result:
    """交回判决。台账词 = 判决词；交回板子的词过 BOARD_WORD（warm 对板子就是 under）。

    读不到的一切形态（config 不答、BAR0 全 1、FUSECTRL 毒态/停摆）都落成 `lost` + 备注：
    毒态不再中断这一轮搜索，它只是"这一发没读到"，交给 Recoverer 处理。从此刻起
    到下一次开 BAR0 之前，判据只有配置空间。

    `ms` 里填三段计时：`link`（等卡回到 PCIe 并补 memory decode）、`read`（开 BAR0 读判据）、
    `post`（交回判决）。分段记下来才知道每一发的时间到底花在哪一段。
    """
    ms = ms if ms is not None else {}
    session, attempt = token
    time.sleep(cfg["first_read_s"])
    word, outcome, regs, note = "lost", "lost", {}, ""
    t0 = time.monotonic()
    try:
        if not restore(bdf, wait_s=cfg["restore_grace_s"], settle_s=0.0):
            raise Bar0Unavailable("等不到配置空间应答")
        ms["link"] = _lap(t0)
        t0 = time.monotonic()
        v = read_state(bdf, cfg["confirm_reads"], cfg["stable_s"])
        word, outcome = attempt_outcome(v, label=True), compass_verdict(v)
        regs = {"DSOV": v.dsov, "CRC": v.crc_status, "PRIV": v.priv_mask}
        ms["read"] = _lap(t0)
    except Bar0Unavailable as exc:
        ms["link"] = _lap(t0)
        note = str(exc)
    except FuseControllerStop as exc:
        ms["link"] = ms.get("link", 0)
        note = f"{str(exc).splitlines()[0]}：不再读 BAR0，由板子执行复位恢复"
    if word in TERMINAL:
        board.stop()                      # 红线 3：停火先于交判决
    t0 = time.monotonic()
    ok = board.verdict(session, attempt, BOARD_WORD.get(word, word))
    ms["post"] = _lap(t0)
    if not ok and not note:
        note = "判决未被接收：板子会按 no-judge 结束这一轮"
    return Result(coord["vd"], coord["delay"], coord["pw"], coord["pulses"],
                  word, outcome, note, regs, ms)


def _arm(board: Board, coord: dict, cfg: dict, times: int) -> int:
    """武装一轮战役：同一坐标连打 times 发，板载推进关掉（batch=0，坐标由我们定）。

    返回当时的 nack 计数，`_await` 用它分辨"这一发没打出去"。上一轮的 `op=stop` 是异步的
    （板子下一拍才真收），所以 409 不算失败：等到它闲下来再开一次。
    """
    nack0 = int((board.campaign_state() or {}).get("nack") or 0)
    params = dict(op="start", batch=0, max=times, step=1, minv=coord["vd"],
                  maxv=coord["vd"], delays=coord["delay"], wait=cfg["settle_ms"], keep=1)
    params.update({k: coord[k] for k in policy.WIRE})
    try:
        reply = board.start(params)
    except BoardError as exc:
        if "409" not in str(exc):
            raise Stop(f"开火失败，板子无应答：{exc}")
        _wait_idle(board, cfg)
        try:
            reply = board.start(params)
        except BoardError as exc2:
            raise Stop(f"板子还在忙，开不出新一轮：{exc2}\n"
                       "     先 `python -m ga100vfi stop`，看 status 里 campaign.running=false 再重跑。")
    if "ERR" in reply or "required" in reply:
        raise Stop(f"开火被板子拒绝：{reply.strip()[:120]}")
    return nack0


def _wait_idle(board: Board, cfg: dict) -> None:
    """等板子把上一轮收掉（`op=stop` 只置一个标志，收由板子下一拍做）。"""
    t0 = time.monotonic()
    while time.monotonic() - t0 < cfg["board_idle_s"]:
        st = board.status()
        if not (st.get("campaign") or {}).get("running") \
                and not (st.get("board") or {}).get("busy"):
            return
        time.sleep(cfg["poll_s"])


def _one(board: Board, bdf: str, coord: dict, cfg: dict, nack0: int) -> Result:
    """战役里的一发：等判决窗口 → 读寄存器 → 交回判决。start 由调用方负责。

    分段计时进台账：`await` 是等板子把这一发打完并给出判决窗口（含固件那 settle_ms），
    其余三段由 judge 填；`total` 到判决被接收为止。
    """
    ms: dict = {}
    t_all = time.monotonic()
    t0 = time.monotonic()
    token = _await(board, bdf, nack0, cfg)
    ms["await"] = _lap(t0)
    if token == "absent":
        board.stop()
        ms["total"] = _lap(t_all)
        return Result(coord["vd"], coord["delay"], coord["pw"], coord["pulses"],
                      "lost", "lost", note="卡不在 PCIe 上（没开 BAR0）", ms=ms)
    if token is None:
        board.stop()
        c = board.campaign_state()
        ms["total"] = _lap(t_all)
        return Result(coord["vd"], coord["delay"], coord["pw"], coord["pulses"], "void",
                      "void", ms=ms,
                      note=f"这一发没打出去（phase={c.get('phase')} nack={c.get('nack')}）："
                           "VRM 锁或无应答；清故障后仍 pwd=0 要断电")
    r = judge(board, bdf, token, cfg, coord, ms)
    ms["total"] = _lap(t_all)
    return r


def burst(board: Board, bdf: str, coord: dict, cfg: dict, times: int = 1):
    """一次战役连打 times 发同一坐标：一次 start，判决逐发交回，红线逐发仍然算。

    板子自己走第 2..N 发（省掉每发一次战役建立与两次 HTTP 往返）。"这一发是这一轮的最后一
    发"的那些情形（命中、没打出去、没读到）在 `_one`/`judge` 里就于交判决之前先 `op=stop`
    了，所以这里交回控制权让 run 重新武装；未收尾时下一轮开不出来（409）。
    """
    nack0 = _arm(board, coord, cfg, times)
    for shot in range(times):
        r = _one(board, bdf, coord, cfg, nack0)
        yield r
        if (shot + 1 == times or r.word in TERMINAL or r.word in policy.HIT
                or "判决未被接收" in r.note):
            return
        nack0 = int((board.campaign_state() or {}).get("nack") or 0)


def fire(board: Board, bdf: str, coord: dict, cfg: dict) -> Result:
    """一发一战役：只关心这一发的时候用它。"""
    return next(iter(burst(board, bdf, coord, cfg)))


def forensics(bdf: str, out_dir: str) -> str:
    """命中当场输出取证与后续命令：命令与路径全部给出，不必此时查手册。"""
    d = os.path.join(out_dir, "window")
    rows = os.path.join(d, "rows.txt")
    return "\n".join([
        "     取证（全只读；全表读一遍，CMD_SENSE 由 capture 自己发，收尾复判窗口）：",
        f"       python3 -m ga100vfi window       --bdf {bdf} -o {d}",
        f"       python3 -m ga100vfi fuse capture --bdf {bdf} -o {rows}",
        "     之后（计划要 ffcalc gen → sim=SIMULATION OK → verify=belongs to card；窗口没有"
        "时间限制，可在开窗之后完成，期间不要碰 PEX_RST 与驱动）：",
        f"       python3 -m ga100vfi fuse crosscheck --bdf {bdf} {rows} <plan.json>",
        f"       python3 -m ga100vfi fuse burn       --bdf {bdf} {rows} <plan.json> "
        "--rows <一条>   # 红线 10：先试烧一条并独立重读，再续烧其余",
    ])


def run(board: Board, bdf: str, next_coord, limit: int, cfg: dict, out_dir: str,
        preflight_kw: dict | None = None, revert: bool = False, on_result=None) -> list:
    """主循环。next_coord() 给下一个坐标（dict 或 Burst，None 即结束），on_result(r) 每发一次。

    退出条件只有三种：发数预算用完 / 命中 / 设备无法恢复（自愈预算花光）。其它异常
    形态一律记入台账并继续。
    """
    rec = Recoverer(board, bdf, cfg)
    preflight(board, bdf, cfg=cfg, rec=rec, **(preflight_kw or {}))
    os.makedirs(out_dir, exist_ok=True)
    tsv = os.path.join(out_dir, "shots.tsv")
    results, lost_streak, void_streak, spent = [], 0, 0, 0
    hit = None

    def ledger(r: Result) -> None:
        results.append(r)
        if on_result:
            on_result(r)
        print(r.line(), flush=True)
        with open(tsv, "a", encoding="utf-8") as f:
            f.write("\t".join(str(x) for x in (r.line(), r.outcome)) + "\n")

    try:
        while spent < limit:
            plan = next_coord()
            if plan is None:
                break
            coord, times = (plan.coord, plan.times) if isinstance(plan, Burst) else (plan, 1)
            try:
                for r in burst(board, bdf, coord, cfg, min(times, limit - spent)):
                    spent += 1
                    ledger(r)
                    if r.word in policy.HIT:
                        print(f"== 窗口打开（{r.word}）：什么都别再打，先取证 ==")
                        hit = r
                        return results
                    if r.word == "void":
                        void_streak += 1
                        print(f"     {r.note.split('：')[0]}：不计入数据，继续"
                              f"（连续 {void_streak} 发）")
                        if void_streak >= cfg["max_void"]:
                            raise Stop(f"连续 {void_streak} 发没打出去：{r.note}")
                        continue
                    void_streak = 0
                    if r.word == "lost":
                        lost_streak += 1
                        rec.ensure()          # 救不回就直接 Stop（消息里只有冷启）
                        if lost_streak >= cfg["max_lost"]:
                            raise Stop(f"连续 {lost_streak} 发每发都把卡打离链（每次都自愈回来了）："
                                       "这也不是坐标问题，先查接线与配方")
                    else:
                        lost_streak = 0
            except FuseControllerStop as exc:
                # judge 之外（战役建立路上）读到毒态：同样是一发 lost + 一轮自愈
                ledger(Result(coord["vd"], coord["delay"], coord["pw"], coord["pulses"],
                              "lost", "lost", str(exc)))
                board.stop()
                rec.ensure()
    finally:
        board.stop()
        if revert:
            board.cmd("w")
        st = board.campaign_state()
        print(f"== 结束：{len(results)} 发（板子 tries={st.get('tries')} phase={st.get('phase')}）"
              f" 证据：{out_dir} ==")
        if hit:
            print(forensics(bdf, out_dir))
    return results


def status(board: Board, bdf: str) -> dict:
    """一次体检：板子版本对不对、卡在不在、熔丝块读得到吗、窗口开没开。

    没绑驱动也没人开 memory decode 的时候 BAR0 就是全 1，所以这里先把卡自己的
    COMMAND.MSE 补上（同 `fuse wake`）：否则第一次查看永远是"读不到"。
    """
    st = board.status()
    out = {"build": (st.get("net") or {}).get("build"), "ip": (st.get("net") or {}).get("ip"),
           "baud": (st.get("board") or {}).get("baud"), "campaign": st.get("campaign")}
    if not on_bus(bdf):
        out["config_id"] = "不在总线上"
        return out
    ids = config_id(bdf)
    out["config_id"] = f"{ids[0]:04x}:{ids[1]:04x}"
    if ids[0] == 0x10DE and ids[1] != HEALTHY_DEVICE_ID:
        out["window"] = f"device id {ids[1]:#06x}：熔丝控制器毒态，禁止开 BAR0"
        return out
    wake = ensure_memory_enable(bdf)
    out["mem_decode"] = ("开不了：配置空间不可达" if wake is None else
                         f"已开（COMMAND={wake['after']:#06x}）" if wake["after"] & 0x0002 else
                         f"开不上：COMMAND 仍是 {wake['after']:#06x}（有人不让写）")
    try:
        out["window"] = read_state(bdf).as_dict()
    except Exception as exc:
        out["window"] = f"读不到：{exc}"
    return out
