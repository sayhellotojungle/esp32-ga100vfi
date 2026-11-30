from __future__ import annotations

import mmap
import os
import struct
import time

DEFAULT_BDF = "0000:1a:00.0"
DEFAULT_SIZE = 16 << 20
DEFAULT_BRIDGE = os.environ.get("GA_BRIDGE", "0000:00:01.0")
HEALTHY_DEVICE_ID = 0x20C2
PCI_CAP_ID_PCIE = 0x10
PCIEXP_LINK_STATUS = 0x12

def _probe(msg: str) -> None:
    path = os.environ.get("GA_PROBE_LOG") or os.path.expandvars("$HOME/ga100vfi/logs/probe.log")
    if path == "off":
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {os.getpid()} bar0: {msg}\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass

def link_state(bridge: str = DEFAULT_BRIDGE) -> dict:
    path = f"/sys/bus/pci/devices/{bridge}/config"
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return {}
    try:
        ptr = struct.unpack("<B", os.pread(fd, 1, 0x34))[0]
        for _ in range(48):
            if ptr < 0x40 or ptr == 0xFF:
                break
            hdr = os.pread(fd, 2, ptr)
            if len(hdr) < 2:
                break
            if hdr[0] == PCI_CAP_ID_PCIE:
                sta = struct.unpack("<H", os.pread(fd, 2, ptr + PCIEXP_LINK_STATUS))[0]
                return {"cap": ptr, "status": sta,
                        "speed": sta & 0xF, "width": (sta >> 4) & 0x3F,
                        "training": (sta >> 11) & 1, "dll_active": (sta >> 13) & 1}
            ptr = hdr[1]
        return {}
    finally:
        os.close(fd)

class Bar0Unavailable(RuntimeError):
    pass

def device_ids(bdf: str = DEFAULT_BDF):
    try:
        fd = os.open(f"/sys/bus/pci/devices/{bdf}/config", os.O_RDONLY)
    except OSError:
        return None
    try:
        vd = struct.unpack("<I", os.pread(fd, 4, 0x00))[0]
    finally:
        os.close(fd)
    if vd == 0xFFFFFFFF:
        return None
    return vd & 0xFFFF, (vd >> 16) & 0xFFFF

def link_evidence(bridge: str = DEFAULT_BRIDGE) -> dict:
    return link_state(bridge)

def card_answers_config(bdf: str = DEFAULT_BDF) -> tuple:
    ids = device_ids(bdf)
    if ids is None:
        _probe(f"gate REFUSE {bdf}: config all-ones / off the bus")
        raise Bar0Unavailable(f"{bdf} does not answer config space: link is gone; no BAR0 session")
    ven, dev = ids
    _probe(f"gate {bdf} config id={ven:04x}:{dev:04x}")
    if ven == 0x10DE and dev != HEALTHY_DEVICE_ID:
        _probe(f"gate REFUSE {bdf}: poisoned device id {dev:#06x}")
        raise Bar0Unavailable(
            f"{bdf} reads {ven:04x}:{dev:04x}, not 10de:{HEALTHY_DEVICE_ID:#06x} "
            f"-- that is the poisoned-controller config fingerprint (安全红线 1: no BAR0 "
            f"reads after a trip). Clear it with the board's PEX_RST, then re-check.")
    return ids

def require_mapped(bdf: str = DEFAULT_BDF, bridge: str = DEFAULT_BRIDGE) -> None:
    if os.environ.get("GA_SKIP_LINK_GATE"):
        return
    try:
        card_answers_config(bdf)
    except Bar0Unavailable as exc:
        sta = link_evidence(bridge)
        raise Bar0Unavailable(f"{exc} | {bridge} LinkStatus="
                              f"{sta.get('status', 0):#06x} dll_active={sta.get('dll_active', 0)}"
                              if sta else str(exc)) from None

def _resource0_start(bdf: str) -> int:
    path = f"/sys/bus/pci/devices/{bdf}/resource"
    try:
        with open(path) as f:
            return int(f.readline().split()[0], 16)
    except FileNotFoundError as e:
        raise FileNotFoundError(f"PCI device {bdf} not found ({path})") from e

def command_reg(bdf: str = DEFAULT_BDF):
    try:
        fd = os.open(f"/sys/bus/pci/devices/{bdf}/config", os.O_RDONLY)
    except OSError:
        return None
    try:
        return struct.unpack("<H", os.pread(fd, 2, 0x04))[0]
    except OSError:
        return None
    finally:
        os.close(fd)

def bar0_first_word(bdf: str = DEFAULT_BDF):
    """探一下 BAR0 到没到：走与 Bar0 相同的 mmap 路径。

    sysfs `pread(resource0)` 有的内核直接 EIO（实测那台 strict_iomem 生效的机器：pread
    报 EIO，同一时刻 mmap 读到 FUSECTRL=IDLE）。拿它当判据会把"解码已通"报成"读不到"。
    """
    try:
        with Bar0(bdf) as bar:
            return bar.rd32(0)
    except (Bar0Unavailable, OSError, ValueError):
        return None

def _pwrite(fd: int, data: bytes, offset: int) -> int:
    try:
        return os.pwrite(fd, data, offset)
    except AttributeError:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.write(fd, data)

def ensure_memory_enable(bdf: str = DEFAULT_BDF):
    cmd = command_reg(bdf)
    if cmd is None or cmd == 0xFFFF:
        return None
    card_answers_config(bdf)
    before_cmd = cmd
    if not cmd & 0x0002:
        _probe(f"wake {bdf}: COMMAND {cmd:#06x} -> {cmd | 0x0002:#06x} (mem decode on)")
        fd = os.open(f"/sys/bus/pci/devices/{bdf}/config", os.O_RDWR)
        try:
            _pwrite(fd, struct.pack("<H", cmd | 0x0002), 0x04)
        finally:
            os.close(fd)
    after = command_reg(bdf) or 0
    word = bar0_first_word(bdf)
    return {"before": before_cmd, "after": after, "changed": after != before_cmd,
            "bar0_ok": word not in (None, 0xFFFFFFFF)}

def restore(bdf: str = DEFAULT_BDF, wait_s: float = 0.25,
            settle_s: float = 0.15) -> bool:
    if settle_s > 0:
        time.sleep(min(settle_s, wait_s))
    start = _resource0_start(bdf)
    cfg_path = f"/sys/bus/pci/devices/{bdf}/config"
    deadline = time.monotonic() + max(0.0, wait_s - settle_s)
    _probe(f"restore {bdf}: open {cfg_path} O_RDWR")
    try:
        fd = os.open(cfg_path, os.O_RDWR)
    except PermissionError as e:
        raise PermissionError(f"cannot open {cfg_path} (run with sudo)") from e
    except FileNotFoundError as e:
        raise FileNotFoundError(f"PCI device {bdf} not found ({cfg_path})") from e
    try:
        while True:
            vd = struct.unpack("<I", os.pread(fd, 4, 0x00))[0]
            if vd != 0xFFFFFFFF:
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        bar0 = struct.unpack("<I", os.pread(fd, 4, 0x10))[0]
        require_mapped(bdf)
        if (bar0 & 0xFFFFFFF0) != (start & 0xFFFFFFF0):
            os.pwrite(fd, struct.pack("<I", start & 0xFFFFFFFF), 0x10)
    finally:
        os.close(fd)
    return ensure_memory_enable(bdf) is not None

class Bar0:

    def __init__(self, bdf: str = DEFAULT_BDF, size: int = DEFAULT_SIZE):
        self.bdf = bdf
        self.path = f"/sys/bus/pci/devices/{bdf}/resource0"
        require_mapped(bdf)
        self.fd = os.open(self.path, os.O_RDWR | os.O_SYNC)
        try:
            self.mm = mmap.mmap(self.fd, size, mmap.MAP_SHARED,
                                mmap.PROT_READ | mmap.PROT_WRITE)
        except Exception:
            os.close(self.fd)
            raise
        self.guard_reads = not os.environ.get("GA_SKIP_LINK_GATE")
        _probe(f"mmap {self.path} size={size} guard_reads={self.guard_reads}")
        self._first_access = True

    def _alive(self) -> None:
        if self.guard_reads:
            card_answers_config(self.bdf)

    def rd32(self, off: int) -> int:
        self._alive()
        if self._first_access:
            self._first_access = False
            _probe(f"first MMIO read {self.bdf} off={off:#x}")
        return struct.unpack_from("<I", self.mm, off)[0]

    def wr32(self, off: int, value: int) -> None:
        self._alive()
        if self._first_access:
            self._first_access = False
            _probe(f"first MMIO write {self.bdf} off={off:#x} value={value:#010x}")
        struct.pack_into("<I", self.mm, off, value & 0xFFFFFFFF)

    def close(self) -> None:
        self.mm.close()
        os.close(self.fd)

    def __enter__(self) -> "Bar0":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
