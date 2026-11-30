# esp32-ga100vfi

ESP32-S3 电压毛刺器：给 NVIDIA GA100（CMP 170HX，`10de:20c2`）的熔丝控制器来一发欠压，
让它在采样控制行时读错，从而打开 **Goldilocks 写窗口**（`DSOV=0`、`CRC=0x55`、PLM 全开）。
窗口是易失的，所以一切都围绕一件事：**用尽可能少的发数把它打开，打开之后立刻取证。**

上游是 [dalzyu/pico-ga100vfi](https://github.com/dalzyu/pico-ga100vfi)（RP2350）与
[kate 的毛刺解锁长文](https://blog.kate.land/posts/using-voltage-glitching-to-unlock-the-a100/)。
FF 链分析与计划交叉验证用同作者的 ffcalc（独立实现，必须与本仓库互相对账）。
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
  SENSE 23 ms 回 IDLE。停摆的窗口里 `CMD_PROGRAM` 被受理却静默不烧，**只能冷启重开窗**，
  重开之后若 `EFP` 已是 1 就直接放行烧（`--no-sense`），别再发 SENSE 去赌。停摆的宏还会
  **自己**退化到毒态：实测一次停摆之后没人 burst、没人补写，下一次映射读回来就是
  `0xBADF510E`。所以停摆之后连"多看一眼"都算风险，收工冷启。
- 判决机上厂商那套 64 GiB **不是熔丝烧出来的**：`/usr/local/share/cmpunlocker/constants.yaml`
  里 `profiles.*.geometry_rewrite: true`，几何由打了补丁的 booter 在 GSP 引导期直写
  `fbpa_cfg1(0x9a0204)`/`ltc_lmr(0x100ce0)`/WPR2，权限由 `unlocks.privilege_masks` 开。
  所以"卡跑着 64 GiB 而熔丝读回来只有 8 GiB"不是矛盾，也不能拿运行态当"熔丝已生效"的证据。
- FF 是"追加 + 后写覆盖"的脚本，所以只能清位（`new & ~old == 0`），空白行是一次性资源。
- **坐标不迁移**：波形是配方（`pulses`/`gap`/`td`/`vr` 固定），`vd`/`delay`/`pw` 是每卡
  待寻的坐标。可迁移的是"在控制行 latch 时刻打一串欠压脉冲"，不可迁移的是你这张卡的
  latch 发生在何时、要多深。
- 命中是每发独立的小概率事件，进度只有一根指标：`DSOV` 是否从 1 变成 0。

## 3. 部署

板子配网：SoftAP `GA100VFI` / `ga100glitch`，连上后用页面或串口 `@W` 改成自己的网络，
之后统一用板子的 LAN 地址（串口横幅或 `/api/status` 的 `net.ip`）。

判决机 = 插着目标卡并跑 Linux 的那台机器（只有它能读 BAR0，因此也只有它能判决）。

```bat
:: Windows 端，一条命令把主机包装到判决机（需要 paramiko；三个值不留默认值）
set BENCH_HOST=<判决机IP> && set BENCH_USER=<登录名> && set BENCH_PW=<口令>
python tools/deploy.py
```

```sh
sudo pip install -e ~/ga100vfi/host      # 判决机上（或直接用 PYTHONPATH=~/ga100vfi/host python -m ga100vfi …）
```

## 4. 开跑

`BOARD` 与 `BDF` 可以从环境取，也可以显式给参数。把它们放进 `~/ga100vfi/env.sh`，
每次 `source` 一次就不用再敲地址：

```sh
export BOARD=http://<设备IP>
export BDF=$(lspci -Dnn -d 10de: | awk '/20c2/{print $1}')   # 只要那个 3D controller

python3 -m ga100vfi status                        # 板子版本/速率/战役 + 卡 + 窗口判据
python3 -m ga100vfi search                        # 自动搜坐标，直到窗口打开
python3 -m ga100vfi search --min-v 366 --max-v 384 --min-delay 40 --max-delay 120
python3 -m ga100vfi shot --vd 375 --delay 64       # 指定坐标打一发
python3 -m ga100vfi shot --vd 375 --delay 64 --shots 20   # 同坐标连发：一次闸门、一次战役、一份 tsv
```

`search` 的带（`--min-v/--max-v/--min-delay/--max-delay/--pw/--min-pw/--max-pw/--pulses/--max-shots`）
默认就是 `policy.LIMITS`，即上游那套配方与带；带填反了、给了负相位、`--pulses` 超过 16，都在
第一发发出去之前就停手（`[停] …`，退出码 2），不会走到板子回 400。`shot --vd` 落在默认带
之外只提醒不拦（那是你故意越界），`--delay` 为负直接停。

`status` 是这些查询里唯一会碰一下卡的：卡没绑驱动时没人给它开 memory decode，BAR0 就
永远读回全 1，所以它会先把卡自己的 `COMMAND.MSE` 置上（就是 `fuse wake` 那一下，不碰
上游桥）再读窗口判据。`mem_decode: 已开` 且 `window.checks` 里 `DSOV=1`、`CRC=0x55`
是"卡活着、窗口还没开"的正常起点。

节奏：连发同一坐标时实测约 **1.1 s 一发**（`shots.tsv` 相邻时间戳相减）。整段连发只有一次
`op=start`（`max=N`）：板子自己走第 2..N 发，判决仍逐发交回，省的只是战役建立与 HTTP 往返。
静默只留一段 —— 板子打完自己等 `settle_ms`（250 ms，固件下限）再报"待判决"，主机随后只确认
配置空间应答就读判据，不再二次盲睡。每发的 `t(await=… link=… read=… post=… total=…)` 是毫秒
分段：`await` 等板子给出判决窗口（含 `settle_ms`），`link` 等卡回到 PCIe 并补 memory decode，
`read` 开 BAR0 读判据，`post` 交回判决，`total` 之外才是主机自己的开销。哪一段大就压哪一段，
别凭猜。想更慢：`--settle-ms`、`--first-read`；`poll_s` 在 `policy.PACING` 里。压静默之前先
想清楚它等的是卡的启动窗，不是礼貌时间。

一条命令 = 一个电源周期：它自己跑完发前闸门（固件版本、I²C 速率、等卡回 PCIe、毒态、
网格几何），逐发判决并落账，命中即停。断电上电之后**还是同一条命令**，状态在
`~/ga100vfi/state/search.json`（只有"发出去的坐标 + 读回来的结局"这一份历史）。

收尾默认 `keep=1`：战役停了但 VRM 仍由板子驱动，窗口留着让你取证。加 `--revert` 才把
VRM 交回 PWM-VID —— 那一下实测会关掉窗口，只在确定不再需要它时用。

WiFi 还没配好（新用户最容易卡在这一步）就把 `--board` 换成 `--port`：开火、待判决、
交判决、心跳、`PEX_RST` 全走 UART0，动作与 HTTP 完全一致，只要多一个 pyserial
（`sudo pip install -e "~/ga100vfi/host[serial]"`）：

```sh
python3 -m ga100vfi status --port /dev/ttyACM0
python3 -m ga100vfi search --port /dev/ttyACM0 --echo    # 把板子说的不是回话的话转到 stderr
```

一条串口只能有一个读者：判决循环占着它的时候别再开串口终端，也别同时跑两个判决进程。
OTA 只在 HTTP 上做（`flash` 子命令）。

剩下的子命令都不开火，只在需要时查一眼或记账：

```sh
python3 -m ga100vfi dry --shots 10        # 规划器接下来会打哪些坐标（不发）
python3 -m ga100vfi verify                # 只读一次窗口判据
python3 -m ga100vfi stop                  # 收掉挂着的战役：上一发被打断在判决之前时
python3 -m ga100vfi reset                 # 板子按 PEX_RST 2 s 并回读窗口：卡离链/读全 1 时
python3 -m ga100vfi unfreeze "已烧写"      # 认账：命中已处理，允许继续搜同一份历史
python3 -m ga100vfi import <旧运行目录>    # 把老发数变成先验，不重付预算
python3 -m ga100vfi flash --img <bin>     # OTA 升级板子并回读 build
```

每发的证据落在 `~/ga100vfi/logs/<时间戳>-{search,shot}/shots.tsv`：
`时刻(毫秒) vd delay pw p 判据寄存器 t(分段毫秒) -> 判决词  备注`。判决词：`under` 没打够、
`over` 打过头、`hit` 进了窗口但 CRC 不干净、`goldilocks` 五检全过（=窗口开了）、
`warm`/`crc_fail` 读数说不清、`lost` 没读回来、`void` 根本没打出去。算每发间隔：
`awk` 减相邻时刻，扣掉 `total` 就是主机自己占的。

## 5. 命中之后（只读取证 → 计划 → 烧写）

判到 `goldilocks`/`hit` 的那条命令会把下面这几条连同 BDF 与证据目录一起打出来 —— 窗口易失，
不必翻手册。手动版：

```sh
python3 -m ga100vfi window -o ~/ga100vfi/logs/w1        # 窗口五检 + 影子快照（只读）
python3 -m ga100vfi fuse capture -o ~/ga100vfi/logs/w1/rows.txt   # 全表取证：一遍 + 抽样复核
python3 -m ga100vfi fuse crosscheck rows.txt plan.json            # 独立复核计划
python3 -m ga100vfi fuse burn rows.txt plan.json                  # 试烧 1 条 → 独立重读 → 续烧
python3 -m ga100vfi fuse diffrows rows-before.txt rows-after.txt --plan plan.json
```

`fuse capture` 读**一遍**全表（512 行）再抽样复核（默认 32 行，`--reverify`；0 关掉）。读两遍
不会更可信，只会把窗口多暴露一倍时间；真怀疑 `CMD_READ` 的时候 `--twice` 再走第二遍全表。
`CMD_SENSE` 由 capture 自己发，而且发两次：**读表前**一次（把 `ENABLE_FUSE_PROGRAM` 唤回融合值
1 —— 没 SENSE 就读出来的表和 `burn` 那一刻看到的不是一回事），**收尾**一次并复判 `DSOV/CRC`：
窗口是不是被这遍取证弄丢的，当场报，不用等 `burn` 才发现。任何一项不过（读数不一致、收尾窗口
已关、EFP 不为 1）快照都不落盘 —— 这份表是烧写的依据，不可信就别拿它当依据。

计划由 ffcalc 生成（`ffcalc gen` → `sim` 必须 `SIMULATION OK` → `verify` 必须
`belongs to card`），再过本仓库的 `crosscheck`。两套实现互相对账，不许只信一套。
冷启动之后用 `fuse diffrows` 与 `fuse status` 验收：差异恰好是计划内的行、`CRC=0x55`、
`DSOV` 回 1、`SBFE` 回 1。

窗口是易失的：`PEX_RST`、加载 `nvidia` 驱动、热重启都会关掉它。所以计划、脚本、
交叉验证在开窗之前全部就绪；判到命中**不再补发**。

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
| `0xFFFFFFFF` | unreachable | 判 `lost`，卡不在总线上，停火不补发 |
| `0xBADFxxxx` | poisoned | 停手，禁止再读 BAR0 |
| 其他（实测见过 `0x00000000`） | 窗口内 = 宏的命令口死了（`FUSEADDR` 同时落不住；`EFP` 可能已经是 1）；窗口外 = unknown | 停手。窗口内不要试热复位：实测"停摆之后热复位/再打一发"跟着就是端点离链，直接冷启（下电或重启走 POST） |

`VOUT_COMMAND` 的 LSB 是 6.25 mV：`372/374/376` 是同一个 PMBus 码 60。搜索按码走，
台账里的坐标也先对齐到码 —— 默认的 280..380 mV 之间只有 16 个可分辨坐标。

## 7. 安全红线

1. `FUSECTRL=0xBADFxxxx` 之后不再读 BAR0：继续读会挂死 PCIe 上游、整机复位。判据链里
   没有"再读一次确认"。
2. `FUSECTRL` 非 IDLE 不发下一条命令。
3. 一发 `lost` 即停火，不补发；停火先于交判决。
4. 判到 `over`/`hit`/`goldilocks` 立即停手只读，不"再打一发确认"。
5. 记录编码、清位规则（`new & ~old == 0`）、目标行空白，三查缺一不烧。
6. 永不直写 PLM（`0x8200F4/F8/FC`）；用 `WDATA_WR_SECURE=0`。
7. 驱动加载或 `PEX_RST` 都会终结窗口：计划与交叉验证在开窗前就绪。
8. 未解锁的那一发不算数据：固件每发前先解锁（`ensure_unlocked`），被拒时这一发根本打不
   出去，报 `void`（串口 `z` 或那一发的 `glitch done pwd=…` 里的 `pwd=0` 就是它）。别把
   `void` 当成"这个坐标不行"：它不进搜索历史，主机当没打过接着发下一发；连着
   `max_void`（默认 3）发才停手，那时候该查的是接线与上拉，不是坐标。
9. 一次战役只打一个坐标（`ndelays=1`、`batch=0`）：板载那套网格推进要自己判
   `under`/`over`，而判决在主机这边，坐标必须由主机挑。
10. 首次命中后先单烧 1 条并独立重读复核，再烧其余；已烧行不重写。
11. 卡离链不许对上游桥写 `Retrain`+`rescan`（实测无效，且两次把判决机整机挂死）。
12. 恢复顺序：`ga100vfi reset`（板子拉 `PEX_RST` 2 s）→ 重启判决机（POST 拉同一根线）
    → 整机断电 ≥30 s。
 13. `CMD_SENSE` 跑不完的窗口不算窗口：里面烧不进去东西，且实测"停摆之后再打一发"紧跟着的
     就是端点离链。停摆即收工冷启，别拿重复打窗当恢复手段。

## 8. 出问题怎么办

| 症状 | 含义 | 处置 |
|---|---|---|
| `void`（板子 nack++，phase=retry） | VRM 锁着或无应答，那一发根本没打出去 | 单发不算数据，接着打就是了；**连续 3 发**（`policy.PACING.max_void`）才当硬件问题：查接线/上拉/地址，清故障后仍 `pwd=0` 才断电 |
| `baud` 不是 1000000 | 总线降级，配方几何不再可比 | 查上拉、线长、接触；`--expect-baud 0` 只是放行，不修复问题 |
| 整批 0 判决，卡消失 | 首发把卡打离链 | 先 `ga100vfi status` 看配置空间，再 `ga100vfi reset`；叫不回就断电 ≥30 s |
| `config` 读全 1 且 `reset` 叫不回，桥 `LnkSta.dll_active=0` | 端点自己关掉 | 只能断电 ≥30 s；这一发就是 `lost`，别再补读 |
| `0xBADFxxxx` 但设备还在 | 控制器锁死 | `ga100vfi reset --hold 5`；仍不清才重启判决机。毒态在 config 的 device id（`0x2080`）里就看得见，一次 BAR0 都不用开 |
| 卡回来了但 `BAR0` 全 `0xffffffff` | 复位会把 BAR 寄存器清成 0：内核那份地址还在，设备却不在解码，MMIO 全读回 1。不是卡死 | `ga100vfi reset`（它按完复位会照内核那份地址重写 BAR0 再读）；`ga100vfi fuse wake` 只补 Memory Enable |
| 板子重启（`board.boot` 涨） | 毛刺看门狗在时间表最后一笔写上咬了，战役状态在板载 RAM 里 | 这一批剩下的发数已蒸发，重跑同一条命令 |
| 开火被 `HTTP Error 409: Conflict` 挡回 | 上一轮还没收干净：`op=stop` 只是置标志，板子下一拍才收 | 连发里主机自己等到闲下来再开第二轮；仍报 409 就 `ga100vfi stop`，`status` 里 `campaign.running=false` 再重跑 |
| 每发比预期慢 | 台账 `t()` 分段看：`await` 大 = 等板子（含 `settle_ms`）；`link` 大 = 卡回 PCIe 慢，那是物理时间；`read` 大 = 确认读次数或 BAR0 映射 | 分段看清再压：`--settle-ms 250`、`--confirm-reads 1`、`--first-read 0`；`total` 与相邻时刻之差才是主机自己的 |
| `lost` 且备注是"等不到配置空间应答" | 这一发打完了，但卡回到能答 config 比 `restore_grace_s` 慢 —— 它是截止不是睡眠，放宽不花稳态时间 | 看台账 `t(link=…)` 的分布再放宽 `policy.PACING.restore_grace_s`；每次 lost 会搭一次 4 s 的 revive，所以宁可放宽截止 |
| `capture` 报「取证结束时窗口已经不在了」 | 这一遍读表做完之前窗口先关了（期间碰了 `PEX_RST`、加载了驱动，或它本来就在临界） | 快照不落盘，坐标已在台账里：重跑同一条 `shot`/`search` 重新开窗，取证期间别再开火、别再 `--revert`；要再省时间用 `--reverify 0` |
| 窗口内 `CMD_SENSE` 不回 IDLE，`FUSECTRL` 恒读 `0x00000000`、`FUSEADDR` 落不住，可 `EFP` 却已翻到 1（过一会儿不理会它，会自己变成 `0xBADFxxxx` 毒态） | 宏受理了 SENSE、也把融合块重锁了（`SBFE` 回 1），但 FSM 不再报 IDLE —— 命令口在窗口内死了。卸载 `cmp_hbm_pm`、等 20 s、burst、整机电源冷启、5 种波形配方 × 9 个窗口都不改变它；窗口外同一条 SENSE 23 ms 回 IDLE | 这个窗口烧不进去（`CMD_PROGRAM` 静默不烧），别再原地补打同一坐标：它是这张卡的稳定行为，不是坐标产物。冷启重开窗后走 `--no-sense`（`EFP` 已是 1 就别再发 SENSE）；要换的是环境（另一台机器/卡被完整驱动初始化），不是同一个坐标再加发 |
| 想软覆盖 `STATUS_OPT_*` | 「`CTRL_OPT_*` 在数据中心 GA100 上是惰性的」这个结论的条件是**窗口外** `EN_SW_OVERRIDE=0`；窗口内实测 `OPT_FBP_DISABLE(0x820364)` 写得进，`STATUS_OPT_FBP(0x820d38)` 立刻跟着变 | 易失覆盖可以在窗口内伪造几何（冷启即失效），但它救不了 SENSE：把 `STATUS_OPT_FBP` 顶成与 `defective` 一致之后 SENSE 仍然跑不完。持久上限只有 FF 一条路 |
| 坐标打了 N 发零反应 | 命中是概率事件，零反应不是"该格空"的证据 | 换相位档或换码，别在同一个码上无限加发 |

参数只有一个出处：`host/ga100vfi/policy.py`（波形配方、搜索边界、每发节奏）。
命令行上的 `--settle-ms`/`--first-read`/`--confirm-reads` 是显式覆盖，改了就是你在做实验。

## 9. 构建与测试

见 [docs/BUILD.md](docs/BUILD.md)。离线测试：`python3 -m unittest discover -s host/tests`。

```
main/            固件（唯一维护源）；arduino/ga100vfi/ 是同步副本
host/ga100vfi/   主机端：policy 规程、board HTTP 与 uart 串口两条通道、flow 主循环、
                 search 搜索、classify 判决、bar0 读寄存器、burn 烧写
docs/images/     接线图
tools/           deploy.py 部署、gen_webui.py、sync_arduino.py、attach_identity.py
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
