# 构建

[**中文**](BUILD.md) | [English](BUILD_en.md)

`main/` 是固件唯一维护源，`arduino/ga100vfi/` 里的 `.c/.h` 是同步副本（git 忽略）。
`main/webui.h` 是 `main/webui.html` 的生成物。修改源文件后重新生成，不要直接改副本。

| 用途 | 要求 |
|---|---|
| 固件（ESP-IDF 路径） | ESP-IDF 5.3，芯片目标 `esp32s3` |
| 固件（Arduino 路径） | Arduino-ESP32 3.x（内置 ESP-IDF 需满足 5.3 API 基线） |
| 主机端与测试 | Python 3.10+；判决需要 Linux 与插着目标卡的那台机器 |

## 1. 版本闸门

`main/board.h` 的 `GA_FW_VERSION`、`host/pyproject.toml` 的 `version`、
`host/ga100vfi/policy.py` 的 `FW` 三处必须相等。开火前的闸门用板子自报的
`net.build` 首词与 `policy.FW` 比对，不一致直接退出；`tools/deploy.py` 在部署时断言这件事。
发版只改这三处。

## 2. 生成物

```sh
python3 tools/gen_webui.py        # 改了 main/webui.html 之后
python3 tools/sync_arduino.py     # 改了 main/*.c|h 或 partitions.csv 之后
python3 tools/sync_arduino.py --check    # 只校验副本是否与源一致
```

## 3. ESP-IDF

```sh
idf.py -B build-idf set-target esp32s3
idf.py -B build-idf build
idf.py -B build-idf -p <串口> flash monitor        # COM7 / /dev/ttyACM0
```

分区表用仓库根的 `partitions.csv`：16 MB flash，两个各 3 MiB 的 OTA 应用分区。
从旧分区布局升级必须串口完整刷写一次（bootloader + 分区表 + app），OTA 改不了分区表。
控制台是 UART0 115200 8N1。判决方有两条等价通道：HTTP，以及同一根 UART0
（`@S` 打印一份与 `/api/status` 同形状的 JSON，`@C start|stop|status`、`@V`、`@A`
与 HTTP 那几个端点一一对应）。

## 4. Arduino

```sh
python3 tools/sync_arduino.py
arduino-cli compile --fqbn "esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,PartitionScheme=custom" \
    --build-path build-arduino --warnings all arduino/ga100vfi
arduino-cli upload -p <串口> --fqbn "esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,PartitionScheme=custom" \
    --input-dir build-arduino arduino/ga100vfi
```

IDE 里等价选项：Board = ESP32S3 Dev Module、Flash Size = 16 MB、PSRAM = OPI PSRAM
（N16R8 模组）、Partition Scheme = Custom、USB CDC On Boot = Disabled（控制台走 UART0）。

`PartitionScheme=custom` 必须显式写。core 3.3.x 在 sketch 目录里放了 `partitions.csv` 时会使用它，
但报告的占用上限仍是 `boards.txt` 里的静态值；该次构建看不到这个文件时会静默退回 1.2 MB
的默认表，两个 OTA 槽消失。真实上限是 `partitions.csv` 里的 3 MiB 槽位（当前 app 903 KB
≈ 28.7%），CLI 打印的百分比不能用来判断余量。

## 5. OTA 升级

只上传该次构建的**应用镜像**（`build-idf/esp32_ga100vfi.bin` 或
`build-arduino/ga100vfi.ino.bin`），不要传 bootloader、分区表或 merged image。

```sh
python3 -m ga100vfi flash --board http://<设备IP> --img build-idf/esp32_ga100vfi.bin
```

这条命令上传之后回读 `net.build` 并打印；版本号不一致时不要继续开火。
自动流程运行期间 OTA 会被拒绝（返回冲突），先等它结束或执行 `ga100vfi stop`。

## 6. 主机包与离线测试

```sh
sh host/install.sh                        # 判决机上的安装：版本闸门 + pyserial + /usr/local/bin/ga100vfi
python3 -m ga100vfi --help                # 包装脚本没在 PATH 上就直接 python3 -m …
python3 -m unittest discover -s host/tests     # 不碰硬件：判决、搜索、流程、熔丝计划、scan
```

`install.sh` 不 pip install 而是写包装脚本（`PYTHONPATH` 指向它自己所在的 `host/`）：读
BAR0 要 root，而 `sudo` 看不见 `--user` 装的那份 site-packages。参数：`--no-serial` 跳过
pyserial、`--user` 装到 `~/.local/bin`、`--no-wrapper` 只装依赖。

测试用的替身是假熔丝控制器、假板子（HTTP 与串口各一套）、假 sysfs 目录树，覆盖的是判据与
闸门：毒态是否立刻停止读 BAR0、五检少一项是否仍算窗口、命中之后是否完全停止开火、停火是否
先于交判决、读不回设备时的自愈与退出、计划能否通过 crosscheck、串口通道发出的命令行是否为
固件 `protocol.c` 所识别、`scan` 能否从串口与 sysfs 中得到地址与 BDF。

把 `host/` 装到判决机（两条路等价，装的东西一样）：

```bat
set BENCH_HOST=<判决机IP> && set BENCH_USER=<登录名> && set BENCH_PW=<口令>
python tools/deploy.py                    # 拷 host/ 过去，然后在判决机上 sh host/install.sh
```

```sh
sudo pip install -e ~/ga100vfi/host       # 也可以用 pip：不经 sudo -E 时须自行设置 PYTHONPATH
```

## 7. 工具

| 工具 | 作用 |
|---|---|
| `tools/deploy.py` | 断言版本一致 → `py_compile` 全部主机代码 → 打包 `host/` 装到判决机 → 装完再自检一次 |
| `host/install.sh` | 判决机上：Python 版本闸门、pyserial、PATH 上的 `ga100vfi`、自检 |
| `tools/gen_webui.py` | `main/webui.html` → `main/webui.h`（`WEBUI_HTML[]`） |
| `tools/sync_arduino.py` | `main/*.c\|h` + `partitions.csv` → sketch 目录 |
| `tools/attach_identity.py` | 给 ffcalc 的 dump 补上无驱动主机读不到的身份字段（uuid/fingerprint）；`--ffcalc` 默认就用 submodule 那份 `third_party/ffcalc` |

ffcalc 以 submodule 固定在 `third_party/ffcalc`（`git submodule update --init` 取它，钉住的是
一个 commit，`git submodule status` 看得见）：它是出 FF 计划与对账的另一套实现，判决链
`host/ga100vfi/` 不 import 它，`tools/deploy.py` 也不会把它装到判决机上（部署的只有 `host/`）。
