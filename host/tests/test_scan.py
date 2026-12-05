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

    def test_the_link_speed_is_reported_when_the_kernel_exposes_it(self):
        """每打完一次卡都要重训链路：scan 顺手把协商到的代数打出来，人才知道值不值得设 Gen1。"""
        root = fake_sysfs({BDF: (0x10DE, 0x20C2)})
        for name, val in (("current_link_speed", "8.0 GT/s PCIe"), ("current_link_width", "16"),
                          ("max_link_speed", "16.0 GT/s PCIe"), ("max_link_width", "16")):
            with open(os.path.join(root, BDF, name), "w", encoding="utf-8") as f:
                f.write(val + "\n")
        card = discover.pick_card(discover.pci_cards(root))
        self.assertEqual(card["link"]["current_link_speed"], "8.0 GT/s PCIe")
        text = discover.report({"boards": [], "cards": [card], "card": card})
        self.assertIn("8.0 GT/s", text)
        self.assertIn("Gen1", text)

    def test_a_kernel_without_those_attributes_says_nothing(self):
        """老内核 / 假 sysfs 没这几个文件：不提链路，也不许因此少报卡。"""
        card = discover.pick_card(discover.pci_cards(fake_sysfs({BDF: (0x10DE, 0x20C2)})))
        self.assertEqual(card["link"], {})
        text = discover.report({"boards": [], "cards": [card], "card": card})
        self.assertIn(BDF, text)
        self.assertNotIn("链路", text)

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

    def test_two_channels_recorded_means_http_is_the_default(self):
        """两条都在 config.json 里：默认走 HTTP。串口一旦成为默认，拔掉 USB 线就等于
        「scan 明明成功了，后面没有一条命令能用」。"""
        discover.save_config({"board": "http://10.0.0.9", "port": "/dev/ttyACM0", "bdf": BDF})
        with patch("ga100vfi.uart.UartBoard") as mk:
            self.assertEqual(cli._board(self.a).url, "http://10.0.0.9")
        mk.assert_not_called()

    def test_an_explicit_port_still_takes_the_serial_channel(self):
        """`--port` 是人的显式要求（WiFi 没配好、网不通），它压过记录里的 HTTP 地址。"""
        discover.save_config({"board": "http://10.0.0.9", "port": "/dev/ttyACM0", "bdf": BDF})
        with patch("ga100vfi.uart.UartBoard") as mk:
            cli._board(types.SimpleNamespace(port="/dev/ttyACM0", board="", bdf="", echo=False))
        self.assertEqual(mk.call_args[0][0], "/dev/ttyACM0")


class EnvFile(unittest.TestCase):
    """`scan` 顺手写的那份 env.sh：source 它之后仍然要能用 HTTP 那条通道。"""

    def test_the_serial_is_not_exported_while_http_exists(self):
        text = discover.env_sh({"board": "http://10.0.0.9", "port": "/dev/ttyACM0", "bdf": BDF})
        self.assertIn("export BOARD=http://10.0.0.9", text)
        self.assertIn("export BDF=" + BDF, text)
        self.assertNotIn("export GA_PORT", [l.strip() for l in text.splitlines()])
        self.assertIn("--port /dev/ttyACM0", text)          # 那条通道仍然说得出怎么要用

    def test_a_serial_only_board_does_get_exported(self):
        text = discover.env_sh({"port": "/dev/ttyACM0", "bdf": BDF})
        self.assertIn("export GA_PORT=/dev/ttyACM0", text)
        self.assertNotIn("export BOARD", text)


class Cmd(unittest.TestCase):
    FOUND = {"board": "http://10.0.0.9", "port": "/dev/ttyACM0", "bdf": BDF,
             "card": {"device": 0x20C2, "poisoned": False}}

    def scan_main(self, found, argv=("scan",), base=None, env=None):
        """跑一次 `cli.main(["scan", …])`，把 stdout/stderr 与落盘目录一起交回来。"""
        out, err = io.StringIO(), io.StringIO()
        base = base or tempfile.mkdtemp()
        with patch.dict(os.environ, dict(env or {}, GA_BASE=base)), \
                patch.object(discover, "scan", lambda **kw: dict(found, found_at="x")), \
                patch.object(discover, "report", lambda f: "  板子 串口 /dev/ttyACM0"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for name in ("BOARD", "BDF", "GA_PORT"):
                os.environ.pop(name, None)             # 先清掉 shell 里残留的，逐条测试自己给
            os.environ.update(env or {})
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue(), base

    def test_scan_writes_the_config_and_points_at_the_next_command(self):
        rc, text, _, _ = self.scan_main(self.FOUND)
        self.assertEqual(rc, 0)
        self.assertIn("config.json", text)
        self.assertIn("ga100vfi status", text)          # 下一步敲什么，当场就说

    def test_a_scan_that_found_no_card_is_not_a_success(self):
        """没找到卡 = 这台机器不是判决机：退出码要能被脚本看出来。"""
        rc, _, _, _ = self.scan_main({"port": "/dev/ttyACM0"})
        self.assertEqual(rc, 2)

    def test_no_save_leaves_no_file(self):
        base = tempfile.mkdtemp()
        rc, _, _, _ = self.scan_main({"board": "http://10.0.0.9", "bdf": BDF},
                                     argv=("scan", "--no-save"), base=base)
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(os.path.join(base, "config.json")))
        self.assertFalse(os.path.exists(os.path.join(base, "env.sh")))

    def test_scan_writes_env_sh_without_being_asked(self):
        """「scan 了之后还是不能用」的一半原因就是这个参数：要 source 的人不该先想到加开关。"""
        base = tempfile.mkdtemp()
        rc, text, _, _ = self.scan_main(self.FOUND, base=base)
        self.assertEqual(rc, 0)
        with open(os.path.join(base, "env.sh"), encoding="utf-8") as f:
            body = f.read()
        self.assertIn("export BOARD=http://10.0.0.9", body)
        self.assertIn("env.sh", text)                   # 写没写、写在哪，当场说出来
        self.assertNotIn("export GA_PORT", [l.strip() for l in body.splitlines()])

    def test_no_env_leaves_that_file_alone(self):
        base = tempfile.mkdtemp()
        self.scan_main(self.FOUND, base=base)           # 先让它写一份
        rc, text, _, _ = self.scan_main(self.FOUND, argv=("scan", "--no-env"), base=base)
        self.assertEqual(rc, 0)
        self.assertIn("--no-env", text)

    def test_the_old_env_flag_is_still_accepted(self):
        """README 与手顺里出现过 `scan --env`：它现在什么都不做，但不能报错。"""
        base = tempfile.mkdtemp()
        rc, _, _, _ = self.scan_main(self.FOUND, argv=("scan", "--env"), base=base)
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(base, "env.sh")))

    def test_a_stale_BOARD_in_the_shell_is_said_out_loud(self):
        """scan 找到的是新地址，shell 里还 source 着旧的：当场说出来，别让人去查代码。"""
        rc, _, err, _ = self.scan_main(self.FOUND, env={"BOARD": "http://192.168.67.116"})
        self.assertEqual(rc, 0)
        self.assertIn("192.168.67.116", err)
        self.assertIn("env.sh", err)

    def test_matching_environment_is_not_complained_about(self):
        rc, _, err, _ = self.scan_main(self.FOUND, env={"BOARD": "http://10.0.0.9"})
        self.assertEqual(rc, 0)
        self.assertNotIn("[注意]", err)


if __name__ == "__main__":
    unittest.main()
