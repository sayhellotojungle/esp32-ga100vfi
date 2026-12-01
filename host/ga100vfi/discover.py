"""找到板子与卡：`ga100vfi scan` 的实现，也是"没给环境变量时地址从哪儿来"的答案。

新用户最先卡住的一定是 `BOARD` 与 `BDF` 这两个值，而它们本来就不该由人抄：板子在串口上
自报自己的 ip（`@S` 与 `/api/status` 是同一份 JSON），卡在 sysfs 里自报 BDF 与 device id。
这里只做四件事：串口上问一圈、拿到 ip 之后用 HTTP 复核一次、本地 sysfs 认一次卡、把结果
写进 `~/ga100vfi/config.json`。之后所有子命令不必带 `--board`/`--bdf`，也不必 source 什么。
"""
from __future__ import annotations

import json
import os
import time

from . import uart
from .bar0 import HEALTHY_DEVICE_ID
from .board import Board, BoardError

VENDOR_NVIDIA = 0x10DE
SYSFS = "/sys/bus/pci/devices"
POISON_DEVICE_ID = 0x2080      # 熔丝控制器毒化之后 config 里露出来的 device id


def base_dir() -> str:
    return os.environ.get("GA_BASE", os.path.expanduser("~/ga100vfi"))


def config_path() -> str:
    return os.path.join(base_dir(), "config.json")


def load_config(path: str | None = None) -> dict:
    """上次 scan 的结果；没有就返回空 dict（不是错误，命令行还能显式给）。"""
    try:
        with open(path or config_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(cfg: dict, path: str | None = None) -> str:
    path = path or config_path()
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def serial_ports() -> list[str]:
    """机器上的串口。没装 pyserial 就返回空列表（scan 会告诉你缺什么）。"""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return [p.device for p in list_ports.comports()]


def _read(status: dict, **over) -> dict:
    net = status.get("net") or {}
    board = status.get("board") or {}
    camp = status.get("campaign") or {}
    return dict(build=str(net.get("build", "")), sta=bool(net.get("sta")),
                ip=str(net.get("ip", "-")), rssi=net.get("rssi", 0),
                baud=int(board.get("baud", 0) or 0), phase=str(camp.get("phase", "")),
                booted=board.get("boot"), **over)


def probe_serial(port: str, timeout: float = 2.0) -> dict:
    """在串口上问一次 `@S`：板子自报 build、ip、I²C 速率，人不需要先知道任何地址。"""
    link = None
    try:
        link = uart.UartBoard(port, timeout=timeout)
        return _read(link.status(), port=port, error=None)
    except (BoardError, SystemExit) as exc:
        return {"port": port, "error": str(exc)}
    finally:
        if link is not None:
            link.close()


def set_wifi(port: str, ssid: str, password: str = "", timeout: float = 25.0) -> dict:
    """串口上把板子接到本机器的 WiFi：新用户最麻烦的一步，不必开页面。

    板子存完凭据会自己重连，所以这里等它把 ip 报回来；等不到也不算失败（密码错误时
    连接一直是 down 的），把 `@W` 的应答原样返回，由人判断。
    """
    link = uart.UartBoard(port, timeout=timeout)
    try:
        said = link.cmd(f"@W {ssid} {password}".rstrip())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = _read(link.status(), port=port, error=None)
            if st["sta"] and st["ip"] not in ("", "-"):
                return st
            time.sleep(1)
        return {"port": port, "error": f"配完 {ssid} 还是没拿到 ip：{said or '@W 无回话'}",
                "sta": False, "ip": "-"}
    finally:
        link.close()


def probe_http(url: str, timeout: float = 1.5) -> dict:
    """拿到 ip 之后复核一次：串口上答得好的板子也可能没连上这个网。"""
    try:
        return _read(Board(url, timeout=timeout).status(), url=url, error=None)
    except (BoardError, ValueError) as exc:
        return {"url": url, "error": str(exc)}


def pci_cards(root: str = SYSFS) -> list[dict]:
    """本地 sysfs 认卡：配置空间头 4 字节就是身份，`0x2080` 是毒态指纹。

    读 config 要 root，读不动的设备静默跳过：scan 不许因为权限问题报错。
    """
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        try:
            with open(os.path.join(root, name, "config"), "rb") as f:
                hdr = f.read(4)
        except OSError:
            continue
        if len(hdr) < 4:
            continue
        vd = int.from_bytes(hdr, "little")
        ven, dev = vd & 0xFFFF, (vd >> 16) & 0xFFFF
        if ven != VENDOR_NVIDIA or dev == 0xFFFF:
            continue
        out.append({"bdf": name, "device": dev,
                    "healthy": dev == HEALTHY_DEVICE_ID,
                    "poisoned": dev == POISON_DEVICE_ID})
    return out


def pick_card(cards: list[dict]) -> dict | None:
    """目标卡 = GA100（10de:20c2），毒态的 2080 也算同一张卡：那是它现在的样子，不是别的卡。"""
    for key in ("healthy", "poisoned"):
        for c in cards:
            if c[key]:
                return c
    return None


def scan(ports: list[str] | None = None, timeout: float = 2.0,
         also: list[str] | None = None, root: str = SYSFS) -> dict:
    """扫一遍：串口上的板子 + 它们自报的 ip（HTTP 复核）+ 本地那张卡。

    `also` 是额外要试的地址（上次 config 里那个、命令行 --board 给的），扫不到板子时它
    往往是唯一还能用的线索。`root` 是 sysfs 的根，测试用。
    """
    boards, seen = [], set()
    for port in (serial_ports() if ports is None else ports):
        b = probe_serial(port, timeout)
        boards.append(b)
        if b.get("error") or not b.get("ip") or b["ip"] == "-":
            continue
        url = f"http://{b['ip']}"
        if url in seen:
            continue
        seen.add(url)
        b["http"] = probe_http(url)
    for url in also or []:
        if url not in seen:
            seen.add(url)
            got = probe_http(url)
            got["http"] = {"url": url, "error": got.get("error")}
            boards.append(got)
    cards = pci_cards(root)
    card = pick_card(cards)
    out = {"boards": boards, "cards": cards, "card": card,
           "found_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    live = [b for b in boards if not b.get("error")]
    via_http = [b for b in live if b.get("http", {}).get("error") is None and "http" in b]
    if via_http:
        out["board"] = via_http[0]["http"]["url"]
    serial = [b["port"] for b in live if b.get("port")]
    if serial:
        out["port"] = serial[0]                  # 串口那条通道留着：HTTP 不通时它就是唯一通道
    if card:
        out["bdf"] = card["bdf"]
    return out


def report(found: dict) -> str:
    """把 scan 的结果打成可读清单：板子在哪、卡在哪、下一步是什么命令。"""
    lines = []
    for b in found.get("boards", []):
        if b.get("error"):
            lines.append(f"  {b.get('url') or ('串口 ' + b['port'])}：{b['error']}")
            continue
        build, ip = b["build"] or "?", b["ip"]
        where = f"串口 {b['port']}" if b.get("port") else b.get("url", "")
        net = ("没配网（SoftAP GA100VFI / ga100glitch；`scan --wifi <SSID> <口令>` 可以"
               "直接在串口上配好）" if not b["sta"] else
               f"{ip} rssi={b['rssi']}" +
               ("，HTTP 通" if (b.get("http") or {}).get("error") is None else
                f"，但 HTTP 不通：{b['http']['error']}" if b.get("http") else ""))
        lines.append(f"  板子 {where}：build {build}，I2C {b['baud']} Hz，"
                     f"战役 {b['phase'] or '-'}，{net}")
    if not found.get("boards"):
        lines.append("  没找到板子：插上 USB 线再试（`scan` 会扫全部串口），或者显式给"
                     " --board http://<设备IP> / --port /dev/ttyACM0")
    if not found.get("cards"):
        lines.append("  本机 sysfs 里没有 NVIDIA 设备：判决机必须是插着目标卡的那台 Linux 机器"
                     "（读 BAR0 要在它上面做；没 root 时读不到 config，用 sudo 再 scan 一次）")
    for c in found.get("cards", []):
        if not found.get("card") or c is not found["card"]:
            continue
        state = ("10de:20c2，健康" if c["healthy"] else
                 f"10de:{c['device']:#06x}，毒态（板子拉一次 PEX_RST 就能清）")
        lines.append(f"  卡 {c['bdf']}：{state}")
    return "\n".join(lines)


def env_sh(cfg: dict) -> str:
    """可选的一份环境变量：子命令自己会读 config.json，这份供习惯 source 的场合使用。"""
    rows = ["# ga100vfi scan 写的；source 它，或者直接跑子命令（它们自己会读 config.json）"]
    for key, name in (("board", "BOARD"), ("port", "GA_PORT"), ("bdf", "BDF")):
        if cfg.get(key):
            rows.append(f"export {name}={cfg[key]}")
    if not cfg.get("bdf"):
        rows.append("# BDF：本机没看到 10de:20c2；卡在哪台机器上就在哪台机器上 scan")
    return "\n".join(rows) + "\n"
