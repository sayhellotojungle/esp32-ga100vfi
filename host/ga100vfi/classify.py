from __future__ import annotations

from dataclasses import dataclass, field

DSOV = 0x00820084
FPF_ROW = 0x00824314
DSOV_SET = 0x00820040
PRIV_MASK = 0x008200fc
CRC_STATUS = 0x00820070
CRC_GOOD = 0x55

SHADOW = {
    "STATUS_OPT_GPC": 0x00820C1C,
    "NV_FUSE_OPT_GPC_DEFECTIVE": 0x008205C4,
    "STATUS_OPT_FBP": 0x00820D38,
    "FBP_DEFECTIVE": 0x008205CC,
    "FBPA_DEFECTIVE": 0x008205D0,
}

UNREADABLE = 0xFFFFFFFF

CRC_EXPLAINABLE = (CRC_GOOD, 0x00000000, UNREADABLE)

FUSECTRL = 0x00820000
POISON_TAG = 0xBADF0000
FUSE_IDLE = 0xE0040000

STATE_IDLE = "idle"
STATE_POISONED = "poisoned"
STATE_UNREACHABLE = "unreachable"
STATE_UNKNOWN = "unknown"

class FuseControllerStop(RuntimeError):
    pass

class Poisoned(FuseControllerStop):
    pass

class ControllerUnknown(FuseControllerStop):
    pass

def fusectrl_state(ctrl: int) -> str:
    if ctrl == UNREADABLE:
        return STATE_UNREACHABLE
    if (ctrl & 0xFFFF0000) == POISON_TAG:
        return STATE_POISONED
    if ctrl == FUSE_IDLE:
        return STATE_IDLE
    return STATE_UNKNOWN

def require_usable_ctrl(ctrl: int) -> int:
    state = fusectrl_state(ctrl)
    if state == STATE_POISONED:
        raise Poisoned(
            f"FUSECTRL={ctrl:#010x}：熔丝控制器毒态。每次再读 BAR0 都可能挂死 PCIe 上游，"
            "判据链里没有\"再读一次确认\"。判决机自己就按恢复顺序走：停火 → 按住 PEX_RST 2 s"
            " 再释放 → 只读配置空间确认（device id 回到 10de:20c2 就算清，一次 BAR0 都不开）；"
            "手动版是 `reset`；仍无法恢复才重启判决机（POST 拉同一根线），最后整机断电 ≥30 s。")
    if state == STATE_UNKNOWN:
        raise ControllerUnknown(
            f"FUSECTRL={ctrl:#010x}：既不是 IDLE（{FUSE_IDLE:#010x}）也不是 0xBADFxxxx 触发标记。"
            "不要解释它，也不要再开火：让毛刺板按 PEX_RST 2 s 后释放，重读一次 FUSECTRL，"
            "回到 IDLE 才继续。窗口内读到这个多半是 CMD_SENSE 停摆（实测见过 0x00000000）："
            "这一发按 lost 记账，要烧这个窗口的东西得冷启重开。")
    return ctrl

def require_usable(bar) -> int:
    return require_usable_ctrl(bar.rd32(FUSECTRL))

require_unpoisoned = require_usable

@dataclass
class Verdict:
    dsov: int
    fpf_row: int
    dsov_writeback: int
    priv_mask: int
    crc_status: int
    shadow: dict[str, int] = field(default_factory=dict)
    shadow_diff: dict[str, tuple[int, int]] = field(default_factory=dict)
    writeback_probed: bool = True

    @property
    def checks(self) -> dict[str, bool]:
        return {
            "dsov_zero": self.dsov == 0,
            "fpf_readable": self.fpf_row != UNREADABLE,
            "dsov_settable": self.writeback_probed and self.dsov_writeback == 1,
            "priv_mask_open": self.priv_mask == 0xFFFFFFFF,
            "crc_valid": self.crc_status == CRC_GOOD,
        }

    @property
    def passed(self) -> bool:
        return all(self.checks.values())

    def as_dict(self) -> dict:
        return {
            "passed": self.passed,
            "checks": self.checks,
            "dsov": self.dsov,
            "fpf_row": self.fpf_row,
            "dsov_writeback": self.dsov_writeback,
            "writeback_probed": self.writeback_probed,
            "priv_mask": self.priv_mask,
            "crc_status": self.crc_status,
            "shadow": self.shadow,
            "shadow_diff": self.shadow_diff,
        }

def snapshot(bar) -> dict[str, int]:
    require_usable(bar)
    return {name: bar.rd32(off) for name, off in SHADOW.items()}

BOARD_WORD = {"warm": "under"}

def attempt_outcome(v: Verdict, *, label: bool = False) -> str:
    if v.dsov == UNREADABLE:
        return "lost"
    if v.passed:
        return "goldilocks"
    if v.dsov != 0:
        if label and v.crc_status not in CRC_EXPLAINABLE:
            return "warm"
        return "under"
    return "hit" if v.crc_status == CRC_GOOD else "over"

def classify(bar, baseline: dict[str, int] | None = None, *,
             probe_writeback: bool = False) -> Verdict:
    require_usable(bar)
    dsov = bar.rd32(DSOV)
    fpf = bar.rd32(FPF_ROW)
    writeback, probed = 0, False
    if dsov == 0 or probe_writeback:
        bar.wr32(DSOV_SET, 1)
        writeback, probed = bar.rd32(DSOV_SET), True
    priv = bar.rd32(PRIV_MASK)
    crc = bar.rd32(CRC_STATUS)
    shadow = snapshot(bar)
    diff = {}
    if baseline:
        diff = {k: (baseline.get(k), v) for k, v in shadow.items() if baseline.get(k) != v}
    return Verdict(dsov, fpf, writeback, priv, crc, shadow, diff, writeback_probed=probed)
