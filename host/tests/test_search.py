import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ga100vfi import adaptive, policy, search

BOUNDS = dict(policy.LIMITS, min_v=360, max_v=384, step_delay=10, cycle_shots=40)
ADAPTIVE = dict(BOUNDS, strategy="adaptive")


class State(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "search.json")
        self.addCleanup(self.dir.cleanup)

    def search(self, seed=1, bounds=None):
        return search.Search(self.path, dict(bounds or BOUNDS), seed=seed)

    def test_first_coord_is_a_real_pmbus_code(self):
        coord = self.search().next_coord()
        self.assertEqual(coord["vd"], search.align_mv(coord["vd"]))
        self.assertEqual(coord["vd"], search.align_mv(coord["vd"] + 1))
        self.assertEqual(coord["pw"], BOUNDS["pw"])
        self.assertEqual(coord["pulses"], BOUNDS["pulses"])

    def test_align_drops_millivolts_that_are_not_addressable(self):
        self.assertEqual(search.align_mv(372), search.align_mv(374))

    def test_history_is_the_only_state(self):
        s = self.search()
        coord = s.next_coord()
        s.record("under", coord["vd"], coord["delay"], coord["pw"], coord["pulses"])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual([h["word"] for h in json.load(f)], ["under"])
        self.assertEqual(self.search().pl.t, 1)
        self.assertEqual(self.search().next_coord(), self.search().next_coord())

    def test_planner_learns_from_replayed_history(self):
        """带内收窄的规划器以历史为先验：重放一遍要得到同样的进度。"""
        first = self.search(bounds=ADAPTIVE)
        a = first.next_coord()
        first.record("under", a["vd"], a["delay"], a["pw"], a["pulses"])
        self.assertEqual(self.search(bounds=ADAPTIVE).pl.t, 1)

    def test_hit_freezes_until_unfrozen(self):
        s = self.search()
        c = s.next_coord()
        s.record("goldilocks", c["vd"], c["delay"], c["pw"], c["pulses"], dsov=0, crc=0x55)
        self.assertIsNone(self.search().next_coord())
        self.assertEqual(self.search().unfreeze("已取证并烧写"), 1)
        self.assertIsNotNone(self.search().next_coord())

    def test_a_frozen_hit_names_the_commands_that_come_next(self):
        """续跑/查 status 时也要看得见下一步敲什么：光说「去取证」等于没说。"""
        s = self.search()
        c = s.next_coord()
        s.record("goldilocks", c["vd"], c["delay"], c["pw"], c["pulses"], dsov=0, crc=0x55)
        report = self.search().report()
        self.assertIn("ga100vfi window", report)
        self.assertIn("fuse capture", report)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(self.search().next_coord())
        self.assertIn("unfreeze", err.getvalue())

    def test_history_outside_the_band_leaves_no_armless_cluster(self):
        """历史里有带外坐标（换过带）时别留下空簇。

        带外坐标会被夹到带内再记账，簇却按带外的原坐标建，建不出 arm 就留下一个空簇；空簇
        只有先验、分数偏乐观，被选中之后 `max(arms)` 拿到空列表 —— search 打完一次就崩在
        开下一次之前。
        """
        bounds = dict(ADAPTIVE, cycle_shots=1000)     # 默认带：delay 10..480
        s = search.Search(self.path, bounds, seed=3)
        for d in range(1, 401):                      # 历史是按 1..400 打的
            s.record("warm", 375, d, s.b["pw"], s.b["pulses"], dsov=1, crc=0x57)
        self.assertEqual([c for c in s.pl.clusters if not c.arms], [], "规划器留下了空簇")
        s = search.Search(self.path, bounds, seed=3)
        s.pl.coarse_queue, s.pl._coarse_round = [], 2   # 粗扫排干：带打完就是这个状态
        dead = adaptive._Cluster(1234, s.b["pw"])
        dead.score = lambda *a: 9e9                  # 空簇哪怕出现了也必定被选中
        s.pl.clusters.append(dead)
        self.assertIsNotNone(s.next_coord())

    def test_shot_cap_ends_a_power_cycle(self):
        s = self.search()
        for i in range(BOUNDS["cycle_shots"]):
            c = s.next_coord()
            self.assertIsNotNone(c, f"第 {i} 次就不该给了")
            s.record("under", c["vd"], c["delay"], c["pw"], c["pulses"])
        self.assertIsNone(s.next_coord())


class Scatter(unittest.TestCase):
    """默认策略：整带均匀散布。判决词只记账，不作为"这一带不行"的证据。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "search.json")
        self.addCleanup(self.dir.cleanup)

    def coords(self, n, outcomes=("under",), **over):
        b = policy.bounds(**over)
        s = search.Search(self.path, b, seed=7)
        out = []
        for _ in range(n):
            c = s.next_coord()
            self.assertIsNotNone(c)
            out.append(c)
            s.record(outcomes[len(out) % len(outcomes)], c["vd"], c["delay"],
                     c["pw"], c["pulses"])
        return out

    def test_the_default_band_is_the_command_you_are_told_to_run(self):
        b = policy.bounds()
        self.assertEqual((b["min_v"], b["max_v"]), (280, 380))
        self.assertEqual((b["min_delay"], b["max_delay"]), (10, 480))
        self.assertEqual((b["pw"], b["pulses"], b["cycle_shots"]), (198, 3, 1000))
        self.assertEqual(b["strategy"], "scatter")

    def test_it_walks_the_whole_band_and_repeats_no_coordinate_twice(self):
        got = self.coords(300, min_v=280, max_v=380, min_delay=10, max_delay=480)
        codes = {search.mv_to_code(c["vd"]) for c in got}
        self.assertEqual(len(codes), len(range(45, 61)), "带里的码没走全：散布范围不够")
        self.assertGreater(max(c["delay"] for c in got) - min(c["delay"] for c in got), 300)
        seq = [(c["vd"], c["delay"]) for c in got]
        self.assertEqual([p for i, p in enumerate(seq[1:]) if p == seq[i]], [],
                         "同一格连打两次不增加信息")

    def test_fifty_shots_without_a_reaction_do_not_narrow_anything(self):
        """夹逼把样本落在一条轴上；均匀散布在同样证据下仍覆盖整带，这是要的行为。"""
        got = self.coords(50, min_v=280, max_v=380, min_delay=10, max_delay=480)
        self.assertGreaterEqual(len({c["vd"] for c in got}), 8)
        self.assertGreaterEqual(len({c["delay"] for c in got}), 20)

    def test_pw_stays_put_unless_the_pw_band_is_widened_on_purpose(self):
        fixed = self.coords(30, min_v=280, max_v=380, pw=220)
        self.assertEqual({c["pw"] for c in fixed}, {220})
        wide = self.coords(60, min_v=280, max_v=380, min_pw=150, max_pw=260)
        self.assertGreater(len({c["pw"] for c in wide}), 3)

    def test_a_run_dry_lists_the_same_plan(self):
        s = search.Search(self.path, dict(policy.LIMITS), seed=3)
        self.assertEqual(len(s.dry(5).splitlines()), 5)


class Import(unittest.TestCase):
    def test_old_run_becomes_prior(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        run = os.path.join(d.name, "logs", "20261129-101010-shot")
        os.makedirs(run)
        with open(os.path.join(run, "shots.tsv"), "w", encoding="utf-8") as f:
            f.write("10:10:11 vd=375 delay=64 pw=222 p=2 DSOV=0x00000001 CRC=0x00000055"
                    " PRIV=0xffffffff -> under\tunder\n")
            f.write("10:10:40 vd=375 delay=72 pw=222 p=2 DSOV=0x00000000 CRC=0x00000055"
                    " PRIV=0xffffffff -> goldilocks\tgoldilocks\n")
        state = os.path.join(d.name, "state.json")
        self.assertEqual(search.import_run(run, state), 2)
        s = search.Search(state, dict(BOUNDS))
        self.assertEqual([h["outcome"] for h in s.hist], ["under", "goldilocks"])
        self.assertIsNotNone(s.frozen())


class Bounds(unittest.TestCase):
    def test_band_overrides_reach_the_planner(self):
        b = policy.bounds(min_v=366, max_v=384, min_delay=20, max_delay=60, pw=180)
        self.assertEqual((b["min_v"], b["max_v"], b["min_delay"], b["max_delay"], b["pw"]),
                         (366, 384, 20, 60, 180))

    def test_seed_delay_follows_a_band_that_excludes_it(self):
        self.assertEqual(policy.bounds(min_delay=200, max_delay=480)["seed_delay"], 200)

    def test_a_nonsense_band_stops_before_any_shot(self):
        for over in (dict(min_v=380, max_v=366), dict(min_delay=-50), dict(pulses=20),
                     dict(pw=0), dict(min_pw=200, max_pw=150), dict(cycle_shots=0),
                     dict(strategy="lucky")):
            with self.assertRaises(policy.BadBand):
                policy.bounds(**over)

    def test_giving_only_pw_nails_the_pulse_width(self):
        """`--pw 220` 是"这一轮就用 220"，不是"以 220 为中心自己找"：那得显式给脉宽带。"""
        b = policy.bounds(pw=220)
        self.assertEqual((b["min_pw"], b["max_pw"], b["pw"]), (220, 220, 220))
        self.assertEqual(policy.bounds(min_pw=150, max_pw=260, pw=220)["min_pw"], 150)


if __name__ == "__main__":
    unittest.main()
