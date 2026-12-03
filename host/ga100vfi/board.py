"""毛刺板的通道。HTTP 走这里，串口走 uart.py，两者共用 Link 里的动作与闸门。

板子对缺参数的请求是直接拒绝的，所以参数由 policy.WIRE 给全，这里不补默认值。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request


class BoardError(RuntimeError):
    pass


class Link:
    """通道公共部分：子类只要给 status()、cmd()、_raw()。"""

    def __init__(self):
        self._seq = 0

    def campaign_state(self) -> dict:
        return self.status().get("campaign", {}) or {}

    def build(self) -> str:
        return str((self.status().get("net") or {}).get("build", ""))

    def reset(self, hold_s: float = 2) -> None:
        """请求板子拉一次 PEX_RST：只拉低再释放，不做其他操作。"""
        self.cmd("j")
        time.sleep(hold_s)
        self.cmd("J")

    def heartbeat(self, info: dict) -> bool:
        """判决方心跳（板子 peer.c 的 @A 帧）：可打印 ASCII、整帧不超长度上限。

        可观测性不是闸门：心跳失败绝不影响判决，所以这里只返回成败。
        """
        clean = {k: "".join(ch for ch in str(v) if 0x20 <= ord(ch) <= 0x7E)[:24]
                 for k, v in info.items()}
        try:
            frame = (f"@A seq={self._seq} " +
                     json.dumps(clean, separators=(",", ":"),
                                ensure_ascii=True)).encode("ascii")[:240]
        except UnicodeEncodeError:
            return False
        try:
            self._raw(frame)
        except BoardError:
            return False
        self._seq += 1
        return True


class Board(Link):
    """HTTP 入口：/api/status、/api/cmd、/api/campaign、/api/verdict。"""

    def __init__(self, url: str, timeout: float = 4.0):
        super().__init__()
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _open(self, path: str, data: bytes | None = None) -> str:
        req = urllib.request.Request(self.url + path, data=data,
                                     headers={"Cache-Control": "no-cache"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read().decode(errors="replace")
        except urllib.error.URLError as exc:
            raise BoardError(f"{self.url}{path}: {exc}") from None

    def status(self) -> dict:
        return json.loads(self._open("/api/status"))

    def cmd(self, line: str) -> str:
        return self._open("/api/cmd", line.encode("ascii"))

    def start(self, params: dict) -> str:
        return self._open("/api/campaign?" + urllib.parse.urlencode(params))

    def stop(self) -> str:
        return self._open("/api/campaign?op=stop")

    def verdict(self, session: int, attempt: int, word: str) -> bool:
        q = urllib.parse.urlencode({"session": session, "attempt": attempt, "r": word})
        try:
            return self._open("/api/verdict?" + q).strip() == "ok"
        except BoardError:
            return False

    def _raw(self, frame: bytes) -> None:
        self._open("/api/cmd", frame)
