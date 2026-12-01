#!/bin/sh
# 判决机上的一键安装：把 host/ 整个拷过去，然后 `sh host/install.sh`。
#
# 它只做四件事，全部可核对：
#   1. 确认 Python 够新（3.10+：标注里有 X | None）
#   2. 装 pyserial（只有走串口那条通道才要；--no-serial 跳过）
#   3. 在 PATH 上放一个 ga100vfi 包装脚本，指向本目录 —— 不 pip install，
#      因为读 BAR0 必须 root，而 sudo 会把 --user 装的那份 site-packages 挡在门外
#   4. 自检（import + --help），然后告诉你第一条该敲的命令
#
# 参数：--no-serial 跳过 pyserial；--user 装到 ~/.local/bin；--no-wrapper 只做第 1、2、4 步
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
PY=${PYTHON:-python3}
SERIAL=1
PREFIX=/usr/local/bin
WRAPPER=1

for a in "$@"; do
    case "$a" in
        --no-serial)   SERIAL=0 ;;
        --user)        PREFIX="$HOME/.local/bin" ;;
        --no-wrapper)  WRAPPER=0 ;;
        -h|--help)     sed -n '2,14p' "$0"; exit 0 ;;
        *)             echo "install.sh: 不认识的参数 $a（可用：--no-serial --user --no-wrapper）" >&2
                       exit 2 ;;
    esac
done

say() { echo "[install] $*"; }

# 1. Python 版本：闸门在开火之前，不如先在这里说清楚
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    say "要 Python 3.10+，现在是 $("$PY" -V 2>&1)；装一个再来（apt install python3）" >&2
    exit 1
fi
say "$("$PY" -V) 够用"

# 2. 串口那条通道要 pyserial；HTTP 那条什么都不额外要
if [ "$SERIAL" = 1 ]; then
    if "$PY" -c 'import serial' 2>/dev/null; then
        say "pyserial 已在"
    elif "$PY" -m pip install --quiet pyserial 2>/dev/null \
            || "$PY" -m pip install --quiet --break-system-packages pyserial 2>/dev/null; then
        say "pyserial 已装（--port /dev/ttyACM0 那条通道可用了）"
    else
        say "pyserial 没装上：sudo apt install python3-serial，或者用 --no-serial 只走 HTTP"
    fi
fi

# 3. PATH 上的入口。写 PYTHONPATH 而不是 pip install：sudo 之下 --user 那份是看不见的
if [ "$WRAPPER" = 1 ]; then
    mkdir -p "$PREFIX"
    cat > "$PREFIX/ga100vfi" <<EOF
#!/bin/sh
# 由 $HERE/install.sh 生成；换机器就重跑那个脚本（PYTHONPATH 指向它自己所在的 host/）
export PYTHONPATH=$HERE\${PYTHONPATH:+:\$PYTHONPATH}
export GA_BASE=\${GA_BASE:-\$HOME/ga100vfi}
exec $PY -m ga100vfi "\$@"
EOF
    chmod +x "$PREFIX/ga100vfi"
    say "入口 $PREFIX/ga100vfi → PYTHONPATH=$HERE"
fi

# 4. 自检：不碰硬件，只证明包能起来
GA_PROBE_LOG="$HOME/ga100vfi/logs/probe.log" \
    "$PY" -c 'import sys; sys.path.insert(0, "'"$HERE"'"); from ga100vfi import cli, flow, discover; print("模块 ok：cli/flow/discover")'
if [ "$WRAPPER" = 1 ]; then
    "$PREFIX/ga100vfi" --help >/dev/null && say "ga100vfi --help ok"
fi

if [ ! -d /sys/bus/pci/devices ]; then
    say "注意：本机没有 /sys/bus/pci —— 判决必须是插着目标卡的那台 Linux 机器，这里只装了工具"
    exit 0
fi
say "下一步（读 BAR0 要 root）：sudo -E $PREFIX/ga100vfi scan"
say "（scan 会扫串口，板子自报 ip；结果写 $HOME/ga100vfi/config.json，之后不用再带地址）"
