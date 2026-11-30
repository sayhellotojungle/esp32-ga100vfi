import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ga100vfi import flow, policy
from ga100vfi.bar0 import Bar0Unavailable
from ga100vfi.board import BoardError
from ga100vfi.classify import UNREADABLE, Poisoned, Verdict

CFG = dict(policy.PACING, verdict_wait_s=2, poll_s=0.01, first_read_s=0, stable_s=0,
           presence_grace_s=0.05, post_shot_grace_s=0.05, card_settle_s=0)

UNDER = Verdict(dsov=1, fpf_row=0, dsov_writeback=1, priv_mask=UNREADABLE,
                crc_status=0x55, writeback_probed=True)
WINDOW = Verdict(dsov=0, fpf_row=0, dsov_writeback=1, priv_mask=UNREADABLE,
                 crc_status=0x55, writeback_probed=True)


class Bus:
    def __init__(self, present=True):
        self.present = present


class Board:
    def __init__(self, fw=policy.FW, baud=policy.BAUD, empty_shot=False,
                 asks_for_verdict=True, bus=None, present_after_start=True, accepts=True,
                 async_stop=False, busy_polls=0):
        self.status_json = {"net": {"build": fw + " build-1", "ip": "10.0.0.9"},
                            "board": {"baud": baud},
                            "campaign": {"running": False, "phase": "idle",
                                         "nack": 0, "tries": 0}}
        self.bus = bus or Bus()
        self.empty_shot = empty_shot
        self.asks_for_verdict = asks_for_verdict
        self.present_after_start = present_after_start
        self.accepts = accepts
        self.async_stop = async_stop
        self.busy_polls, self.busy_left = busy_polls, busy_polls
        self.stopping = False
        self.max, self.done = 1, 1
        self.starts, self.verdicts, self.stops, self.cmds = [], [], [], []

    def status(self):
        if self.stopping:
            self.stopping = False
            self.status_json["campaign"].update(running=False, awaiting_verdict=False,
                                                phase="stopped")
        self.status_json["board"]["busy"] = bool(self.busy_left)
        self.busy_left = max(0, self.busy_left - 1)
        return self.status_json

    def campaign_state(self):
        return dict(self.status()["campaign"])

    def start(self, params):
        if self.busy_left:
            raise BoardError("HTTP Error 409: Conflict")
        if self.status_json["campaign"].get("running"):
            raise BoardError("HTTP Error 409: Conflict")
        self.starts.append(dict(params))
        self.max = int(params.get("max", 1))
        self.done = 1
        c = self.status_json["campaign"]
        c.update(running=True, tries=c["tries"] + 1)
        if self.empty_shot:
            c.update(nack=c["nack"] + 1, phase="retry")
        elif self.asks_for_verdict:
            c.update(awaiting_verdict=True, session=7, attempt=c["tries"],
                     phase="wait_host")
        self.bus.present = self.present_after_start
        return "campaign started"

    def verdict(self, session, attempt, word):
        """判决收下之后，板子自己走这一轮的下一发，直到 max。"""
        self.verdicts.append((session, attempt, word))
        c = self.status_json["campaign"]
        if not self.accepts:
            return False
        more = self.asks_for_verdict and self.done < self.max
        c.update(awaiting_verdict=more, running=more, phase="wait_host" if more else "limit")
        if more:
            self.done += 1
            c.update(tries=c["tries"] + 1, attempt=c["tries"] + 1)
        return True

    def stop(self):
        self.stops.append(1)
        if self.async_stop:
            self.stopping = True
            self.busy_left = self.busy_polls
            return
        self.status_json["campaign"].update(running=False, awaiting_verdict=False)

    def cmd(self, line):
        self.cmds.append(line)
        return "ok"

    def reset(self, hold_s=2):
        self.cmds.append(f"reset {hold_s}")

    def heartbeat(self, info):
        return True


class Drops(Board):
    """判决交完就掉链的板子：连发中途卡离链的那一种。"""

    def verdict(self, session, attempt, word):
        ok = super().verdict(session, attempt, word)
        self.bus.present = False
        self.status_json["campaign"].update(running=False, awaiting_verdict=False)
        return ok


class OnceEmpty(Board):
    """第一发被 VRM 挡回来、之后正常：void 不该算在坐标头上。"""

    def start(self, params):
        reply = super().start(params)
        self.empty_shot = False
        return reply


def coord(**over):
    c = dict(policy.RECIPE)
    c.update(vd=375, delay=64)
    c.update(over)
    return c


def pf():
    return dict(fw=policy.FW, baud=policy.BAUD, wait_card_s=1)


@contextlib.contextmanager
def bench(bus=None, verdicts=(), ids=(0x10DE, 0x20C2)):
    bus = bus or Bus()
    queue = iter(verdicts)
    with patch.object(flow, "on_bus", lambda bdf: bus.present), \
            patch.object(flow, "config_id", lambda bdf: ids), \
            patch.object(flow, "ensure_memory_enable",
                         lambda bdf: {"after": 6, "bar0_ok": True}), \
            patch.object(flow, "restore",
                         lambda bdf, wait_s=0, settle_s=0: bus.present), \
            patch.object(flow, "read_state", lambda bdf, c=1, s=0: next(queue)):
        yield bus


class Gates(unittest.TestCase):
    def test_wrong_firmware_never_fires(self):
        with bench(), self.assertRaises(flow.Stop) as cm:
            flow.preflight(Board(fw="0.0.1"), "0000:01:00.0", **pf())
        self.assertIn("固件", str(cm.exception))

    def test_downgraded_bus_never_fires(self):
        with bench(), self.assertRaises(flow.Stop) as cm:
            flow.preflight(Board(baud=100000), "0000:01:00.0", **pf())
        self.assertIn("1000000", str(cm.exception))

    def test_a_shot_left_awaiting_a_verdict_is_not_double_started(self):
        b = Board()
        b.status_json["campaign"].update(running=True, awaiting_verdict=True,
                                         phase="wait_host")
        with bench(), self.assertRaises(flow.Stop) as cm:
            flow.preflight(b, "0000:01:00.0", **pf())
        self.assertIn("ga100vfi stop", str(cm.exception))

    def test_poison_is_seen_in_config_before_opening_bar0(self):
        with bench(ids=(0x10DE, 0x2080)), self.assertRaises(flow.Stop) as cm:
            flow.preflight(Board(), "0000:01:00.0", fw=policy.FW, baud=0, wait_card_s=1)
        self.assertIn("2080", str(cm.exception))


class OneShot(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_params_hold_the_window_and_match_the_geometry(self):
        b = Board()
        with bench(verdicts=(UNDER,)):
            r = flow.fire(b, "0000:01:00.0", coord(), CFG)
        p = b.starts[0]
        self.assertEqual((p["minv"], p["maxv"], p["delays"], p["batch"], p["max"]),
                         (375, 375, 64, 0, 1))
        self.assertEqual(p["keep"], 1)
        self.assertEqual(b.verdicts, [(7, 1, "under")])
        self.assertEqual((r.word, r.outcome), ("under", "under"))

    def test_an_empty_shot_is_void_not_under(self):
        b = Board(empty_shot=True)
        with bench():
            r = flow.fire(b, "0000:01:00.0", coord(), CFG)
        self.assertEqual(r.word, "void")
        self.assertEqual(b.verdicts, [])
        self.assertEqual(b.stops, [1])

    def test_a_card_that_died_mid_shot_judges_lost_without_touching_bar0(self):
        b = Board(asks_for_verdict=False, present_after_start=False)
        with bench(b.bus) as bus:
            with patch.object(flow, "read_state",
                              side_effect=AssertionError("不该开 BAR0")):
                r = flow.fire(b, "0000:01:00.0", coord(), CFG)
            self.assertFalse(bus.present)
        self.assertEqual(r.word, "lost")

    def test_the_link_grace_comes_from_cfg_not_a_hardcoded_number(self):
        """等卡回链的上限只能取自 cfg：写死的小数字会把回链慢一点的卡判成 lost。"""
        seen = []
        with bench(verdicts=(UNDER,)), patch.object(
                flow, "restore",
                lambda bdf, wait_s=0, settle_s=0: seen.append(wait_s) or True):
            flow.fire(Board(), "0000:01:00.0", coord(), dict(CFG, restore_grace_s=1.5))
        self.assertEqual(seen, [1.5])


class Loop(unittest.TestCase):
    def setUp(self):
        self.out = os.path.join(tempfile.mkdtemp(), "run")

    def test_stops_at_the_hit_and_leaves_the_window_open(self):
        b = Board()
        coords = iter([coord(delay=64), coord(delay=72), coord(delay=80)])
        with bench(verdicts=(UNDER, WINDOW)):
            res = flow.run(b, "0000:01:00.0", lambda: next(coords), 9, CFG, self.out, pf())
        self.assertEqual([r.word for r in res], ["under", "goldilocks"])
        self.assertEqual(len(b.starts), 2)
        self.assertEqual(b.verdicts, [(7, 1, "under"), (7, 2, "goldilocks")])
        self.assertNotIn("w", b.cmds)
        with open(os.path.join(self.out, "shots.tsv"), encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_revert_is_opt_in(self):
        b = Board()
        with bench(verdicts=(UNDER,)):
            flow.run(b, "0000:01:00.0", iter([coord()]).__next__, 1, CFG, self.out,
                     pf(), revert=True)
        self.assertIn("w", b.cmds)

    def test_a_hit_prints_the_commands_for_everything_after_it(self):
        """判决当场把取证与后续命令摊开：窗口易失，人不该在这时候去翻手册。"""
        b = Board()
        coords = iter([coord(), coord()])
        with bench(verdicts=(UNDER, WINDOW)):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                flow.run(b, "0000:01:00.0", lambda: next(coords), 9, CFG, self.out, pf())
        text = out.getvalue()
        self.assertIn("fuse capture", text)
        self.assertIn("fuse crosscheck", text)
        self.assertIn("fuse burn", text)
        self.assertIn(os.path.join(self.out, "window"), text)   # 目录都给全，抄了就能跑

    def test_a_poison_is_ledgered_before_everything_stops(self):
        b = Board()
        coords = iter([coord(), coord()])
        with bench(), patch.object(flow, "read_state",
                                   side_effect=Poisoned("FUSECTRL=0xbadf510e")), \
                self.assertRaises(Poisoned):
            flow.run(b, "0000:01:00.0", lambda: next(coords), 5, CFG, self.out, pf())
        self.assertEqual(len(b.starts), 1)
        self.assertEqual(b.verdicts, [])
        with open(os.path.join(self.out, "shots.tsv"), encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 1)

    def test_one_lost_card_stops_the_firing(self):
        b = Board(asks_for_verdict=False, present_after_start=False)
        coords = iter([coord(), coord()])
        with bench(b.bus), patch.object(flow, "revive", lambda board, bdf, cfg: False):
            with patch.object(flow, "read_state", side_effect=AssertionError):
                with self.assertRaises(flow.Stop) as cm:
                    flow.run(b, "0000:01:00.0", lambda: next(coords), 5, CFG, self.out, pf())
        self.assertEqual(len(b.starts), 1)
        self.assertIn("叫不回", str(cm.exception))


class Health(unittest.TestCase):
    def test_status_opens_memory_decode_before_reading_the_window(self):
        with bench(verdicts=(WINDOW,)):
            out = flow.status(Board(), "0000:01:00.0")
        self.assertEqual(out["config_id"], "10de:20c2")
        self.assertIn("已开", out["mem_decode"])
        self.assertTrue(out["window"]["passed"])

    def test_status_reports_a_command_bit_nobody_would_let_us_set(self):
        with bench(verdicts=(WINDOW,)), patch.object(
                flow, "ensure_memory_enable", lambda bdf: {"after": 0x0000}):
            out = flow.status(Board(), "0000:01:00.0")
        self.assertIn("开不上", out["mem_decode"])

    def test_status_never_opens_bar0_on_a_poisoned_id(self):
        with bench(ids=(0x10DE, 0x2080)), patch.object(flow, "read_state",
                                                      side_effect=AssertionError):
            out = flow.status(Board(), "0000:01:00.0")
        self.assertIn("毒态", out["window"])

    def test_status_says_off_bus_instead_of_guessing(self):
        with bench(Bus(present=False)):
            out = flow.status(Board(), "0000:01:00.0")
        self.assertEqual(out["config_id"], "不在总线上")


class Burst(unittest.TestCase):
    def setUp(self):
        self.out = os.path.join(tempfile.mkdtemp(), "run")

    def test_the_same_coordinate_is_one_campaign_for_all_shots(self):
        b = Board()
        with bench(verdicts=(UNDER, UNDER, UNDER)):
            res = flow.run(b, "0000:01:00.0", iter([flow.Burst(coord(), 3)]).__next__,
                           3, CFG, self.out, pf())
        self.assertEqual([r.word for r in res], ["under"] * 3)
        self.assertEqual(len(b.starts), 1)
        self.assertEqual(b.starts[0]["max"], 3)
        self.assertEqual(b.verdicts, [(7, 1, "under"), (7, 2, "under"), (7, 3, "under")])
        with open(os.path.join(self.out, "shots.tsv"), encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 3)

    def test_every_shot_is_ledgered_with_timed_segments(self):
        """每发把时间拆四段记进台账：等窗口、等回链、读判据、交判决（总时长含其余）。"""
        b = Board()
        with bench(verdicts=(UNDER, UNDER)):
            res = flow.run(b, "0000:01:00.0", iter([flow.Burst(coord(), 2)]).__next__,
                           2, CFG, self.out, pf())
        for r in res:
            parts = [r.ms[k] for k in ("await", "link", "read", "post")]
            self.assertLessEqual(sum(parts), r.ms["total"])
        self.assertRegex(res[0].line(), r"^\d\d:\d\d:\d\d\.\d{3} vd=")
        self.assertRegex(res[0].line(),
                         r"t\(await=\d+ link=\d+ read=\d+ post=\d+ total=\d+\)")
        with open(os.path.join(self.out, "shots.tsv"), encoding="utf-8") as f:
            self.assertIn("t(await=", f.read())

    def test_a_shot_that_never_fired_is_timed_without_judging_segments(self):
        """没打出去的那一发没有 link/read 可言，但 await/total 照记，行不许拼歪。"""
        b = Board(empty_shot=True)
        with bench(), self.assertRaises(flow.Stop):
            flow.run(b, "0000:01:00.0", lambda: coord(), 9, CFG, self.out, pf())
        with open(os.path.join(self.out, "shots.tsv"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 3)
        for l in lines:
            self.assertRegex(l, r"t\(await=\d+ total=\d+\) -> void")
            self.assertNotIn("link=", l)

    def test_a_hit_mid_burst_gives_the_remaining_shots_back(self):
        b = Board()
        with bench(verdicts=(UNDER, WINDOW)):
            res = flow.run(b, "0000:01:00.0", iter([flow.Burst(coord(), 5)]).__next__,
                           5, CFG, self.out, pf())
        self.assertEqual([r.word for r in res], ["under", "goldilocks"])
        self.assertEqual(len(b.starts), 1)
        self.assertEqual(len(b.verdicts), 2)
        self.assertEqual(len(b.stops), 1)

    def test_a_verdict_the_board_will_not_take_ends_the_burst(self):
        b = Board(accepts=False)
        asked = {"n": 0}

        def nxt():
            asked["n"] += 1
            return None if asked["n"] > 2 else flow.Burst(coord(), 4)

        with bench(verdicts=(UNDER, UNDER)):
            res = flow.run(b, "0000:01:00.0", nxt, 4, CFG, self.out, pf())
        self.assertEqual([r.word for r in res], ["under", "under"])
        self.assertTrue(all("判决未被接收" in r.note for r in res))
        self.assertEqual(len(b.starts), 2)

    def test_a_lost_card_mid_burst_re_arms_the_remaining_shots(self):
        b = Drops()
        spent = {"n": 0}

        def nxt():
            left = 4 - spent["n"]
            return None if left <= 0 else flow.Burst(coord(), left)

        with bench(b.bus, verdicts=(UNDER, UNDER)), \
                patch.object(flow, "revive", lambda board, bdf, cfg: True):
            res = flow.run(b, "0000:01:00.0", nxt, 4, CFG, self.out, pf(),
                           on_result=lambda r: spent.update(n=spent["n"] + 1))
        self.assertEqual([r.word for r in res], ["under", "lost", "under", "lost"])
        self.assertEqual([s["max"] for s in b.starts], [4, 2])


    def test_a_judged_lost_round_is_stopped_before_re_arming(self):
        b = Board(async_stop=True, busy_polls=2)
        spent = {"n": 0}

        def nxt():
            left = 3 - spent["n"]
            return None if left <= 0 else flow.Burst(coord(), left)

        with bench(b.bus), patch.object(flow, "read_state",
                                        side_effect=Bar0Unavailable("等不到配置空间应答")), \
                patch.object(flow, "revive", lambda board, bdf, cfg: True):
            res = flow.run(b, "0000:01:00.0", nxt, 3, CFG, self.out, pf(),
                           on_result=lambda r: spent.update(n=spent["n"] + 1))
        self.assertEqual([r.word for r in res], ["lost"] * 3)
        self.assertEqual(len(b.starts), 3)
        self.assertEqual(len(b.verdicts), 3)
        self.assertEqual(len(b.stops), 3)


    def test_a_void_is_ledgered_but_the_run_keeps_going(self):
        b = OnceEmpty(empty_shot=True)
        spent = {"n": 0}

        def nxt():
            left = 3 - spent["n"]
            return None if left <= 0 else flow.Burst(coord(), left)

        with bench(verdicts=(UNDER, UNDER)):
            res = flow.run(b, "0000:01:00.0", nxt, 3, CFG, self.out, pf(),
                           on_result=lambda r: spent.update(n=spent["n"] + 1))
        self.assertEqual([r.word for r in res], ["void", "under", "under"])
        with open(os.path.join(self.out, "shots.tsv"), encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 3)

    def test_three_voids_in_a_row_are_a_hardware_fault_not_bad_luck(self):
        b = Board(empty_shot=True)
        with bench(), self.assertRaises(flow.Stop) as cm:
            flow.run(b, "0000:01:00.0", lambda: coord(), 9, CFG, self.out, pf())
        self.assertIn("连续 3 发没打出去", str(cm.exception))
        self.assertEqual(len(b.starts), 3)
        self.assertEqual(b.verdicts, [])


if __name__ == "__main__":
    unittest.main()
