import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ga100vfi import flow, policy, uart
from ga100vfi.board import BoardError
from test_flow import CFG, UNDER, bench, coord, pf

OPTIONS = {"delay", "delays", "vd", "batch", "max", "minv", "maxv", "step", "pw", "gap",
           "td", "vr", "tr", "pulses", "mode", "wait", "swin", "revert", "keep"}


def _ints(text):
    try:
        return [int(p) for p in text.split(",")]
    except ValueError:
        return None


class Console:
    """串口那头的板子：只按固件的规矩说话（main.c 的 dispatch + protocol.c 的语法）。"""

    def __init__(self, fw=policy.FW, empty_shot=False, chatter=True):
        self.build = fw + " Nov 29 2026"
        self.empty_shot = empty_shot
        self.chatter = chatter
        self.campaign = {"running": False, "phase": "idle", "nack": 0, "tries": 0}
        self.awaiting, self.max, self.done = None, 1, 1
        self.verdicts = []
        self.holds = []
        self.cmds = []

    def status(self):
        return {"net": {"sta": True, "ip": "10.0.0.9", "rssi": -55, "ap": "GA100VFI",
                        "build": self.build},
                "board": {"baud": policy.BAUD}, "campaign": dict(self.campaign),
                "peer": {"seq": 0}}

    def start(self, opts):
        opts_d = {}
        for tok in opts:
            key, eq, val = tok.partition("=")
            if key not in OPTIONS or not eq or not _ints(val):
                return ["ERR invalid campaign option"]
            if key == "mode" and val != "1":
                return ["ERR mode removed: the host judges every shot (mode=1)"]
            opts_d[key] = int(val)
        self.max, self.done = opts_d.get("max", 1), 1
        self.campaign.update(running=True, tries=self.campaign["tries"] + 1)
        if self.empty_shot:
            self.campaign.update(nack=self.campaign["nack"] + 1, phase="retry")
        else:
            self.awaiting = (9, self.campaign["tries"])
            self.campaign.update(awaiting_verdict=True, session=9,
                                 attempt=self.campaign["tries"], phase="wait_host")
        out = ["campaign: started"]
        if self.chatter:
            out.insert(0, "attempt %d queued" % self.campaign["tries"])
        return out

    def verdict(self, args):
        parts = args.split()
        if len(parts) != 3 or self.awaiting != (int(parts[0]), int(parts[1])):
            return ["verdict stale: no shot is waiting for that session/attempt"]
        self.verdicts.append(args)
        more = self.done < self.max
        if more:
            self.done += 1
            self.campaign.update(tries=self.campaign["tries"] + 1,
                                 attempt=self.campaign["tries"] + 1,
                                 awaiting_verdict=True, running=True, phase="wait_host")
            self.awaiting = (9, self.campaign["tries"])
        else:
            self.awaiting = None
            self.campaign.update(awaiting_verdict=False, running=False, phase="wait_timer")
        return ["verdict accepted session=%s attempt=%s r=%s" % tuple(parts)]

    def lines(self, line):
        if line == "@S":
            return ["status " + json.dumps(self.status(), separators=(",", ":"))]
        if line == "@C status":
            return ["campaign " + json.dumps(dict(self.campaign), separators=(",", ":"))]
        if line == "@C stop":
            self.campaign.update(running=False, awaiting_verdict=False)
            return ["campaign: stopping"]
        if line.startswith("@C start "):
            return self.start(line[len("@C start "):].split())
        if line.startswith("@V "):
            return self.verdict(line[3:])
        if line.startswith("@A "):
            return ["peer stored seq=%s req=none" % line.split()[1][4:]]
        if line in ("j", "J", "w"):
            if line != "w":
                self.holds.append(line)
            else:
                self.cmds.append(line)
            return ["ok: " + line]
        return ["ERR unknown command"]


class FakeUart:
    def __init__(self, console, banner=True):
        self.console = console
        self.tx = bytearray(("esp32-ga100vfi ready\r\n" if banner else "").encode())
        self.pend = bytearray()
        self.received = []
        self.mute = False
        self.closed = False

    @property
    def in_waiting(self):
        return len(self.tx)

    def read(self, n):
        got = bytes(self.tx[:n])
        del self.tx[:n]
        return got

    def write(self, blob):
        self.pend += blob
        while b"\n" in self.pend:
            line, self.pend = self.pend.split(b"\n", 1)
            text = line.decode()
            self.received.append(text)
            if self.mute:
                continue
            for reply in self.console.lines(text):
                self.tx += (reply + "\r\n").encode()

    def flush(self):
        pass

    def close(self):
        self.closed = True


def board(console=None, **over):
    console = console or Console()
    wire = FakeUart(console)
    with patch.object(uart, "_open", lambda port, baud: wire):
        b = uart.UartBoard("/dev/ttyFAKE", timeout=1.0, cmd_s=0.05, **over)
    return b, wire, console


class Channel(unittest.TestCase):
    def test_status_survives_the_boot_banner(self):
        b, _, _ = board()
        st = b.status()
        self.assertEqual(st["net"]["build"], policy.FW + " Nov 29 2026")
        self.assertEqual(st["board"]["baud"], policy.BAUD)
        self.assertEqual(st["campaign"]["phase"], "idle")

    def test_the_shot_line_is_what_the_firmware_accepts(self):
        b, wire, _ = board()
        params = dict(op="start", batch=1, max=1, step=1, minv=375, maxv=375, delays=64,
                      wait=400, keep=1, vd=375)
        params.update({k: v for k, v in policy.RECIPE.items() if k in policy.WIRE})
        self.assertEqual(b.start(params), "campaign: started")
        line = wire.received[-1]
        self.assertTrue(line.startswith("@C start "))
        self.assertNotIn("op=", line)
        self.assertLess(len(line), 256)
        for key in tuple(policy.WIRE) + ("batch", "max", "step", "minv", "maxv",
                                         "delays", "wait", "keep"):
            self.assertIn(f"{key}=", line)

    def test_a_parameter_the_firmware_does_not_know_is_refused(self):
        b, _, _ = board()
        self.assertIn("ERR", b.start({"op": "start", "tv": 8, "vd": 375}))

    def test_the_board_answers_only_for_the_shot_it_is_waiting_on(self):
        b, _, console = board()
        b.start({"op": "start", "vd": 375, "batch": 1, "max": 1, "step": 1, "minv": 375,
                 "maxv": 375, "delays": 64, "wait": 400, "keep": 1})
        self.assertTrue(b.verdict(9, 1, "under"))
        self.assertEqual(console.verdicts, ["9 1 under"])
        self.assertFalse(b.verdict(9, 1, "under"))

    def test_a_heartbeat_frame_fits_the_frame_size_limit(self):
        b, wire, _ = board()
        self.assertTrue(b.heartbeat({"state": "waiting", "phase": "wait_host", "note": "好"}))
        frame = wire.received[-1]
        self.assertTrue(frame.startswith("@A seq=0 "))
        self.assertLessEqual(len(frame.encode()), 240)
        self.assertTrue(all(0x20 <= ord(ch) <= 0x7E for ch in frame))
        self.assertTrue(b.heartbeat({"state": "firing"}))
        self.assertTrue(wire.received[-1].startswith("@A seq=1 "))

    def test_an_overlong_command_never_reaches_the_wire(self):
        b, wire, _ = board()
        with self.assertRaises(BoardError):
            b.cmd("w" * 400)
        self.assertEqual(wire.received, [])

    def test_a_board_that_says_nothing_reports_what_it_last_said(self):
        b, wire, _ = board()
        wire.mute = True
        with self.assertRaises(BoardError) as cm:
            b.status()
        self.assertIn("@S", str(cm.exception))
        self.assertIn("ga100vfi ready", str(cm.exception))

    def test_answers_are_not_echoed_but_other_board_chatter_is(self):
        heard = []
        b, _, _ = board(echo=heard.append)
        b.status()
        b.campaign_state()
        self.assertEqual(heard, ["esp32-ga100vfi ready"])
        b.start({"op": "start", "vd": 375, "batch": 1, "max": 1, "step": 1, "minv": 375,
                 "maxv": 375, "delays": 64, "wait": 400, "keep": 1})
        self.assertEqual(heard, ["esp32-ga100vfi ready", "attempt 1 queued"])

    def test_reset_only_presses_and_releases(self):
        b, _, console = board()
        b.reset(0)
        self.assertEqual(console.holds, ["j", "J"])

    def test_the_port_is_released_on_close(self):
        b, wire, _ = board()
        b.close()
        self.assertTrue(wire.closed)


class SerialIsADropInForTheLoop(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_one_shot_over_the_wire_is_ledgered_like_any_other(self):
        b, _, console = board()
        with bench(verdicts=(UNDER,)):
            r = flow.fire(b, "0000:01:00.0", coord(), CFG)
        self.assertEqual((r.word, r.outcome), ("under", "under"))
        self.assertEqual(console.verdicts, ["9 1 under"])
        self.assertFalse(b.campaign_state()["running"])

    def test_the_whole_run_from_preflight_to_revert(self):
        b, wire, _ = board()
        with bench(verdicts=(UNDER,)), patch.object(flow.time, "sleep", lambda s: None):
            res = flow.run(b, "0000:01:00.0", lambda: coord(), 1, CFG, self.dir, pf(),
                           revert=True)
        self.assertEqual([r.word for r in res], ["under"])
        with open(os.path.join(self.dir, "shots.tsv"), encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 1)
        self.assertEqual(wire.received[-3:], ["@C stop", "w", "@C status"])

    def test_a_burst_walks_its_attempts_on_a_single_start(self):
        b, wire, console = board()
        with bench(verdicts=(UNDER, UNDER)):
            res = flow.run(b, "0000:01:00.0", iter([flow.Burst(coord(), 2)]).__next__,
                           2, CFG, self.dir, pf())
        self.assertEqual([r.word for r in res], ["under", "under"])
        self.assertEqual(console.verdicts, ["9 1 under", "9 2 under"])
        self.assertEqual(sum(l.startswith("@C start") for l in wire.received), 1)

    def test_an_empty_shot_is_void_over_the_wire_too(self):
        b, _, _ = board(Console(empty_shot=True, chatter=False))
        with bench():
            r = flow.fire(b, "0000:01:00.0", coord(), CFG)
        self.assertEqual(r.word, "void")
        self.assertIn("pwd", r.note)


if __name__ == "__main__":
    unittest.main()
