import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ga100vfi.burn import (CMD_PROGRAM, CMD_READ, CRC_STATUS, DSOV_STATUS, EFP_STATUS,
                           FF_ROW_MIN, FUSEADDR, FUSECTRL, FUSEDATA, FUSEDEBUG, FUSEWDATA,
                           IDLE_CTRL, PLM_FUSE, RIR_ROWS, SBFE_SHADOW, WDATA_WR_SECURE,
                           FuseError, FuseMacro, burn_plan, crosscheck, decode,
                           diff_snapshots, encode, rir_decode, rir_encode)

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


class Controller(unittest.TestCase):
    def setUp(self):
        self.rows = {}
        self.reg = {0x0: 0x170000A1, FUSECTRL: IDLE_CTRL, FUSEADDR: 0, FUSEDATA: 0,
                    FUSEDEBUG: 0, CRC_STATUS: 0x55, DSOV_STATUS: 0, EFP_STATUS: 1,
                    SBFE_SHADOW: 0, WDATA_WR_SECURE: 0, PLM_FUSE: 0xFFFFFFFF}
        self.programs = []

    def rd(self, off):
        return self.reg.get(off, 0)

    def wr(self, off, value):
        if off == FUSECTRL:
            cmd = value & 0x1F
            if cmd == CMD_READ:
                self.reg[FUSEDATA] = self.rows.get(self.reg[FUSEADDR], 0)
            elif cmd == CMD_PROGRAM:
                self.programs.append((self.reg[FUSEADDR], self.reg[FUSEWDATA]))
                self.rows[self.reg[FUSEADDR]] = self.reg[FUSEWDATA]
            self.reg[FUSECTRL] = IDLE_CTRL
        else:
            self.reg[off] = value

    def macro(self):
        return FuseMacro(self.rd, self.wr, sleep=lambda s: None)

    def test_read_row(self):
        self.rows[7] = 0xABCD0142
        self.assertEqual(self.macro().read_row(7), 0xABCD0142)

    def test_a_poisoned_controller_refuses_everything(self):
        self.reg[FUSECTRL] = 0xBADF510E
        with self.assertRaises(FuseError):
            self.macro().read_row(7)
        self.assertEqual(self.programs, [])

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


if __name__ == "__main__":
    unittest.main()
