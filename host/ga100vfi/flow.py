"""核心自动化流程：闸门 → 开火 → 判决 → 记账。一发一条记录，命中即停手。

红线在这里的落点：
  * 判决只由插着卡的主机给出；FUSECTRL 非 IDLE 立即停，不再读第二次 BAR0。
  * 每次开 BAR0 之前先看配置空间答不答 10de（bar0.py 的闸门）。
  * 反应（DSOV 离开健康值 / over / hit / goldilocks）= 当发停手，不补发。

同一坐标连打几发时走一次战役（burst）：板子自己走第 2..N 发，判决仍逐发交回，
所以逐发判据一条不少，省的只是战役建立与 HTTP 往返。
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

# 台账里 t(...) 的分段顺序：等判决窗口 → 等卡回链 → 读判据 → 交回判决 → 这一发总时长
TIMING = ("await", "link", "read", "post", "total")


def now() -> str:
    """台账时间戳，毫秒：算逐发间隔要用它减 t(total) 才知道主机自己占了多少。"""
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


class Stop(RuntimeError):
    """闸门或红线要求停手：消息里写清了下一步做什么。"""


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


def wait_card(board: Board, bdf: str, timeout: float) -> None:
    """等卡回到 PCIe：判据是配置空间应答，中途只请板子按一次 PEX_RST（rescan 挂死过整机）。"""
    t0 = time.monotonic()
    nudged = False
    while time.monotonic() - t0 < timeout:
        if on_bus(bdf):
            return
        if not nudged and time.monotonic() - t0 > timeout / 2:
            nudged = True
            print("     配置空间不应答 → 请板子按住 PEX_RST 2 s 再释放")
            board.reset(2)
        time.sleep(1)
    raise Stop(f"{bdf} 在 {timeout:.0f}s 内没回到 PCIe。先分清是叫得回还是叫不回："
               "板子按 PEX_RST 后仍不答 = 整机断电 ≥30 s 再试。")


def preflight(board: Board, bdf: str, fw: str, baud: int, wait_card_s: float) -> dict:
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
        raise Stop(f"板子上还挂着一轮战役（phase={c.get('phase')} "
                   f"awaiting_verdict={bool(c.get('awaiting_verdict'))}）：上一发被打断在判决之前。"
                   "先 `python -m ga100vfi stop` 收掉它，再重跑这条命令。")
    wait_card(board, bdf, wait_card_s)
    if ensure_memory_enable(bdf) is None:
        raise Stop(f"{bdf} 配置空间不可达（卡不在总线上）。")
    ids = config_id(bdf)
    if ids and ids[0] == 0x10DE and ids[1] != HEALTHY_DEVICE_ID:
        raise Stop(f"{bdf} 读作 10de:{ids[1]:#06x}，不是 10de:{HEALTHY_DEVICE_ID:#06x}："
                   "这是熔丝控制器毒化的指纹，禁止再读 BAR0。"
                   "先 `ga100vfi reset --hold 5` 让板子按 PEX_RST，再重判。")
    time.sleep(policy.PACING["card_settle_s"])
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
            raise Stop(f"开火失败，板子答不上来：{exc}")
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

    板子自己走第 2..N 发（省掉每发一次战役建立与两次 HTTP 往返）。命中、反应、
    没打出去、卡离链，任何一种都先 `op=stop` 把这一轮收干净再交回控制权：判决交回之后
    板子是立刻自己打下一发的，不收干净下一轮就开不出来（409）。
    """
    nack0 = _arm(board, coord, cfg, times)
    for shot in range(times):
        r = _one(board, bdf, coord, cfg, nack0)
        yield r
        if shot + 1 == times:
            return
        if r.word in policy.REACTIVE or r.word in ("void", "lost") or "判决未被接收" in r.note:
            board.stop()
            return
        nack0 = int((board.campaign_state() or {}).get("nack") or 0)


def fire(board: Board, bdf: str, coord: dict, cfg: dict) -> Result:
    """一发一战役：只关心这一发的时候用它。"""
    return next(iter(burst(board, bdf, coord, cfg)))


def revive(board: Board, bdf: str, cfg: dict) -> bool:
    """卡离链后最便宜的一下：只按 PEX_RST，不碰电压、不 rescan。"""
    for _ in range(cfg["revive_max"]):
        board.reset(0.2)
        time.sleep(4)
        if on_bus(bdf):
            return True
    return False


def forensics(bdf: str, out_dir: str) -> str:
    """命中当场把「用什么取证、之后用什么」摊开：窗口易失，人不该在这时候翻手册。"""
    d = os.path.join(out_dir, "window")
    rows = os.path.join(d, "rows.txt")
    return "\n".join([
        "     取证（全只读；全表就一遍，CMD_SENSE 由 capture 自己发，收尾顺带复判窗口）：",
        f"       python3 -m ga100vfi window       --bdf {bdf} -o {d}",
        f"       python3 -m ga100vfi fuse capture --bdf {bdf} -o {rows}",
        "     之后（计划要在开窗之前就备好：ffcalc gen → sim=SIMULATION OK → "
        "verify=belongs to card）：",
        f"       python3 -m ga100vfi fuse crosscheck --bdf {bdf} {rows} <plan.json>",
        f"       python3 -m ga100vfi fuse burn       --bdf {bdf} {rows} <plan.json> "
        "--rows <一条>   # 红线 10：先试烧一条并独立重读，再续烧其余",
    ])


def run(board: Board, bdf: str, next_coord, limit: int, cfg: dict, out_dir: str,
        preflight_kw: dict | None = None, revert: bool = False, on_result=None) -> list:
    """主循环。next_coord() 给下一个坐标（dict 或 Burst，None 即收工），on_result(r) 每发一次。"""
    preflight(board, bdf, **(preflight_kw or {}))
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
                        print(f"== 窗口打开（{r.word}）：什么都别再动，先取证 ==")
                        hit = r
                        return results
                    if r.word in policy.REACTIVE:
                        print("== 有反应但未命中：停手，坐标由人挑 ==")
                        return results
                    if r.word == "void":
                        void_streak += 1
                        print(f"     {r.note.split('：')[0]}：不算数据，接着打"
                              f"（连续 {void_streak} 发）")
                        if void_streak >= cfg["max_void"]:
                            raise Stop(f"连续 {void_streak} 发没打出去：{r.note}")
                        continue
                    void_streak = 0
                    if r.word == "lost":
                        lost_streak += 1
                        if lost_streak >= cfg["max_lost"]:
                            if not revive(board, bdf, cfg):
                                raise Stop("卡离链且下拉复位叫不回：整机断电 ≥30 s，"
                                           "上电后重跑同一条命令。")
                            print("     下拉复位，卡已恢复，接着打")
                            lost_streak = 0
                    else:
                        lost_streak = 0
            except FuseControllerStop as exc:
                ledger(Result(coord["vd"], coord["delay"], coord["pw"], coord["pulses"],
                              "lost", "lost", str(exc)))
                raise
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
    """一眼能看懂的体检：板子对不对、卡在不在、熔丝块读得到吗、窗口开没开。

    没绑驱动也没人开 memory decode 的时候 BAR0 就是全 1，所以这里顺手把卡自己的
    COMMAND.MSE 补上（`fuse wake` 那一下）：否则第一次看永远是"读不到"。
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
