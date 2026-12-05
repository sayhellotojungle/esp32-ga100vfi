# Build

[中文](BUILD.md) | **English**

`main/` is the single maintained firmware source; the `.c/.h` files in `arduino/ga100vfi/` are
synced copies (git-ignored). `main/webui.h` is generated from `main/webui.html`. Edit sources and
regenerate; never edit the copies.

| Purpose | Requirements |
|---|---|
| Firmware (ESP-IDF path) | ESP-IDF 5.3, chip target `esp32s3` |
| Firmware (Arduino path) | Arduino-ESP32 3.x (its bundled ESP-IDF must meet the 5.3 API baseline) |
| Host and tests | Python 3.10+; judging needs Linux and the machine with the target card |

## 1. Version gate

`GA_FW_VERSION` in `main/board.h`, `version` in `host/pyproject.toml` and `FW` in
`host/ga100vfi/policy.py` must be equal. The pre-fire gate compares the first word of the board's
self-reported `net.build` against `policy.FW` and exits on a mismatch; `tools/deploy.py` asserts the
same during deployment. A release changes these three places only.

## 2. Generated files

```sh
python3 tools/gen_webui.py        # after changing main/webui.html
python3 tools/sync_arduino.py     # after changing main/*.c|h or partitions.csv
python3 tools/sync_arduino.py --check    # only verify the copies match the sources
```

## 3. ESP-IDF

```sh
idf.py -B build-idf set-target esp32s3
idf.py -B build-idf build
idf.py -B build-idf -p <port> flash monitor        # COM7 / /dev/ttyACM0
```

The partition table is `partitions.csv` at the repository root: 16 MB flash, two 3 MiB OTA app
partitions. Upgrading from an older partition layout requires one full serial flash (bootloader +
partition table + app); OTA cannot change the partition table. The console is UART0 115200 8N1. The
judging side has two equivalent channels: HTTP, and the same UART0 (`@S` prints the same JSON shape
as `/api/status`; `@C start|stop|status`, `@V`, `@A` map one-to-one onto the HTTP endpoints).

## 4. Arduino

```sh
python3 tools/sync_arduino.py
arduino-cli compile --fqbn "esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,PartitionScheme=custom" \
    --build-path build-arduino --warnings all arduino/ga100vfi
arduino-cli upload -p <port> --fqbn "esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,PartitionScheme=custom" \
    --input-dir build-arduino arduino/ga100vfi
```

Equivalent IDE options: Board = ESP32S3 Dev Module, Flash Size = 16 MB, PSRAM = OPI PSRAM (N16R8
module), Partition Scheme = Custom, USB CDC On Boot = Disabled (the console is UART0).

`PartitionScheme=custom` must be written explicitly. Core 3.3.x does use a `partitions.csv` found in
the sketch directory, but the utilisation ceiling it reports is still the static value from
`boards.txt`; when the file is not visible to a given build, it silently falls back to the 1.2 MB
default table and the two OTA slots disappear. The real ceiling is the 3 MiB slot in
`partitions.csv` (current app 903 KB ≈ 28.7%), so the percentage printed by the CLI says nothing
about headroom.

## 5. OTA update

Upload only that build's **application image** (`build-idf/esp32_ga100vfi.bin` or
`build-arduino/ga100vfi.ino.bin`); never the bootloader, the partition table or the merged image.

```sh
python3 -m ga100vfi flash --board http://<device IP> --img build-idf/esp32_ga100vfi.bin
```

The command uploads, reads back `net.build` and prints it; do not continue firing if the version
differs. OTA is refused (conflict) while an automated run is in progress — wait for it to finish or
run `ga100vfi stop`.

## 6. Host package and offline tests

```sh
sh host/install.sh                        # installation on the bench machine: version gate + pyserial + /usr/local/bin/ga100vfi
python3 -m ga100vfi --help                # if the wrapper is not on PATH, use python3 -m … directly
python3 -m unittest discover -s host/tests     # no hardware: judging, search, flow, fuse plan, scan
```

`install.sh` writes a wrapper instead of running `pip install` (`PYTHONPATH` points at the `host/`
directory it lives in): reading BAR0 requires root, and `sudo` does not see a `--user`
site-packages. Options: `--no-serial` skips pyserial, `--user` installs into `~/.local/bin`,
`--no-wrapper` installs dependencies only.

The test doubles are a fake fuse controller, a fake board (one for HTTP, one for serial) and a fake
sysfs tree, and they cover criteria and gates: whether BAR0 reads stop immediately on poison, whether
one missing check still counts as a window, whether firing stops completely after a hit, whether cease
fire precedes submitting the verdict, self-healing and exit when the device cannot be read back,
whether a plan passes crosscheck, whether the command lines issued over serial are recognised by the
firmware's `protocol.c`, and whether `scan` derives addresses and the BDF from serial and sysfs.

Installing `host/` on the bench machine (both paths are equivalent and install the same thing):

```bat
set BENCH_HOST=<bench IP> && set BENCH_USER=<login> && set BENCH_PW=<password>
python tools/deploy.py                    # copy host/ over, then sh host/install.sh on the bench machine
```

```sh
sudo pip install -e ~/ga100vfi/host       # pip works too: without sudo -E you must set PYTHONPATH yourself
```

## 7. Tools

| Tool | Purpose |
|---|---|
| `tools/deploy.py` | asserts versions match → `py_compile` on all host code → packages `host/` and installs it on the bench machine → self-checks once more afterwards |
| `host/install.sh` | on the bench machine: Python version gate, pyserial, `ga100vfi` on PATH, self-check |
| `tools/gen_webui.py` | `main/webui.html` → `main/webui.h` (`WEBUI_HTML[]`) |
| `tools/sync_arduino.py` | `main/*.c\|h` + `partitions.csv` → the sketch directory |
| `tools/attach_identity.py` | adds the identity fields (uuid/fingerprint) that a driverless host cannot read to an ffcalc dump; `--ffcalc` defaults to the submodule at `third_party/ffcalc` |

ffcalc is pinned as a submodule at `third_party/ffcalc` (`git submodule update --init`; the pin is a
commit, visible via `git submodule status`): it is the other implementation that emits FF plans and
reconciles them. The judging chain in `host/ga100vfi/` never imports it, and `tools/deploy.py` never
ships it to the bench machine (only `host/` is deployed).
