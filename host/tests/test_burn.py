import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ga100vfi import burn
from ga100vfi.burn import (CMD_PROGRAM, CMD_READ, CMD_SENSE, CRC_STATUS, DSOV_STATUS,
                           EFP_STATUS, FF_ROW_MIN, FUSEADDR, FUSECTRL, FUSEDATA, FUSEDEBUG,
                           FUSEWDATA, IDLE_CTRL, PLM_FUSE, RIR_ROWS, SBFE_SHADOW,
                           WDATA_WR_SECURE, FuseError, FuseMacro, burn_plan, capture,
                           crosscheck, decode, diff_snapshots, encode, rir_decode,
                           rir_encode, sample_rows)

SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "samples")


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def rows_of(name):
    return {int(k): int(v) for k, v in load_json(os.path.join(SAMPLES, name))["ff_rows"].items()}


class Records(unittest.TestCase):
    def test_roundtrip(self):
        for chain, block, data in ((1, 5, 0x8007), (0, 0, 0xFFFF), (3, 15, 0)):
            rec = encode(chain, block, data)
            self.assertEqual(decode(rec), {"chain": chain, "block": block, "data": data})

    def test_rir_roundtrip(self):
        for bit in (0, 7, 63, RIR_ROWS * 32 - 1):
            rec = rir_encode(bit, 1)
            self.assertEqual(rir_decode(rec)["abs_bit"], bit)


class Gates(unittest.TestCase):
    def setUp(self):
        self.rows = rows_of("bench-card-85b20be7.json")
        self.plan = load_json(os.path.join(SAMPLES, "bench-card-85b20be7.burn.json"))

    def test_the_shipped_sample_plan_passes_the_shipped_sample_dump(self):
        self.assertEqual(crosscheck(self.rows, self.plan), [])

    def test_a_set_bit_is_refused(self):
        rec = dict(self.plan["burn"][0])
        rec["new"] = "0xFFFF"
        rec["record"] = hex(encode(rec["chain"], rec["block"], 0xFFFF))
        problems = crosscheck(self.rows, dict(self.plan, burn=[rec]))
        self.assertTrue(any("clear-only" in p for p in problems), problems)

    def test_a_taken_target_row_is_refused(self):
        rec = dict(self.plan["burn"][0])
        rows = {**self.rows, int(rec["row"]): 0x1234}
        problems = crosscheck(rows, dict(self.plan, burn=[rec]))
        self.assertTrue(any("not blank" in p for p in problems), problems)

    def test_old_must_equal_the_replayed_value(self):
        rec = dict(self.plan["burn"][0])
        rec["old"] = "0x0000"
        problems = crosscheck(self.rows, dict(self.plan, burn=[rec]))
        self.assertTrue(any("snapshot replay" in p for p in problems), problems)

    def test_diffrows_sees_a_row_nobody_planned(self):
        after = dict(self.rows)
        row = int(self.plan["burn"][0]["row"])
        after[row] = int(self.plan["burn"][0]["record"], 16)
        after[FF_ROW_MIN + 1] = 0
        d = diff_snapshots(self.rows, after, self.plan)
        self.assertEqual(d["expected"], [row])
        self.assertEqual(d["unexpected"], [FF_ROW_MIN + 1])


class Sim:
    """熔丝控制器的假设备：记下发过的每条命令。

    `unstable[row] = v` 让这一行从第二次读起返回 v（复核就是为了抓它）；
    `on_cmd(cmd, row)` 在每条命令落地后被调用一次，用来模拟窗口中途关掉；
    `dead = True` 模拟判决机上的现场：宏受理了 CMD_SENSE 之后命令口不再应答，
    `FUSECTRL` 恒读 0x00000000、`FUSEADDR` 写不进去。
    """

    def __init__(self, rows=None, reg=None):
        self.rows = rows or {}
        self.reg = {0x0: 0x170000A1, FUSECTRL: IDLE_CTRL, FUSEADDR: 0, FUSEDATA: 0,
                    FUSEDEBUG: 0, CRC_STATUS: 0x55, DSOV_STATUS: 0, EFP_STATUS: 1,
                    SBFE_SHADOW: 0, WDATA_WR_SECURE: 0, PLM_FUSE: 0xFFFFFFFF}
        self.reg.update(reg or {})
        self.programs, self.cmds, self.reads = [], [], {}
        self.unstable = {}            # row -> 第二次及之后读到这个值
        self.on_cmd = None            # f(cmd, row)：命令落地时的钩子（用来模拟窗口中途关掉）
        self.dead = False             # 宏不应答：FUSECTRL 读 0、FUSEADDR 落不住

    def rd(self, off):
        if self.dead and off in (FUSECTRL, FUSEADDR):
            return 0x00000000
        return self.reg.get(off, 0)

    def wr(self, off, value):
        if self.dead and off == FUSEADDR:
            return
        if off != FUSECTRL:
            self.reg[off] = value
            return
        cmd = value & 0x1F
        self.cmds.append(cmd)
        if cmd == CMD_READ:
            row = self.reg[FUSEADDR]
            self.reads[row] = self.reads.get(row, 0) + 1
            if self.unstable.get(row) is not None and self.reads[row] > 1:
                self.reg[FUSEDATA] = self.unstable[row]
            else:
                self.reg[FUSEDATA] = self.rows.get(row, 0)
        elif cmd == CMD_PROGRAM:
            self.programs.append((self.reg[FUSEADDR], self.reg[FUSEWDATA]))
            self.rows[self.reg[FUSEADDR]] = self.reg[FUSEWDATA]
        self.reg[FUSECTRL] = IDLE_CTRL
        if self.on_cmd:
            self.on_cmd(cmd, self.reg[FUSEADDR])

    def macro(self):
        return FuseMacro(self.rd, self.wr, sleep=lambda s: None)

    @property
    def read_count(self):
        return sum(self.reads.values())


class Controller(unittest.TestCase):
    def setUp(self):
        self.sim = Sim()
        self.rows = self.sim.rows
        self.reg = self.sim.reg
        self.programs = self.sim.programs

    def rd(self, off):
        return self.sim.rd(off)

    def wr(self, off, value):
        self.sim.wr(off, value)

    def macro(self):
        return self.sim.macro()

    def test_read_row(self):
        self.rows[7] = 0xABCD0142
        self.assertEqual(self.macro().read_row(7), 0xABCD0142)

    def test_a_poisoned_controller_refuses_everything(self):
        self.reg[FUSECTRL] = 0xBADF510E
        with self.assertRaises(FuseError):
            self.macro().read_row(7)
        self.assertEqual(self.programs, [])

    def test_the_command_port_gate_passes_a_macro_that_latches_address(self):
        self.assertTrue(self.macro().command_port_ok(timeout=0.0))

    def test_the_command_port_gate_fails_when_address_stops_latching(self):
        self.sim.dead = True
        self.assertFalse(self.macro().command_port_ok(timeout=0.0))

    def test_a_parked_macro_is_reported_as_a_dead_port_not_a_closed_window(self):
        # 判决机上「窗口还开着（DSOV=0、CRC=0x55）但宏不应答」的那副样子：报的必须是
        # 命令口死了 + 冷启，而不是含糊的「不在 IDLE」，否则下一步会被引去重新开窗。
        self.sim.dead = True
        rows, meta, problems = capture(self.macro())
        self.assertEqual((rows, meta), ({}, {}))
        self.assertEqual(self.sim.cmds, [])
        self.assertTrue(any("命令口" in p and "冷启" in p for p in problems), problems)

    def test_sense_timeout_blames_the_command_port_when_it_stops_answering(self):
        # 现场：CMD_SENSE 被受理，融合块也确实重新锁上（EFP 翻到 1），但 FSM 不再报 IDLE。
        # 这条错误必须自己说清「别再补烧、冷启后重开窗」，否则下一位会把 EFP=1 读成可烧。
        self.sim.on_cmd = lambda cmd, row: setattr(self.sim, "dead", cmd == CMD_SENSE)
        with patch.object(burn, "SENSE_TIMEOUT_S", 0.0):
            with self.assertRaises(FuseError) as ctx:
                self.macro().sense()
        msg = str(ctx.exception)
        self.assertIn("命令口", msg)
        self.assertIn("冷启", msg)

    def test_arm_needs_a_real_window(self):
        self.reg[DSOV_STATUS] = 1
        problems = self.macro().armed_problems()
        self.assertTrue(any("DSOV" in p for p in problems), problems)
        with self.assertRaises(FuseError):
            self.macro().arm()

    def test_burn_leaves_plm_alone(self):
        self.macro().burn(12, 0x80070141)
        self.assertEqual(self.programs, [(12, 0x80070141)])
        self.assertEqual(self.reg[PLM_FUSE], 0xFFFFFFFF)
        self.assertEqual(self.rows[12], 0x80070141)

    def test_burn_refuses_a_row_that_is_not_blank(self):
        self.rows[12] = 0x1234
        with self.assertRaises(FuseError):
            self.macro().burn(12, 0x80070141)
        self.assertEqual(self.programs, [])

    def test_burn_plan_refuses_a_plan_that_does_not_crosscheck(self):
        plan = load_json(os.path.join(SAMPLES, "bench-card-85b20be7.burn.json"))
        rec = dict(plan["burn"][0])
        rec["new"] = "0xFFFF"
        rec["record"] = hex(encode(rec["chain"], rec["block"], 0xFFFF))
        plan["burn"] = [rec]
        rows = rows_of("bench-card-85b20be7.json")
        self.assertEqual(burn_plan(self.macro(), plan, rows, log=lambda *a: None), 1)
        self.assertEqual(self.programs, [])

    def no_sense_plan_and_rows(self):
        plan = load_json(os.path.join(SAMPLES, "bench-card-85b20be7.burn.json"))
        return plan, rows_of("bench-card-85b20be7.json")

    def test_no_sense_burns_when_efp_is_already_one(self):
        """--no-sense 只在 EFP 已经是 1 的场合有意义：一条 SENSE 都不发，照常烧。"""
        plan, rows = self.no_sense_plan_and_rows()
        sim = Sim(dict(rows))                      # Sim 默认 EFP_STATUS=1
        notes = []
        self.assertEqual(burn_plan(sim.macro(), plan, rows, log=notes.append, sense=False), 0)
        self.assertNotIn(CMD_SENSE, sim.cmds)
        self.assertEqual(len(sim.programs), len(plan["burn"]))

    def test_no_sense_refuses_when_efp_is_zero(self):
        """不发 SENSE 而 EFP 读 0 必须拒烧，不是记个 NOTE 就压 PROGRAM。

        实机依据（2026-11-30）：窗口里 option words 被归零，`EFP_STATUS` 又是只读的
        （写 1 读回 0），此时 `CMD_PROGRAM` 被受理、几毫秒回 IDLE、什么也不烧；
        拿 arm 的断言当担保也没用 —— `FUSEWDATA` 本来就恒读 0。
        """
        plan, rows = self.no_sense_plan_and_rows()
        sim = Sim(dict(rows), {EFP_STATUS: 0})
        notes = []
        self.assertEqual(burn_plan(sim.macro(), plan, rows, log=notes.append, sense=False), 2)
        self.assertNotIn(CMD_SENSE, sim.cmds)
        self.assertEqual(sim.programs, [])
        self.assertTrue(any("REFUSED" in n and "EFP=0" in n for n in notes), notes)

    def test_sense_is_still_the_default_and_still_gates_on_efp(self):
        plan, rows = self.no_sense_plan_and_rows()
        sim = Sim(dict(rows), {EFP_STATUS: 0})
        with self.assertRaises(FuseError):
            burn_plan(sim.macro(), plan, rows, log=lambda *a: None)
        self.assertIn(CMD_SENSE, sim.cmds)
        self.assertEqual(sim.programs, [])


class Forensics(unittest.TestCase):
    """全表取证：CMD_SENSE 前置 → 一遍 CMD_READ → 抽样复核 → 收尾复判窗口。"""

    def rows64(self):
        return {r: 0x00010000 | r for r in range(64)}

    def test_the_sample_covers_the_whole_table_both_ends_included(self):
        picked = sample_rows({r: 0 for r in range(512)}, 8)
        self.assertEqual(len(picked), 8)
        self.assertEqual((picked[0], picked[-1]), (0, 511))

    def test_one_pass_plus_a_sample_and_sense_at_both_ends(self):
        sim = Sim(self.rows64())
        rows, meta, problems = capture(sim.macro(), 0, 63, reverify=8, log=lambda *a: None)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(rows), list(range(64)))
        self.assertEqual(sim.cmds[0], CMD_SENSE)              # 读表之前的第一条命令就是 SENSE
        self.assertEqual(sim.cmds.count(CMD_SENSE), 2)        # 前置 + 收尾
        self.assertEqual(sim.read_count, 64 + 8)              # 一遍全表 + 8 行复核，不是两遍
        self.assertEqual(meta["passes"], 1)

    def test_twice_is_the_expensive_option_and_says_so_in_the_reads(self):
        sim = Sim(self.rows64())
        capture(sim.macro(), 0, 63, twice=True, log=lambda *a: None)
        self.assertEqual(sim.read_count, 128)

    def test_a_closed_window_reads_nothing(self):
        sim = Sim(self.rows64(), {DSOV_STATUS: 1})
        rows, meta, problems = capture(sim.macro(), 0, 63, log=lambda *a: None)
        self.assertEqual(rows, {})
        self.assertEqual(sim.read_count, 0)
        self.assertTrue(any("DSOV" in p for p in problems), problems)

    def test_a_poison_stops_before_the_first_read(self):
        sim = Sim(self.rows64(), {FUSECTRL: 0xBADF510E})
        rows, meta, problems = capture(sim.macro(), 0, 63, log=lambda *a: None)
        self.assertEqual(rows, {})
        self.assertEqual(sim.cmds, [])
        self.assertTrue(any("红线 1" in p for p in problems), problems)

    def test_sense_must_come_back_with_enable_fuse_program(self):
        sim = Sim(self.rows64(), {EFP_STATUS: 0})
        rows, meta, problems = capture(sim.macro(), 0, 63, reverify=8, log=lambda *a: None)
        self.assertTrue(any("ENABLE_FUSE_PROGRAM" in p for p in problems), problems)

    def test_a_row_that_reads_differently_the_second_time_is_a_problem(self):
        bad = sample_rows({r: 0 for r in range(64)}, 8)[3]
        sim = Sim(self.rows64())
        sim.unstable[bad] = 0xDEADBEEF
        rows, meta, problems = capture(sim.macro(), 0, 63, reverify=8, log=lambda *a: None)
        self.assertTrue(any("复核读数不一致" in p for p in problems), problems)

    def test_a_window_lost_mid_capture_is_reported_instead_of_burning_the_next_person(self):
        sim = Sim(self.rows64())

        def closes(cmd, row):
            if cmd == CMD_SENSE and sim.cmds.count(CMD_SENSE) == 2:
                sim.reg[DSOV_STATUS] = 1              # 收尾那次 SENSE 发现窗口已经关了

        sim.on_cmd = closes
        rows, meta, problems = capture(sim.macro(), 0, 63, reverify=8, log=lambda *a: None)
        self.assertTrue(any("窗口" in p for p in problems), problems)
        self.assertEqual(len(rows), 64)               # 读数照旧交回，但 problems 挡着不落盘

    def test_the_snapshot_file_says_which_card_which_window_and_what_was_checked(self):
        sim = Sim(self.rows64())
        bar = types.SimpleNamespace(close=lambda: None)
        out = os.path.join(tempfile.mkdtemp(), "rows.txt")
        with patch.object(FuseMacro, "for_bdf",
                          classmethod(lambda cls, bdf: (sim.macro(), bar))):
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                rc = burn.main(["--bdf", "0000:01:00.0", "capture", "-o", out, "--last", "63"])
        self.assertEqual(rc, 0)
        with open(out, encoding="utf-8") as f:
            head = f.read().splitlines()
        self.assertIn("0000:01:00.0", head[0])
        self.assertIn("一遍 CMD_READ", head[0])
        self.assertIn("CMD_SENSE", head[1])
        self.assertEqual(len([l for l in head if not l.startswith("#")]), 64)
        self.assertEqual(burn._load_rows(out), self.rows64())
        self.assertIn("captured 64 rows", printed.getvalue())


if __name__ == "__main__":
    unittest.main()
