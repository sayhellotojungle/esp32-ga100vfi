"""毛刺板的串口通道：与 HTTP 通道同一套动作，覆盖必须碰到板子的命令。

一条串口只能有一个读者：这条通道被判决循环占着的时候别再开串口终端，也别同时跑
两个判决进程。板子说的话只有没被当成回话的那部分会交给 echo。
"""
from __future__ import annotations

import json
import time
from collections import deque

from .board import BoardError, Link

COMMAND_MAX = 255


def _open(port: str, baudrate: int):
    try:
        import serial
    except ImportError:
        raise SystemExit("--port 要 pyserial：python3 -m pip install pyserial")
    s = serial.Serial()
    s.port = port
    s.baudrate = baudrate
    s.timeout = 0
    s.dtr = False
    s.rts = False
    try:
        s.open()
    except serial.SerialException as exc:
        raise BoardError(f"{port}: {exc}") from None
    return s


class UartBoard(Link):
    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 6.0,
                 cmd_s: float = 0.5, echo=None):
        super().__init__()
        self._s = _open(port, baudrate)
        self.port = port
        self.url = f"serial://{port}"
        self.timeout = timeout
        self.cmd_s = cmd_s
        self.echo = echo
        self._buf = b""
        self._noise = deque((), 12)

    def close(self) -> None:
        self._s.close()

    def _collect(self) -> list[str]:
        while getattr(self._s, "in_waiting", 0):
            self._buf += self._s.read(min(4096, int(self._s.in_waiting)))
        lines = []
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            text = raw.decode(errors="replace").strip()
            if text:
                lines.append(text)
        return lines

    def _write(self, blob: bytes) -> None:
        if len(blob) > COMMAND_MAX:
            raise BoardError(f"命令超过 {COMMAND_MAX} 字节：{blob[:40]!r}…")
        try:
            self._s.write(blob + b"\n")
            self._s.flush()
        except OSError as exc:
            raise BoardError(f"{self.port}: {exc}") from None

    def _send(self, line: str) -> None:
        self._write(line.encode("ascii", "replace"))

    def _raw(self, frame: bytes) -> None:
        self._write(frame)

    def _ask(self, command: str, match, timeout: float | None = None):
        self._send(command)
        limit = timeout or self.timeout
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            for text in self._collect():
                value = match(text)
                if value is not None:
                    return value
                self._noise.append(text)
                if self.echo:
                    self.echo(text)
            time.sleep(0.01)
        raise BoardError(f"{command[:60]}: 串口在 {limit:g}s 内等不到回话"
                         f"（板子最近说：{' / '.join(self._noise) or '无'}）")

    def _json_line(self, prefix: str, text: str):
        body = text[len(prefix):].lstrip() if text.startswith(prefix) else ""
        if not body.startswith("{"):
            return None
        try:
            return json.loads(body)
        except ValueError:
            return None

    def status(self) -> dict:
        return self._ask("@S", lambda t: self._json_line("status", t))

    def campaign_state(self) -> dict:
        return self._ask("@C status", lambda t: self._json_line("campaign", t))

    def cmd(self, line: str) -> str:
        """控制命令（j/J/w）：不等固定回话，把板子接着说的话读干净即可。"""
        self._send(line)
        seen = []
        deadline = time.monotonic() + self.cmd_s
        quiet = time.monotonic() + 0.15
        while time.monotonic() < deadline and time.monotonic() < quiet:
            got = self._collect()
            if got:
                seen += got
                quiet = time.monotonic() + 0.15
            else:
                time.sleep(0.01)
        seen += self._collect()
        if self.echo:
            for text in seen:
                self.echo(text)
        return "\n".join(seen)

    def start(self, params: dict) -> str:
        opts = " ".join(f"{k}={v}" for k, v in params.items() if k != "op")
        return self._ask("@C start " + opts,
                         lambda t: t if "campaign: started" in t or "ERR" in t else None)

    def stop(self) -> str:
        self._send("@C stop")
        return "stopping"

    def verdict(self, session: int, attempt: int, word: str) -> bool:
        try:
            return self._ask(f"@V {session} {attempt} {word}",
                             lambda t: t.startswith("verdict accepted")
                             if t.startswith("verdict ") else None) is True
        except BoardError:
            return False
