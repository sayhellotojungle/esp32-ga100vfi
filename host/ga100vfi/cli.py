"""命令行入口：一条命令完成部署后要做的事。

    python -m ga100vfi search  --board http://<IP> --bdf <BDF>      # 自动寻坐标
    python -m ga100vfi shot    --board http://<IP> --bdf <BDF> --vd 372 --delay 64
    python -m ga100vfi status  --board http://<IP> --bdf <BDF>
    python -m ga100vfi search  --port /dev/ttyACM0 --bdf <BDF>      # 没配 WiFi 走串口
    python -m ga100vfi window  --bdf <BDF> -o DIR                   # 命中后取证（只读）
    python -m ga100vfi fuse    --bdf <BDF> burn snap.json plan.json # 烧写（不可逆）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import flow, policy, search
from .bar0 import DEFAULT_BDF, Bar0, Bar0Unavailable, ensure_memory_enable, restore
from .board import Board, BoardError
from .classify import FuseControllerStop, snapshot
from .flow import Stop, on_bus, read_state


def _echo(text: str) -> None:
    print(f"  [板] {text}", file=sys.stderr, flush=True)


def _board(a):
    port = getattr(a, "port", "")
    if port:
        from .uart import UartBoard
        return UartBoard(port, echo=_echo if getattr(a, "echo", False) else None)
    url = a.board or os.environ.get("BOARD")
    if not url:
        raise SystemExit("要联系毛刺板：--board http://<设备IP>（或环境变量 BOARD），"
                         "没配 WiFi 就 --port /dev/ttyACM0")
    return Board(url)


def _cfg(a) -> dict:
    cfg = dict(policy.PACING)
    cfg["first_read_s"] = a.first_read
    cfg["confirm_reads"] = a.confirm_reads
    cfg["settle_ms"] = a.settle_ms
    return cfg


def _out_dir(a, tag: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return a.out or os.path.join(os.environ.get("GA_BASE", os.path.expanduser("~/ga100vfi")),
                                 "logs", f"{stamp}-{tag}")


def _pf_kwargs(a) -> dict:
    return dict(fw=a.expect_fw, baud=a.expect_baud, wait_card_s=a.wait_card)


def cmd_search(a) -> int:
    b = policy.bounds(min_v=a.min_v, max_v=a.max_v, min_delay=a.min_delay,
                      max_delay=a.max_delay, cycle_shots=a.max_shots, pw=a.pw,
                      min_pw=a.min_pw, max_pw=a.max_pw, pulses=a.pulses)
    sr = search.Search(a.state, b, seed=a.seed)
    print(sr.report().splitlines()[0])
    out = _out_dir(a, "search")
    try:
        flow.run(_board(a), a.bdf, sr.next_coord, a.max_shots, _cfg(a), out,
                 _pf_kwargs(a), revert=a.revert, on_result=sr.record_result)
    except Stop as exc:
        print(f"[停] {exc}", file=sys.stderr)
        print(sr.report())
        return 3
    print(sr.report())
    return 0 if any(h.get("word") in policy.HIT for h in sr.hist[-1:]) else 1


def cmd_shot(a) -> int:
    vd = search.align_mv(a.vd)
    if vd != a.vd:
        print(f"vd={a.vd} 不是 PMBus 码的格子：发 vd={vd}（LSB 6.25 mV）")
    if not 0 <= a.delay <= policy.FW_MAX_TIME_US:
        raise policy.BadBand(f"delay 必须非负（板子对负相位直接拒），现在 {a.delay} µs")
    if not policy.LIMITS["min_v"] <= vd <= policy.LIMITS["max_v"]:
        print(f"[注意] vd={vd} 在默认安全带 {policy.LIMITS['min_v']}.."
              f"{policy.LIMITS['max_v']} mV 之外：这一发的几何没有生存数据背书")
    c = policy.coord(vd, a.delay, pw=a.pw, pulses=a.pulses)
    spent = {"n": 0}

    def nxt():
        left = a.shots - spent["n"]
        return None if left <= 0 else flow.Burst(c, left)

    def tally(r):
        spent["n"] += 1

    try:
        res = flow.run(_board(a), a.bdf, nxt, a.shots, _cfg(a), _out_dir(a, "shot"),
                       _pf_kwargs(a), revert=a.revert, on_result=tally)
    except Stop as exc:
        print(f"[停] {exc}", file=sys.stderr)
        return 3
    return 0 if any(r.word in policy.HIT for r in res) else 1


def cmd_status(a) -> int:
    print(json.dumps(flow.status(_board(a), a.bdf), indent=2, ensure_ascii=False))
    if os.path.exists(a.state):
        print(search.Search(a.state).report())
    return 0


def cmd_window(a) -> int:
    """命中后的第一道取证，全部只读（classify 固有的一次 DSOV 写）。

    它只回答「窗口开没开」；「能不能烧」要 CMD_SENSE 之后看 ENABLE_FUSE_PROGRAM，
    那是 `fuse capture`（自己会发）与 `fuse probe` 的事。
    """
    os.makedirs(a.out, exist_ok=True)
    if not on_bus(a.bdf):
        print(f"{a.bdf} 不在总线上：窗口随卡一起没了。", file=sys.stderr)
        return 2
    if ensure_memory_enable(a.bdf) is None:
        print(f"{a.bdf} 配置空间不可达。", file=sys.stderr)
        return 2
    try:
        v = read_state(a.bdf, confirm_reads=2).as_dict()
        with Bar0(a.bdf) as bar:
            shadow = snapshot(bar)
    except FuseControllerStop as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 4
    except Bar0Unavailable as exc:
        print(f"读不到：{exc}", file=sys.stderr)
        return 2
    with open(os.path.join(a.out, "window.json"), "w", encoding="utf-8") as f:
        json.dump({"verdict": v, "shadow": shadow}, f, indent=2, ensure_ascii=False)
    print(json.dumps(v["checks"], indent=2))
    print("窗口判据：" + ("全部通过" if v["passed"] else "未全通过（看上面的分项）"))
    rows = os.path.join(a.out, "rows.txt")
    print("下一步：熔丝全表取证 —— 一遍 CMD_READ + 抽样复核（CMD_SENSE 由 capture 自己发："
          "读表前唤回 ENABLE_FUSE_PROGRAM，收尾复判窗口）")
    print(f"  python -m ga100vfi fuse capture --bdf {a.bdf} -o {rows}")
    print("之后：计划由 ffcalc gen/sim/verify 出，与 crosscheck 互相对账，再按红线 10 先试烧一条")
    print(f"  python -m ga100vfi fuse crosscheck --bdf {a.bdf} {rows} <plan.json>")
    print(f"  python -m ga100vfi fuse burn --bdf {a.bdf} {rows} <plan.json>")
    return 0 if v["passed"] else 1


def cmd_burn_status(a) -> int:
    try:
        v = read_state(a.bdf).as_dict()
    except FuseControllerStop as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 4
    except Bar0Unavailable as exc:
        print(f"读不到 {a.bdf}：{exc}（卡没绑驱动时先跑 `status` 或 `fuse wake` 给它开 memory decode）",
              file=sys.stderr)
        return 2
    print(json.dumps(v, indent=2, ensure_ascii=False))
    return 0


def cmd_dry(a) -> int:
    print(search.Search(a.state, policy.bounds(min_v=a.min_v, max_v=a.max_v,
                                              min_delay=a.min_delay,
                                              max_delay=a.max_delay)).dry(a.shots))
    return 0


def cmd_stop(a) -> int:
    """收掉板子上挂着的那一轮（被打断在判决之前时最容易留下）。"""
    b = _board(a)
    b.stop()
    if a.revert:
        b.cmd("w")
    print(json.dumps(b.campaign_state(), indent=2, ensure_ascii=False))
    return 0


def cmd_reset(a) -> int:
    """让板子拉一次 PEX_RST：卡离链或 BAR0 读回全 1 时的第一下，不碰电压、不 rescan。"""
    b = _board(a)
    if (b.campaign_state() or {}).get("running"):
        print("板子上还挂着战役：先 `ga100vfi stop`（战役执行期间按复位等于改那一发）",
              file=sys.stderr)
        return 3
    b.reset(a.hold)
    # 复位会把 BAR 寄存器清成 0：内核的分配还在，设备却不在解码，MMIO 全读回 1。这里按
    # 内核那份地址重写一遍（开火路径每发都这么做），否则读不到的窗口会被误判成卡死。
    try:
        back = restore(bdf=a.bdf, wait_s=a.settle, settle_s=0.0)
    except (FileNotFoundError, Bar0Unavailable) as exc:
        print(f"复位之后 {a.bdf} 没回来：{exc}", file=sys.stderr)
        return 3
    st = flow.status(b, a.bdf)
    print(json.dumps(st, indent=2, ensure_ascii=False))
    win = st.get("window")
    if isinstance(win, dict):
        print("卡回来了：" + ("窗口开着" if win.get("passed") else "窗口判据未全过（正常：还没打中）"))
        return 0
    where = "配置空间都不答" if not back else "config 答但 BAR0 仍读回全 1"
    print(f"还是读不到窗口（{where}）", file=sys.stderr)
    print("     再按一次 `ga100vfi reset --hold 5`；仍不行按红线走：重启判决机让内核重新枚举"
          "（POST 拉同一根线），再不行断电 ≥30 s。", file=sys.stderr)
    return 3


def cmd_unfreeze(a) -> int:
    n = search.Search(a.state).unfreeze(a.note)
    print(f"unfreeze: {n} 处命中记为已处理（理由：{a.note or '未说明'}）")
    return 0


def cmd_import(a) -> int:
    n = search.import_run(a.run, a.state)
    print(f"import: 从 {a.run} 导入 {n} 发")
    return 0 if n else 2


def cmd_fuse(a) -> int:
    from . import burn
    return burn.main(["--bdf", a.bdf] + a.rest)


def cmd_flash(a) -> int:
    url = (a.board or os.environ.get("BOARD") or "").rstrip("/")
    if not url:
        print("OTA 只走 HTTP：--board http://<设备IP>", file=sys.stderr)
        return 2
    with open(a.img, "rb") as f:
        blob = f.read()
    print(f"上传 {a.img}（{len(blob)} 字节）…")
    import urllib.request
    req = urllib.request.Request(url + "/api/ota", data=blob,
                                 method="POST", headers={"Content-Type": "application/octet-stream"})
    try:
        print(urllib.request.urlopen(req, timeout=120).read().decode(errors="replace").strip())
    except Exception as exc:                                # noqa: BLE001
        print(f"OTA 失败：{exc}", file=sys.stderr)
        return 1
    print("板子已重启；等 5 s 后回读 build。")
    time.sleep(5)
    build = Board(url).build()
    print(f"板子自报 build = {build}")
    return 0


def _common(p, board=True):
    if board:
        p.add_argument("--board", default="", help="毛刺板地址（http://<IP>），或环境变量 BOARD")
        p.add_argument("--port", default=os.environ.get("GA_PORT", ""),
                       help="串口通道（/dev/ttyACM0 或 COM7）：给了它就不看 --board")
        p.add_argument("--echo", action="store_true", help="把板子串口说的话转到 stderr")
    p.add_argument("--bdf", default=os.environ.get("BDF", DEFAULT_BDF), help="目标卡 PCIe BDF")
    p.add_argument("--expect-fw", default=policy.FW, help=f"期望固件版本（{policy.FW}，any 放行）")
    p.add_argument("--expect-baud", type=int, default=policy.BAUD,
                   help=f"期望 I2C 速率（{policy.BAUD}，0 放行）")
    p.add_argument("--wait-card", type=int, default=policy.PACING["wait_card_s"],
                   help="等卡回到 PCIe 的秒数")
    p.add_argument("--settle-ms", type=int, default=policy.PACING["settle_ms"],
                   help="板子打完一发到要判决之间的静默")
    p.add_argument("--first-read", type=float, default=policy.PACING["first_read_s"],
                   help="一发之后到第一次开 BAR0 的秒数（红线：卡还在自己的启动窗里时读熔丝块）")
    p.add_argument("--confirm-reads", type=int, default=policy.PACING["confirm_reads"],
                   help="对熔丝块的读数次数：2 = 连读两次一致才盖章")
    p.add_argument("--out", default="", help="本次运行的证据目录")
    p.add_argument("--revert", action="store_true", help="收尾把 VRM 交回 PWM-VID（会关掉窗口）")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="ga100vfi", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="自动搜索坐标直到窗口打开")
    s.add_argument("--state", default=os.path.join(
        os.environ.get("GA_BASE", os.path.expanduser("~/ga100vfi")), "state", "search.json"),
        help="搜索历史（发过的坐标 + 读回的结局）：断电之后靠它续")
    s.add_argument("--seed", type=int, default=None, help="规划器随机种子（复现这一次搜索）")
    s.add_argument("--min-v", type=int, default=None,
                   help=f"电压带下界 mV（默认 {policy.LIMITS['min_v']}；6.25 mV 一格）")
    s.add_argument("--max-v", type=int, default=None,
                   help=f"电压带上界 mV（默认 {policy.LIMITS['max_v']}）")
    s.add_argument("--min-delay", type=int, default=None,
                   help=f"相位带下界 µs（默认 {policy.LIMITS['min_delay']}）")
    s.add_argument("--max-delay", type=int, default=None,
                   help=f"相位带上界 µs（默认 {policy.LIMITS['max_delay']}）")
    s.add_argument("--pw", type=int, default=None,
                   help=f"脉宽种子 µs（默认 {policy.RECIPE['pw']}；规划器在 --min-pw..--max-pw 里搜它）")
    s.add_argument("--min-pw", type=int, default=None,
                   help=f"脉宽下界 µs（默认 {policy.LIMITS['min_pw']}）")
    s.add_argument("--max-pw", type=int, default=None,
                   help=f"脉宽上界 µs（默认 {policy.LIMITS['max_pw']}）")
    s.add_argument("--pulses", type=int, default=None,
                   help=f"一发里几个脉冲（默认 {policy.RECIPE['pulses']}，固件允许 1..16）")
    s.add_argument("--max-shots", type=int, default=policy.LIMITS["cycle_shots"],
                   help="本次（一个电源周期）最多打几发")
    _common(s)
    s.set_defaults(fn=cmd_search)

    h = sub.add_parser("shot", help="指定坐标开火（可重复同一坐标）")
    h.add_argument("--vd", type=int, default=policy.V_DEFAULT,
                   help=f"这一发的欠压深度 mV（默认 {policy.V_DEFAULT}；不是码的格子会就近对齐）")
    h.add_argument("--delay", type=int, default=policy.LIMITS["seed_delay"],
                   help=f"脉冲串相对 PEX_RST 释放沿的相位 µs（默认 {policy.LIMITS['seed_delay']}）")
    h.add_argument("--pw", type=int, default=policy.RECIPE["pw"],
                   help=f"单个脉冲的宽度 µs（默认按配方 {policy.RECIPE['pw']}）")
    h.add_argument("--pulses", type=int, default=policy.RECIPE["pulses"],
                   help=f"一发里几个脉冲（默认 {policy.RECIPE['pulses']}，固件允许 1..16）")
    h.add_argument("--shots", type=int, default=1,
                   help="同一坐标连发几发（一次战役；命中/over 提前收手，void 换一轮重打）")
    _common(h)
    h.set_defaults(fn=cmd_shot)

    st = sub.add_parser("status", help="板子 + 卡 + 搜索状态")
    st.add_argument("--state", default=os.path.join(
        os.environ.get("GA_BASE", os.path.expanduser("~/ga100vfi")), "state", "search.json"))
    _common(st)
    st.set_defaults(fn=cmd_status)

    w = sub.add_parser("window", help="命中后取证（只读）")
    w.add_argument("-o", "--out", required=True, help="取证目录")
    w.add_argument("--bdf", default=os.environ.get("BDF", DEFAULT_BDF))
    w.set_defaults(fn=cmd_window)

    bs = sub.add_parser("verify", help="只读一次窗口判据")
    bs.add_argument("--bdf", default=os.environ.get("BDF", DEFAULT_BDF))
    bs.set_defaults(fn=cmd_burn_status)

    d = sub.add_parser("dry", help="不开火：列出接下来 N 发的坐标")
    d.add_argument("--state", default=os.path.join(
        os.environ.get("GA_BASE", os.path.expanduser("~/ga100vfi")), "state", "search.json"))
    d.add_argument("--shots", type=int, default=20)
    d.add_argument("--min-v", type=int, default=None)
    d.add_argument("--max-v", type=int, default=None)
    d.add_argument("--min-delay", type=int, default=None)
    d.add_argument("--max-delay", type=int, default=None)
    d.set_defaults(fn=cmd_dry)

    sp = sub.add_parser("stop", help="收掉板子上挂着的那一轮战役（被打断在判决之前时用它）")
    _common(sp)
    sp.set_defaults(fn=cmd_stop)

    r = sub.add_parser("reset", help="让板子拉一次 PEX_RST（卡离链、BAR0 读回全 1 时的第一下）")
    r.add_argument("--hold", type=float, default=2.0,
                   help="拉低几秒；毒态（device id 读成 0x2080）按 5 s")
    r.add_argument("--settle", type=float, default=4.0,
                   help="释放后最多等几秒让卡回链（顺带照内核那份地址重写 BAR0）")
    _common(r)
    r.set_defaults(fn=cmd_reset)

    u = sub.add_parser("unfreeze", help="认账：命中已处理，允许继续搜")
    u.add_argument("--state", default=os.path.join(
        os.environ.get("GA_BASE", os.path.expanduser("~/ga100vfi")), "state", "search.json"))
    u.add_argument("note", nargs="?", default="")
    u.set_defaults(fn=cmd_unfreeze)

    i = sub.add_parser("import", help="把已跑过的运行目录的判决导入搜索状态")
    i.add_argument("run")
    i.add_argument("--state", default=os.path.join(
        os.environ.get("GA_BASE", os.path.expanduser("~/ga100vfi")), "state", "search.json"))
    i.set_defaults(fn=cmd_import)

    f = sub.add_parser("flash", help="OTA 升级板子固件并回读 build")
    f.add_argument("--board", default="")
    f.add_argument("--img", required=True)
    f.set_defaults(fn=cmd_flash)

    b = sub.add_parser("fuse", help="熔丝操作（status/capture/crosscheck/burn/diffrows/wake/rir）")
    b.add_argument("--bdf", default=os.environ.get("BDF", DEFAULT_BDF))
    b.add_argument("rest", nargs=argparse.REMAINDER)
    b.set_defaults(fn=cmd_fuse)

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        print("中断：状态已落盘，重跑同一条命令即接着做。", file=sys.stderr)
        return 130
    except FuseControllerStop as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 4
    except policy.BadBand as exc:
        print(f"[停] {exc}", file=sys.stderr)
        return 2
    except BoardError as exc:
        print(f"[停] {exc}\n     板子没答上：ping 一下、看页面还在不在；"
              "台账已写到这里，重跑同一条命令即接着做", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
