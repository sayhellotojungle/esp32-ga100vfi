import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ga100vfi.classify import (CRC_STATUS, DSOV, DSOV_SET, FPF_ROW, FUSECTRL,
                              PRIV_MASK, ControllerUnknown, Poisoned, Verdict,
                              attempt_outcome, classify, fusectrl_state, snapshot)

IDLE = 0xE0040000
WINDOW = {FUSECTRL: IDLE, DSOV: 0x00000000, FPF_ROW: 0x00000000, DSOV_SET: 0x00000001,
          PRIV_MASK: 0xFFFFFFFF, CRC_STATUS: 0x55}


class Bar:
    def __init__(self, regs, stop_after_ctrl=False, sticky_writeback=False):
        self.regs = dict(regs)
        self.reads = []
        self.stop_after_ctrl = stop_after_ctrl
        self.sticky_writeback = sticky_writeback

    def rd32(self, off):
        self.reads.append(off)
        if self.stop_after_ctrl and off != FUSECTRL:
            raise AssertionError(f"闸门没拦住：还读了 {off:#x}")
        return self.regs.get(off, 0)

    def wr32(self, off, val):
        if not (self.sticky_writeback and off == DSOV_SET):
            self.regs[off] = val


class FourStates(unittest.TestCase):
    def test_four_answers(self):
        self.assertEqual(fusectrl_state(IDLE), "idle")
        self.assertEqual(fusectrl_state(0xFFFFFFFF), "unreachable")
        self.assertEqual(fusectrl_state(0xBADF510E), "poisoned")
        self.assertEqual(fusectrl_state(0x00000000), "unknown")

    def test_poison_stops_after_the_one_required_read(self):
        bar = Bar({FUSECTRL: 0xBADF510E})
        with self.assertRaises(Poisoned):
            classify(bar)
        self.assertEqual(bar.reads, [FUSECTRL])
        bar = Bar({FUSECTRL: 0xBADF510E, DSOV: 0}, stop_after_ctrl=True)
        with self.assertRaises(Poisoned):
            snapshot(bar)

    def test_third_state_also_stops(self):
        with self.assertRaises(ControllerUnknown):
            classify(Bar({FUSECTRL: 0x00000000}))


class Words(unittest.TestCase):
    def test_goldilocks_needs_all_five(self):
        bar = Bar(WINDOW)
        v = classify(bar)
        self.assertTrue(v.passed, v.checks)
        self.assertEqual(attempt_outcome(v, label=True), "goldilocks")

    def test_each_check_is_load_bearing(self):
        for off, val, failing in ((CRC_STATUS, 0x00, "crc_valid"),
                                  (PRIV_MASK, 0x0F0F0F0F, "priv_mask_open"),
                                  (FPF_ROW, 0xFFFFFFFF, "fpf_readable")):
            regs = dict(WINDOW)
            regs[off] = val
            v = classify(Bar(regs))
            self.assertFalse(v.checks[failing], hex(off))
            self.assertFalse(v.passed)

    def test_a_dsov_that_cannot_be_set_back_to_one_is_not_a_window(self):
        bar = Bar({**WINDOW, DSOV_SET: 0}, sticky_writeback=True)
        v = classify(bar, probe_writeback=True)
        self.assertFalse(v.checks["dsov_settable"])
        self.assertEqual(attempt_outcome(v, label=True), "hit")

    def test_words(self):
        def v(**kw):
            base = dict(dsov=1, fpf_row=0, dsov_writeback=1, priv_mask=0xFFFFFFFF,
                        crc_status=0x55, writeback_probed=True)
            base.update(kw)
            return Verdict(**base)

        self.assertEqual(attempt_outcome(v(), label=True), "under")
        self.assertEqual(attempt_outcome(v(crc_status=0xAA), label=True), "warm")
        self.assertEqual(attempt_outcome(v(dsov=0, crc_status=0xFF), label=True), "over")
        self.assertEqual(attempt_outcome(v(dsov=0, writeback_probed=False), label=True), "hit")
        self.assertEqual(attempt_outcome(v(dsov=0xFFFFFFFF), label=True), "lost")


if __name__ == "__main__":
    unittest.main()
