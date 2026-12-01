from __future__ import annotations

import argparse
import json
import os
import sys
import time

FUSECTRL = 0x00820000
FUSEADDR = 0x00820004
FUSEDATA = 0x00820008
FUSEWDATA = 0x0082000C
FUSEDEBUG = 0x00820060
PLM_DEBUGCTRL = 0x00820054
FBP_DEFECTIVE_SHADOW = 0x008205CC
BOOT0 = 0x00000000
CRC_STATUS = 0x00820070
EFP_STATUS = 0x00820078
DSOV_STATUS = 0x00820084
SBFE_SHADOW = 0x00821108
WDATA_WR_SECURE = 0x0082048C
PLM_FUSE = 0x008200F4

CMD_READ = 1
CMD_PROGRAM = 2
CMD_SENSE = 3
IDLE_CTRL = 0xE0040000
# FF 池的最后一行是 487（IFF_RECORD 把 IFF 窗口摆在 488..507），少读这一行 ffcalc 就
# 拒绝出计划：它要 222..487 全 266 行才能重放整条链。上一版写的是 486，取证永远差一行。
FF_ROW_MIN, FF_ROW_MAX = 222, 487
ROW_COUNT = 512
# 全表取证只读一遍，复核改成抽样：关掉窗口的是 PEX_RST、加载驱动、热重启这三样，不是读表
# 本身（实测开窗 40 分钟后照样取证），所以没必要为"少花时间"付两遍全表的代价。
# 怀疑 CMD_READ 本身不稳的时候再用 --twice 走第二遍全表。
REVERIFY_ROWS = 32
PROGRAM_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 0.5
# SENSE 要等多久由现场说了算：这张卡上 CMD_SENSE 有时几十毫秒回 IDLE，有时整个相位都不回。
# 写死 2 s 会把"慢"误判成"死"，所以留环境变量（判决机上的窗口脚本给 20）。
SENSE_TIMEOUT_S = float(os.environ.get("GA100VFI_SENSE_TIMEOUT_S", "8"))
DEBUGCTRL_RWL = 1 << 1
RIR_ROWS = 8
RIR_FBP_DEFECTIVE_ROW, RIR_FBP_DEFECTIVE_BIT = 26, 16

def encode(chain: int, block: int, data: int) -> int:
    return (data & 0xFFFF) << 16 | (block & 0x3FF) << 6 | (chain & 0x1F)

def decode(record: int) -> dict:
    if (record >> 5) & 1:
        raise ValueError("not an FF record (IFF bit set): 0x%08x" % record)
    return {"chain": record & 0x1F,
            "block": (record >> 6) & 0x3FF,
            "data": (record >> 16) & 0xFFFF}

def rir_encode(abs_bit: int, value: int) -> int:
    return (abs_bit & 0x3FFF) << 2 | (1 if value else 0) << 1 | 1

def rir_decode(rec: int) -> dict:
    return {"enabled": rec & 1, "value": (rec >> 1) & 1, "abs_bit": (rec >> 2) & 0x3FFF}

def rir_slots(rows: dict) -> dict:
    slots = []
    for row in sorted(int(r) for r in rows):
        value = int(rows[row] if not isinstance(rows[row], str) else int(rows[row], 0))
        for half in (0, 1):
            rec = (value >> 16) if half else (value & 0xFFFF)
            slot = {"slot": row * 2 + half, "macro_row": row, "half": "hi" if half else "lo",
                    "rec": rec, "free": rec == 0, "full": rec == 0xFFFF}
            if rec:
                d = rir_decode(rec)
                slot.update(d)
                slot["main_row"] = d["abs_bit"] >> 5
                slot["main_bit"] = d["abs_bit"] & 31
            slots.append(slot)
    return {"slots": slots,
            "free": [s["slot"] for s in slots if s["free"]],
            "used": [s["slot"] for s in slots if not s["free"]]}

def rir_fix_defective_fbps(mask: int) -> list:
    out = []
    for fbp in range(12):
        if (mask >> fbp) & 1:
            abs_bit = RIR_FBP_DEFECTIVE_ROW * 32 + RIR_FBP_DEFECTIVE_BIT + fbp
            out.append({"fbp": fbp, "abs_bit": abs_bit,
                        "record": "0x%04x" % rir_encode(abs_bit, 0)})
    return out

def rir_report(dump: dict, defective: int | None = None) -> list:
    rows = {int(k): int(v if not isinstance(v, str) else int(v, 0))
            for k, v in (dump.get("rows") or {}).items()}
    info = rir_slots(rows)
    lines = ["卡状态 DSOV=%s CRC=0x%02x  FUSEDEBUG 起点=0x%08x 收尾=%s  PLM@0x%08x=0x%08x"
             % (dump.get("dsov", "?"), dump.get("crc", 0),
                dump.get("fusedebug_before", 0),
                "0x%08x" % dump["fusedebug_after"] if "fusedebug_after" in dump else "未读到",
                PLM_DEBUGCTRL, dump.get("plm_debugctrl", 0))]
    by_row = {}
    for s in info["slots"]:
        by_row.setdefault(s["macro_row"], []).append(s)
    for macro_row in sorted(by_row):
        parts = []
        for s in by_row[macro_row]:
            if s["free"]:
                parts.append("slot%-2d 空" % s["slot"])
            elif s["full"]:
                parts.append("slot%-2d 已用 0xffff（整半字烧满）" % s["slot"])
        else:
                parts.append("slot%-2d 已用 0x%04x 强制%d @row%d:bit%d%s"
                             % (s["slot"], s["rec"], s["value"], s["main_row"], s["main_bit"],
                                "" if s["enabled"] else "（enable=0：占位不生效）"))
        lines.append("   RIR row %d: 0x%08x  %s" % (macro_row, rows[macro_row], "  ".join(parts)))
    if not rows:
        lines.append("   （一行都没读到，见下面 error）")
    lines.append("   空槽 %d / %d%s" % (len(info["free"]), RIR_ROWS * 2,
                                   "（全空）" if not info["used"] else
                                   "；已用槽 " + ",".join(str(s) for s in info["used"])))
    if dump.get("error"):
        lines.append("   [!!] %s" % dump["error"])
    if defective is not None:
        fixes = rir_fix_defective_fbps(defective)
        lines.append("   fbp_defective=0x%03x（判死 FBP %s）。要把某几位从读法上改判成好的，"
                     "一条记录一位：" % (defective, ",".join(str(f["fbp"]) for f in fixes) or "无"))
        for f in fixes:
            lines.append("      FBP%-2d  row%d:bit%-2d  -> 记录 %s（占 1 槽）"
                         % (f["fbp"], RIR_FBP_DEFECTIVE_ROW,
                            RIR_FBP_DEFECTIVE_BIT + f["fbp"], f["record"]))
        need = max(0, len(fixes) - 2)
        free = len(info["free"])
        lines.append("   64→80 GiB 需要恢复 %d 块 = %d 槽，可用空槽 %d ⇒ %s"
                     % (need, need, free,
                        "本来就是 10 块，不需要 RIR" if not need else
                        ("有路（还差『哪几块真是好的』这个判据）" if free >= need else
                         "此路已死：80 GiB 在这张卡上没有熔丝手段")))
    return lines

def replay(rows: dict) -> tuple:
    blocks, holders = {}, {}
    for row in sorted(int(r) for r in rows):
        value = int(rows[row] if not isinstance(rows[row], str)
                    else int(rows[row], 0))
        if not FF_ROW_MIN <= row <= FF_ROW_MAX or value == 0:
            continue
        try:
            d = decode(value)
        except ValueError:
            continue
        blocks[(d["chain"], d["block"])] = d["data"]
        holders[(d["chain"], d["block"])] = row
    return blocks, holders

def crosscheck(snapshot_rows: dict, plan: dict, resumed=(), allow_set=False,
               notes=None) -> list:
    rows = {int(k): int(v, 0) if isinstance(v, str) else int(v)
            for k, v in snapshot_rows.items()}
    resumed = {int(r) for r in resumed}
    notes = notes if notes is not None else []
    problems = []
    burned, seen_cb = {}, {}
    for rec in plan["burn"]:
        row, old, new = int(rec["row"]), int(rec["old"], 16), int(rec["new"], 16)
        record = int(rec["record"], 16)
        tag = f"row {row} ({rec['record']})"
        try:
            d = decode(record)
            if d != {"chain": rec["chain"], "block": rec["block"], "data": new}:
                problems.append(f"{tag}: record decodes to {d}, plan says "
                                f"chain {rec['chain']} block {rec['block']} new {rec['new']}")
        except ValueError as e:
            problems.append(f"{tag}: {e}")
            continue
        if encode(rec["chain"], rec["block"], new) != record:
            problems.append(f"{tag}: re-encode mismatch")
        if new & ~old:
            if allow_set:
                if notes is not None:
                    notes.append(f"{tag}: 置位记录 new & ~old = 0x%04x，操作员显式豁免"
                                 % (new & ~old))
            else:
                problems.append(f"{tag}: clear-only violated (new & ~old = 0x%x)"
                                % (new & ~old))
        if row in resumed:
            if rows.get(row, 0) != record:
                problems.append(f"{tag}: listed as resumed but the snapshot reads "
                                f"0x{rows.get(row, 0):08x}")
        elif rows.get(row, 0) != 0:
            problems.append(f"{tag}: target row not blank in snapshot "
                            f"(reads 0x{rows[row]:08x})")
        cb = (rec["chain"], rec["block"])
        if cb in seen_cb:
            problems.append(f"{tag}: chain.block already used by row {seen_cb[cb]}")
        seen_cb[cb] = row
        burned[row] = record
    blocks, holders = replay(rows)
    for rec in plan["burn"]:
        row = int(rec["row"])
        if row in resumed:
            continue
        cb = (rec["chain"], rec["block"])
        cur = blocks.get(cb)
        if cur != int(rec["old"], 16):
            problems.append(f"row {row}: old={rec['old']} but snapshot replay "
                            f"of chain.block {cb} gives "
                            + ("no record" if cur is None else hex(cur)))
        elif cb in holders and row <= holders[cb]:
            problems.append(f"row {row}: does not override existing record at "
                            f"row {holders[cb]} for chain.block {cb}")
    merged = dict(rows)
    merged.update(burned)
    after, _ = replay(merged)
    for rec in plan["burn"]:
        got = after.get((rec["chain"], rec["block"]))
        if got != int(rec["new"], 16):
            problems.append(f"post-burn replay of chain.block {(rec['chain'], rec['block'])} "
                            f"= {'none' if got is None else hex(got)}, expected {rec['new']}")
    return problems

class FuseError(RuntimeError):
    pass

class FuseMacro:

    def __init__(self, rd, wr, sleep=time.sleep, clock=time.monotonic):
        self.rd, self.wr, self.sleep, self.clock = rd, wr, sleep, clock
        self._wrote_wdata = False
        self._efp_required = True

    @classmethod
    def for_bdf(cls, bdf: str) -> "FuseMacro":
        from .bar0 import Bar0, restore
        if not restore(bdf, wait_s=1.0, settle_s=0.2):
            raise FuseError(f"{bdf}: config space unreachable (0xffffffff)")
        bar = Bar0(bdf)
        return cls(bar.rd32, bar.wr32), bar

    @staticmethod
    def is_idle(ctrl: int) -> bool:
        return ((ctrl >> 16) & 31) == 4 and (ctrl & 3) == 0

    @property
    def poisoned(self) -> bool:
        return (self.rd(FUSECTRL) & 0xFFFF0000) == 0xBADF0000

    def _wait_idle(self, timeout: float) -> bool:
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            ctrl = self.rd(FUSECTRL)
            if self.is_idle(ctrl):
                return True
            if (ctrl & 0xFFFF0000) == 0xBADF0000:
                raise FuseError("fuse controller poisoned (FUSECTRL=0x%08x): "
                                "stop BAR0 reads, cold-boot required" % ctrl)
            self.sleep(0.001)
        return False

    def status(self) -> dict:
        return {"boot0": self.rd(BOOT0), "fusectrl": self.rd(FUSECTRL),
                "fusedebug": self.rd(FUSEDEBUG), "crc": self.rd(CRC_STATUS),
                "efp": self.rd(EFP_STATUS), "dsov": self.rd(DSOV_STATUS),
                "sbfe": self.rd(SBFE_SHADOW), "wdata_wr_secure": self.rd(WDATA_WR_SECURE),
                "plm_fuse": self.rd(PLM_FUSE)}

    def window_ok(self) -> bool:
        st = self.status()
        return (st["boot0"] not in (0, 0xFFFFFFFF)
                and st["crc"] == 0x55 and st["dsov"] == 0
                and self.is_idle(st["fusectrl"]) and st["fusedebug"] == 0)

    def command_port_ok(self, timeout: float = 2.0) -> bool:
        """宏还在不在应答我们的命令 —— 与 `window_ok()` 问的不是一个问题。

        `window_ok()` 问「窗口在不在、权限够不够」，这一条问「宏理不理我们」。窗口完好而宏
        不应答是实测到的状态：窗口内发过一次 `CMD_SENSE` 之后，这张卡的宏会把融合块重新锁上
        （`EFP` 0->1、`SBFE` 0->1、`PLM_FUSE` 回融合值 0xffffff8f），随后 `FUSEADDR` 落不住、
        `FUSECTRL` 恒读 0x00000000。此时 `CMD_PROGRAM` 会被受理但静默不烧，每条等满
        `PROGRAM_TIMEOUT_S` 才报，行纹丝不动。

        不加这道闸门的话，这个状态会被读成两种误判：`FUSECTRL=0` 既不是 IDLE 也不是
        `0xBADFxxxx`，看着像「忙」；而 `read_row` 抛的 "controller not idle" 看着像「窗口没了」。
        两者处置完全不同 —— 前者要冷启，后者要重新开窗 —— 所以分开报。
        """
        deadline = self.clock() + timeout
        ok = False
        while True:
            self.wr(FUSEADDR, FF_ROW_MAX)
            if self.rd(FUSEADDR) == FF_ROW_MAX:
                ok = self.is_idle(self.rd(FUSECTRL))
                break
            if self.clock() >= deadline:
                break
            self.sleep(0.02)
        self.wr(FUSEADDR, 0)
        return ok

    def read_row(self, row: int) -> int:
        if not self._wait_idle(READ_TIMEOUT_S):
            raise FuseError(f"controller not idle before reading row {row}")
        orig = self.rd(FUSEADDR)
        self.wr(FUSEADDR, row)
        if self.rd(FUSEADDR) != row:
            raise FuseError(f"FUSEADDR did not latch row {row}")
        self.wr(FUSECTRL, CMD_READ)
        if not self._wait_idle(READ_TIMEOUT_S):
            raise FuseError(f"CMD_READ timeout at row {row}")
        value = self.rd(FUSEDATA)
        self.wr(FUSEADDR, orig)
        return value

    def capture_rows(self, first: int = 0, last: int = ROW_COUNT - 1) -> dict:
        rows = {}
        for row in range(first, last + 1):
            rows[row] = self.read_row(row)
        return rows

    def rir_dump(self) -> dict:
        before = self.status()
        if (before["fusectrl"] & 0xFFFF0000) == 0xBADF0000:
            raise FuseError("FUSECTRL=0x%08x：poison，别再读 BAR0" % before["fusectrl"])
        if not self.is_idle(before["fusectrl"]):
            raise FuseError("FUSECTRL=0x%08x 不在 IDLE，不动 FUSEDEBUG" % before["fusectrl"])
        if before["fusedebug"] & DEBUGCTRL_RWL:
            raise FuseError("FUSEDEBUG=0x%08x 已经有人开着 RWL，不接手" % before["fusedebug"])
        if before["boot0"] in (0, 0xFFFFFFFF):
            raise FuseError("PMC_BOOT_0=0x%08x：卡没醒/不在总线，读 RIR 没有意义" % before["boot0"])
        out = {"fusedebug_before": before["fusedebug"], "dsov": before["dsov"],
               "crc": before["crc"], "plm_debugctrl": self.rd(PLM_DEBUGCTRL),
               "rows": {}, "error": None}
        dbg0 = before["fusedebug"] & ~DEBUGCTRL_RWL
        self.wr(FUSEDEBUG, dbg0 | DEBUGCTRL_RWL)
        latch = self.rd(FUSEDEBUG)
        if not latch & DEBUGCTRL_RWL:
            self.wr(FUSEDEBUG, dbg0 & ~DEBUGCTRL_RWL)
            out["error"] = ("RWL 没锁上（FUSEDEBUG 读回 0x%08x，PLM=0x%08x）："
                            "RIR 读不到，先 unbind 驱动再来" % (latch, out["plm_debugctrl"]))
            return out
        try:
            for row in range(RIR_ROWS):
                out["rows"][row] = self.read_row(row)
        finally:
            self.wr(FUSEDEBUG, dbg0 & ~DEBUGCTRL_RWL)
            after = self.rd(FUSEDEBUG)
            out["fusedebug_after"] = after
            if after & DEBUGCTRL_RWL:
                out["error"] = ("FUSEDEBUG 没能清回 0（读回 0x%08x）：RWL 还开着，"
                                "立刻冷启（断电 ≥30 s）" % after)
        return out

    def sense(self) -> None:
        """发 `CMD_SENSE`，把 `ENABLE_FUSE_PROGRAM` 唤回融合值 1。

        顺序要求：SENSE 会把 option words 全部重读成融合值，`SBFE_SHADOW` 与
        `WDATA_WR_SECURE` 跟着回 1，所以**放行必须在 SENSE 之后重做一次**；上游那份
        记录里「SENSE 之后 SBFE 回到融合值 1」说的就是这件事。调用方（`capture`/`burn`）
        都是 `sense()` 紧接 `arm()`，顺序反了等于没放行。
        """
        if not self._wait_idle(READ_TIMEOUT_S):
            raise FuseError("not idle before SENSE_CTRL")
        self.wr(FUSECTRL, CMD_SENSE)
        if not self._wait_idle(SENSE_TIMEOUT_S):
            ctrl = self.rd(FUSECTRL)
            detail = ""
            if not self.command_port_ok(timeout=0.5):
                detail = ("；而且宏的命令口已不应答（FUSEADDR 落不住）。这张卡上 "
                          "CMD_SENSE 跑不完就是这个样子：EFP 可能已经翻到 1（融合块确实"
                          "被重新锁上了），但 FSM 不再报 IDLE，之后任何 CMD_PROGRAM 都只是"
                          "静默不烧。出路只有冷启之后重新开窗，别再在这个窗口里补烧；"
                          "重新开窗后若 EFP 已是 1，用 --no-sense 直接 arm+PROGRAM")
            raise FuseError("SENSE_CTRL did not return to IDLE within %.0f s "
                            "(FUSECTRL=0x%08x)%s" % (SENSE_TIMEOUT_S, ctrl, detail))
        if self.rd(DSOV_STATUS) != 0:
            raise FuseError("DSOV is not 0 after SENSE_CTRL: not a usable window")

    def arm(self, efp_required: bool = True) -> None:
        """放行 WDATA 写入口：清 SBFE_SHADOW 与 WDATA_WR_SECURE（PLM 自动全开）。

        efp_required=False 用于「不发 CMD_SENSE」的路径：这张卡上 SENSE 会把 FSM 停在非
        IDLE，而 EFP 是 ENABLE_FUSE_PROGRAM 这个 option word 的镜像 —— 窗口里 option words
        全 0，不发 SENSE 它就读 0。此时 WDATA 有没有真开，由 SBFE_SHADOW==0、
        WDATA_WR_SECURE==0、FUSEWDATA 读回 0 与烧完的逐行回读担保，不靠 EFP。
        """
        self.wr(SBFE_SHADOW, 0)
        self.wr(WDATA_WR_SECURE, 0)
        self._wrote_wdata = False
        self._efp_required = efp_required
        problems = self.armed_problems()
        if problems:
            raise FuseError("armed assertions failed: " + "; ".join(problems))

    def armed_problems(self) -> list:
        st = self.status()
        problems = []
        if st["fusectrl"] != IDLE_CTRL:
            problems.append(f"FUSECTRL=0x{st['fusectrl']:08x} != IDLE")
        if st["fusedebug"] != 0:
            problems.append(f"FUSEDEBUG=0x{st['fusedebug']:08x} != 0")
        if st["crc"] != 0x55:
            problems.append(f"CRC=0x{st['crc']:08x} != 0x55")
        if st["efp"] != 1 and self._efp_required:
            problems.append(f"EFP={st['efp']} != 1")
        if st["dsov"] != 0:
            problems.append(f"DSOV={st['dsov']} != 0")
        if st["sbfe"] != 0:
            problems.append(f"SBFE shadow={st['sbfe']} != 0")
        if st["wdata_wr_secure"] != 0:
            problems.append(f"WDATA_WR_SECURE={st['wdata_wr_secure']} != 0")
        if self.rd(FUSEWDATA) != 0 and not self._wrote_wdata:
            problems.append("FUSEWDATA write port not readable-as-zero")
        return problems

    def burn(self, row: int, record: int, blank_check: bool = True) -> int:
        problems = self.armed_problems()
        if problems:
            raise FuseError("armed assertions failed: " + "; ".join(problems))
        if blank_check and self.read_row(row) != 0:
            raise FuseError(f"target row {row} is not blank; refusing to burn")
        orig = self.rd(FUSEADDR)
        self.wr(FUSEADDR, row)
        if self.rd(FUSEADDR) != row:
            raise FuseError(f"FUSEADDR did not latch row {row}")
        self.wr(FUSEWDATA, record)
        self._wrote_wdata = True
        self.wr(FUSECTRL, CMD_PROGRAM)
        if not self._wait_idle(PROGRAM_TIMEOUT_S):
            raise FuseError(f"PROGRAM at row {row} did not return to IDLE "
                            "(cold-boot; row may or may not have burned — re-read)")
        self.wr(FUSEADDR, orig)
        got = self.read_row(row)
        if got != record:
            raise FuseError(f"row {row} readback 0x{got:08x} != 0x{record:08x}")
        return got

def sample_rows(rows: dict, n: int) -> list:
    """复核抽样的行号：均匀铺开、两端必取 —— 抽样也要覆盖全表，不是只挑开头几行。"""
    keys = sorted(rows)
    if n <= 0 or len(keys) <= n:
        return keys
    step = (len(keys) - 1) / (n - 1)
    return sorted({keys[round(i * step)] for i in range(n)})


def capture(macro, first: int = 0, last: int = ROW_COUNT - 1, *, sense: bool = True,
            reverify: int = REVERIFY_ROWS, twice: bool = False,
            log=print) -> tuple:
    """全表取证：CMD_SENSE → 一遍 CMD_READ → 抽样复核 → 复判窗口。返回 (rows, meta, problems)。

    一遍就够：这份表是烧写的依据，读两遍不提高可信度，只多花一遍时间。可信度由抽样复核
    （默认 32 行）与收尾复判窗口担保：窗口没有时间限制（实测开窗 40 分钟后仍可烧写），
    停摆与毒态会在复判里暴露，那才是这一遍要防的情况。

    CMD_SENSE 必须在读表之前：它把 ENABLE_FUSE_PROGRAM 唤回融合值 1 而 DSOV 保持 0，
    没 SENSE 就读出来的表，和 burn 那一刻看到的不是一回事。收尾再发一次并把 DSOV/CRC
    复判一遍：窗口是不是被这遍取证弄丢的，当场就报，不用等 burn 才发现。

    problems 非空 = 这份表不能当烧写依据（调用方不许落盘）。
    """
    st0 = macro.status()
    if (st0["fusectrl"] & 0xFFFF0000) == 0xBADF0000:
        return {}, {}, ["FUSECTRL=0x%08x：poison，别再读 BAR0（红线 1）" % st0["fusectrl"]]
    if not FuseMacro.is_idle(st0["fusectrl"]):
        if not macro.command_port_ok(timeout=0.5):
            return {}, {}, ["宏的命令口不应答（FUSECTRL=0x%08x、FUSEADDR 落不住）：这个窗口已经"
                            "烧不进去东西了，读回来的也只是上一份快照。冷启（下电或拉 PEX_RST）"
                            "之后重新开窗（红线 2）" % st0["fusectrl"]]
        return {}, {}, ["FUSECTRL=0x%08x 不在 IDLE，一条命令都别发（红线 2）" % st0["fusectrl"]]
    if st0["boot0"] in (0, 0xFFFFFFFF):
        return {}, {}, ["PMC_BOOT_0=0x%08x：卡没醒/不在总线，读表没有意义" % st0["boot0"]]
    if st0["dsov"] != 0:
        return {}, {}, ["DSOV=%s：窗口没开，全表取证读不到东西（先寻坐标）" % st0["dsov"]]

    problems = []
    if sense:
        try:
            macro.sense()
        except FuseError as exc:
            return {}, {}, ["SENSE_CTRL 失败：%s —— 这不是可用窗口，先 `fuse probe` 看差哪一项" % exc]
    st1 = macro.status()
    log("%s之后：EFP %s -> %s  DSOV=%s CRC=0x%02x FUSECTRL=0x%08x"
        % ("CMD_SENSE " if sense else "未发 CMD_SENSE（--no-sense），",
           st0["efp"], st1["efp"], st1["dsov"], st1["crc"], st1["fusectrl"]))
    if sense and st1["efp"] != 1:
        problems.append("CMD_SENSE 之后 ENABLE_FUSE_PROGRAM=%s（要 1；`fuse probe` 看差哪一项）"
                        % st1["efp"])

    rows = macro.capture_rows(first, last)
    check = sample_rows(rows, len(rows) if twice else reverify)
    drift = []
    for row in check:
        again = macro.read_row(row)
        if again != rows[row]:
            drift.append("%d:0x%08x/0x%08x" % (row, rows[row], again))
    if drift:
        problems.append("复核读数不一致（%d/%d 行：%s）：CMD_READ 本身不可信"
                        % (len(drift), len(check), ", ".join(drift[:8])))

    if sense:
        try:
            macro.sense()
        except FuseError as exc:
            problems.append("收尾 CMD_SENSE：%s —— 窗口在这遍取证里丢了" % exc)
    st2 = macro.status()
    log("窗口在这遍取证期间：DSOV %s -> %s  CRC 0x%02x -> 0x%02x  EFP %s -> %s"
        % (st0["dsov"], st2["dsov"], st0["crc"], st2["crc"], st0["efp"], st2["efp"]))
    if st2["dsov"] != 0 or st2["crc"] != 0x55:
        problems.append("取证结束时窗口已经不在了（DSOV=%s CRC=0x%02x）：这一遍读到的留作记录，"
                        "但要烧得重新开窗" % (st2["dsov"], st2["crc"]))
    meta = {"rows": [first, last], "passes": 1, "reverify": len(check), "sense": sense,
            "before": st0, "after": st2}
    return rows, meta, problems


def diff_snapshots(before: dict, after: dict, plan: dict = None,
                   first: int = FF_ROW_MIN, last: int = FF_ROW_MAX) -> dict:
    def norm(d):
        return {int(k): int(v, 0) if isinstance(v, str) else int(v) for k, v in d.items()}

    a, b = norm(before), norm(after)
    keys = set(a) | set(b)
    changed = sorted(r for r in keys if first <= r <= last and a.get(r, 0) != b.get(r, 0))
    out = {"changed": changed, "expected": [], "unexpected": [], "missing": [],
           "mismatch": []}
    if plan is None:
        return out
    want = {int(r["row"]): int(r["record"], 16) for r in plan["burn"]}
    out["expected"] = sorted(r for r in changed if r in want and b.get(r) == want[r])
    out["unexpected"] = sorted(r for r in changed if r not in want)
    out["mismatch"] = sorted(r for r in changed if r in want and b.get(r) != want[r])
    out["missing"] = sorted(r for r in want
                            if r not in changed and b.get(r, 0) != want[r]
                            and a.get(r, 0) != want[r])
    return out

def burn_plan(macro, plan: dict, snapshot_rows: dict, rows=None, log=print,
              allow_set=False, sense: bool = True) -> int:
    wanted = None if not rows else {int(x) for x in rows}
    all_rows = {int(r["row"]): int(r["record"], 16) for r in plan["burn"]}
    if wanted:
        unknown = wanted - set(all_rows)
        if unknown:
            log("REFUSED: rows %s not in plan" % sorted(unknown))
            return 1
    records = [r for r in plan["burn"] if wanted is None or int(r["row"]) in wanted]

    live = {row: macro.read_row(row) for row in sorted(all_rows)}
    resumed = sorted(row for row, rec in all_rows.items() if live[row] == rec)
    foreign = sorted((row, val) for row, val in live.items()
                     if val not in (0, all_rows[row]))
    log("现场回读 %d 行：%d 行已是本计划记录（跳过），%d 行空白"
        % (len(live), len(resumed), len(live) - len(resumed)))
    if foreign:
        for row, val in foreign:
            log("REFUSED: row %d 读回 0x%08x，既不是空白也不是本计划记录 —— "
                "这块 die 的目标行被人动过，先查清再烧" % (row, val))
        return 1

    notes = []
    problems = crosscheck(snapshot_rows, plan, resumed, allow_set=allow_set, notes=notes)
    for n in notes:
        log("NOTE: " + n)
    for p in problems:
        log("FAIL: " + p)
    if problems:
        log("cross-check failed — refusing to burn")
        return 1

    if not macro.window_ok():
        log("no goldilocks window, aborting: %s" % (macro.status(),))
        return 2
    if sense:
        macro.sense()
    else:
        st = macro.status()
        log("跳过 CMD_SENSE：现场判据 CRC=0x%02x DSOV=%s EFP=%s FUSECTRL=0x%08x"
            % (st["crc"], st["dsov"], st["efp"], st["fusectrl"]))
        if st["efp"] != 1:
            # 2026-11-30 实机量出来的：不发 SENSE 时 EFP 读 0（它是 option words 的镜像，
            # 窗口里被归零；EFP_STATUS 是只读的，写 1 读回 0），此时 CMD_PROGRAM 会被受理、
            # 几毫秒回 IDLE、但什么也不烧——烧的是没装载数据的 0，空白行原地不动，一格不消耗。
            # 所以「不发 SENSE 也能烧」不成立，别拿 arm 的断言当担保：FUSEWDATA 本来就恒读 0，
            # 写不进去也是 0。--no-sense 对烧写只有一种情形可用：EFP 已经因为别的原因读 1。
            log("REFUSED: EFP=%s —— 没发 SENSE 就没有 ENABLE_FUSE_PROGRAM，PROGRAM 会被静默忽略"
                "（受理、回 IDLE、不落任何熔丝）。--no-sense 请只用于纯读取证（fuse capture）"
                % st["efp"])
            return 2
    macro.arm(efp_required=sense)
    log("armed; burning %d record(s)..." % len(records))
    for rec in records:
        row = int(rec["row"])
        if row in resumed:
            log("skip row %3d 已是 0x%08x（续烧）" % (row, live[row]))
            continue
        got = macro.burn(row, int(rec["record"], 16))
        log("OK row %3d 0x%08x fields=%s" % (row, got, rec.get("fields")))
    st = macro.status()
    log("post: CRC=0x%x DSOV=%d FUSEDEBUG=0x%x FUSECTRL=0x%08x"
        % (st["crc"], st["dsov"], st["fusedebug"], st["fusectrl"]))
    log("done — cold-boot required for the new FF chain to take effect")
    return 0

def _load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def _load_rows(path: str) -> dict:
    if path.endswith(".json"):
        dump = _load_json(path)
        return {int(k): v for k, v in dump["ff_rows"].items()}
    rows = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                a, b = line.split()
                rows[int(a)] = int(b, 0)
    return rows

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ga100vfi.burn",
                                 description="GA100 fuse macro burn tool (see README)")
    ap.add_argument("--bdf", default="0000:01:00.0")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="print fuse-controller status (read-only)")
    p_probe = sub.add_parser(
        "probe", help="命中窗口【能不能烧】：SENSE_CTRL + 影子放行 + 七项断言；一行都不烧")
    p_probe.add_argument("--no-sense", action="store_true",
                         help="只读断言，不发 SENSE_CTRL（默认发：ENABLE_FUSE_PROGRAM 只有它能唤回）")
    p_cap = sub.add_parser(
        "capture", help="全表取证（读表前 CMD_SENSE + 一遍 CMD_READ + 抽样复核，只读）")
    p_cap.add_argument("-o", "--out", required=True, help="rows.txt or ffcalc dump json")
    p_cap.add_argument("--first", type=int, default=0, help="起始行（默认 0：全表）")
    p_cap.add_argument("--last", type=int, default=ROW_COUNT - 1,
                       help="结束行（默认 %d：FF 池 222..487 之外的行也一并留证据）" % (ROW_COUNT - 1))
    p_cap.add_argument("--no-sense", action="store_true",
                       help="不发 CMD_SENSE（默认发两次：读表前唤回 ENABLE_FUSE_PROGRAM，"
                            "收尾证明窗口没被这遍取证弄丢）")
    p_cap.add_argument("--reverify", type=int, default=REVERIFY_ROWS,
                       help="抽样复核的行数（默认 %d；0 = 不复核）" % REVERIFY_ROWS)
    p_cap.add_argument("--twice", action="store_true",
                       help="复核改成再读一遍全表：窗口多暴露一倍时间，怀疑 CMD_READ 时才用")

    p_cc = sub.add_parser("crosscheck",
                          help="offline plan cross-check + live blank-row re-read")
    p_cc.add_argument("snapshot", help="rows.txt or ffcalc dump json")
    p_cc.add_argument("plan", help="burn plan json")
    p_cc.add_argument("--no-live", action="store_true",
                      help="skip re-reading target rows live")
    p_cc.add_argument("--allow-set", action="store_true",
                      help="豁免 clear-only（退回/undo 类计划必然是置位记录）；逐条打 NOTE")

    p_burn = sub.add_parser("burn", help="sense, arm, burn plan rows, verify")
    p_burn.add_argument("snapshot", help="rows.txt or dump json (cross-check source)")
    p_burn.add_argument("plan", help="burn plan json")
    p_burn.add_argument("--rows", help="comma-separated row subset (e.g. test row first)")
    p_burn.add_argument("--yes", action="store_true", help="skip interactive confirm")
    p_burn.add_argument("--allow-set", action="store_true",
                        help="同 crosscheck：豁免 clear-only，把置位记录逐条记进日志")
    p_burn.add_argument("--no-sense", action="store_true",
                        help="不发 CMD_SENSE：这张卡上 SENSE 会把 FSM 停在非 IDLE（宏停摆，要 PEX_RST "
                             "才活）。此时改以 EFP==1 + arm 的七项断言为放行判据，EFP 不为 1 直接拒烧")

    p_diff = sub.add_parser("diffrows",
                            help="offline: two FF snapshots vs the plan (only planned rows?)")
    p_diff.add_argument("before", help="snapshot before the burn (rows.txt or dump json)")
    p_diff.add_argument("after", help="snapshot after the burn / after cold boot")
    p_diff.add_argument("--plan", help="burn plan json; without it only the delta is shown")

    sub.add_parser("wake", help="set Memory Space Enable so BAR0 stops reading all-ones")

    p_rir = sub.add_parser("rir", help="read the 8-row RIR macro (RWL read gate, restored)")
    p_rir.add_argument("-o", "--out", help="also dump the raw result as json")
    p_rir.add_argument("--defective", help="fbp_defective 影子值（如 0x2d），用来出槽位判据")
    p_rir.add_argument("--no-shadow", action="store_true",
                       help="不读 BAR0 的 fbp_defective 影子（默认读，用来自动出判据）")

    # 碰卡的子命令也能自带 --bdf（SUPPRESS：不写就沿用顶层那份）：命中当场抄给人的命令里
    # 带着 BDF，操作者就不用回头翻环境。diffrows 是离线的，不加。
    for name in ("status", "probe", "capture", "crosscheck", "burn", "wake", "rir"):
        sub.choices[name].add_argument("--bdf", default=argparse.SUPPRESS,
                                       help="目标卡 PCIe BDF")

    args = ap.parse_args(argv)

    if args.cmd == "rir":
        macro, bar = FuseMacro.for_bdf(args.bdf)
        dump, defective, ctrl = {}, None, None
        try:
            dump = macro.rir_dump()
            ctrl = macro.rd(FUSECTRL)
            if not args.no_shadow and args.defective is None \
                    and (ctrl & 0xFFFF0000) != 0xBADF0000:
                defective = macro.rd(FBP_DEFECTIVE_SHADOW) & 0xFFF
        except FuseError as exc:
            print("[!!] %s" % exc)
            return 3
        finally:
            bar.close()
        if args.defective is not None:
            defective = int(args.defective, 0)
        for line in rir_report(dump, defective):
            print(line)
        print("   收尾 FUSECTRL=%s（%s）" % (
            "?" if ctrl is None else "0x%08x" % ctrl,
            "IDLE" if ctrl is not None and FuseMacro.is_idle(ctrl) else "非 IDLE：见 §5 红线 1"))
        if args.out:
            dump["fusectrl_end"] = ctrl
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(dump, f, indent=1, sort_keys=True)
            print("raw ->", args.out)
        return 1 if dump.get("error") else 0

    if args.cmd == "capture":
        macro, bar = FuseMacro.for_bdf(args.bdf)
        try:
            rows, meta, problems = capture(macro, args.first, args.last,
                                           sense=not args.no_sense,
                                           reverify=args.reverify, twice=args.twice)
        finally:
            bar.close()
        for p in problems:
            print("[!!] %s" % p)
        if problems:
            print("快照没落盘：%d 项不过，这份表不能当烧写依据" % len(problems))
            return 1
        meta["bdf"] = args.bdf
        with open(args.out, "w", encoding="utf-8") as f:
            if args.out.endswith(".json"):
                json.dump({"ff_rows": {str(k): v for k, v in rows.items()},
                           "bdf": args.bdf, "capture": meta,
                           "source": "ga100vfi.burn"}, f, indent=1)
            else:
                # 快照得自己说清是哪张卡、哪个窗口、一致性是怎么查的：这份文件是烧写的依据
                b, z = meta["before"], meta["after"]
                f.write("# ga100vfi fuse capture %s rows %d..%d：一遍 CMD_READ + %d 行抽样复核"
                        "（逐字节一致）\n"
                        % (args.bdf, meta["rows"][0], meta["rows"][1], meta["reverify"]))
                f.write("# CMD_SENSE %s：窗口 DSOV %s->%s CRC 0x%02x->0x%02x EFP %s->%s\n"
                        % ("前置 + 收尾" if meta["sense"] else "未发（--no-sense）",
                           b["dsov"], z["dsov"], b["crc"], z["crc"], b["efp"], z["efp"]))
                for row in sorted(rows):
                    f.write("%d 0x%08x\n" % (row, rows[row]))
        print("captured %d rows（全表一遍 + %d 行复核，窗口全程 DSOV=0 CRC=0x55）-> %s"
              % (len(rows), meta["reverify"], args.out))
        return 0

    if args.cmd == "crosscheck":
        rows = _load_rows(args.snapshot)
        plan = _load_json(args.plan)
        notes = []
        problems = crosscheck(rows, plan, allow_set=args.allow_set, notes=notes)
        if not args.no_live:
            macro, bar = FuseMacro.for_bdf(args.bdf)
            try:
                for rec in plan["burn"]:
                    live = macro.read_row(int(rec["row"]))
                    if live != 0:
                        problems.append(f"row {rec['row']}: live re-read is "
                                        f"0x{live:08x}, not blank")
            finally:
                bar.close()
        for p in problems:
            print("FAIL:", p)
        for n in notes:
            print("NOTE:", n)
        print("%s: plan cross-checks (%d records, %d problems%s)"
              % ("OK" if not problems else "REFUSED", len(plan["burn"]), len(problems),
                 "，%d 条置位豁免" % len(notes) if notes else ""))
        return 1 if problems else 0

    if args.cmd == "status":
        macro, bar = FuseMacro.for_bdf(args.bdf)
        try:
            st = macro.status()
            for k, v in st.items():
                print(f"{k:18s} 0x{v:08x}")
            print("goldilocks window:", "OPEN" if macro.window_ok() else "closed")
        finally:
            bar.close()
        return 0

    if args.cmd == "probe":
        macro, bar = FuseMacro.for_bdf(args.bdf)
        try:
            st0 = macro.status()
            print("起点：DSOV=%s CRC=0x%08x EFP=%s FUSECTRL=0x%08x"
                  % (st0["dsov"], st0["crc"], st0["efp"], st0["fusectrl"]))
            if st0["dsov"] != 0:
                print("结论：不可烧 —— DSOV != 0，窗口本身就没开（这不是取证失败）")
                return 3
            if not args.no_sense:
                try:
                    macro.sense()
                except FuseError as exc:
                    print("结论：不可烧 —— SENSE_CTRL 之后 %s" % exc)
                    return 2
                st1 = macro.status()
                print("SENSE_CTRL 之后：DSOV=%s CRC=0x%08x EFP=%s（EFP %s -> %s）"
                      % (st1["dsov"], st1["crc"], st1["efp"], st0["efp"], st1["efp"]))
            macro.wr(SBFE_SHADOW, 0)
            macro.wr(WDATA_WR_SECURE, 0)
            problems = macro.armed_problems()
            for p in problems:
                print("FAIL:", p)
            print("结论：%s（%d 项断言不过；burn 走的是同一套，所以这里过了就是真能烧）"
                  % ("可烧" if not problems else "不可烧", len(problems)))
            return 1 if problems else 0
        except FuseError as exc:
            print("[!!] %s" % exc)
            return 2
        finally:
            bar.close()

    if args.cmd == "wake":
        from .bar0 import ensure_memory_enable
        r = ensure_memory_enable(args.bdf)
        if r is None:
            print(f"{args.bdf}: 配置空间读不到（全 0xff 或节点不存在）—— 这是掉卡/没电，"
                  "不是 memory enable 没开；先按 README「卡不见了」那节分形状")
            return 3
        print(f"{args.bdf}: Command {r['before']:#06x} -> {r['after']:#06x}"
              + ("（原本已开）" if not r["changed"] else "（本次打开 memory decode）")
              + f"；BAR0 现在{'可读' if r['bar0_ok'] else '仍读回 0xffffffff'}")
        return 0 if r["after"] & 0x2 else 1

    if args.cmd == "diffrows":
        before, after = _load_rows(args.before), _load_rows(args.after)
        plan = _load_json(args.plan) if args.plan else None
        d = diff_snapshots(before, after, plan)
        print("变化 %d 行：%s" % (len(d["changed"]), d["changed"] or "无"))
        if plan:
            print("   与计划记录相符：%s" % (d["expected"] or "无"))
            print("   计划内但没落地：%s" % (d["missing"] or "无"))
            print("   计划外的改动：%s" % (d["unexpected"] or "无"))
            print("   变化了却不等于计划记录：%s" % (d["mismatch"] or "无"))
            bad = d["missing"] + d["unexpected"] + d["mismatch"]
            print("结论：只有计划内的行按记录改变" if not bad
                  else "结论：差异与计划不一致 → 停下来查，别再烧")
            return 1 if bad else 0
        return 0

    if args.cmd == "burn":
        rows = _load_rows(args.snapshot)
        plan = _load_json(args.plan)
        if not args.yes:
            n = len(plan["burn"]) if not args.rows else len(
                [r for r in plan["burn"] if int(r["row"]) in
                 {int(x) for x in args.rows.split(",")}])
            input(f"burn {n} record(s) irreversibly? Enter to continue: ")
        macro, bar = FuseMacro.for_bdf(args.bdf)
        try:
            return burn_plan(macro, plan, rows,
                             rows=args.rows.split(",") if args.rows else None,
                             allow_set=args.allow_set, sense=not args.no_sense)
        except FuseError as e:
            print("STOP:", e)
            return 2
        finally:
            bar.close()

    return 2

if __name__ == "__main__":
    sys.exit(main())
