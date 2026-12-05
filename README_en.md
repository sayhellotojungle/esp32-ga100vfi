# esp32-ga100vfi

[中文](README.md) | **English**

ESP32-S3 undervoltage glitcher for the NVIDIA GA100 fuse controller (CMP 170HX, `10de:20c2`).
One undervoltage pulse makes the controller mis-sample its control lines, which opens the
**Goldilocks write window** (`DSOV=0`, `CRC=0x55`, PLM fully open). Only three actions close the
window: `PEX_RST`, loading the `nvidia` driver, a warm reboot. The window does not decay with time
— forensics and burning still worked 40 minutes after it opened. So there is one goal:
**open the window with as few shots as possible.**

Upstream: [dalzyu/pico-ga100vfi](https://github.com/dalzyu/pico-ga100vfi) (RP2350) and
[kate's write-up on unlocking the A100 by voltage glitching](https://blog.kate.land/posts/using-voltage-glitching-to-unlock-the-a100/).
FF-chain analysis and plan cross-checks use the same author's
[cmp170hx-ffcalc](https://github.com/sayhellotojungle/cmp170hx-ffcalc) (independent implementation —
the two must be reconciled against each other). It is pinned here as a submodule at
`third_party/ffcalc`: `git submodule update --init` gets it, nobody has to go looking for it, and the
judging chain in `host/ga100vfi/` never imports it — the reconciliation needs two distinct trees.
Geometry rewriting and Gen4 retraining beyond the
fuses belong to the driver layer (cmpunlocker and friends) and are out of scope here.

## 1. Wiring

| Function | ESP32-S3 GPIO |
|---|---:|
| I²C SDA → MP2888B SMBUS | 6 |
| I²C SCL | 7 |
| `PEX_RST` (open-drain, **pull low or release only**) | 10 |
| UART0 TX / RX (console 115200 8N1) | 43 / 44 |
| GND ↔ GPU board GND | one wire, directly |

![Solder points](docs/images/wiring-points.png)
![Wiring overview](docs/images/wiring-overview.png)

Two hardware invariants: `PEX_RST` belongs to a 1.8 V net — never drive it high, never switch it
to push-pull; the strapping pins (0/3/45/46) carry neither of these two signals. Pin definitions
live in [main/board.h](main/board.h), which rejects at compile time any assignment that conflicts
with strapping, native USB or flash.

## 2. Theory (enough to operate the tool)

- The fuse controller's outputs are option words, and the chip consumes only option words. A
  `_DISABLE` mask can go no lower than the `_DEFECTIVE` mask: the unlock ceiling is set by the die.
- The FF region to be burned is guarded by `SBFE`. The glitch does not hit the fuses, it hits the
  **latch that samples the control lines**: under Goldilocks rows 0/1 stay as they are while the
  derived option words go all-zero (`DSOV=0`, `CRC=0x55` show the mirror itself is intact).
- Once open, send one `CMD_SENSE`: `ENABLE_FUSE_PROGRAM` returns to its fused value 1 while `DSOV`
  stays 0. **Arm only after it**: `CMD_SENSE` re-reads the option words as fused values, so `SBFE`
  returns to 1; writing `SBFE_SHADOW=0` + `WDATA_WR_SECURE=0` before SENSE is arming for nothing.
  Both forensics and burning follow "SENSE → arm" (`fuse capture` sends one before and one after
  reading the table; the closing one also proves the window is still alive, §5).
- Measured on the bench: inside the same window `CMD_SENSE` **sometimes never completes** —
  `FUSECTRL` reads `0x00000000` continuously (neither IDLE nor `0xBADFxxxx`), `FUSEADDR` does not
  latch, yet `EFP` has flipped to 1 and `SBFE` is back to 1: the macro did re-latch the fused
  block, its command port simply stopped answering. It is uncorrelated with the power governor
  (`cmp_hbm_pm` unloading, `enable=N`), wait length (2/8/20 s), command order, chassis cold boot and
  burst. Control case: the same SENSE outside a window returns IDLE in 23 ms. In a parked window
  `CMD_PROGRAM` is accepted but silently burns nothing; burning must wait for a cold boot and a
  reopened window, and if `EFP` already reads 1 then arm and burn directly (`--no-sense`) instead of
  sending SENSE again. A parked macro also **decays on its own** into the poison state: once, after
  a park with no burst and no extra writes, the very next mapping read returned `0xBADF510E`.
- The host records both park and poison the same way, as "this shot did not read back": verdict word
  `lost`, the campaign is closed, the board holds `PEX_RST` and releases it, and config space alone
  is read to confirm the card is back as `10de:20c2`; then the search continues (§4, §7 rules 1/13).
  Poison is already visible in the config device id (`0x2080`) — no BAR0 mapping needed — so the
  "cease fire → confirm" chain never touches anything that can hang the upstream port.
- The vendor 64 GiB on the bench machine **was not burned into fuses**:
  `/usr/local/share/cmpunlocker/constants.yaml` sets `profiles.*.geometry_rewrite: true`, so geometry
  is written directly by a patched booter during GSP boot to `fbpa_cfg1(0x9a0204)`,
  `ltc_lmr(0x100ce0)` and WPR2, with permissions granted by `unlocks.privilege_masks`. "The card
  runs 64 GiB while the fuses read back 8 GiB" is therefore not a contradiction, and runtime state
  is not evidence that the fuses took effect.
- FF is an "append + later write wins" script, so bits can only be cleared (`new & ~old == 0`) and a
  blank row is a one-shot resource.
- **Coordinates do not transfer.** The waveform is the recipe (`pulses`/`gap`/`td`/`vr` fixed);
  `vd`/`delay`/`pw` are coordinates to be searched per card. What transfers is "hit the moment the
  control lines latch with a burst of undervoltage pulses"; what does not is when that moment is on
  your card and how deep the dip has to be.
- A hit is an independent low-probability event per shot, and there is one progress metric: did
  `DSOV` go from 1 to 0. Exactly because shots are independent, "this coordinate gave nothing after
  N shots" is not evidence that "this region is dead" — hence a search that scatters over the whole
  band (§4).

## 3. Deployment

Board provisioning: join SoftAP `GA100VFI` / `ga100glitch` and change it on the page, or plug in
USB and do it in one serial step (`ga100vfi scan --wifi <SSID> <pass>` — no page, no address
lookup). Afterwards always address the board by its LAN address (the serial banner, or `net.ip`
from `/api/status`).

The bench machine is the Linux machine the target card sits in: only it can read BAR0, so only it
can judge.

```bat
:: Windows side, one command to deploy the host package onto the bench machine (paramiko; no defaults for the three values)
set BENCH_HOST=<bench IP> && set BENCH_USER=<login> && set BENCH_PW=<password>
python tools/deploy.py
```

```sh
sh ~/ga100vfi/host/install.sh        # on the bench machine: check Python, install pyserial, put ga100vfi on PATH
sudo -E ga100vfi scan                # scan serial ports + identify the card in this machine: board ip and card BDF are reported by the devices
```

`install.sh` does not `pip install`; it writes a `/usr/local/bin/ga100vfi` wrapper pointing at that
`host/` tree. Reading BAR0 requires root, and `sudo` does not see a `--user` site-packages. Both
spellings below are the same program: `ga100vfi` is that wrapper, `python3 -m ga100vfi` the module
form. After that, every subcommand takes its addresses from one of two places: `--board`/`--bdf`
(or the `BOARD`/`BDF` environment variables) win; otherwise the values `scan` wrote into
`~/ga100vfi/config.json`. `scan` also rewrites `~/ga100vfi/env.sh` every time it runs
(`--no-env` to skip, `--no-save` to skip both): an env.sh frozen at last round's addresses is
worse than none — a shell that sourced it hides config.json, which is how "scan succeeded and
then nothing works" happens; `scan` prints a `[注意]` line naming the overriding variable. When
config.json holds both HTTP and serial, the default channel is HTTP; the serial one needs an
explicit `--port` (it is the fallback for "WiFi not provisioned / network down", not the default).

## 4. Running

```sh
sudo -E ga100vfi status                     # board version / bus speed / campaign + card + window criteria
sudo -E ga100vfi search                     # uniform scatter over the whole band, until the window opens
sudo -E ga100vfi shot --vd 375 --delay 64   # one shot at a given coordinate
sudo -E ga100vfi shot --vd 375 --delay 64 --shots 20   # repeat that coordinate: one gate, one campaign, one tsv
```

`search`'s defaults are exactly that recommended command, so reuse it verbatim:

```sh
ga100vfi search --pulses 3 --pw 198 --min-v 280 --max-v 380 \
                --min-delay 10 --max-delay 480 --max-shots 1000
```

### Why uniform scatter over the band rather than boundary search

A hit is an independent low-probability event per shot. Twenty `under` readings at one coordinate
say only that those twenty shots missed, not that neighbouring coordinates miss. Boundary search
first picks a direction that would narrow the band from `under`/`over`/`warm`/`crc_fail`, then
uses another dozen shots to confirm it — those samples fall on an axis that carries no information,
while the band is the entire prior. The default policy (`policy.LIMITS["strategy"] = "scatter"`)
therefore draws (PMBus code, phase) independently and uniformly inside the band: pulse width stays
at the recipe value (whatever `--pw` gives; widening requires an explicit `--min-pw`/`--max-pw`),
and verdict words go to the ledger and history without narrowing the band. The band-narrowing
planner is kept and used only with `--strategy adaptive`; `dry --shots 20` lists the coordinates it
would fire (without firing).

### Time to a window, and what shortens it

Time to open the window = per-shot time × shots required, and shots required follows from the
per-shot hit probability (expectation 1/p). Every row below is a lever and its justification:

| Practice | Reason |
|---|---|
| Take the full band (`--min-v 280 --max-v 380 --min-delay 10 --max-delay 480`), set the shot cap generously (`--max-shots 1000`) | Per-shot hit probability is set by coordinate and recipe; narrowing the band does not raise it, it only re-samples cells that uniform coverage already covers |
| Fix the pulse width (`--pw 198`), keep width out of the search | Width is a recipe parameter; one more axis multiplies the shots required |
| Repeat one coordinate with `shot --shots N` (one `op=start`, `max=N`) | The board runs shots 2..N itself, saving one campaign setup and two HTTP round trips per shot; measured ≈ **1.1 s/shot** (difference of adjacent `shots.tsv` timestamps) |
| Keep only the on-board `settle_ms` (250 ms, firmware floor) as quiet time; the host adds no second blind sleep | Only the config-space response is confirmed before judging; every shot's `t(...)` segments are auditable — shorten whichever is longest (`--settle-ms`, `--first-read`) |
| Where you can, set the slot to Gen1 (2.5 GT/s) in the BIOS | Every shot makes the card retrain its link, which is the `t(link=…)` segment in the ledger, and retrain time grows with the generation. **Not measured in this repo**: run a batch before and after and compare the `t(link=…)` distribution; `scan` prints the current `current_link_speed` and the cap |
| Judging reads five BAR0 registers plus config space; no driver load, no `rescan` | Writing `Retrain` + `rescan` proved ineffective and hung the whole bench machine twice (rule 11) |
| Stop firing immediately on `hit`/`goldilocks`, read only | One extra shot replaces the sole origin of this window (rule 4) |
| Poison, parked macro and brief link loss do not interrupt; recovery reads config space only | A single BAR0 read can hang the upstream port, and a chassis reset loses far more time than one `lost` (rules 1, 13) |
| No `--revert` at the end | Handing the VRM back to PWM-VID was measured to close the window; forensics and burning would then need a reopen |
| One command per power cycle, history in `state/search.json` | After a power cycle the same command resumes; shots already fired are not re-fired |
| Confirm addresses, firmware version, `DSOV=1`, `CRC=0x55` with `scan` and `status` before the first shot | On a configuration mismatch the gate fires nothing and exits; aligning config first saves a whole batch of wasted shots |
| Use the `--port` serial channel when WiFi is unprovisioned or the network is flaky | Two fewer HTTP round trips; the judging loop is unaffected by the network |

A reversed band, a negative phase, `--pulses` above 16, or an unknown strategy name all stop before
the first shot (`[停]`, exit code 2) rather than waiting for the board to answer 400. A
`shot --vd` outside the default band only warns (an explicit out-of-band choice); a negative
`--delay` stops outright.

`status` is the only one of these queries that touches the card: with no driver bound, nobody
enabled memory decode, so BAR0 reads all-ones; it therefore sets the card's own `COMMAND.MSE` first
(same as `fuse wake`, upstream bridge untouched) and then reads the window criteria.
`mem_decode: 已开` (decode on) together with `DSOV=1` and `CRC=0x55` under `window.checks` is the
"card healthy, window still closed" starting point.

Each shot's `t(await=… link=… read=… post=… total=…)` are milliseconds: `await` waits for the
board's verdict window (includes `settle_ms`), `link` waits for the card to return to PCIe and
re-applies memory decode, `read` maps BAR0 and reads the criteria, `post` submits the verdict; only
outside `total` is the host's own overhead. `link` waits out the card's boot window, which is
physical time; to tighten pace, read the distribution of these segments in the ledger before
touching `--settle-ms` or `--first-read` (`poll_s` is in `policy.PACING`).

**There are exactly four exit conditions**: the shot cap (`--max-shots`) is reached, a
`hit`/`goldilocks` is judged, the bench machine fails to read the device back for a cumulative
`--dead-s`, or `max_lost` consecutive shots each required self-healing. Everything else is recorded
and the run continues:

| Condition | What the host does |
|---|---|
| `void` (shot never left the board, `pwd=0`) | Not counted as data, continue; 3 in a row (`max_void`) is treated as a hardware problem |
| `over` (DSOV=0, CRC not clean) | Recorded, continue; no confirming re-shot (rule 4) |
| `lost` (card off the link / config not answering / `FUSECTRL=0xBADFxxxx` / parked at `0x00000000` inside a window) | Cease fire → submit verdict → board pulls `PEX_RST` (2 s, 5 s after two rounds) → confirm via config space only → continue after recovery |
| Campaign left open from a previous round | The gate sends `op=stop` first, then starts a new campaign |
| Firmware mismatch / I²C speed downgraded | Nothing is fired (shots are meaningless under a mismatched config): bypass with `--expect-fw any` / `--expect-baud 0` |
| Bench machine cannot read the device back for a cumulative `--dead-s` (default 180 s) | Exit code 3, with one hint only: cut chassis power for ≥30 s, then rerun the same command |
| 8 consecutive shots (`max_lost`) all judged `lost` | Exit code 3: self-healing succeeded between every shot, but eight shots with no criteria mean this coordinate region or the wiring is wrong, not that the search has not found the spot |

Self-healing is judged by "can the device be read back", not by "did poison occur": the accumulated
timer restarts after every successful recovery. So a run of 200 shots in which the card drops briefly
and is recovered every time yields 200 data points, not 200 incidents. Use `--no-recover` when a
no-self-healing control run is wanted.

One command = one power cycle: it runs the pre-shot gate itself (firmware version, I²C speed,
closing an unfinished campaign, waiting for the card to return to PCIe, grid geometry), judges every
shot, writes the ledger and stops on a hit. After a power cycle **it is still the same command**;
state lives in `~/ga100vfi/state/search.json` (history of "coordinates fired + verdicts read back",
nothing else).

`keep=1` is the default ending: the campaign stops but the VRM stays driven by the board, so the
window remains available for forensics. `--revert` hands the VRM back to PWM-VID, and in our
measurements that closes the window, so use it only once the window is definitely no longer needed.

Before WiFi is provisioned, replace `--board` with `--port` (`scan` records it in config.json):
firing, awaiting a verdict, submitting it, heartbeats and `PEX_RST` all go over UART0 with exactly
the same actions as HTTP, and the only extra dependency is pyserial (the one `install.sh` installs):

```sh
python3 -m ga100vfi status --port /dev/ttyACM0
python3 -m ga100vfi search --port /dev/ttyACM0 --echo    # forward the board's non-reply output to stderr
```

A serial port has one reader only: while the judging loop owns it, do not open a terminal on it and
do not run two judging processes at once. OTA is HTTP-only (the `flash` subcommand).

The remaining subcommands never fire; they only query or record on demand:

```sh
python3 -m ga100vfi scan                        # find board and card, write ~/ga100vfi/{config.json,env.sh}
python3 -m ga100vfi scan --wifi <SSID> <pass>   # provision the network over serial
python3 -m ga100vfi dry --shots 10              # which coordinates the planner would fire next (no shots)
python3 -m ga100vfi verify                      # read the window criteria once
python3 -m ga100vfi stop                        # close an unfinished campaign on the board
python3 -m ga100vfi reset                       # board holds PEX_RST 2 s and re-reads the window: card off-link or all-ones reads
python3 -m ga100vfi unfreeze "burned"           # acknowledge: hit handled, resume searching the same history
python3 -m ga100vfi import <old run dir>        # merge old shots into history as prior art, none of them re-fired
python3 -m ga100vfi flash --img <bin>           # OTA-update the board and read back the build
```

Evidence for every shot goes to `~/ga100vfi/logs/<timestamp>-{search,shot}/shots.tsv`:
`time(ms) vd delay pw p criteria-registers t(segmented ms) -> verdict word  note`. Verdict words:
`under` not enough, `over` too deep, `hit` inside the window but CRC not clean, `goldilocks` all
five checks passed (= window open), `warm`/`crc_fail` readings inconclusive, `lost` did not read
back (the note gives the reason), `void` never fired. To compute shot intervals: `awk` the
difference of adjacent timestamps and subtract `total` for the host's own share.

## 5. After a hit (read-only forensics → plan → burn)

The command that judged `goldilocks`/`hit` prints the following together with the BDF and the
evidence directory, so no manual lookup is needed mid-run. Closing the window takes exactly three
actions: `PEX_RST`, loading the driver, a warm reboot; the window has no time limit (forensics and
burning still worked 40 minutes after opening), so planning and cross-checking may be done after
opening. Manual form:

```sh
python3 -m ga100vfi window -o ~/ga100vfi/logs/w1        # five window checks + shadow snapshot (read-only)
python3 -m ga100vfi fuse capture -o ~/ga100vfi/logs/w1/rows.txt   # full-table forensics: one pass + sampled re-read
python3 -m ga100vfi fuse crosscheck rows.txt plan.json            # independent re-check of the plan
python3 -m ga100vfi fuse burn rows.txt plan.json                  # burn 1 test row → independent re-read → continue
python3 -m ga100vfi fuse diffrows rows-before.txt rows-after.txt --plan plan.json
```

`fuse capture` reads the whole table **once** (512 rows) and then re-reads a sample (32 rows by
default, `--reverify`; 0 disables). A second pass adds no information, only time; when `CMD_READ` itself
is suspected, `--twice` adds a second full pass. `CMD_SENSE` is sent by
capture itself, twice: **before reading** (to bring `ENABLE_FUSE_PROGRAM` back to its fused value 1
— a table read without SENSE is not what `burn` will see at its moment) and **at the end**,
re-judging `DSOV/CRC`: whether this forensic pass lost the window is reported on the spot instead of
waiting for `burn` to find out. If any single item fails (readings disagree, window gone at the
end, EFP not 1), the snapshot is not written: an untrustworthy table must not become the basis for
burning.

The plan comes from ffcalc (`gen` → `sim` must print `SIMULATION OK` → `verify` must print
`belongs to card`), then through this repository's `fuse crosscheck`. Two independent implementations
must be reconciled; trusting one is not allowed — which is why ffcalc is only *referenced*: it is this
repository's submodule ([cmp170hx-ffcalc](https://github.com/sayhellotojungle/cmp170hx-ffcalc), pinned
at `third_party/ffcalc`), the judging chain never imports it, and its own README stays the single
source of truth for its flags, snapshot format and verdict wording.

```sh
git submodule update --init                                  # once; ffcalc lands in third_party/ffcalc
cd third_party/ffcalc
python3 -m ffcalc gen    cards/<uuid>.json -o plan.json      # targets via --set, see ffcalc's README
python3 -m ffcalc sim    cards/<uuid>.json plan.json         # must print SIMULATION OK
python3 -m ffcalc verify plan.json --dump cards/<uuid>.json  # must print belongs to card
cd ../..
python3 tools/attach_identity.py third_party/ffcalc/cards/<uuid>.json --bdf 0000:01:00.0
```

That last one needs no `--ffcalc`: it defaults to `third_party/ffcalc` (`cards/` and `plans/` are
ffcalc's own cwd-relative run artifacts — never commit them). After a cold boot, accept the result with
`fuse diffrows` and `fuse status`: the delta is exactly the planned rows, `CRC=0x55`, `DSOV` back
to 1, `SBFE` back to 1.

`PEX_RST`, loading the `nvidia` driver and a warm reboot close the window, so have the plan and the
cross-check ready before opening; **never fire a second shot after a hit** (that shot is the
window's sole origin, and a re-shot replaces it).

## 6. Criteria and registers (BAR0, values confirmed on hardware)

| Register | Offset | Notes |
|---|---:|---|
| `FUSECTRL` | `0x00820000` | command in the low 5 bits; FSM in `bits[20:16]`. `0xE0040000`=IDLE, `0xBADFxxxx`=latched up |
| `FUSEADDR` | `0x00820004` | row number 0–511 |
| `FUSEDATA` | `0x00820008` | read-only data port (writes here are silently lost) |
| `FUSEWDATA` | `0x0082000C` | record write port |
| `FUSEDEBUG` | `0x00820060` | must be 0 |
| `CRC_STATUS` | `0x00820070` | `0x55`=mirror valid |
| `EFP_STATUS` | `0x00820078` | 1 after a `CMD_SENSE` (= WDATA writes allowed) |
| `DSOV_STATUS` | `0x00820084` | 0 inside the window (normally 1) |
| `NV_FUSE_OPT_PRIV_LEVEL_MASK` | `0x008200FC` | `0xffffffff` inside the window |
| `SBFE_SHADOW` | `0x00821108` | writable when `DSOV=0`; writing 0 authorizes FF burning |
| `WDATA_WR_SECURE` | `0x0082048C` | writing 0 opens `PLM_FUSE` fully (never write PLM directly) |

Commands: `CMD_READ=1`, `CMD_PROGRAM=2`, `CMD_SENSE=3`. A blank row reads back `0x00000000`.

The four `FUSECTRL` states (`host/ga100vfi/classify.py`, the single implementation of the judging
chain):

| Reading | State | Handling |
|---|---|---|
| `0xE0040000` | idle | proceed |
| `0xFFFFFFFF` | unreachable | judge `lost`, card is off the bus; cease fire, no re-shot |
| `0xBADFxxxx` | poisoned | stop reading BAR0; recovery is self-healing's job (table in §4) |
| anything else (`0x00000000` observed) | inside a window = the macro's command port is dead (`FUSEADDR` also fails to latch; `EFP` may already be 1); outside a window = unknown | also judged `lost`: this shot did not read back, cease fire and request a reset. Do not try a warm reset plus another shot inside a window: we measured that a reset or re-shot after a park is followed by the endpoint dropping off the link; to burn what this window holds, wait for a cold boot and reopen (`--no-sense`) |

`VOUT_COMMAND`'s LSB is 6.25 mV: `372/374/376` are the same PMBus code 60. The search walks codes,
and recorded coordinates are aligned to codes too — between the default 280..380 mV there are only 16
distinguishable coordinates.

## 7. Safety rules

1. After `FUSECTRL=0xBADFxxxx`, no further BAR0 reads: continuing to read hangs the PCIe upstream
   and forces a chassis reset. The judging chain has no "read once more to confirm". Recovery reads
   config space only (the device id suffices), so self-healing does not break this rule.
2. No next command while `FUSECTRL` is not IDLE.
3. One `lost` ends firing, no re-shot; cease fire precedes submitting the verdict (once the verdict
   is back with the board it fires the next shot, and the card may be gone by then).
4. Stop firing and read only on `hit`/`goldilocks`, no confirming re-shot; `over` is recorded and
   the search continues.
5. Record encoding, clear-only rule (`new & ~old == 0`), target row blank — all three checked or
   nothing is burned.
6. Never write PLM directly (`0x8200F4/F8/FC`); use `WDATA_WR_SECURE=0`.
7. Driver load and `PEX_RST` both end the window: keep plan and cross-check ready before opening.
   The window itself is not time-limited.
8. A shot that was never unlocked is not data: the firmware unlocks before every shot
   (`ensure_unlocked`) and a refusal means the shot never left, reported as `void` (criteria: `pwd=0`
   in the serial `z` line or in that shot's `glitch done pwd=…`). Do not read `void` as "this
   coordinate does not work": it does not enter search history, the host treats it as not having
   happened and fires the next shot; only `max_void` (default 3) in a row exits, and then check
   wiring and pull-ups, not coordinates.
9. One campaign fires one coordinate (`ndelays=1`, `batch=0`): the on-board grid walker would have
   to judge `under`/`over` itself, while judging happens on the host, so the host picks coordinates.
10. After the first hit, burn a single row and re-read it independently before burning the rest;
    never rewrite a burned row.
11. After the card drops off the link, do not write `Retrain` + `rescan` to the upstream bridge
    (proved ineffective; it hung the whole bench machine twice).
12. Recovery order (the host walks it itself, in this order): `op=stop` → board pulls `PEX_RST`
    (2 s, 5 s after two rounds) → reboot the bench machine (POST pulls the same line) → cut chassis
    power for ≥30 s. Self-healing can do the first two steps and cannot do the last two, so when the
    cumulative `dead_s` of unreadable device expires, it stops and tells you this.
13. A window where `CMD_SENSE` does not complete is not a window: nothing can be burned in it. It is
    recorded as `lost` and recovered by self-healing, but do not treat repeated window openings as
    recovery: to burn what this window holds, cold boot and reopen (`--no-sense`).

## 8. Troubleshooting

Host output is Chinese; the messages quoted below are translated, code spans are literal.

| Symptom | Meaning | Action |
|---|---|---|
| `scan` reports "no board found" | USB cable unplugged / pyserial missing / board on another machine | plug in and scan again; `install.sh` installs pyserial; with a known address use `--board http://<IP>` |
| `scan` finds the board but `sta=false` | the board is not provisioned | `ga100vfi scan --wifi <SSID> <pass>`, or join SoftAP `GA100VFI`/`ga100glitch` and open the page |
| `scan` sees no card in this machine | this machine is not the bench machine, or no root (config in sysfs unreadable) | run it on the machine with the card; `sudo -E ga100vfi scan` |
| `scan` succeeds but every command afterwards fails to connect | the shell still has a sourced env: `BOARD`/`GA_PORT`/`BDF` outrank config.json | source `~/ga100vfi/env.sh` again (`scan` rewrites it every run and prints a `[注意]` on such an override), or `unset BOARD GA_PORT BDF` |
| Every shot waits a long time for the card to come back | the link runs at Gen3/Gen4: each shot forces a retrain | set the slot to Gen1 in the BIOS where you can (§4 table); compare the `t(link=…)` distribution before and after. Never use a `setpci` write of `Retrain` on the upstream bridge as a recovery step (rule 11) |
| `void` (board nack++, phase=retry) | the VRM is locked or not answering, the shot never left | not counted as data, continue; **3 in a row** (`policy.PACING.max_void`) is a hardware problem: check wiring/pull-ups/address; only cut power if `pwd=0` persists after clearing the fault |
| `baud` is not 1000000 | bus downgraded, recipe geometry no longer comparable | check pull-ups, cable length, contacts; `--expect-baud 0` only bypasses, it does not fix anything |
| A ledger full of `lost` with the note "config space never answered" | the shot completed, but the card came back to answering config slower than `restore_grace_s` — a deadline, not a sleep | look at the `t(link=…)` distribution in the ledger before raising `policy.PACING.restore_grace_s`; every lost already includes one reset as part of self-healing |
| Every shot drops the link briefly and is recovered | the recipe makes the card drop briefly every time | continue, these are data; after **8 in a row** (`policy.PACING.max_lost`) the host exits and the thing to check is wiring and recipe, not more shots in the same coordinate region. Use `--no-recover` for a control run without self-healing |
| Whole batch with no verdicts, card gone | the first shot took the card off the link and self-healing could not recover it | `ga100vfi status` for config space, `ga100vfi reset --hold 5`; if still unrecoverable, cut power ≥30 s |
| `config` reads all-ones and `reset` does not help, bridge `LnkSta.dll_active=0` | the endpoint closed itself | chassis power off ≥30 s is the only option; that shot is recorded as `lost`, do not read again |
| `0xBADFxxxx` but the device is still there | controller latched up | no intervention needed during a search: the shot is recorded as `lost`, the host performs `PEX_RST` and confirms via config space only. Manually: `ga100vfi reset --hold 5` then `verify`; reboot the bench machine only if it stays set. Poison is visible in the config device id (`0x2080`), no BAR0 mapping needed |
| Card is back but `BAR0` reads all `0xffffffff` | a reset zeroes the BAR registers: the kernel still holds the address, the device is not decoding, MMIO reads all-ones. Not a hang | `ga100vfi reset` (after the reset it rewrites BAR0 from the kernel's address and reads); `ga100vfi fuse wake` only re-applies Memory Enable |
| Board restarted (`board.boot` increased) | the glitch watchdog bit at the last timestamp entry; campaign state lives in on-board RAM | the remaining shots of this batch are gone; rerun the same command |
| Firing refused with `HTTP Error 409: Conflict` | the previous round is not closed: `op=stop` only sets a flag, the board completes it on the next tick | inside a burst the host waits for idle before starting round two; if 409 persists, `ga100vfi stop` and rerun once `status` shows `campaign.running=false` |
| Shots slower than expected | read the ledger's `t()` segments: large `await` = waiting for the board (includes `settle_ms`); large `link` = the card is slow to return to PCIe, which is physical time; large `read` = number of confirming reads or the BAR0 mapping | see the segments first, then compress: `--settle-ms 250`, `--confirm-reads 1`, `--first-read 0`; only the difference to adjacent timestamps beyond `total` is the host's own |
| `capture` reports "window already gone when forensics finished" | the window closed before the table finished reading: `PEX_RST` or the driver was touched meanwhile, or that shot was parked anyway | the snapshot is not written and the coordinates are in the ledger: rerun the same `shot`/`search` to reopen, and during forensics do not fire and do not `--revert` |
| Inside a window `CMD_SENSE` never returns to IDLE, `FUSECTRL` reads `0x00000000` continuously, `FUSEADDR` does not latch, yet `EFP` flipped to 1 (and it decays on its own to the `0xBADFxxxx` poison state even if nothing is touched) | the macro accepted SENSE and re-latched the fused block (`SBFE` back to 1), but the FSM no longer reports IDLE — the command port stopped responding inside the window. Unloading `cmp_hbm_pm`, waiting 20 s, burst, chassis cold boot, 5 waveform recipes × 9 windows change nothing; the same SENSE outside a window returns IDLE in 23 ms | nothing burns in this window (`CMD_PROGRAM` silently burns nothing); the host records it as `lost` and continues with other coordinates: it is stable behaviour of this card, not a product of the coordinate. When it is time to burn, cold boot, reopen and use `--no-sense` (`EFP` already 1 → do not send SENSE again); what has to change is the environment (another machine / a card fully initialised by the driver), not more shots at the same coordinate |
| Wanting a soft override of `STATUS_OPT_*` | the conclusion "`CTRL_OPT_*` is inert on datacenter GA100" holds under `EN_SW_OVERRIDE=0` **outside** a window; inside a window `OPT_FBP_DISABLE(0x820364)` measurably takes a write and `STATUS_OPT_FBP(0x820d38)` follows immediately | a volatile override can fake geometry inside the window (lost on cold boot), but it does not rescue SENSE: forcing `STATUS_OPT_FBP` to agree with `defective` still leaves SENSE incomplete. The persistent ceiling has one path only: FF |
| N shots at a coordinate, zero response | hits are probabilistic; no response is not evidence that "this cell is empty" | keep searching: `search` changes code and phase inside the band, do not add manual shots at one code |

The single source for parameters is `host/ga100vfi/policy.py` (waveform recipe, search band and
strategy, per-shot pacing, self-healing time limit). `--settle-ms` / `--first-read` /
`--confirm-reads` / `--dead-s` are explicit overrides: changing them means you are running an
experiment.

## 9. Build and test

See [docs/BUILD_en.md](docs/BUILD_en.md). Offline tests:
`python3 -m unittest discover -s host/tests`.

```
main/            firmware (single maintained source); arduino/ga100vfi/ is a synced copy
host/ga100vfi/   host side: policy rules, discover finds devices, board HTTP and uart serial channels,
                 flow main loop and self-healing, adaptive coordinate strategies, search history, classify verdicts,
                 bar0 register reads, burn
host/install.sh  installation on the bench machine (Python version, pyserial, ga100vfi on PATH)
docs/images/     wiring diagrams
tools/           deploy.py, gen_webui.py, sync_arduino.py, attach_identity.py
third_party/     ffcalc (submodule): the other implementation that emits FF plans; the judging
                 chain never imports it, it is only reconciled against it
```

## 10. Known limits

- The boot-phase model of the fuse controller is inferred from black-box behaviour (no RTL) and is
  used as a "reproducible assumption".
- The reset timeline is scheduled in software; `board.last.slip_us`/`reset_slip_us` (`slip=` and
  `reset_slip=` on serial) report execution jitter, with no deterministic hardware timing promised.
- `board.last.vout_uv` comes from `STATUS_VOUT(0x0b)` bit 4, a bit position with no vendor
  documentation behind it; it is used only for "does the VRM answer" and must not be quoted as a
  rail voltage.
- The benefit ceiling is set by the die (the vendor `_DEFECTIVE` mask cannot be cleared); this
  repository guarantees only verifiable criteria such as "shadow equals target, remaining plan 0 rows".

## License

Unlicense (see [LICENSE](LICENSE)): public domain, no copyright reserved. Copyright of the cited
upstream implementations and external work (dalzyu/pico-ga100vfi, kate-land, amoghmunikote, hexkyz
and others) belongs to their respective authors.
