# esp32-ga100vfi

[**中文**](README.md) | [English](README_en.md)

ESP32-S3 电压毛刺器：给 NVIDIA GA100（CMP 170HX，`10de:20c2`）的熔丝控制器施加一次欠压
脉冲，让它在采样控制行时得到错误值，从而打开 **Goldilocks 写窗口**（`DSOV=0`、`CRC=0x55`、
PLM 全开）。关掉窗口的操作只有三个：`PEX_RST`、加载 `nvidia` 驱动、热重启；窗口本身不随
时间失效（实测开窗 40 分钟之后仍可取证、可烧写）。所以目标只有一个：**用最少的次数打开
窗口。**

上游是 [dalzyu/pico-ga100vfi](https://github.com/dalzyu/pico-ga100vfi)（RP2350）与
[kate 的毛刺解锁长文](https://blog.kate.land/posts/using-voltage-glitching-to-unlock-the-a100/)。
FF 链分析与计划交叉验证用同作者的
[cmp170hx-ffcalc](https://github.com/sayhellotojungle/cmp170hx-ffcalc)（独立实现，必须与本仓库
互相对账）：它作为 submodule 固定在 `third_party/ffcalc`，clone 之后 `git submodule update --init`
就现成可用，不必另外找。判决链 `host/ga100vfi/` 不 import 它 —— 对账要的就是两份不同源的实现。
熔丝之外的几何显现与 Gen4 重训属驱动层（cmpunlocker 一类），不在本仓库范围。

## 1. 接线

| 功能 | ESP32-S3 GPIO |
|---|---:|
| I²C SDA → MP2888B SMBUS | 6 |
| I²C SCL | 7 |
| `PEX_RST`（开漏，**只拉低或释放**） | 10 |
| UART0 TX / RX（控制台 115200 8N1） | 43 / 44 |
| GND ↔ 显卡 GND | 直接接一根线 |

![焊接点位](docs/images/wiring-points.png)
![接线全图](docs/images/wiring-overview.png)

两条硬件不变量：`PEX_RST` 是 1.8 V 网络，任何情况下不得输出高电平或改推挽；
strapping 脚（0/3/45/46）不接这两个信号。引脚定义在 [main/board.h](main/board.h)，
编译期会拒绝与 strapping / 原生 USB / flash 冲突的分配。

## 2. 原理（够用来操作即可）

- 熔丝控制器的输出是 option words，芯片只消费 option words。`_DISABLE` 掩码只能降到
  `_DEFECTIVE` 掩码：解锁上限由 die 决定。
- 要烧的 FF 区被 `SBFE` 挡着。毛刺打的不是熔丝而是**控制行的采样锁存**：Goldilocks 下
  行 0/1 原文不变、派生的 option words 全 0（`DSOV=0`、`CRC=0x55` 说明镜像本身完好）。
- 打开之后发一次 `CMD_SENSE`：`ENABLE_FUSE_PROGRAM` 回融合值 1 而 `DSOV` 保持 0。
  **放行必须做在它之后**：`CMD_SENSE` 就是把 option words 重读成融合值，`SBFE` 会随之回 1，
  先写 `SBFE_SHADOW=0`+`WDATA_WR_SECURE=0` 再发 SENSE 等于白放行。取证与烧写都按
  "SENSE → 放行" 这个顺序（`fuse capture` 在读表前后各发一次，收尾那次顺便证明窗口还活着，§5）。
- 判决机实测：同一个窗口里 `CMD_SENSE` **有时跑不完** —— `FUSECTRL` 恒读 `0x00000000`
  （既不是 IDLE 也不是 `0xBADFxxxx`）、`FUSEADDR` 落不住，而 `EFP` 已翻到 1、`SBFE` 已回 1：
  宏确实重锁了融合块，只是命令口不再应答。这跟功耗 governor（`cmp_hbm_pm` 卸载、`enable=N`）、
  等待时长（2/8/20 s）、发命令的顺序、整机电源冷启、burst 全都无关；对照是窗口外同一条
  SENSE 23 ms 回 IDLE。停摆的窗口里 `CMD_PROGRAM` 被受理却静默不烧，要烧得等冷启重开窗，
  重开之后若 `EFP` 已是 1 就直接放行烧（`--no-sense`），不要再发 SENSE。停摆的宏还会
  **自己**退化到毒态：实测一次停摆之后没人 burst、没人补写，下一次映射读回来就是
  `0xBADF510E`。
- 停摆与毒态在主机这边都记作"这一次没读到"：判决词 `lost`，战役收尾，由板子按住
  `PEX_RST` 再释放，只读配置空间确认它回到 `10de:20c2`，然后继续搜索（§4、§7 红线 1/13）。
  毒态在 config 的 device id（`0x2080`）里就看得见，一次 BAR0 都不用开，所以"停火 → 确认"
  这条链不需要碰任何可能挂死上游的东西。
- 判决机上厂商那套 64 GiB **不是熔丝烧出来的**：`/usr/local/share/cmpunlocker/constants.yaml`
  里 `profiles.*.geometry_rewrite: true`，几何由打了补丁的 booter 在 GSP 引导期直写
  `fbpa_cfg1(0x9a0204)`/`ltc_lmr(0x100ce0)`/WPR2，权限由 `unlocks.privilege_masks` 开。
  所以"卡跑着 64 GiB 而熔丝读回来只有 8 GiB"不是矛盾，也不能拿运行态当"熔丝已生效"的证据。
- FF 是"追加 + 后写覆盖"的脚本，所以只能清位（`new & ~old == 0`），空白行是一次性资源。
- **坐标不迁移**：波形是配方（`pulses`/`gap`/`td`/`vr` 固定），`vd`/`delay`/`pw` 是每卡
  待寻的坐标。可迁移的是"在控制行 latch 时刻打一串欠压脉冲"，不可迁移的是你这张卡的
  latch 发生在何时、要多深。
- 命中是逐次独立的小概率事件，进度只有一根指标：`DSOV` 是否从 1 变成 0。正因为独立，
  "这个坐标打过几次都没反应"不构成"这一带不行"的证据 —— 搜索因此是整带跳（§4）。

## 3. 部署

板子配网：SoftAP `GA100VFI` / `ga100glitch` 连上页面改；或者插上 USB 线，在串口上一步
到位（`ga100vfi scan --wifi <SSID> <口令>`，不用开页面、不用查地址）。配好之后统一用板子
的 LAN 地址（串口横幅或 `/api/status` 的 `net.ip`）。

判决机 = 插着目标卡并跑 Linux 的那台机器（只有它能读 BAR0，因此也只有它能判决）。

```bat
:: Windows 端，一条命令把主机包装到判决机（需要 paramiko；三个值不留默认值）
set BENCH_HOST=<判决机IP> && set BENCH_USER=<登录名> && set BENCH_PW=<口令>
python tools/deploy.py
```

```sh
sh ~/ga100vfi/host/install.sh        # 判决机上：查 Python 版本、装 pyserial、在 PATH 上放 ga100vfi
sudo -E ga100vfi scan                # 扫串口 + 认本机那张卡：板子的 ip 与卡的 BDF 都由机器自己报
```

`install.sh` 不 pip install，而是写一个 `/usr/local/bin/ga100vfi` 包装脚本指向那份
`host/`：读 BAR0 必须 root，而 `sudo` 看不见 `--user` 装的 site-packages。之后所有子命令
的地址有两个出处：`--board`/`--bdf`（或环境变量 `BOARD`/`BDF`）优先，都没有就用 `scan`
写在 `~/ga100vfi/config.json` 里的那份。`scan` 每次还顺手重写 `~/ga100vfi/env.sh`
（`--no-env` 关掉，`--no-save` 两个都不写）：停在上一轮地址上的 env.sh 比没有更坏 —— source
过它的 shell 会盖住 config.json，于是「scan 明明成功了，后面没有一条命令能用」；`scan` 检测到
这种覆盖会当场吐一条 `[注意]` 告诉你是哪个变量、用的哪一份。config.json 里同时记着 HTTP 与
串口时默认走 HTTP，串口那条要显式 `--port`（它是"WiFi 没配好 / 网不通"时的备用通道，不是默认）。

## 4. 开跑

```sh
sudo -E ga100vfi status                     # 板子版本/速率/战役 + 卡 + 窗口判据
sudo -E ga100vfi search                     # 整带均匀散布，直到窗口打开
sudo -E ga100vfi shot --vd 375 --delay 64   # 指定坐标打一次
sudo -E ga100vfi shot --vd 375 --delay 64 --shots 20   # 同坐标连打：一次闸门、一次战役、一份 tsv
```

`search` 的默认参数就是这条推荐命令，原样反复用即可：

```sh
ga100vfi search --pulses 3 --pw 198 --min-v 280 --max-v 380 \
                --min-delay 10 --max-delay 480 --max-shots 1000
```

### 为什么是整带均匀散布，不是边界探索

命中是逐次独立的小概率事件。一个坐标打了 20 次全是 `under`，只说明这 20 次没有命中，不说明
相邻坐标不行。边界探索要先在 `under`/`over`/`warm`/`crc_fail` 里挑一个能收窄的方向，再打十几次
确认，这些样本落在一条不承载信息的轴上；带是已知的全部先验。所以默认策略
（`policy.LIMITS["strategy"]="scatter"`）在带内独立均匀地抽 (PMBus 码, 相位)：脉宽固定在配方值
（`--pw` 给多少就是多少，放宽要显式给 `--min-pw/--max-pw`），判决词只写台账与历史，不收窄带。
带内收窄的规划器保留，`--strategy adaptive` 才使用；`dry --shots 20` 先列出它会打的坐标（不发）。

### 高效率开窗

开窗耗时 = 每次耗时 × 所需次数，而所需次数由单次命中概率决定（单次命中率为 p 时，期望 1/p 次）。
下表是每一项的做法与依据：

| 做法 | 原因 |
|---|---|
| 带取全（`--min-v 280 --max-v 380 --min-delay 10 --max-delay 480`），次数上限给足（`--max-shots 1000`） | 单次命中概率由坐标与配方决定，收窄带不会提高它，只会让取样重复覆盖已经覆盖过的格子 |
| 脉宽固定（`--pw 198`），不把脉宽放进搜索 | 脉宽是配方参数；多一条轴，所需次数按这一维的格点数成倍增加 |
| 同坐标连打用 `shot --shots N`（一次 `op=start`，`max=N`） | 板子自己走第 2..N 次，省掉每次的战役建立与两次 HTTP 往返；实测约 **1.1 s 一次**（`shots.tsv` 相邻时间戳相减） |
| 静默只留板载 `settle_ms`（250 ms，固件下限）那一段，主机不二次盲睡 | 判决前只确认配置空间应答；每次 `t(...)` 分段可核对，哪一段最长就缩短哪一段（`--settle-ms`、`--first-read`） |
| 有条件就在 BIOS 里把这条槽设成 Gen1（2.5 GT/s） | 每打完一次卡都要重训链路，台账里 `t(link=…)` 就是那一段，而重训时间随代数增加。**这条未在本地实测**：改之前、改之后各跑一批，比 `t(link=…)` 的分布再定；`scan` 会打出当前 `current_link_speed` 与上限 |
| 判决只读 BAR0 五个寄存器与配置空间，不加载驱动、不 `rescan` | 写 `Retrain`+`rescan` 实测无效，且两次使判决机整机挂死（红线 11） |
| 判到 `hit`/`goldilocks` 立即停止开火，只读取证 | 补打一次就会把这次开窗的来源换掉（红线 4） |
| 毒态、停摆、短暂离链不中断，恢复期只读配置空间 | 一次 BAR0 读就可能使上游挂死；整机复位损失的时间远大于一次 `lost`（红线 1、13） |
| 收尾不加 `--revert` | 把 VRM 交回 PWM-VID 实测会关闭窗口，之后取证与烧写得重新开窗 |
| 一条命令跑完一个电源周期，历史写在 `state/search.json` | 断电上电后重跑同一条命令即续上，已经打过的不重打 |
| 先用 `scan` 与 `status` 确认地址、固件版本、`DSOV=1`、`CRC=0x55` 再开第一次 | 配置不符时闸门一次都不打就退出，先把配置对齐省掉一整批无效触发 |
| WiFi 未配好或网络不稳时用 `--port` 串口通道 | 少两次 HTTP 往返，判决循环不受网络影响 |

带填反了、给了负相位、`--pulses` 超过 16、策略名不认识，都在第一次发出之前停止（`[停] …`，
退出码 2），不会走到板子回 400。`shot --vd` 落在默认带之外只提示不拦（显式越界），
`--delay` 为负直接停。

`status` 是这些查询里唯一会访问卡的：卡未绑驱动时没人给它开 memory decode，BAR0 读回全 1，
所以它先把卡自己的 `COMMAND.MSE` 置上（同 `fuse wake`，不碰上游桥）再读窗口判据。
`mem_decode: 已开` 且 `window.checks` 里 `DSOV=1`、`CRC=0x55` 是"卡正常、窗口未开"的起点。

每次的 `t(await=… link=… read=… post=… total=…)` 是毫秒分段：`await` 等板子给出判决窗口
（含 `settle_ms`），`link` 等卡回到 PCIe 并补 memory decode，`read` 开 BAR0 读判据，`post`
交回判决，`total` 之外才是主机自己的开销。`link` 等的是卡的启动窗，是物理时间；要压节奏先
看台账里这几段的分布，再动 `--settle-ms`、`--first-read`（`poll_s` 在 `policy.PACING` 里）。

**退出条件只有四种**：打满次数上限（`--max-shots`）、判到 `hit`/`goldilocks`、判决机累计
`--dead-s` 读不回设备、连续 `max_lost` 次，每一次都需要自愈才恢复。其余形态一律记入台账并继续：

| 形态 | 主机做什么 |
|---|---|
| `void`（这一次没打出去，`pwd=0`）| 不计入数据并继续；连续 3 次（`max_void`）按硬件问题处理 |
| `over`（DSOV=0、CRC 不干净）| 记入台账并继续；不补打确认（红线 4）|
| `lost`（卡离链 / config 不答 / `FUSECTRL=0xBADFxxxx` / 窗口内停摆 `0x00000000`）| 停火 → 交判决 → 由板子拉 `PEX_RST`（2 s，两轮之后 5 s）→ 只读配置空间确认 → 恢复后继续 |
| 上一轮战役未收尾 | 闸门先发 `op=stop`，收尾之后再开新战役 |
| 固件版本不符 / I²C 速率降级 | 一次都不打就停（配置不符时次数没有意义）：`--expect-fw any`/`--expect-baud 0` 放行 |
| 判决机累计 `--dead-s`（默认 180 s）读不回设备 | 退出，退出码 3；提示只有一条：整机断电 ≥30 s 之后重跑同一条命令 |
| 连续 8 次（`max_lost`）每次都判 `lost` | 退出，退出码 3：每次之间自愈都成功，但连续 8 次没有判据，说明这片坐标或接线有问题，不是坐标没搜到 |

自愈的判据是"能否读回设备"，不是"是否出现过毒态"：每次恢复成功，累计时长清零重计。因此一次
跑 200 次、每次都短暂离链并被恢复，得到的是 200 次记录，不是 200 次事故。需要一份不自愈的
对照时用 `--no-recover`。

一条命令 = 一个电源周期：它自己执行开火前闸门（固件版本、I²C 速率、结束未收尾的战役、等卡
回 PCIe、网格几何），逐次判决并写入台账，命中即停。断电上电之后**仍是同一条命令**，状态在
`~/ga100vfi/state/search.json`（只有"已打出去的坐标 + 读回的结局"这一份历史）。

收尾默认 `keep=1`：战役停止但 VRM 仍由板子驱动，窗口保留供取证。加 `--revert` 才把
VRM 交回 PWM-VID；这一步实测会关闭窗口，只在确定不再需要窗口时使用。

WiFi 还没配好就把 `--board` 换成 `--port`（`scan` 会把它记进 config.json）：开火、待判决、
交判决、心跳、`PEX_RST` 全走 UART0，动作与 HTTP 完全一致，只要多一个 pyserial
（`install.sh` 安装的依赖就是它）：

```sh
python3 -m ga100vfi status --port /dev/ttyACM0
python3 -m ga100vfi search --port /dev/ttyACM0 --echo    # 把板子的非回话输出转到 stderr
```

一条串口只能有一个读者：判决循环占着它的时候别再开串口终端，也别同时跑两个判决进程。
OTA 只在 HTTP 上做（`flash` 子命令）。

剩下的子命令都不开火，只在需要时查询或记入台账：

```sh
python3 -m ga100vfi scan                        # 找板子与卡，写 ~/ga100vfi/{config.json,env.sh}
python3 -m ga100vfi scan --wifi <SSID> <口令>    # 在串口上配置网络
python3 -m ga100vfi dry --shots 10        # 规划器接下来会打哪些坐标（不发）
python3 -m ga100vfi verify                # 只读一次窗口判据
python3 -m ga100vfi stop                  # 结束板上未收尾的那一轮战役
python3 -m ga100vfi reset                 # 板子按 PEX_RST 2 s 并回读窗口：卡离链/读全 1 时
python3 -m ga100vfi unfreeze "已烧写"      # 认账：命中已处理，允许继续搜同一份历史
python3 -m ga100vfi import <旧运行目录>    # 旧记录作为先验并入历史，不重打
python3 -m ga100vfi flash --img <bin>     # OTA 升级板子并回读 build
```

每次的证据落在 `~/ga100vfi/logs/<时间戳>-{search,shot}/shots.tsv`：
`时刻(毫秒) vd delay pw p 判据寄存器 t(分段毫秒) -> 判决词  备注`。判决词：`under` 没打够、
`over` 打过头、`hit` 进了窗口但 CRC 不干净、`goldilocks` 五检全过（=窗口开了）、
`warm`/`crc_fail` 读数无法判定、`lost` 没读回来（备注写明原因）、`void` 根本没打
出去。算每次间隔：`awk` 减相邻时刻，扣掉 `total` 就是主机自己占的。

## 5. 命中之后（只读取证 → 计划 → 烧写）

判到 `goldilocks`/`hit` 的那条命令会把下面这几条连同 BDF 与证据目录一起打出来，不必查手册。
关闭窗口只有三种操作：`PEX_RST`、加载驱动、热重启；窗口没有时间限制（实测开窗 40 分钟之后
仍可取证与烧写），所以计划与交叉验证可以在开窗之后做。手动版：

```sh
python3 -m ga100vfi window -o ~/ga100vfi/logs/w1        # 窗口五检 + 影子快照（只读）
python3 -m ga100vfi fuse capture -o ~/ga100vfi/logs/w1/rows.txt   # 全表取证：一遍 + 抽样复核
python3 -m ga100vfi fuse crosscheck rows.txt plan.json            # 独立复核计划
python3 -m ga100vfi fuse burn rows.txt plan.json                  # 试烧 1 条 → 独立重读 → 续烧
python3 -m ga100vfi fuse diffrows rows-before.txt rows-after.txt --plan plan.json
```

`fuse capture` 读**一遍**全表（512 行）再抽样复核（默认 32 行，`--reverify`；0 关掉）。读两遍
不会更可信，只是多耗一遍时间；真怀疑 `CMD_READ` 的时候 `--twice` 再走第二遍全表。
`CMD_SENSE` 由 capture 自己发，而且发两次：**读表前**一次（把 `ENABLE_FUSE_PROGRAM` 唤回融合值
1 —— 没 SENSE 就读出来的表和 `burn` 那一刻看到的不是一回事），**收尾**一次并复判 `DSOV/CRC`：
窗口是不是被这遍取证弄丢的，当场报，不用等 `burn` 才发现。任何一项不过（读数不一致、收尾窗口
已关、EFP 不为 1）快照都不落盘：这份表是烧写的依据，不可信时不得作为依据。

计划由 ffcalc 生成（`gen` → `sim` 必须打印 `SIMULATION OK` → `verify` 必须打印
`belongs to card`），再过本仓库的 `fuse crosscheck`。两套实现互相对账，不许只信一套 ——
所以 ffcalc 只是**引用**：它是本仓库的 submodule
（[cmp170hx-ffcalc](https://github.com/sayhellotojungle/cmp170hx-ffcalc)，固定在
`third_party/ffcalc`），判决链 `host/ga100vfi/` 不 import 它，参数、快照格式与判定文案以它
自己的 README 为唯一出处，这里不复制。

```sh
git submodule update --init                                  # 一次就好：ffcalc 落在 third_party/ffcalc
cd third_party/ffcalc
python3 -m ffcalc gen    cards/<uuid>.json -o plan.json      # 目标值用 --set 给，见 ffcalc 的 README
python3 -m ffcalc sim    cards/<uuid>.json plan.json         # 必须打印 SIMULATION OK
python3 -m ffcalc verify plan.json --dump cards/<uuid>.json  # 必须打印 belongs to card
cd ../..
python3 tools/attach_identity.py third_party/ffcalc/cards/<uuid>.json --bdf 0000:01:00.0
```

最后那条不需要 `--ffcalc`：它默认就去找 `third_party/ffcalc`（`cards/`、`plans/` 是 ffcalc 按
cwd 放的运行产物，别提交）。

冷启动之后用 `fuse diffrows` 与 `fuse status` 验收：差异恰好是计划内的行、`CRC=0x55`、
`DSOV` 回 1、`SBFE` 回 1。

`PEX_RST`、加载 `nvidia` 驱动、热重启会关掉窗口，所以计划与交叉验证在开窗之前就备好；
判到命中**不再补打**（那一次是窗口唯一的来源，补打等于把它换掉）。

## 6. 判据与寄存器（BAR0，实机确认值）

| 寄存器 | 偏移 | 说明 |
|---|---:|---|
| `FUSECTRL` | `0x00820000` | 低 5 位写命令；FSM 在 `bits[20:16]`。`0xE0040000`=IDLE，`0xBADFxxxx`=锁死 |
| `FUSEADDR` | `0x00820004` | 行号 0–511 |
| `FUSEDATA` | `0x00820008` | 只读数据口（写这里静默丢失） |
| `FUSEWDATA` | `0x0082000C` | 记录写入口 |
| `FUSEDEBUG` | `0x00820060` | 必须为 0 |
| `CRC_STATUS` | `0x00820070` | `0x55`=镜像有效 |
| `EFP_STATUS` | `0x00820078` | 发过 `CMD_SENSE` 之后为 1（=允许写 WDATA） |
| `DSOV_STATUS` | `0x00820084` | 窗口内 = 0（正常为 1） |
| `NV_FUSE_OPT_PRIV_LEVEL_MASK` | `0x008200FC` | 窗口内 `0xffffffff` |
| `SBFE_SHADOW` | `0x00821108` | `DSOV=0` 时可写；写 0 = 授权烧 FF |
| `WDATA_WR_SECURE` | `0x0082048C` | 写 0 → `PLM_FUSE` 自动全开（不得直写 PLM） |

命令：`CMD_READ=1`、`CMD_PROGRAM=2`、`CMD_SENSE=3`。空白行读回 `0x00000000`。

`FUSECTRL` 四态（`host/ga100vfi/classify.py`，判决链唯一实现）：

| 读数 | 状态 | 处置 |
|---|---|---|
| `0xE0040000` | idle | 放行 |
| `0xFFFFFFFF` | unreachable | 判 `lost`，卡不在总线上，停火不补打 |
| `0xBADFxxxx` | poisoned | 停止读 BAR0；恢复由自愈处理（§4 的表）|
| 其他（实测见过 `0x00000000`） | 窗口内 = 宏的命令口死了（`FUSEADDR` 同时落不住；`EFP` 可能已经是 1）；窗口外 = unknown | 同样判 `lost`：这一次没读到，停火请复位。窗口内别试热复位再打一次：实测"停摆之后热复位/再打一次"跟着就是端点离链；要烧这一窗口的东西得等冷启重开（`--no-sense`） |

`VOUT_COMMAND` 的 LSB 是 6.25 mV：`372/374/376` 是同一个 PMBus 码 60。搜索按码走，
台账里的坐标也先对齐到码 —— 默认的 280..380 mV 之间只有 16 个可分辨坐标。

## 7. 安全红线

1. `FUSECTRL=0xBADFxxxx` 之后不再读 BAR0：继续读会挂死 PCIe 上游、整机复位。判据链里
   没有"再读一次确认"。恢复期只读配置空间（device id 就够判），所以这条不被自愈打破。
2. `FUSECTRL` 非 IDLE 不发下一条命令。
3. 一次 `lost` 即停火，不补打；停火先于交判决（判决一交回板子就打下一次，这时卡可能已经
   不在了）。
4. 判到 `hit`/`goldilocks` 立即停止开火只读，不补打确认；`over` 只记入台账，继续搜索。
5. 记录编码、清位规则（`new & ~old == 0`）、目标行空白，三查缺一不烧。
6. 永不直写 PLM（`0x8200F4/F8/FC`）；用 `WDATA_WR_SECURE=0`。
7. 驱动加载或 `PEX_RST` 都会终结窗口：计划与交叉验证在开窗前就绪。窗口本身不限时。
8. 未解锁的那一次不算数据：固件每次触发前先解锁（`ensure_unlocked`），被拒时这一次根本打不
   出去，报 `void`（判据是串口 `z` 或那一次的 `glitch done pwd=…` 中的 `pwd=0`）。不要把
   `void` 当成"这个坐标不行"：它不进搜索历史，主机按未发生处理并发下一次；连着
   `max_void`（默认 3）次才退出，此时应检查接线与上拉，而不是坐标。
9. 一次战役只打一个坐标（`ndelays=1`、`batch=0`）：板载那套网格推进要自己判
   `under`/`over`，而判决在主机这边，坐标必须由主机挑。
10. 首次命中后先单烧 1 条并独立重读复核，再烧其余；已烧行不重写。
11. 卡离链不许对上游桥写 `Retrain`+`rescan`（实测无效，且两次把判决机整机挂死）。
12. 恢复顺序（主机就按这个顺序自己走）：`op=stop` → 板子拉 `PEX_RST`（2 s，两轮之后 5 s）
    → 重启判决机（POST 拉同一根线）→ 整机断电 ≥30 s。前两步自愈做，后两步它做不了，
    所以累计 `dead_s` 读不回设备时就停下来告诉你这件事。
13. `CMD_SENSE` 跑不完的窗口不算窗口：里面烧不进去东西。它按 `lost` 记入台账、由自愈恢复，
    但别拿重复打窗当恢复手段：要烧这个窗口的东西得冷启重开（`--no-sense`）。

## 8. 出问题怎么办

| 症状 | 含义 | 处置 |
|---|---|---|
| `scan` 说"没找到板子" | USB 线没插 / 没装 pyserial / 板子不在本机 | 插线再 scan；`install.sh` 装 pyserial；知道地址就 `--board http://<IP>` |
| `scan` 找到板子但 `sta=false` | 板子还没配网 | `ga100vfi scan --wifi <SSID> <口令>`，或连 SoftAP `GA100VFI`/`ga100glitch` 开页面 |
| `scan` 在本机看不到卡 | 这台机器不是判决机，或没 root（读不动 sysfs 的 config） | 到插着卡的那台机器上跑；`sudo -E ga100vfi scan` |
| `scan` 成功了，后面每条命令却都连不上 | shell 里 source 过旧的 env：`BOARD`/`GA_PORT`/`BDF` 优先于 config.json | 重新 source `~/ga100vfi/env.sh`（`scan` 每次重写它，冲突也当场吐 `[注意]`），或 `unset BOARD GA_PORT BDF` 再跑 |
| 每次判决前都要等卡回链很久 | 链路跑在 Gen3/Gen4：每打完一次都得重训一遍 | 有条件在 BIOS 里把这条槽设成 Gen1（§4 的表）；改前改后各跑一批比 `t(link=…)`。别拿 `setpci` 写上游桥的 `Retrain` 当恢复手段（红线 11） |
| `void`（板子 nack++，phase=retry） | VRM 锁着或无应答，那一次根本没打出去 | 单次不计入数据，继续；**连续 3 次**（`policy.PACING.max_void`）按硬件问题处理：查接线/上拉/地址，清故障后仍 `pwd=0` 才断电 |
| `baud` 不是 1000000 | 总线降级，配方几何不再可比 | 查上拉、线长、接触；`--expect-baud 0` 只是放行，不修复问题 |
| 台账里一片 `lost`，备注是"等不到配置空间应答" | 这一次打完了，但卡回到能答 config 比 `restore_grace_s` 慢 —— 它是截止不是睡眠 | 看台账 `t(link=…)` 的分布再放宽 `policy.PACING.restore_grace_s`；每次 lost 的自愈本来就搭一次复位 |
| 每次都短暂离链并且每次都被恢复 | 配方使卡每次都短暂离链 | 可以继续，这些是数据；**连续 8 次**（`policy.PACING.max_lost`）之后主机退出，此时应检查接线与配方，而不是在同一片坐标里继续加打。需要不自愈的对照用 `--no-recover` |
| 整批 0 判决，卡消失 | 第一次使卡离链，且自愈无法恢复 | `ga100vfi status` 看配置空间，`ga100vfi reset --hold 5`；仍无法恢复就断电 ≥30 s |
| `config` 读全 1 且 `reset` 无法恢复，桥 `LnkSta.dll_active=0` | 端点自己关闭 | 只能断电 ≥30 s；这一次记 `lost`，不要再补读 |
| `0xBADFxxxx` 但设备还在 | 控制器锁死 | 搜索期间无需人工介入：这一次按 `lost` 记入台账，主机自行执行 `PEX_RST` 并只读配置空间确认。手动场合 `ga100vfi reset --hold 5` 之后 `verify`；仍不清才重启判决机。毒态在 config 的 device id（`0x2080`）里就看得见，一次 BAR0 都不用开 |
| 卡回来了但 `BAR0` 全 `0xffffffff` | 复位会把 BAR 寄存器清成 0：内核那份地址还在，设备却不在解码，MMIO 全读回 1。不是卡死 | `ga100vfi reset`（它按完复位会照内核那份地址重写 BAR0 再读）；`ga100vfi fuse wake` 只补 Memory Enable |
| 板子重启（`board.boot` 涨） | 毛刺看门狗在时间表最后一笔写上咬了，战役状态在板载 RAM 里 | 这一批剩下的发全部作废，重跑同一条命令 |
| 开火被 `HTTP Error 409: Conflict` 挡回 | 上一轮尚未收尾：`op=stop` 只置标志，板子下一拍才完成 | 同一坐标连打时主机自己等到闲下来再开第二轮；仍报 409 就 `ga100vfi stop`，`status` 里 `campaign.running=false` 再重跑 |
| 每次比预期慢 | 台账 `t()` 分段看：`await` 大 = 等板子（含 `settle_ms`）；`link` 大 = 卡回 PCIe 慢，那是物理时间；`read` 大 = 确认读次数或 BAR0 映射 | 分段看清再压：`--settle-ms 250`、`--confirm-reads 1`、`--first-read 0`；`total` 与相邻时刻之差才是主机自己的 |
| `capture` 报「取证结束时窗口已经不在了」 | 这一遍读表做完之前窗口先关了：期间碰了 `PEX_RST`、加载了驱动，或者上一次本来就停摆 | 快照不落盘，坐标已在台账里：重跑同一条 `shot`/`search` 重新开窗，取证期间别再开火、别再 `--revert` |
| 窗口内 `CMD_SENSE` 不回 IDLE，`FUSECTRL` 恒读 `0x00000000`、`FUSEADDR` 落不住，可 `EFP` 却已翻到 1（放置不动也会自行退化为 `0xBADFxxxx` 毒态） | 宏受理了 SENSE、也把融合块重锁了（`SBFE` 回 1），但 FSM 不再报 IDLE —— 命令口在窗口内停止响应。卸载 `cmp_hbm_pm`、等 20 s、burst、整机电源冷启、5 种波形配方 × 9 个窗口都不改变它；窗口外同一条 SENSE 23 ms 回 IDLE | 这个窗口烧不进去（`CMD_PROGRAM` 静默不烧），主机按 `lost` 记入台账并继续搜索其他坐标：它是这张卡的稳定行为，不是坐标产物。要烧的时候冷启重开窗走 `--no-sense`（`EFP` 已是 1 就不要再发 SENSE）；要换的是环境（另一台机器/卡被完整驱动初始化），不是同一个坐标再加打 |
| 想软覆盖 `STATUS_OPT_*` | 「`CTRL_OPT_*` 在数据中心 GA100 上是惰性的」这个结论的条件是**窗口外** `EN_SW_OVERRIDE=0`；窗口内实测 `OPT_FBP_DISABLE(0x820364)` 写得进，`STATUS_OPT_FBP(0x820d38)` 立刻跟着变 | 易失覆盖可以在窗口内伪造几何（冷启即失效），但它救不了 SENSE：把 `STATUS_OPT_FBP` 顶成与 `defective` 一致之后 SENSE 仍然跑不完。持久上限只有 FF 一条路 |
| 坐标打了 N 次零反应 | 命中是概率事件，零反应不是"该格空"的证据 | 继续搜：`search` 会在带内换码换相位，不要在同一个码上手动加打 |

参数只有一个出处：`host/ga100vfi/policy.py`（波形配方、搜索带与策略、触发节奏、自愈时限）。
命令行上的 `--settle-ms`/`--first-read`/`--confirm-reads`/`--dead-s` 是显式覆盖，改了就是你在
做实验。

## 9. 构建与测试

见 [docs/BUILD.md](docs/BUILD.md)（[English](docs/BUILD_en.md)）。
离线测试：`python3 -m unittest discover -s host/tests`。

```
main/            固件（唯一维护源）；arduino/ga100vfi/ 是同步副本
host/ga100vfi/   主机端：policy 规程、discover 找设备、board HTTP 与 uart 串口两条通道、
                 flow 主循环与自愈、adaptive 两种坐标策略、search 历史、classify 判决、
                 bar0 读寄存器、burn 烧写
host/install.sh  判决机上的安装（Python 版本、pyserial、PATH 上的 ga100vfi）
docs/images/     接线图
tools/           deploy.py 部署、gen_webui.py、sync_arduino.py、attach_identity.py
third_party/     ffcalc（submodule）：出 FF 计划的另一套实现；判决链不 import 它，只与它对账
```

## 10. 已知边界

- 熔丝控制器的启动阶段模型是黑盒推断（无 RTL），按"可复现假设"使用。
- 复位时间轴由软件调度，`board.last.slip_us`/`reset_slip_us`（串口那行是 `slip=`/`reset_slip=`）
  报执行偏差，不承诺确定性硬件时序。
- `board.last.vout_uv` 取自 `STATUS_VOUT(0x0b)` bit4，位位置无厂商文档佐证，只用于"VRM 是否
  应答"，不许当作轨电压读数引用。
- 收益上限由 die 决定（原厂 `_DEFECTIVE` 掩码清不掉）；本仓库只担保"影子等于目标、
  剩余计划 0 条"这类可验证判据。

## 许可

Unlicense（见 [LICENSE](LICENSE)）：公有领域，不保留版权。引用的上游实现与外部研究
（dalzyu/pico-ga100vfi、kate-land、amoghmunikote、hexkyz 等）版权归各自作者。
