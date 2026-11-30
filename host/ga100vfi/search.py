"""坐标搜索：状态只有历史（发出去的坐标 + 读回来的结局）。

断电、换进程、Ctrl-C 之后重跑同一条命令就是接着搜：规划器由历史重放，不序列化内部对象。
命中即冻结 —— 窗口是唯一资产，不许"再补一发确认"。
"""
from __future__ import annotations

import json
import os
import random
import sys

from . import policy
from .adaptive import Planner, Shot, compass, code_to_mv, mv_to_code

HIT = ("goldilocks", "hit")


def align_mv(mv: int) -> int:
    """把坐标挪到 PMBus 码的格子上：发出去的与记下来的必须是同一个数。"""
    return code_to_mv(mv_to_code(mv))


def load(path: str) -> list:
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (ValueError, OSError):
        return []
    return data if isinstance(data, list) else []


def save(path: str, hist: list) -> None:
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False)
    os.replace(tmp, path)


class Search:
    def __init__(self, state: str, b: dict | None = None, seed: int | None = None):
        self.state = state
        self.b = b or policy.bounds()
        self.hist = [h for h in load(state) if h.get("outcome")]
        self.spent = 0
        self.pl = Planner(self.b["min_v"], self.b["max_v"], self.b["min_delay"],
                          self.b["max_delay"], min_pw=self.b["min_pw"],
                          max_pw=self.b["max_pw"],
                          seed_delay=self.b["seed_delay"], seed_pw=self.b["pw"],
                          rng=random.Random(seed))
        for h in self.hist:
            self.pl.record(Shot(h["vd"], h["delay"], h["pw"]), h["outcome"])

    def frozen(self) -> dict | None:
        for h in self.hist:
            if h.get("word") in HIT and not h.get("consumed"):
                return h
        return None

    def next_coord(self) -> dict | None:
        w = self.frozen()
        if w:
            print(f"search: 历史里有未处理的命中 {w['word']}（vd={w['vd']} delay={w['delay']}）"
                  f"⇒ 先取证：`python3 -m ga100vfi window -o <目录>` 然后 `fuse capture` 读全表"
                  f"（计划用 ffcalc 出，再 `fuse crosscheck` / `fuse burn`）；"
                  f"确认窗口已过去再 `python -m ga100vfi unfreeze \"<为什么>\"`",
                  file=sys.stderr)
            return None
        if self.spent >= self.b["cycle_shots"]:
            return None
        s = self.pl.next_shot()
        vd = align_mv(s.v_dip_mv)
        return {**policy.RECIPE, "vd": vd, "delay": s.delay_us,
                "pw": s.pw_us, "pulses": self.b["pulses"]}

    def record(self, word: str, vd: int, delay: int, pw: int, pulses: int,
               dsov=None, crc=None) -> None:
        self.append({"vd": vd, "delay": delay, "pw": pw, "pulses": pulses, "word": word,
                     "outcome": compass(word, dsov=dsov, crc=crc)})

    def append(self, h: dict) -> None:
        """一条历史 = 发出去的坐标 + 读回来的结局，没有别的状态。"""
        self.spent += 1
        self.hist.append(h)
        save(self.state, self.hist)
        self.pl.record(Shot(h["vd"], h["delay"], h["pw"]), h["outcome"])

    def record_result(self, r) -> None:
        """flow.run 的 on_result：判决词与规划器结局都由 flow 算好，这里只落账。

        `void` 不进历史：那一发根本没打出去，不是这个坐标的证据（红线 8）。
        """
        if r.word == "void":
            return
        self.append({"vd": r.vd, "delay": r.delay, "pw": r.pw, "pulses": r.pulses,
                     "word": r.word, "outcome": r.outcome})

    def report(self) -> str:
        tally: dict = {}
        for h in self.hist:
            tally[h["outcome"]] = tally.get(h["outcome"], 0) + 1
        out = [f"搜索状态 {self.state}：{len(self.hist)} 发有判决 "
               + " ".join(f"{k}={v}" for k, v in sorted(tally.items()))]
        w = self.frozen()
        if w:
            out.append(f"  [窗口] {w['word']} @ vd={w['vd']} delay={w['delay']} ⇒ 取证："
                       "python3 -m ga100vfi window -o <目录> → fuse capture -o <目录>/rows.txt"
                       " → ffcalc 出计划 → fuse crosscheck/burn")
        else:
            s = self.pl.next_shot()
            out.append(f"  下一发：vd={align_mv(s.v_dip_mv)} delay={s.delay_us} pw={s.pw_us}"
                       f"（本周期已花 {self.spent}/{self.b['cycle_shots']} 发）")
        return "\n".join(out)

    def dry(self, n: int = 20, assume: str = "under") -> str:
        pl = Planner(self.b["min_v"], self.b["max_v"], self.b["min_delay"],
                     self.b["max_delay"], min_pw=self.b["min_pw"],
                     max_pw=self.b["max_pw"],
                     seed_delay=self.b["seed_delay"], seed_pw=self.b["pw"])
        for h in self.hist:
            pl.record(Shot(h["vd"], h["delay"], h["pw"]), h["outcome"])
        lines = []
        for i in range(n):
            s = pl.next_shot()
            lines.append(f"{i + 1:3d}  vd={align_mv(s.v_dip_mv)}  delay={s.delay_us}  pw={s.pw_us}")
            pl.record(s, assume)
        return "\n".join(lines)

    def unfreeze(self, note: str) -> int:
        n = 0
        for h in self.hist:
            if h.get("word") in HIT and not h.get("consumed"):
                h["consumed"] = note or "未说明"
                n += 1
        save(self.state, self.hist)
        return n


def import_run(path: str, state: str, b: dict | None = None) -> int:
    """把旧运行目录的 shots.tsv 导成历史（老发数变成先验，不重付预算）。"""
    import re
    b = b or policy.bounds()
    pat = re.compile(r"vd=(\d+).*?(?:delay|d)=(-?\d+).*?-> (\w+)")
    hist = load(state)
    added = 0
    for name in ("shots.tsv", "agent.log"):
        f = os.path.join(path, name)
        if not os.path.exists(f):
            continue
        with open(f, encoding="utf-8", errors="replace") as src:
            for ln in src:
                m = pat.search(ln)
                if not m:
                    continue
                vd, delay, word = int(m.group(1)), int(m.group(2)), m.group(3)
                hist.append({"vd": align_mv(vd), "delay": delay, "pw": b["pw"],
                             "pulses": b["pulses"], "word": word,
                             "src": os.path.basename(path),
                             "outcome": compass(word)})
                added += 1
    save(state, hist)
    return added
