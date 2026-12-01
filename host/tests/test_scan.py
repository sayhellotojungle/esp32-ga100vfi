"""`scan` 与"没给环境变量时地址从哪儿来"。替身：假 sysfs 目录 + 假串口控制台 + 假 HTTP。"""
import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ga100vfi import cli, discover, policy
from ga100vfi.board import BoardError
import test_uart


def fake_sysfs(cards: dict) -> str:
    """cards: {bdf: (vendor, device)}；写成一棵长得像 /sys/bus/pci/devices 的目录树。

    Windows 不许目录名里有冒号，假树里用 `_` 代替（代码只看目录名，不解析它），
    所以断言里的 BDF 都写成 BDF 常量那样。
    """
    root = tempfile.mkdtemp()
    for bdf, (ven, dev) in cards.items():
        d = os.path.join(root, bdf.replace(":", "_"))
        os.makedirs(d)
        with open(os.path.join(d, "config"), "wb") as f:
            f.write(struct.pack("<HH", ven, dev) + b"\0" * 60)
    return root


BDF = "0000_1a_00.0"          # 真机上这一层目录名是 0000:1a:00.0


class FakeHttp:
    """假 HTTP 通道：/api/status 返回假板子那份 JSON；记录的 URL 用于断言。"""

    def __init__(self, url, timeout=1.5):
        self.url = url

    def status(self):
        return test_uart.Console().status()


class Cards(unittest.TestCase):
    def test_it_reads_the_card_straight_out_of_sysfs(self):
        root = fake_sysfs({"0000:00:02.0": (0x8086, 0x0412),
                           BDF: (0x10DE, 0x20C2)})
        found = discover.pci_cards(root)
        self.assertEqual([c["bdf"] for c in found], [BDF])
        card = discover.pick_card(found)
        self.assertEqual((card["bdf"], card["device"]), (BDF, 0x20C2))

    def test_a_poisoned_card_is_the_same_card_not_a_different_one(self):
        """毒化之后 device id 变成 0x2080：那还是目标卡，只是现在它这副样子。"""
        root = fake_sysfs({BDF: (0x10DE, 0x2080)})
        card = discover.pick_card(discover.pci_cards(root))
        self.assertTrue(card["poisoned"])
        self.assertFalse(card["healthy"])

    def test_a_machine_without_sysfs_is_not_an_error(self):
        self.assertEqual(discover.pci_cards("/definitely/not/here"), [])
        self.assertIsNone(discover.pick_card([]))


class Serial(unittest.TestCase):
    def test_the_board_tells_us_its_own_ip_on_the_uart(self):
        wire = test_uart.FakeUart(test_uart.Console())
        with patch.object(discover.uart, "_open", lambda port, baud: wire):
            got = discover.probe_serial("/dev/ttyFAKE")
        self.assertEqual(got["ip"], "10.0.0.9")
        self.assertEqual(got["build"], policy.FW + " Nov 29 2026")
        self.assertEqual(got["baud"], policy.BAUD)
        self.assertIsNone(got["error"])
        self.assertTrue(wire.closed)

    def test_a_port_that_says_nothing_is_reported_not_raised(self):
        """一个不是板子的串口（蓝牙、GPS）不让整个 scan 失败。"""
        with patch.object(discover.uart, "_open",
                          side_effect=BoardError("/dev/ttyUSB9: [Errno 16] Resource busy")):
            got = discover.probe_serial("/dev/ttyUSB9")
        self.assertIn("Resource busy", got["error"])

    def test_wifi_over_the_uart_waits_for_the_ip(self):
        """`scan --wifi` 就是替人开页面：发 @W，然后等板子把 ip 报回来。"""
        link = types.SimpleNamespace(cmd=lambda line: "wifi: saved",
                                     status=lambda: {"net": {"sta": True, "ip": "10.0.0.9"},
                                                     "board": {}, "campaign": {}},
                                     closed=[])
        link.close = lambda: link.closed.append(1)
        heard = []
        link.cmd = lambda line: heard.append(line) or "wifi: saved"
        with patch.object(discover.uart, "UartBoard", lambda port, timeout=2: link):
            got = discover.set_wifi("/dev/ttyFAKE", "lab", "pw")
        self.assertEqual(heard, ["@W lab pw"])
        self.assertEqual(got["ip"], "10.0.0.9")
        self.assertEqual(link.closed, [1])


class Scan(unittest.TestCase):
    def setUp(self):
        self.root = fake_sysfs({BDF: (0x10DE, 0x20C2)})
        self.base = tempfile.mkdtemp()
        self.env = patch.dict(os.environ, {"GA_BASE": self.base})
        self.env.start()
        self.addCleanup(self.env.stop)

    def scan(self, console=None, ports=("/dev/ttyFAKE",), **over):
        console = console or test_uart.Console()
        wire = test_uart.FakeUart(console)
        with patch.object(discover.uart, "_open", lambda port, baud: wire), \
                patch.object(discover, "Board", FakeHttp):
            return discover.scan(ports=list(ports), root=self.root, **over)

    def test_it_finds_the_board_the_ip_and_the_card(self):
        found = self.scan()
        self.assertEqual(found["board"], "http://10.0.0.9")
        self.assertEqual(found["port"], "/dev/ttyFAKE")
        self.assertEqual(found["bdf"], BDF)
        text = discover.report(found)
        self.assertIn("10.0.0.9", text)
        self.assertIn(BDF, text)
        self.assertIn(policy.FW, text)

    def test_a_board_that_has_not_configured_wifi_says_so_in_tips(self):
        """新用户最容易卡住的就是配网：scan 必须直接说出 SoftAP 与 scan --wifi 这条路。"""
        console = test_uart.Console()
        st = console.status()
        st["net"].update(sta=False, ip="-")
        console.status = lambda: st
        found = self.scan(console)
        self.assertNotIn("board", found)
        text = discover.report(found)
        self.assertIn("GA100VFI", text)
        self.assertIn("--wifi", text)

    def test_a_board_on_the_uart_but_unreachable_over_http_still_gives_a_channel(self):
        """串口答得好、HTTP 不通（ip 是旧的/网不通）：那串口就是通道，别报"没找到板子"。"""
        wire = test_uart.FakeUart(test_uart.Console())
        with patch.object(discover.uart, "_open", lambda port, baud: wire), \
                patch.object(discover, "Board", lambda url, timeout=1.5: _Broken(url)):
            found = discover.scan(ports=["/dev/ttyFAKE"], root=self.root)
        self.assertNotIn("board", found)
        self.assertEqual(found["port"], "/dev/ttyFAKE")
        self.assertEqual(found["bdf"], BDF)
        self.assertIn("HTTP 不通", discover.report(found))

    def test_the_last_known_address_is_tried_again_even_with_no_serial(self):
        found = self.scan(ports=(), also=["http://10.0.0.9"])
        self.assertEqual(found["board"], "http://10.0.0.9")

    def test_config_round_trip(self):
        path = discover.save_config({"board": "http://10.0.0.9", "bdf": BDF})
        self.assertEqual(path, os.path.join(self.base, "config.json"))
        self.assertEqual(discover.load_config()["board"], "http://10.0.0.9")
        with open(os.path.join(self.base, "broken.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(discover.load_config(os.path.join(self.base, "broken.json")), {})


class _Broken:
    def __init__(self, url, timeout=1.5):
        self.url = url

    def status(self):
        raise BoardError("timed out")


class Fallbacks(unittest.TestCase):
    """`--board`/`--bdf` 没给时的三级回落：命令行 > 环境变量 > scan 落的那份。"""

    def setUp(self):
        self.env = patch.dict(os.environ, {"GA_BASE": tempfile.mkdtemp()}, clear=False)
        self.env.start()
        os.environ.pop("BOARD", None)
        os.environ.pop("BDF", None)
        self.addCleanup(self.env.stop)
        self.a = types.SimpleNamespace(board="", port="", bdf="", echo=False)

    def test_it_uses_what_scan_found(self):
        discover.save_config({"board": "http://10.0.0.9", "bdf": BDF})
        self.assertEqual(cli._board(self.a).url, "http://10.0.0.9")
        self.assertEqual(cli._bdf(self.a), BDF)

    def test_the_environment_still_wins(self):
        discover.save_config({"board": "http://10.0.0.9", "bdf": BDF})
        with patch.dict(os.environ, {"BOARD": "http://10.0.0.2", "BDF": "0000:05:00.0"}):
            self.assertEqual(cli._board(self.a).url, "http://10.0.0.2")
            self.assertEqual(cli._bdf(self.a), "0000:05:00.0")

    def test_nothing_found_tells_you_to_run_scan(self):
        with self.assertRaises(SystemExit) as cm:
            cli._board(self.a)
        self.assertIn("scan", str(cm.exception))

    def test_a_serial_only_config_is_a_channel_not_a_dead_end(self):
        discover.save_config({"port": "/dev/ttyACM0", "bdf": BDF})
        with patch("ga100vfi.uart.UartBoard") as mk:
            cli._board(self.a)
        self.assertEqual(mk.call_args[0][0], "/dev/ttyACM0")


class Cmd(unittest.TestCase):
    def scan_main(self, found, argv=("scan",)):
        out = io.StringIO()
        with patch.dict(os.environ, {"GA_BASE": tempfile.mkdtemp()}), \
                patch.object(discover, "scan", lambda **kw: dict(found, found_at="x")), \
                patch.object(discover, "report", lambda f: "  板子 串口 /dev/ttyACM0"), \
                contextlib.redirect_stdout(out):
            rc = cli.main(list(argv))
        return rc, out.getvalue()

    def test_scan_writes_the_config_and_points_at_the_next_command(self):
        rc, text = self.scan_main({"board": "http://10.0.0.9", "port": "/dev/ttyACM0",
                                   "bdf": BDF,
                                   "card": {"device": 0x20C2, "poisoned": False}})
        self.assertEqual(rc, 0)
        self.assertIn("config.json", text)
        self.assertIn("ga100vfi status", text)          # 下一步敲什么，当场就说

    def test_a_scan_that_found_no_card_is_not_a_success(self):
        """没找到卡 = 这台机器不是判决机：退出码要能被脚本看出来。"""
        rc, _ = self.scan_main({"port": "/dev/ttyACM0"})
        self.assertEqual(rc, 2)

    def test_no_save_leaves_no_file(self):
        base = tempfile.mkdtemp()
        with patch.dict(os.environ, {"GA_BASE": base}):
            rc, _ = self.scan_main({"board": "http://10.0.0.9", "bdf": BDF},
                                   argv=("scan", "--no-save"))
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(os.path.join(base, "config.json")))


if __name__ == "__main__":
    unittest.main()
