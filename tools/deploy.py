"""把 host/ 装到判决机上，并断言装好之后判决链是完整的。

用法（Windows，需要 paramiko）：
    set BENCH_HOST=<判决机IP> && set BENCH_USER=<登录名> && set BENCH_PW=<口令>
    python tools/deploy.py

地址与口令不留默认值：仓库里写死一台判决机，等于给下一个用它的人一个不是他的目标。
"""
import io
import os
import posixpath
import re
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOST = os.environ.get("BENCH_HOST")
USER = os.environ.get("BENCH_USER", "root")
PW = os.environ.get("BENCH_PW")
KEY = os.environ.get("BENCH_KEY")
PREFIX = os.environ.get("BENCH_PREFIX")


def versions() -> str:
    """固件、主机包、规程三处版本号必须一致：开火闸门拿它比对板子自报的 build。"""
    fw = re.search(r'#define\s+GA_FW_VERSION\s+"([^"]+)"',
                   (REPO / "main" / "board.h").read_text(encoding="utf-8"))
    pkg = re.search(r'^version\s*=\s*"([^"]+)"',
                    (REPO / "host" / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    pol = re.search(r'^FW = "([^"]+)"',
                    (REPO / "host" / "ga100vfi" / "policy.py").read_text(encoding="utf-8"), re.M)
    if not (fw and pkg and pol):
        sys.exit("找不到版本号：main/board.h、host/pyproject.toml、host/ga100vfi/policy.py")
    if not (fw.group(1) == pkg.group(1) == pol.group(1)):
        sys.exit(f"版本不一致：board.h={fw.group(1)} pyproject={pkg.group(1)} policy.py={pol.group(1)}")
    print(f"[ok] 版本一致：{fw.group(1)}")
    return fw.group(1)


def bundle() -> bytes:
    import py_compile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in sorted((REPO / "host").rglob("*")):
            if not p.is_file() or "__pycache__" in p.parts \
                    or p.suffix not in (".py", ".toml", ".json", ".sh"):
                continue
            rel = p.relative_to(REPO).as_posix()
            src = p.read_text(encoding="utf-8")
            if p.suffix == ".py":
                py_compile.compile(str(p), doraise=True)
            payload = io.BytesIO(src.replace("\r\n", "\n").encode("utf-8"))
            info = tarfile.TarInfo(rel)
            info.size = len(payload.getvalue())
            # install.sh 是要被 `sh` 或被放进 PATH 的东西：别以 0600 落过去
            info.mode = 0o755 if p.suffix == ".sh" else 0o644
            tar.addfile(info, payload)
    print(f"[ok] 打包 host/（{len(buf.getvalue()) // 1024} KiB，全部 py_compile 通过）")
    return buf.getvalue()


def main() -> int:
    fw = versions()
    if not HOST or not (PW or KEY):
        sys.exit("必须给 BENCH_HOST 与 BENCH_PW（或 BENCH_KEY）：判决机地址与口令不进仓库")
    try:
        import paramiko
    except ImportError:
        sys.exit("部署这一步要 paramiko：python -m pip install paramiko")
    blob = bundle()
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(HOST, username=USER, password=PW, key_filename=KEY)
    with cli.open_sftp() as sftp:
        home = sftp.normalize(".")
        prefix = PREFIX or posixpath.join(home, "ga100vfi")
        for d in (prefix, posixpath.join(prefix, "logs"), posixpath.join(prefix, "state")):
            try:
                sftp.mkdir(d)
            except IOError:
                pass
        with sftp.open(posixpath.join(prefix, "host.tgz"), "wb") as f:
            f.write(blob)

    def run(cmd: str) -> tuple:
        _, out, err = cli.exec_command(cmd)
        text = out.read().decode(errors="replace") + err.read().decode(errors="replace")
        return out.channel.recv_exit_status(), text.strip()

    code, text = run(f"cd {prefix} && rm -rf host && tar xzf host.tgz && rm host.tgz "
                     f"&& cd host && PYTHONPATH=. python3 -c \""
                     f"from ga100vfi import flow, policy, search, burn, classify, discover;"
                     f"assert policy.FW == '{fw}', policy.FW;"
                     f"print('[ok] 判决链 import 成功，policy.FW=' + policy.FW)\"")
    print(text or "(无输出)")
    if code:
        print("[!!] 部署后自检失败：装了但没有防护的包比部署失败更危险", file=sys.stderr)
        return 1
    print(f"\n装到 {prefix}/host。接下来两条（读 BAR0 要 root）：\n"
          f"  sh {prefix}/host/install.sh\n"
          f"  sudo -E ga100vfi scan && sudo -E ga100vfi search")
    print("  （install.sh 在 PATH 上放 ga100vfi 并装 pyserial；scan 把板子的 ip 与卡的 BDF"
          "写进 ~/ga100vfi/config.json，之后不用再带地址）")
    cli.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
