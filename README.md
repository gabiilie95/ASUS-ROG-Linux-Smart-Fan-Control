# ROG G18 audio crackle (Fedora 45)

Machine: ASUS ROG Strix G814JZ, i9-13980HX, RTX 4080, HM770 chipset, BIOS 334.
Audio: Universal Audio Volt 2 on USB (via ThinkPad Thunderbolt 4 dock), internal speakers, NVIDIA HDMI.

## Status (2026-12-18)

**Cooling helped in repeat tests, but USB packet loss still occurs.** The component responsible
remains unidentified. The [smart fan service](#smart-fan-service) now manages the fan curves in
Auto. The November tests below describe earlier configurations.

The service journal showed two different situations (local time, EST).

- **Dec 14, 18:23:40–18:30:26.** The controller had already requested 100/100/100% at 18:22:34.
  All 162 boost records showed those same minimums, fan speeds of 6100–6300 / 6800–7000 /
  7300–7400 rpm and SEN3 at 84–91 °C. The triggering samples alone accounted for 41,053
  skipped packets. Repeated boosts can belong to one incident. These measurements show the
  limit of fan control and leave open whether reducing heat input would help.
- **Dec 15, 12:43:23.** At 49.2 W smoothed GPU power and 63 °C SEN3, the learner was still
  in the 50 W band, but the fan minimums had fallen to 0/0/4%. The triggering sample lost
  43 packets. The revised policy keeps 35/40/70% in this case. A simulation reproduced the
  old minimums and verified the change. Whether this prevents the dropout needs a hardware test.

On Dec 18 the installed service reported 99 skipped packets since startup, none during
stream warm-up. A two-minute check at 09:07–09:09 saw 960,062 additional Volt 2 packets
with zero skips (GPU 22–45 W, SEN3 53–58 °C). This was a light-load check of the existing
installation. The revised policy ran offline against 4,651 samples in `data/logs/`. It raised
at least one fan minimum in 108 samples and lowered none. The historical logs cannot predict
how the changed airflow would affect packet loss.

## Initial findings (2026-11-16, after the 13:10 freeze and reboot)

The USB capture showed bursts of about 9 missing Volt 2 packets, roughly 1 ms of audio.
The internal sound controller also showed underruns. A heat-sensitive stall on a shared
chipset path is one explanation. The original Performance fan curve topped out at
84 % / 69 % / 43 % (CPU / GPU / middle fan).

For this test, `tools/fans-max.sh` set all three fans to 100 % from 70 °C in Performance.
asusd saved the curve in `/etc/asusd/fan_curves.ron` and it survived the reboot.
- Middle fan alone at 100 % (`tools/fans-mid-max.sh`) was clean at ~128 W GPU but left about
  16 stalls/s at ~153 W with the CPU uncapped (board 87 °C). All three at 100 % took that to 0.
- Undo: `tools/fans-original.sh`.
- Confirmed by ear at about 12:36 ("it's gone").

CPU side, applied 2026-11-16 ~14:05 with `root-tests/setup-cool-performance.sh`: tuned profile
`rog-performance` mapped to the Performance power profile. Verified right after: all 32 CPUs on
the `powersave` governor with `balance_performance`, cap 55 % (min 15 %), ASUS profile still
Performance, fan curves untouched. Undo: `sudo bash root-tests/setup-cool-performance.sh undo`.
Not yet verified: behaviour across a reboot, and temperatures / stall rate / fps under a
gaming load with this setup. Governor and cap do not affect the crackle directly; they reduce
the heat that does.

## Evidence

| Check | Result |
|---|---|
| Digital signal PipeWire sends to the Volt 2 (sink monitor) | no clicks above 17.5 kHz in 31 s |
| Phone recordings at 12:02, 12:03 and 12:07 | 30, 87 and 79 high-frequency spikes respectively |
| USB capture of the Volt 2 (usbmon, 30 s) | Estimated 9.47% playback packet errors, 84 bursts/s, median 9 packets |
| Internal sound controller, silence played straight to `hw:0,0` | ~75 excess interrupts/s about a minute before the USB capture |
| NVIDIA HDMI audio controller, same test | 0 |
| Fans slowed 5500 → 4300 rpm, GPU power constant | stalls 75 → 90+/s within 20 s |
| All fans to maximum, GPU power constant | stalls 80 → 0/s in ~70 s |
| Only the middle fan at maximum | stalls stay at 0 (3 min; 10 min soak in `data/logs`) |

The 8–15 second trials found no immediate change with CPU caps of 55/70/100, turbo off,
uncore clock pinned, governor or profile changes, reduced CPU throttling, split locks,
sensor polling, different PCM formats or periods, or synthetic CPU, memory and disk loads.
SMI rate was zero. Delayed thermal effects remain possible.

### Rechecking the recordings and logs (2026-12-18)

- **USB errors.** The [Linux usbmon text format](https://docs.kernel.org/usb/usbmon.html)
  shows at most five packet descriptors per transfer. Of 239,990 playback packets, 182,800
  statuses were visible. Exactly 17,256 showed [`-EXDEV`](https://docs.kernel.org/driver-api/usb/error-codes.html),
  including 1,928 with a nonzero reported length. Extending the last visible status through
  each unseen tail gives 22,718 estimated errors. The aggregate transfer error counter stayed
  at zero. A packet error doesn't tell us exactly how much audio the listener lost.
- **Feedback timing.** All 114 failed feedback completions fell within ±1 ms of the first
  failed playback completion of a burst. Only 5,081 of 29,885 successful feedback completions
  did (17%). The 114 failures came in 38 clusters. Callback timing links the two USB directions
  but cannot locate the fault in the controller, dock or interface.
- **Internal audio.** The kernel did log DMA errors. Subtracting expected period interrupts
  from a controller-wide IRQ count estimates their rate. It cannot match individual events
  to USB errors. In `03-all-fans-to-max.csv`, that estimate fell from 80/s in the first
  30 seconds to approximately zero at 120–150 seconds, with mean GPU power 146.9 and 147.5 W
  respectively. This supports a cooling effect without identifying which part was hot.
- **Recordings.** The phone spike counts reproduced with the filter below. Spikes alone cannot
  distinguish speaker crackle from other transients. The original digital monitor recording
  was unavailable for rechecking.

### Checking the shared USB controller

On the G814JZ the mouse connected directly to port `1-6` and the Volt 2 on `1-1.4.3`
both use Intel xHCI `0000:00:14.0`. Both devices were active with USB power control
set to `on`. A delay anywhere from USB scheduling through desktop event handling
can look like a mouse freeze. The first test is to compare completion times on the bus.

1. Start USB playback. Use the mouse's USB connection. The check excludes Bluetooth.
2. While the problem is happening, open **Monitor → USB drop check → Compare mouse and
   audio (30 s)**. After the password prompt, move the mouse continuously in small circles.
3. In **Last result**, find the mouse's port. Compare the fraction of audio error bursts
   that started in unusually long mouse intervals with the fraction of normal audio
   completions in those intervals. Repeat under the same load. A consistent excess during
   bursts supports a shared timing problem. A single coincidence is weak evidence.
   A clean run or little movement is inconclusive. If the pointer freezes during regular
   USB reports, check desktop input processing and rendering latency next.

The check uses one usbmon clock and reads only while requested. It retains timestamps and
counts in memory, saves no input or audio payload, and never changes the fans or trains
the learner. It compares active USB audio with mouse-protocol HID interfaces on the same
bus. Composite receivers may expose extra mouse interfaces. A report gap is at least
1.75 times the surrounding median interval, with steady reports on both sides. Long
pauses and the first second of each playback stream are excluded from the comparison.
This measures callback timing. It cannot tell whether individual mouse events were lost.

From a checkout, list routes without root or run a longer comparison with usbmon loaded.

    python3 -IB service/rog_usb_timing.py --list
    sudo python3 -IB service/rog_usb_timing.py --seconds 60

## Fan-speed tuning (2026-11-16, game at 125–146 W GPU)

| Middle fan | rpm | Stalls per second |
|---|---|---|
| 43 % (original Performance curve) | 4300 | 75–90 |
| 70 % | 5700 | 35 and still rising after 150 s |
| 84 % | 6600 | settles around 20 (it read 0 only while the game was running light, ~100 W) |
| 100 % | 7400 | 0 |

So there is no quieter setting that holds under full load; the curve stays at 100 %.
The Balanced and Quiet profiles still cap the middle fan at 40 % and 32 %, so the crackle will
come back under load in those profiles.

10-minute soak at 100 % (`data/logs/07-soak-mid-fan-100.csv`, 12:51–13:01): 0 stalls throughout
(max 0.6/s in any 2 s sample), GPU 74–153 W (mean 128 W), board sensor 79–85 °C.
`05-soak-mid-fan-max.csv` is only 48 s; an earlier soak was spoiled when its silent player was
killed by mistake.

## Quieter curve with the cooler CPU profile (2026-11-16 ~14:10–14:25, cap 70 %, powersave)

| CPU / GPU / middle fan (rpm) | GPU load | Stalls per second |
|---|---|---|
| 6300 / 6900 / 7400 (`tools/fans-max.sh`) | up to 168 W | 0 |
| 4650 / 4900 / 7400 (CPU and GPU original) | 147 W, board 82 °C | 0 |
| same | 159 W, board 86 °C | 4, peaks of 13 |
| 4270 / 6090 / 6100 (all ramped) | 134 W, board 79 °C | 5 and rising |
| 4270 / 6090 / 7400 (`tools/fans-ramped.sh`, current) | 135 W, board 79 °C | 0 (3 min) |

The middle fan has to be at full speed under a gaming load; the CPU fan can stay on its original
curve; the GPU fan can ramp and reach 100 % at 80 °C. `fans-ramped.sh` is not yet verified at
peak load (GPU ~160 W, board 86 °C). With cap 55 the CPU ran 57–74 °C instead of 72–87 °C.

## CPU heat and the board sensor; thermald (2026-11-16 afternoon)

- thermald 2.5.13 is installed and running in `--adaptive` mode, and the BIOS provides the DPTF
  tables it uses (passive policy; the board sensor SEN3 is handed to user space with a passive trip
  at 65 C). Even so, SEN3 reached 87-91 C with the CPU power limit untouched at 105 W, so it is not
  effectively cooling this area. (The `PCIe_Port_Link_Speed_*` cooling devices showing a non-zero
  state only reflect idle links running slower; not thermal throttling.)
- CPU heat does raise the board sensor. From the logs, middle fan at full speed: cap 55 -> CPU
  69 C, board 75.1 C (GPU 153 W); cap 70 -> CPU 83 C, board 82.3 C (GPU 147 W). Rough fit:
  +10 C on the CPU package is about +3 C on the board. Observational, not a controlled test.
- Correction: the earlier "cap and governor do not affect the stall rate" came from 8-15 s tests,
  too short for the board to cool (about a minute). Directly they do nothing; through board heat
  they probably do. Cap 55 is the recommended setting for gaming.
- thermald rule drafted, not installed: `root-tests/thermald-sen3/` (`thermal-conf.xml` + `install.sh`,
  `install.sh undo`). When SEN3 passes 78 C it lowers the CPU power limit, then the frequency cap.
  thermald's adaptive mode disables rule files entirely (its source sets `parser_disabled = true`),
  so the installer runs thermald without `--adaptive`; that drops the BIOS DPTF tables, which were
  not keeping SEN3 down anyway. XML and script syntax checked only.
- Alternative not built: a small user-level watcher of SEN3 that switches the fan curve (the
  measured fix) only when the board is hot, e.g. full middle fan above 80 C, back below 74 C.
  Needs no root (asusctl works as the user). Generic fan tools (fancontrol, CoolerControl) cannot
  drive these fans directly: the EC runs them from curves, which only asusd sets.

## Light-load stalls (2026-11-16 ~17:30, Rocksmith via PipeASIO)

- About 23-30 stalls/s at light load (GPU about 60 W) with the board sensor at only 70 C. The fan
  curves follow CPU/GPU temperature, so the fans ran at 3000 / 3600 / 5100 rpm.
- All three fans at full (every curve point 255): 23 -> 0 stalls/s within 40 s, board 70 -> 65 C.
  So it is still heat, but the board sensor is a poor guide to it: under heavy load with full fans
  it read 79-84 C with no stalls. Airflow over the chipset area is what matters.
- PipeWire logged `spa.alsa: hw:V2p: follower ... resync` 3-6 times a second during the stalls and
  none once the fans were at full: a consequence of the dropped USB packets, not a separate fault.
- The GPU's PCIe link stayed at 16 GT/s throughout (link retraining ruled out).

## Fan calibration at light load (2026-11-16 ~18:05-18:26, Rocksmith songs, GPU 63-84 W)

`tools/fan-calibrate.py` (log `data/logs/10-fan-calibration-light.csv`), 3 min per step, judged
after the first minute:

| Step | Fans CPU / GPU / middle (rpm) | Stalls/s avg (max) |
|---|---|---|
| all full | 6200 / 6900 / 7300 | 0.0 |
| middle 90 %, others on curve | 2600 / 3100 / 6900 | 0.0 |
| middle 80 % | 3000 / 3700 / 6400 | 0.0 |
| middle 70 % | 3000 / 3600 / 5800 | 0.0 |
| middle 60 % | 3000 / 3700 / 5200 | 7.2 (10.4), crackle heard |
| middle 60 % + GPU fan full | 2600 / 6900 / 5200 | 0.0 |
| middle 60 % + CPU fan full | 6300 / 2600 / 5200 | 0.0 |

At this load the middle fan alone needs about 70 % (5800 rpm). Below that, either other fan at full
makes up the difference: total airflow is what counts, not the middle fan specifically. That means
the airflow can be spread over the three fans so none runs in its high-pitched top range.
Heavy load (about 150 W) still needs its own calibration.

## Fan calibration at heavy load (2026-11-16 ~18:29-18:45, Crimson Desert, GPU 125-168 W)

Log `data/logs/11-fan-calibration-heavy.csv`, 4 min per step, CPU cap 60:

| Step | Fans CPU / GPU / middle (rpm) | Board | Stalls/s |
|---|---|---|---|
| all 100 % | 6200 / 6900 / 7300 | 75 C | 0.0 |
| 80 / 80 / 80 % | 5300 / 5900 / 6300 | 80 C | 0.0 |
| middle 100 %, others on curve | 4300 / 6100 / 7300 | 79 C | 0.0 |
| 70 / 70 / 70 % | 4900 / 5400 / 5700 | 80-81 C | 0.0 for 3.5 min, then the game crashed |

The game crashed at 18:45:18 with NVIDIA Xid 13 (`SKEDCHECK23_CONSTANT_BUFFER_SIZE`), the same
signature as at 11:33 and 11:51. This time there were no graphics-memory errors before it and the
GPU was at 79 C, so neither memory nor the fan test explains it; it looks like a game / vkd3d-proton
/ driver fault. 
Second run (`data/logs/12-fan-calibration-heavy-2.csv`, 135-158 W, board 80-84 C):

| Step | Fans CPU / GPU / middle (rpm) | Stalls/s avg (max) |
|---|---|---|
| 70 / 70 / 70 % | 4800 / 5400 / 5700 | 1.4 (7.8) |
| 80 / 80 / 60 % | 5200 / 6000 / 5100 | 3.2 (6.5) |
| 60 / 60 / 60 % | 4500 / 4900 / 5200 | 39 (47) |

So heavy load needs about 80 / 80 / 80 % (clean in run 1) or a full middle fan; 70 / 70 / 70 was
clean for 3.5 minutes in run 1 but not over a full hotter run. Temperatures seen: light load CPU
57-68 C, GPU 54-66 C; heavy load CPU 66-77 C, GPU 70-79 C.

Recommended and applied: `tools/fans-balanced.sh` (the panel's "balanced" preset): middle about
70 % from 62 C, all three at 80 % from 72 C, full only from 86-88 C. Validated 2026-11-16
19:01-19:21 (`data/logs/13-fan-balanced-validation.csv`): 8 min Crimson Desert at 143-153 W, fans
5200-5400 / 5800 / 6200-6300 rpm; 9 min Rocksmith at about 74 W, fans 3300 / 3200 / 5700-5800 rpm;
0 stalls in every minute, no PipeWire re-syncs. The highest fan speed is now 6300 rpm, against
7300 rpm before.
Caveat: the middle fan follows CPU temperature. If the CPU runs cooler at light load (for example
after removing the C-state limit), the middle fan drops to 60 % at 58 C, which was not enough at
light load; then raise its 58 C point to 178 (70 %).

## After the reboot with the C-state limit removed (2026-11-16 19:29)

- The CPU now uses its deeper idle states (C2, C3); everything else survived the reboot.
- The ALSA card numbers changed: the Volt 2 became card 0 and the laptop's own chip ("PCH") card 1.
  All tools now find the chip by name (`hw:CARD=PCH,DEV=0`, `/proc/asound/PCH`, IRQ label looked
  up from it). Before this fix the stall counter silently measured nothing.
- Idle: 0 stalls in 20 s, CPU 54-57 C (60-63 C with the old limit).
- Still to check: light load (Rocksmith) with the cooler CPU, because the middle fan follows CPU
  temperature and may drop to 60 %, which was not enough at light load.

## Quieter at idle (2026-11-17)

At desktop idle the CPU sits around 58-62 C. The balanced curve ran the middle fan at 60-70 % there,
about 5200 rpm and audibly whiny, while the CPU and GPU fans idled at about 2300-2500 rpm. That part
of the curve predates `rog-fand`. The service now sets the load floors itself (middle fan 70 % from
50 W of GPU power), so the curve below 70 C was lowered and partly moved to the CPU fan:

| CPU temp | Middle fan before / after | CPU fan before / after |
|---|---|---|
| 58 C | 60 % / 31 % | 14 % / 20 % |
| 62 C | 70 % / 39 % | 21 % / 27 % |
| 66 C | 70 % / 51 % | 35 % / 39 % |

From 70 C the curve is unchanged, and the GPU fan is unchanged.

The new curve was checked for 150 s with GPU power at 19-38 W and USB audio playing:

| | Old curve (20 s) | New curve (150 s) |
|---|---|---|
| Middle fan | 5200 rpm | about 4000 rpm (max 4500) |
| CPU fan | about 2300 rpm | about 2800 rpm |
| CPU package | 61 C (max 68) | 60 C (max 69) |
| Board sensor | 55 C | 55 C |
| Internal-audio stalls | - | 0 |
| USB drops | 0 | 0 |

The new curve is in `service/config.example.json`, `tools/fans-balanced.sh` and the panel's
"balanced" preset. An existing install keeps its own `/etc/rog-fand/config.json`, so change
`base_curve` there and restart `rog-fand` to pick it up.

## Graphics memory (separate problem, same day)

The RTX 4080 has 12 GB and the laptop runs in dGPU-only mode (`supergfxctl -g` = AsusMuxDgpu),
so the compositor and every desktop app share it with the game. It ran out at 11:33, 11:51 and
12:35–12:40: the game froze or stuttered, Jellyfin lost its video and then crashed, and KWin
logged 306 allocation failures in one minute.

Typical split at 13:05: game 8.6 GB, Firefox 250 MB, plasmashell 240 MB, plasma-keyboard 230 MB,
KWin 230 MB, Sunshine 190 MB, Unity Hub 160 MB, Steam web helper 210 MB. Jellyfin had been
1.6–4.3 GB.

Tried and reverted: running Jellyfin on the Intel GPU.
- A Vulkan window on the Intel GPU displays correctly in dGPU-only mode; an OpenGL window is
  black. Jellyfin uses OpenGL there, so its window was black.
- OpenGL routed through Vulkan (zink) displayed a test window correctly, and was then applied to
  Jellyfin. The machine hard-froze at 13:10:55, seconds later, with nothing in the log. Cause
  not proven, but do not repeat this without a way to recover (e.g. SSH from another machine).
- Jellyfin is back on its original setup (only the PipeWire socket override remains).

Fix that held (14:29 onward): Jellyfin draws its web interface in software, so only the video
uses graphics memory.
- `flatpak override --user --env=QTWEBENGINE_CHROMIUM_FLAGS=--disable-gpu org.jellyfin.JellyfinDesktop`
- Confirmed working by the user at about 14:35.
- Jellyfin's graphics memory: 470 MB and flat over 3.5 minutes of playback (it used to climb to
  2.7 GB within minutes and 4.3 GB over longer). No context-lost or buffer errors since.
- Cost: about one CPU core for the web layer (renderer ~70 %, main process ~25 %).
- Undo: `flatpak override --user --unset-env=QTWEBENGINE_CHROMIUM_FLAGS org.jellyfin.JellyfinDesktop`
- `--force-gpu-mem-available-mb` / `--force-gpu-mem-discardable-limit-mb` did NOT help.
- The game still expands into free memory (7.8–8.6 GB); the kernel still logs NVIDIA
  "can't update VA space" lines. Untried: Steam launch option
  `DXVK_CONFIG="dxgi.maxDeviceMemory = 7168" %command%`, or lower texture quality.

Optional savings not applied: turn off the virtual keyboard (230 MB, System Settings → Keyboard →
Virtual Keyboard → None), stop Sunshine when not streaming (190 MB), close Unity Hub (160 MB).

## Measuring it again

Stall counter, no root, inaudible (plays silence on the internal speakers' device):

    python3 tools/stall-counter.py 15 "label"          # 15 s, prints stalls per second
    python3 tools/stall-temp-log.py 600 out.csv        # log stalls vs temperatures and fans

To check the Volt, the live capture needs root. It prints the path to a private temporary
file that can contain audio bytes. The saved playback fixture has no audio payload.

    sudo bash root-tests/usb-audio-check.sh
    python3 tools/usbmon-parse.py data/fixtures/usbmon-volt-isoc-out-completions-30s.txt.gz

Click counting in recordings (mono 16-bit 48 kHz WAV, high-passed at 17.5 kHz first):

    ffmpeg -i in.m4a -ac 1 -ar 48000 -af "highpass=f=17500:poles=2,highpass=f=17500:poles=2,highpass=f=17500:poles=2,highpass=f=17500:poles=2,volume=8" hp.wav
    python3 tools/click-count-hf.py hp.wav "label"

## Open questions

- Which component overheats. The board sensor `SEN3` read 87–91 °C against trip points of
  65/75/80 °C, but it is only a rough proxy: stalls stopped at about 84 °C with the middle fan
  at maximum, yet were present at 64–73 °C with the old curve.
- The lowest middle-fan speed that still keeps stalls at 0 (7400 rpm is loud).
- Whether dust or aged thermal pads are why this area runs hot.
- The CPU still runs at 85–95 °C uncapped; that is a separate matter from the crackle.

## Other things found along the way

- The 12 GB GPU ran out of memory twice (11:33 and 11:51), freezing the game. Jellyfin Desktop
  held 4.3 GB at one point. Not related to the crackle.
- Jellyfin "pausing" was caused by an earlier test switching the Volt 2's profile.
- The user is no longer in the `pipewire` and `audio` groups after the migration.

## Folder layout

- `ui/` – the settings panel (see below); also installed as a menu entry, "ROG Settings Panel"
- `tools/` – measuring scripts, the fan presets (`fans-*.sh`), `jellyfin-software-ui.sh`,
  `build-systemdgenie.sh`
- `root-tests/` – scripts that need sudo (`setup-cool-performance.sh`, `chipset-probe.sh`,
  `usb-audio-check.sh`, and two older ones)
- `report/` – drafts for reporting this (kernel mailing list and ASUS), a redacted evidence
  bundle, and `HOW-TO-SEND.md`. The kernel report was sent on 2026-11-16; see
  [USB audio driver fix](#usb-audio-driver-fix-playback_urb_fixup) for the reply.
- `data/logs/` – stall/temperature logs from the tests above
- `data/system-config/` – copies of the tuned profile and mapping, asusd fan curves and the old
  cap unit as they were on 2026-11-16
- `data/usbmon-volt-*.txt.gz` – the raw USB capture
- `data/phone-recordings/` – the three phone recordings of the crackle
- `data/systemdgenie-installed-files.txt` – what the systemdgenie build installed under `~/.local`

## Smart fan service

`rog-fand` samples the G814JZ every two seconds. Smoothed GPU watts select minimum
CPU/GPU/middle fan levels. Each point keeps the higher of the calibrated balanced PWM
and the requested floor. USB drops trigger a boost and raise the learned airflow for that
situation (see [How auto mode learns](#how-auto-mode-learns)). A boost needs one of:
- two drop samples in a row;
- one large burst: 200 or more skipped packets in a sample (`quick_boost_drops`);
- three drop samples within five minutes (`rate_boost_samples`, `rate_boost_window_s`; since
  0.11). An audible dropout can be 1 ms, about 8 packets, so small separate drops never met the
  first two rules and the level they happened at counted as clean. Three in five minutes is far
  above the target of one drop in 8 hours, and a single stray sample still triggers nothing.

Status reports missing sensors. The conservative floor of at least 60/60/80 applies only when
GPU power, a temperature or a fan speed has been missing for three consecutive samples (6 s);
a single gap holds the last GPU reading, and one at the first sample waits on the table's lowest
row. The platform profile is held the same way, so one failed read does not hand the fans back.
CPU power (RAPL) and usbmon are reported when missing
but never force the fallback, because they only feed the heat display and the feedback.
USB skips in the first second of a stream (after 2 s without traffic) are reported as
`warmup_skipped` and do not count as drops. Packets of a cancelled transfer (the stream stopping,
the device unplugged) are not counted at all. `status.json` also carries running totals per
device since the service started (`usb.totals`: `bus`, `dev`, `path`, `name`, `packets`,
`skipped`, `warmup_skipped`), so a reader that misses a sample loses no drops.

**Failures the service rides out** (since 0.11). The loop no longer stops for them:
- **asusctl or asusd** (a restart, a timeout, output it cannot read, a damaged receipt): fan
  control is skipped and retried after 2, 4, 8 ... 60 s. Sampling, the ramp and learning go on.
- **A full disk:** the state, status and sample files are retried the same way. Learned levels
  stay marked unsaved until a write succeeds. Performance is still raised without its receipt
  file (the receipt is the configured base curve; it is kept in memory).
- **Reporting:** one event per kind of error, for example `fan control failed (command exit
  status 1); retrying`, and one when it works again. `status.json` lists failing steps in
  `faults`, and profiles whose own curves wait to be handed back in `pending_restore`.
- **Suspend:** after a resume the curves are written again, and drops are ignored for 10 s while
  devices and streams come back.

**Extra board temperatures** (2026-11-19). The chipset has no readable temperature sensor, and
SEN3 alone predicts stalls poorly: stalls at 70 C under light load, none at 79-84 C with full
fans. So the service also reads six motherboard-area sensors and records them for analysis:
- `dimm_a_c`, `dimm_b_c`: the two DDR5 modules (`spd5118`, named by bus address).
- `lan_c`: the onboard Ethernet chip (RTL8125, `r8169`), which hangs off the chipset.
- `ssd1_c`, `ssd2_c`: the two NVMe drives (by controller, `nvme0`/`nvme1`).
- `wifi_c`: the Wi-Fi card.

They appear in `status.json` as `board_temps`, in the per-minute CSVs (with `log_csv`), and in
every calibration and auto-tune CSV. They are logged and reported only: a missing one is not a
problem and never triggers the fallback. The first auto-tune run will show which of them tracks the
chipset area and its stalls best, and how much warning it gives. Only then would one drive faster,
temperature-aware fan changes.

**Disk and network traffic** (2026-11-30). On the G814JZ both SSDs, Wi-Fi and Ethernet sit behind
the chipset, beside the USB controller, so their traffic may be part of what triggers drops. The
service measures it every sample:
- **Disks:** read and write MB/s for each NVMe disk, from `/proc/diskstats`.
- **Network:** received and sent MB/s for each interface except `lo`, from `/proc/net/dev`.
- **Where:** `status.json` as `io` (per device, plus the totals `disk_read_mbps`,
  `disk_write_mbps`, `net_rx_mbps`, `net_tx_mbps`), the same four totals as columns in the
  per-minute CSVs, and two fields in each drop line (below).
- Logged and reported only. A device that just appeared, or whose counter restarted, has no rate
  for that sample.

**Response timing** (2026-11-17). Going up stays fast, but is no longer a jump. Coming down is
quicker, and slow only while the board is still heat-soaked.
- **Up:** a floor rises by at most 30 points per 2 s sample (`max_up_step`), so a game starting
  ramps the middle fan to 70 % over 6 s instead of in one jump. GPU power is still smoothed with a
  6 s time constant on the way up, so a 2 s burst (a video, a web page) does not raise the fans.
- **Down:** a floor waits 30 s (`hold_s`, was 60 s) after the target drops. It then steps down
  every 10 s (`down_step_s`, was 20 s) by a third of the remaining gap: at least 5 and at most 20
  points (`max_down_step`). It finishes exactly at the target.
- **Heat soak:** while the board sensor reads 75 °C or more (`hot_board_c`), it keeps the old pace
  of 5 points every 20 s (`hot_down_step_s`), so the chipset area cools before airflow drops.
- **Your mode changes** (leaving Max or a preset) skip the hold. A load dip, such as a loading
  screen, does not.
- **GPU power smoothing on the way down:** 30 s (`fall_s`, was 60 s).

Simulated with the controller code (`Policy`) and the real logs:

| | Before | After |
|---|---|---|
| Game ends: middle floor below 50 % | 184 s | 52 s |
| Game ends: all floors 0 | 364 s | 102 s |
| Max preset back to Auto | 440 s | 80 s |
| Crackle burst to boost | 2 s | first sample |
| Game starts: floors reach 80/80/80 | 14 s | 14 s |
| 20 s loading screen | no dip | no dip |
| Biggest single floor change (2.6 h of logs) | 70 points | 30 points |
| Floor changes per hour (same logs) | 10 | 27 |

The extra changes are the smaller up-steps. That is still one change every two minutes, each
gentle. The fans are speed-controlled brushless fans, and the EC limits their acceleration itself.
Varying speed this slowly does not wear them; constant full speed and start/stop cycling would.

An existing `/etc/rog-fand/config.json` was written as a full copy of the old example. Timing
values equal to the old defaults (`fall_s` 60, `hold_s` 60, `down_step_s` 20, `clean_s` 1800 or
900) are therefore treated as unset and pick up the new defaults. Any other value you set is kept.
Keys missing from it take the example's defaults, and keys the service has retired
(`learn_probe_s`) are ignored with one log line instead of stopping the service.

A floor never stops below its target on the way up (since 0.11). Before, a rise of less than 5
points was not followed, so a table row of 38/43/74 stayed at 35/40/70 and a target of 33 stopped
at 30. The 5-point dead band remains on the way down, where it prevents hunting.

### How auto mode learns

Until 0.8 a drop boost added 5 points per fan to that GPU-power row, at most 20, and gave them back
at 2.5 points per 15 clean minutes. With a table that asks for nothing at desktop load, the fans were
back at zero a few hours later and the crackle returned. Since 0.9 auto mode remembers how much
airflow each situation needs. Since 0.11 it decides that from evidence: how long each level
streamed cleanly and how often it dropped.
- **Situation (cell):** a GPU-power band and a board-temperature band. The edges are 25, 50, 110
  and 140 W (`learn_gpu_bands_w`) and 55, 65 and 75 °C (`learn_board_bands_c`), so there are at most
  20 cells, named by their lower edges: `0|0` is under 25 W and under 55 °C. A band is left
  downwards only 5 W or 3 °C below its edge. A fan table row that starts at a GPU band edge
  stays active for the same 5 W on the way down. For example, the 50 W row starts at 50 W
  and releases at 45 W. A custom row starting inside a band follows smoothed power directly.
  A new auto-tune table keeps what was learned.
- **Level:** the airflow a cell adds to the table's floors, in points over the three fans together.
  The table stays the minimum. Each 5-point step goes to the fan where it adds the least noise
  (`noise_weights`, the middle fan counts double): a level of 30 on 0/0/0 is 10/10/10, and on
  35/40/70 the CPU and GPU fans rise to 85 before the middle fan moves. `learn_cap` limits each fan.
- **What is counted:** per cell and per level, the hours of clean streaming and the drop
  incidents that happened there. Clean time counts only while audio streams without drops in auto
  mode, with all sensors present and the fans at that cell's own level. Leftover airflow from a
  boost, a preset or a hotter cell does not count. Nor does the minute after any sample with
  drops, even one too small to boost on. A drop is counted at the airflow that was in force.
- **One stall, one drop:** a stall often spans several samples, and the airflow a boost asks for
  takes seconds to arrive. Boosts within two minutes of the cell's previous one still raise the
  level, but count as the same incident. Before, three drop samples in a row from level 0 counted
  against levels 0, 30 and 70, put the breaking point at 85 and took eleven clean hours to undo.
- **The question:** is this level's drop rate below one drop per 8 hours of audio
  (`learn_target_h`), with 90 % confidence (`learn_confidence`)? Drops are treated as rare random
  events (a Poisson rate with a Gamma estimate, the textbook model for "n events in t hours").
  In hours: a level needs 10.8 clean hours to pass without a drop, 25 with one drop, 37 with two.
- **Benefit of the doubt:** the table is usually fine, so every level starts as if it had already
  run 24 hours (`learn_prior_h`) with half a drop. An untried level therefore counts as safe. A
  level that dropped at once does not; a drop after one clean hour or more is forgiven; two drops
  need 13 clean hours. A larger value forgives more. The service rejects a value so small that an
  untried level would not pass (under 11 hours with these defaults).
- **More air never hurts:** a level's drops are weighed against the clean time at that level and
  at the levels below it (if less air was fine, this level is too). Clean time above a level proves
  nothing about it.
- **Breaking point:** one step (`learn_down_step`, 15) above the highest level that does not pass.
  This is the cell's estimate. The cell does not step below it.
- **Up:** a drop boost still acts at once, whatever the evidence says. The sample that sees the
  drops gets +10/+10/+20, and every further boost of the same incident adds that again, so the
  fans climb fast (three boosts: +30/+30/+60 for about a minute, then the ramp brings them back
  down). The level rises by 30 (`learn_up_step`), or by 60 when the cell's last boost was under ten
  minutes ago, but at most once every 15 seconds: the fans need seconds to spin up and the chipset
  longer to cool. On 2026-12-04 a short incident in Balanced (four drop bursts in 12 seconds, which
  then stopped by themselves) took the level from 0 to the cap of 210 before the first step could
  act. Coming down at one step per clean hour, that meant about 14 hours of loud fans in a common
  situation. The same incident now leaves 30. The level also stops rising once the boosts have every
  fan at 100: more learned airflow would add nothing then, and only keep the fans loud afterwards.
  On 2026-12-14 a minute of drops in Balanced (light GPU, board 65 °C, CPU at 85-90 W) still took
  the level from 15 to 225, the last two steps with the fans already full. The same minute now
  leaves 105.
- **Earlier cooling.** During streaming, Auto watches the next hotter board band at the same
  GPU load. If the board is within 2 °C of that band and warming by at least 1 °C between
  the first and last ten-second averages of a 30-second window, Auto can add up to one
  upward step toward its estimated floor. This requires at least 1.5 weighted incidents at
  the failed level in that band. One incident is insufficient. The panel shows the temporary
  addition separately. Extra airflow earns no clean time for the quieter setting.
- **Quieter recovery.** Normally a cell above its breaking point steps down by 15 after
  one hour (`clean_s`) of clean streaming. After an isolated boost, each step back to the
  previous level takes at most 15 clean minutes if that exact level still passes the confidence
  test including the new incident, using only its own observations. With default settings
  one incident takes about 25 weighted hours to pass. Further skips there cancel the shortcut.
  Restarting also restores normal timing. The shortcut never accelerates a probe below the
  previously tested level.
- **Simulation checks.** With 40 hours of evidence at level 60 and one isolated incident,
  requested floors returned to 20/20/20 in about 32 minutes instead of 122, including the
  ramp. With a simulated six-second fan delay and a known cooling requirement at 55 °C,
  earlier cooling avoided three missed two-second samples. These are synthetic cases.
  Actual changes in noise and USB losses still need measurement on the laptop.
- **Fading:** evidence loses half its weight per 40 hours of streaming in that cell
  (`learn_half_life_h`), or in a hotter cell of the same GPU band, which is held up by this cell's
  breaking point (see Related situations). Otherwise a level inherited from a cool-board situation
  that no longer occurs would never be retried. Nothing else fades while a situation does not
  occur. 40 hours is one to two
  weeks of daily listening: long enough to measure a rate of one drop in many hours (a level can
  hold at most 58 hours of evidence), short enough that a new season, a cleaned fan or a new
  kernel is believed within a few weeks.
- **Retries** follow from the fading, there is no timer. A level that dropped once at once is tried
  again after about 5 hours of clean audio in that cell, after a second failure about 42 hours
  later. A level that always drops is then tried about every 42 hours: one drop per 42 hours, a
  fifth of the target rate. If conditions improved, that try succeeds and the level comes down a
  step per hour.
- **Related situations:** within one GPU band a hotter board never needs less airflow. A cell
  starts from, and never goes below, the breaking points of the cooler cells of its GPU band.
  Clean hours in a hotter cell at the same or less airflow also count for the cooler cells.
- **Proven:** the quietest level that passes on clean hours alone, without the 24-hour head start.
  It is shown for information and does not move the fans.
- **Table change:** each cell is converted so that every fan keeps at least its learned floor. Its
  clean time moves with it; drops move to the nearest level with no more airflow.
- **Full airflow.** When the learned level reaches its cap there is no higher level to try.
  Further boosts remain in the history and leave the existing evidence intact. Previous
  versions erased the entire tally, including failures at lower airflow.
  When temporary boosts alone bring the fans to 100%, the level stops rising and the first
  drop still counts against the level it started at. Three boosts at the requested fan limit
  in one incident log "USB drops persist at the requested fan limit" once per cell. Check the
  recorded rpm to see whether the fans had time to spin up.
- Presets, Off, the sensor fallback and the ramp timing work as before. Learned levels apply in
  auto mode whether or not audio is playing.

Until 0.10 the rules were fixed: one drop marked a level as bad, and the level below was tried
after 8, 16, 32 ... clean hours (`learn_probe_s`, now ignored). The December journal shows the
new rules responding to real drops. The default timing and confidence settings still need
controlled validation.

The memory is `/var/lib/rog-fand/state.json` (version 3: per cell the level and, for at most 12
levels, clean seconds and drops; beyond 12 the lightest evidence goes first, a drop weighing as
much as 8 clean hours, and never the level in use). It is saved on every level change and every
five minutes while audio streams. Version 2 files (0.9, 0.10) are converted on the first start: the level stays, and
the level that had dropped becomes a drop there (plus one per failed probe), so the cell holds
where it was. Margins from before 0.9 are converted too. An unreadable file is moved to
`state.json.bad` and the service starts fresh.

Each boost writes one line to the journal with the conditions at that moment
(`journalctl -u rog-fand | grep "drop conditions"`):

```
drop conditions: cell=0|0 in_cell_s=1240 drops=12 gpu_w=18.2 smoothed_gpu_w=17.5 cpu_w=31 board_c=53.5 cpu_c=61 gpu_c=48 rpm=2100/2300/2000 floors=0/0/0 level=0->30 bad=0 target=10/10/10 estimate=15 proven=- evidence=1/0.3h profile=performance dimm_a_c=52.5 dimm_b_c=54 lan_c=50 ssd1_c=41.9 ssd2_c=43.9 wifi_c=- disk_mbps=nvme0n1:812/3,nvme1n1:0/0 net_mbps=1.2/0.3 disk_1m_mbps=640.2/2.8 disk_15m_mbps=91.5/30 board_15m_c=51/56.5 profile_s=612 window_samples=2 window_s=2 window_skipped=24
```

- `in_cell_s`: time in this cell. `drops`: skipped packets in the sample. `rpm`, `floors` and
  `target` are cpu/gpu/mid; `floors` are those in force when the drops happened, `target` the cell's
  new floors.
- `window_samples` counts pending samples with drops, `window_s` spans the first to the last,
  and `window_skipped` sums their skipped packets, including the triggering sample. A boost,
  mode change or resume clears the window. Isolated skips can expire without triggering a
  boost. Use `usb.totals` in `status.json` for the full per-device counts since startup.
- `level` is before and after, `bad` the highest level that does not pass. `-` is a missing reading.
- `estimate` is the cell's breaking point after this drop, `proven` the level that clean hours
  alone show to be safe, `evidence` the recent drops and streaming hours behind both (faded).
- `disk_mbps`: read/write MB/s per SSD in the 2 s before the drop. `net_mbps`: received/sent MB/s
  over all network interfaces. High values here point at chipset traffic rather than heat.
- `disk_1m_mbps` and `disk_15m_mbps`: mean read/write MB/s over all SSDs in the last minute and the
  last 15 minutes. `board_15m_c`: the board's lowest/highest temperature in those 15 minutes.
  `profile_s`: seconds since the platform profile last changed. A drop can follow the chipset work
  that heated it by minutes: on 2026-12-04, more than an hour of SSD traffic in Performance gave
  no drops, but drops came 10 minutes after a switch to Balanced and 4 minutes after the traffic
  ended. The per-sample rates showed an idle disk.
- Level changes appear as events, for example `learned 0|0: level 135 -> 120 (clean 60 min)` or
  `learned 0|0: level 120 -> 105 (retry after 41 h clean)`.

Tip: set `log_csv` to true to keep per-minute samples. `--replay` accepts one such file or the
whole directory and replays the learning on it, ending with a `{"learned": ..., "estimate": ...}`
line (the state, and per cell the breaking point, the proven level and the evidence). The files
are readable by root only. Replay assumes auto mode and counts stream warm-up skips as drops,
because the CSV does not separate them. Each sample is appended as one line, without forcing it
to disk (the SSD sits behind the chipset being studied), so a power cut can lose the last
seconds. Files older than 30 days are deleted, checked once an hour.

**Profiles.** The service protects the platform profiles listed in `profiles` in
`/etc/rog-fand/config.json`. By default that is all three: Performance, Balanced and Quiet. It used to
act only in Performance. Then on 2026-11-17 one switch to Quiet (Fn+F5 or a power-profile click)
silently removed the protection mid-game, and the USB interface lost 14 % of its packets.
- **Performance** always runs the configured base curve raised to the floors.
- **Balanced and Quiet** keep the laptop's own curves while their floors are zero, so they stay as
  quiet as before at idle. When load or USB drops call for airflow, the service saves that profile's
  own curves and enable flags in `/var/lib/rog-fand/restore-<profile>.json`, then writes the base
  curve raised to the floors. When the floors are back at zero (or in `off`), it restores them
  exactly, which normally just switches custom curves off again.
- Remove a profile from `profiles` to leave it alone entirely.

```sh
python3 -IB service/rog_fand.py --replay data/logs/10-fan-calibration-light.csv
python3 -IB service/rog_fand.py --dry-run --seconds 120
python3 -B -m unittest discover -s service
```

Dry run prints read-only live status to stdout. Replay uses the recorded GPU watts and timestamps.
The historical logs contain internal audio stalls and no USB feedback; the service's own CSVs
(`log_csv`) also replay drops and learning.

For live control, run `sudo service/install.sh install` from a trusted checkout. This installs the
root service and the **ROG Settings Panel** application launcher. Open the panel as your desktop
user and select **Auto**. The installer gives that user the mode control directory.
Scripts may still write one line to `/run/rog-fand/mode`:
`auto`, `off` (exact base), `preset:light` (35/40/70), `preset:heavy` (80/80/80), or
`preset:max` (100/100/100). Read `/run/rog-fand/status.json` or `journalctl -u rog-fand`.
The root-owned `/etc/rog-fand/config.json` holds the base, table and timing. An optional
`/etc/rog-fand/model.json` supplies a replacement `table` in the example config's format.
Set `log_csv` to true for per-minute sample files in `/var/log/rog-fand/` (kept 30 days).

The installer checks that every file it will copy is there before it stops the running service.
If a later step fails (a full disk, for instance), it starts the service again and exits with an
error, so a failed install or update does not leave the fans without it. Run the install again
after fixing the cause: some files may already be the new ones.
`sudo rog_fand.py --restore` while the service runs explains that the service restores the
curves itself when stopped.

`service/install.sh status` shows unit status. `sudo service/install.sh undo` stops the service,
restores its base, and removes the installation, learned airflow (`state.json`, `state.json.bad`) and sample logs. If a profile
switch interrupts restoration, the receipt stays in `/var/lib/rog-fand/` (`restore.json` for
Performance, `restore-<profile>.json` for the others). A profile's curves can only be written while it
is active, so return to the profile that `--restore` or undo names, and the next service run (or a
repeated undo) finishes the restoration. Systemd stop-post cleanup logs deferred profiles and
keeps their receipts without marking the unit failed. Actual restore errors still fail cleanup,
and manual `--restore` and undo require every pending profile to be restored.

Things to know once it is installed:
- In `auto` and the presets, the Performance curve is the configured base (in
  `/etc/rog-fand/config.json`) raised to the floors. Curve edits made elsewhere only stay while the
  mode is `off`.
- `/run` is cleared at boot, so the mode starts as `auto` after every reboot.
- Install with `sudo` or `pkexec`; the installer takes the desktop user from either. Without one,
  the mode can only be changed by root.

## USB audio driver fix (PLAYBACK_URB_FIXUP)

A Linux USB developer answered the kernel report. The stall itself is not a known chipset
behaviour, and better cooling is the real fix (what the fan service does). For the question about
sending late packets instead of dropping them, he pointed at a quirk flag that Linux 7.3 added to
the USB audio driver: `PLAYBACK_URB_FIXUP` queues the most transfers the driver allows (12) and
submits them with `URB_ISO_ASAP`, so the USB controller starts each one as soon as it can (SIA)
instead of in a fixed frame. He doubts it makes the dropouts inaudible: a packet whose slot was
missed cannot be sent later. At best each dropout gets shorter.

The panel's Monitor tab has a **USB audio driver fix** card to find out, per USB audio interface:

- It shows whether the running kernel's driver has the flag (read from the module) and whether it
  is set for the chosen interface: off, on until restart, or kept on at every start.
- **Run test** (about 10 or 17 minutes, asks for the password). While your own audio plays, it
  counts dropouts without the flag, with it for twice as long, and without it again, then puts
  the interface back as it was. That order cancels out a temperature that drifts steadily. Run it
  hot (a game running). The fan service switches to Off for the test, so its drop boost cannot
  speed up the fans and hide the difference, and back afterwards. Each step reports lost audio
  (ms per minute), dropouts per minute, their average length and the board temperature. The
  verdict:

  | Verdict | When |
  |---|---|
  | Helped | lost audio fell by a third or more; **Keep on** is then highlighted |
  | No clear difference | anything in between |
  | Worse | lost audio rose by half or more |
  | Inconclusive | fewer than 20 dropouts without the fix, no audio reached the interface, or audio stopped for part of the test |

  Listen as well: shorter dropouts can still be audible.
- **Try until restart**; **Keep on**, which writes `/etc/modprobe.d/rog-fand-usb-audio.conf`
  (`options snd_usb_audio quirk_flags=VID:PID:PLAYBACK_URB_FIXUP`); **Turn off**, which removes it.
  Keep on refuses while another modprobe file or the kernel command line sets the driver's
  `quirk_flags`, because only one setting applies. Uninstalling removes the file.
- The driver reads quirk flags only when it binds a device, so every change reconnects the
  interface (USB `authorized` 0, then 1). Its sound pauses for a second or two.

The panel runs the root helper `service/rog_usbaudio.py` through `pkexec`. From a terminal:

    python3 service/rog_usbaudio.py status                      # no root needed
    sudo python3 -I service/rog_usbaudio.py test 2b5a:0021      # Ctrl+C stops and puts it back
    sudo python3 -I service/rog_usbaudio.py keep 2b5a:0021      # also: try, off

By hand, until restart: `echo -n 2b5a:0021:PLAYBACK_URB_FIXUP | sudo tee
/sys/module/snd_usb_audio/parameters/quirk_flags`, then reconnect the interface. Keep `-n`: the
driver does not strip the newline and would reject the flag's name.

On 2026-12-18 the status command reported the flag enabled and persistent for the Volt 2 on
Linux 7.3.9 and disabled for the dock's audio. This check did not measure the flag's effect.

## Settings panel

A native window (`ui/`, PySide6, run as the desktop user) that shows temperatures, fans, the fan
service, CPU and GPU readings, and switches the settings that already exist as scripts. The earlier
web panel (`ui/rog-panel.py`, `ui/index.html`) was removed on 2026-12-04; the window does everything
it did.

    python3 ui/rog-panel-qt.py           # installed app menu entry: ROG Settings Panel
    python3 ui/rog-panel-qt.py --dry-run # shows a DRY RUN banner; actions only show the command they would run

The **Status** tab has the readings (every 2 s) and the actions that existed as scripts. Only these
whitelisted commands can run (`ui/rogcore.py`):

- Fan preset: runs `tools/fans-original.sh`, `fans-ramped.sh`, `fans-mid-max.sh` or `fans-max.sh`; the panel says which one matches the live curve.
- Jellyfin software interface on/off: `tools/jellyfin-software-ui.sh`; applies at Jellyfin's next start (it is not restarted).
- CPU cap (40-100) and "Undo CPU profile": run `root-tests/setup-cool-performance.sh` through `pkexec`, so a system dialog asks for the password. The cap is saved for all mapped power modes, including battery overrides, and reapplied by TuneD after reboot. Each mode keeps its existing governor, energy preference and platform settings; an existing stricter CPU limit remains in effect. Applying a cap keeps the currently selected mode. Undo restores the previous mappings, which may include an older Performance-only cap.
- Stall test: 10 s `tools/stall-counter.py`, shows stalls per second; refuses with "internal sound device busy" if the device is in use.

Commands that need root run as `pkexec /usr/bin/bash <script>` (the cap is passed as an argument:
`install 70`). The installed panel runs them only when the script is a root-owned file; from a
checkout they run the checkout's script, and the result says so.

**Fan curves** (`ui/curve_editor.py`). Pick a profile (defaults to the active one), drag the 8 points
per fan on the chart or type temperature (C) and speed (%), then "Apply to <profile>" per fan or
"Apply all three".
- **What it runs:** `asusctl fan-curve --mod-profile ... --fan ... --data ...` plus
  `--enable-fan-curves true`. Bad curves are rejected first (8 points, temps 30-100 C strictly
  increasing, speed non-decreasing, last point at least 40 %).
- **Saved curves:** read from `/etc/asusd/fan_curves.ron` every few seconds. A fan you have not
  edited follows the saved curve, also when the fan service rewrites it. "Unsaved edits" shows only
  for your own changes, and those stay until you apply or reload.
- **Percent and PWM:** speeds are edited in percent and sent as 0-255. A point you did not change is
  sent back exactly; a changed one is kept between its neighbours, so a curve that looks valid is
  accepted.
- **Locks, with the reason shown in the tab:**
  - Performance, and the Status tab's fan presets (which write Performance), while the fan service
    manages it: the service writes its own base curve, raised to the floors, so an edit would soon
    be replaced. With the service in **Off** it leaves the curve alone, so applying is allowed; the
    tab warns that the curve lasts until the service leaves Off, restarts, the laptop sleeps or the profile changes.
  - Performance while the service's status is stale or unreadable (the panel cannot tell who owns
    the curve).
  - Balanced or Quiet while the service is raising it, or while it still has to hand that
    profile's own curves back ("Switch to Balanced once …"; services that report `pending_restore`).
  - Every profile while a calibration run owns the fans.
- **Warnings (not blocking):** middle fan below 70 % from 62 C or any fan below 80 % from 72 C in
  Performance, and editing a profile that is not active.
- **Presets:** built-in and custom presets can be loaded into the editor without applying. Custom
  ones (up to 20) are saved in `ui/custom-presets.json`, or
  `~/.config/rog-settings-panel/custom-presets.json` for the installed panel. An entry that is not
  three valid curves is skipped.


The all-mode cap helper is `root-tests/cpu_cap_profiles.py`; keep it beside the shell script when
running from a checkout. The installer copies both files. It resolves inherited settings using
the installed TuneD library and generates small profiles containing just the CPU percentage
limits. Reapplying a different cap explicitly reloads the active profile, including when its name
has not changed. Legacy Performance-only installations can still use Undo before applying an
all-mode cap. The helper enables `tuned` and `tuned-ppd` for boot; Undo leaves these standard
services enabled.

CPU-cap regression checks use temporary files and mocked service commands, including simulated
startup, mode changes, battery selection, reapply, failures and both undo paths:

```bash
/usr/bin/python3 -IB root-tests/test_cpu_cap.py
```

The panel opens on the **Overview**:
- **Fan service:** its mode, with **Apply mode** (waits for acknowledgement from the service; if
  none comes, the control goes back to the mode in effect) and **Preview live sensors** (runs the
  controller read-only in your desktop session, also before installation). While a calibration or
  the USB audio fix test holds the mode, the control and the tray's mode menu are disabled and say
  so. If the status is stale or unreadable, the line under the heading says why (for example
  which field is missing).
- **Fans:** each fan's live speed (from the fan sensors, so it shows without the service too, as rpm
  and percent of that fan's full speed) beside its requested floor.
- **Audio and heat input:** smoothed heat input, USB drops per device and **Learned airflow**: the
  current situation with the points it adds per fan (`Now: <25 W · <55 °C  +10/10/10`), what the
  evidence says there (`Estimated floor ~+15 (90% +30) · 2 drops in 14 h`: the breaking point, the level
  proven by clean hours alone, and the recent drops and streaming hours, both fading), when the
  next step down or the next try below the breaking point is due, and up to four other situations
  with airflow added. All in points over the three fans together. A situation that has never
  streamed audio reads `No evidence here yet` (or `Assumed +15, untested here`), not "safe". A
  level taken over from a cooler situation reads `+120 taken from a cooler situation · here: 0
  drops in 5.4 h`, so this situation's own figures are not mistaken for its reason.
- **Sensors:** CPU, GPU, board and power cards. Each value has a five-minute sparkline and a
  **Warm** or **Hot** badge from that sensor's own limits. The board card shows SEN3 (with the
  firmware's 75 C hot and 80 C critical trip points), both memory modules, the Ethernet chip, the
  SSDs and the Wi-Fi card. CPU power comes from the fan service (RAPL needs root); GPU readings
  come from the service or `nvidia-smi`. Hover a value for its source and its range since the
  panel opened.
- **Last five minutes:** charts board temperatures, CPU and GPU temperatures, fan speeds, fan
  floors, power or USB drops. Hover the chart to read every series at that moment.
- **Show every sensor:** every hwmon input, the ACPI thermal zones without an hwmon twin, the
  battery and the CPU clocks, each with its lowest and highest value since the panel opened
  (`ui/sensor_scan.py`; about 10 ms per scan, on a worker thread, only while the window is shown).
- **Fan calibration:** until an auto-tune table is installed, a setup card offers a quick or a full
  auto-tune and lists, live, what the run needs: the fan service running, the Performance
  profile, the power adapter, free laptop speakers and (optional) the Volt 2. Starting it switches
  the fan service to Off, runs auto-tune in the Calibrate tab and gives the previous mode back
  afterwards; a finished run asks you to review its table. **Not now** (or the Settings tab) stops
  the suggestion; afterwards the card is one line saying when and how the laptop was calibrated,
  with **Calibrate…** to run it again. If the table you wrote came from a run in which every step
  was clean, the line adds "but no step ever dropped: unproven for daily use" (the panel remembers
  this in its own settings, for the table it wrote).

**Calibrate** offers Observe, Light, Heavy and Custom sessions under your current workload, plus
quick and full auto-tune. Observe measures stalls using the internal sound device. A stepped run
needs Performance; Start session asks, switches the fan service to **Off · base curve** itself and
gives the mode back afterwards. The calibration tool holds control through restoration
of the saved Performance curves and their enable flags. You can cancel a run, inspect per-step
mean and peak stalls, and export the complete or partial sample CSV. Quitting the panel during a
run waits for cleanup; closing the window only hides it to the tray. In panel dry-run mode, the start button previews the command.

- **Cancel and Force stop.** Cancel asks the tool to restore the curves and exit. If it has not
  exited after a minute, **Force stop** appears: it ends the run at once, without that cleanup.
  The fan service writes its own curve again at its next sample once its mode is back.
- **The borrowed fan mode always comes back** (`ui/mode_loan.py`, shared with the USB audio fix
  test). Before the panel requests Off it notes the mode to give back in
  `~/.local/state/rog-settings-panel/mode-loan.json`. Giving back is repeated until the service
  reports a mode other than Off, also while its status is stale. Quitting while the panel still
  waits for Off calls the run off and gives the mode back at once. A panel that was killed leaves
  the note behind; the next panel start finds it and, if the service is still in Off, restores
  the mode. Choosing a mode yourself in the meantime wins.
- **A killed panel ends the run.** The calibration tool and the stall monitor's `aplay` are
  started so that they get SIGTERM when the panel dies; the tool then restores the fan curves.

Calibration also reports temperature trends for the board, CPU and GPU, actual fan-speed
stabilization, and estimated cooling onset. Hover over the **Thermal response** or **Assessment**
cell for details. Cooling onset is an approximate window-based observation after fan speeds
stabilize, not a universal temperature threshold or proof that one fan caused the change.
Audio stalls remain an independent result: temperatures can fall while audio still stalls.

Keep both CPU and GPU workload steady during each step. Fresh CPU package power comes from the
fan service's status (at most six seconds old); missing CPU power, changing workload, sensor gaps,
or unstable fan speeds make the comparison inconclusive. Older CSVs still show temperature slopes
and audio results, but cannot establish a cooling response without CPU power. The CSV now includes
monotonic step time, CPU power and sample age, requested fan percentages (blank means saved curve),
and whether the run was Observe.

The first analysis uses conservative heuristics: sustained fan-speed stability, 60-second thermal
trends, two consecutive 30-second cooling windows, and at least 90 seconds of history after fan
stabilization before declaring temperatures approximately steady. These thresholds need live
validation. A stepped session can extend in 30-second increments by up to 120 seconds when load
and RPM are steady, audio has no detected stall above 1/s, and temperatures are still changing.
Extra settling is skipped if recent CPU or GPU readings reach the shipped base curve's full-speed
temperatures (88 C CPU / 86 C GPU).
Observe never extends. Set `--settle-extra 0` to retain fixed durations (maximum allowed extra time:
600 seconds). Cancellation and exact curve restoration also cover the extended portion.

Analyze an exported calibration without applying fan settings:

```bash
python3 -IB tools/fan-calibrate.py --analyze data/logs/10-fan-calibration-light.csv
```

This prints per-step JSON. On its own, analysis does not generate or apply an Auto model, rank fan
mixes by noise, or change the service's policy. Auto-tune (below) proposes a table from generated
load, and you review it before anything is written.

**Auto-tune** (Overview setup, Calibrate tab, or `tools/autotune.py`; full run about 95-195 minutes,
loud). It generates heat and chipset traffic itself and replaces manual calibration runs.

Why chipset traffic (2026-11-30). Earlier runs never reproduced the drops seen in daily use:
- **Topology.** On the G814JZ both SSDs, the USB controller, Wi-Fi, Ethernet and Thunderbolt sit
  behind the chipset. The Volt 2 shares it with all of them.
- **What was missing.** GPU and CPU load move almost nothing across the chipset. Games stream from
  the SSD and coding reads and writes files, often at low GPU power with slow fans.
- **What the run does now.** It reads from both SSDs at every level, and starts with light levels
  that look like desktop work and are held longer.

Levels run coolest first:

| Level (full run) | GPU | CPU | SSD reads |
|---|---|---|---|
| 1 (light) | idle, no GPU load | 1 thread in bursts | 400 MB/s |
| 2 (light) | 25 W | 1 thread in bursts | 400 MB/s |
| 3-6 | 40, 80, 120, 160 W | 2, 2, 3, 4 threads, steady | 400 MB/s |

- **Light levels** (GPU 25 W or less). The CPU thread works 1 s and sleeps 1 s. The heat soak is
  held at least 15 minutes (quick 10), even if the board settles sooner, and at most 20 (quick 15),
  because light-load drops seem to build up over time with slow fans.
- **SSD reads** (`tools/ioload.py`). One 1 GiB file per NVMe disk, written once with random data,
  then read round and round with O_DIRECT in 4 MiB blocks, so every block crosses the chipset. The
  400 MB/s are split over the disks.
  - One 1 GiB write per SSD per run: auto-tune starts ioload once and only tells it each level's
    rate (0 at a level without reads). After that write it only reads, so no SSD wear.
  - The file goes to `~/.cache/rog-fand/` when the cache is on that disk, else to a hidden
    `.rog-fand-ioload` directory on a filesystem of that disk you can write to with 4 GiB free.
  - It is deleted as soon as it is open, so nothing is left even after a crash.
  - Reading pauses while an SSD is at 75 C or hotter and resumes at 70 C.
  - A step whose judged window measured less than half of its SSD target was judged without the
    load. It is reported as "clean, but SSD load not delivered", the level and the proposal say
    so (`load_delivered` in the results), and that part of the table may be too quiet.
  - A disk without a usable filesystem is skipped. With none at all the run shows a warning and
    continues without SSD reads.
  - Standalone, `--control` reads new rates from standard input (one MB/s number per line) and
    stops when the input closes.
- **Compare with and without.** Untick **Chipset load (SSD reads)** in the Calibrate tab, or pass
  `--no-io`, and run the quick auto-tune both ways. Drops that only show with chipset load on point
  at chipset traffic, not heat alone. The Overview's setup buttons always run with it on.
- **Your own levels.** `--levels` takes `GPU watts:CPU threads[:SSD MB/s]`, for example
  `0:1:800,80:2`. GPU 0 means no GPU load (the idle GPU draws about 18 W anyway). `--io-mbps N`
  sets the rate for levels that name none (0-3000).

Each level searches from quiet to loud:
- **Heat soak.** The level starts at the quietest floors (0/0/0: the saved curve alone) and holds
  them until the board and memory temperatures change by at most 0.4 C/min over two minutes (full:
  at most 12 minutes, quick 8; light levels longer, see above). Chipset stalls build up over minutes at light load, where the saved
  curve keeps the fans slow, so a short check after loud fans would miss them.
- **Judging.** Each step is judged on the next 120 s (quick 90 s): it stalls with more than 1
  stall/s on the internal counter, or any USB drop in the service's status. A step that keeps
  stalling while the board is not cooling is decided before its settling ends. So is a step with a
  USB drop after its minimum settling (180 s, quick 120 s), including during a long heat soak;
  earlier drops are start-up artefacts and do not count.
- **Climbing.** A stall raises the floors one ladder step. Each new step settles at least 180 s
  (quick 120 s), longer while temperatures still move (up to 360 s, quick 240 s), and stalls left
  over from the quieter step are not held against it while the board cools. The first clean step
  is the level's result. Measuring too early can only make a result louder, never let it crackle.
- **Why this order.** Light load can need higher floors than heavy load: under heavy load the saved
  curve already runs the fans fast because the CPU and GPU are hot. The table never lets floors
  fall as GPU power rises, so heavy load keeps at least the light-load floors.
- **Table rows.** A level's floors apply up to the next multiple of 5 W above the GPU power
  measured at it; the next row starts there. (Rounding down, an idle measured at 18.3 W gave a
  second row from 15 W, and real idle ran the next level's floors.)
- **USB drops** are read from the service's running totals per device, so a status sample the
  tool misses while it is busy no longer loses its drops.

Silence plays to the Volt 2 through PipeWire so the USB link stays busy. Hard stops: CPU 95 C, GPU 85 C, board 90 C,
battery power, or the profile leaving Performance; any stop or cancel ends the load and restores
the exact saved curves. The log goes to `data/logs/autotune-<time>.csv` (installed panel:
`~/.local/share/rog-fand/logs/`), the proposal beside it as `.model.json`. The panel shows the
proposed table next to the current one. **Write model…** installs it through pkexec
(`rog_fand.py --write-model`, strictly validated) as `/etc/rog-fand/model.json` and restarts the
service. Delete that file as root to go back to the default table.

**Quick auto-tune** (`--preset quick`; about 40-80 minutes, loud). The hand calibration of
2026-11-16 (a light and a heavy gaming load, a few fan mixes each), unattended, plus a low level so
idle stays quiet and one light level for desktop work:

| | Quick | Full |
|---|---|---|
| Heat levels (GPU W : CPU threads) | 0:1, 40:2, 80:2, 150:4 | 0:1, 25:1, 40:2, 80:2, 120:3, 160:4 |
| SSD reads at every level | 400 MB/s | 400 MB/s |
| Fan ladder (cpu/gpu/middle %), quiet to loud | 0/0/0, 0/0/50, 25/30/60, 50/50/70, 70/70/75, 80, 100 | 11 steps, 0/0/0 to 100 |
| Heat soak at a level's quietest floors | up to 8 min | up to 12 min |
| Heat soak at a light level (GPU 25 W or less) | 10-15 min | 15-20 min |
| Settling per step | 120-240 s | 180-360 s |
| Judged on | 90 s | 120 s |
| Quieter-mix shifts | 10 points | 10, then 20 points |
| Usual run time | about 40-80 min | about 95-195 min |
| Stops after | 100 min | 240 min |

Run times are rough: the earlier estimates (30-50 and 60-120 minutes) plus the light levels. One
light level takes its soak and judging (quick about 12 minutes, full 17) when it is clean at once,
and up to two louder fan steps more (quick about 28 minutes, full 38). That adds 12-28 minutes to
the quick run and 34-76 to the full run, so the stop limits rose from 75 and 180 minutes.

Explicit options (`--levels`, `--settle`, `--settle-max`, `--soak`, `--light-soak-min`, `--light-soak`, `--judge`, `--io-mbps`, ...) override the preset. Quick steps are full-ladder steps,
so the two runs compare. The table is coarser: each row covers a wider GPU-power range, so the
middle of the range may run louder than after a full run. The proposal and the written
`model.json` record which run produced them (`--model-preset`).

Without the Volt 2 connected, the panel runs auto-tune with `--no-usb`: only the internal stall
counter judges each step.

**Reading the results.** The Calibrate tab lists one row per judged step:
- **Settled after:** how long the step ran at its floors before judging began. A level's first step
  is its heat soak; "not steady" means it reached its time limit first.
- **Samples:** the readings in the judged window, one every 2 s (60 = 2 minutes).
- **Board °C and Fans (rpm):** the board sensor at the end, and each fan's mean speed while judged.
  The model log records the speeds as `fan_rpm`.
- **SSD MB/s:** what the SSDs really delivered while the step was judged (`disk_read_mbps`),
  measured from `/proc/diskstats`, not ioload's own count. It should be near the level's target.
  The CSV also has `io_target_mbps`, `disk_write_mbps` and `net_mbps` for every sample.
- **One row per level:** expected when a level is clean at its quietest floors, because there is
  nothing to climb.
- **All steps clean:** the review shows a warning, because the table then only shows that the test
  load ran clean, not that the floors are enough in daily use.

The full run on 2026-11-30 is an example. Every level was clean at 0/0/0 %, yet the fans ran at
about 5,300-6,800 rpm in 86 % of the run. The firmware sped them up whenever the board sensor
reached about 55 °C and let them slow again at about 52 °C, above what the Performance curve asks
for. In daily use at the same 0/0/0 table, USB drops still came back.

**Quieter-mix search.** After a level's quietest clean ladder step, auto-tune moves 10, then 20
points of airflow from the middle fan to the CPU and GPU fans, at the same heat and under the same
stall rules. It keeps the quietest mix that stays clean. Background:
- **Why:** calibration showed that total airflow keeps the chipset area clean, not the middle fan
  alone (middle 60 % plus another fan at full was as clean as middle 70 %), and the middle fan is
  the whiny one.
- **Noise score:** sound power grows roughly with fan speed to the fifth power, so two fans at
  medium speed are quieter than one fast one. The middle fan's whine counts double, using the
  service's `noise_weights`. A mix is only tried if it scores quieter, so an even mix like 80/80/80
  is left alone.
- **Cost:** at most two extra 3-minute steps per level, 0–24 minutes in a run. `--no-rebalance`
  skips the search.
- **The table:** the proposal uses the chosen mixes. Floors still never fall as GPU power rises,
  so a hotter row takes the higher of each fan from the cooler row's mix and its own.

**Microphone noise measurement** (optional; `--mic` for both tools, or **Microphone** in the
Calibrate tab).
- **What it records:** the chosen PipeWire input, as one A-weighted level per second (dBFS(A),
  48 kHz). No audio is recorded or saved; `tools/noise_meter.py` keeps only the levels.
- **How a step is judged:** by the median of its levels, so a cough or a key press does not decide it.
  - **Calibration** shows it in a **Noise dB(A)** column and in the CSV's `noise_db` column.
  - **Auto-tune** writes the same column. The quieter-mix search then keeps a mix only if it
    measures at least 0.5 dB quieter than the best clean mix so far. Without a microphone, the
    noise score decides.
- **Relative levels:** they are not calibrated sound pressure, and are only for comparing fan mixes
  in one session. Place the microphone where you sit and keep the room quiet.
- **Which input:** use a USB microphone or audio interface (for example the Volt 2's input, or the
  dock's headset mic). The laptop's built-in inputs (`alsa_input.pci-…`) are refused, because they
  sit on the same HD-audio controller whose interrupts are the stall counter.
- **Cost:** the A-weighting filter runs in plain Python, using about 2 % of one core. It is within
  0.2 dB of the standard curve up to 6.3 kHz.

```bash
python3 tools/noise_meter.py --list                      # inputs (x = not usable)
python3 tools/noise_meter.py --source <name> --seconds 10   # print levels
```

GPU load comes from `tools/gpuload.py`, not `stress-ng --gpu`, because Fedora's stress-ng is
built without EGL/GBM and skips that stressor. gpuload runs a PTX kernel through the NVIDIA
driver's own `libcuda.so.1` (no toolkit needed). It only sees the NVIDIA GPU, and a duty cycle
holds a target power. Checked on 2026-11-17: `nvidia-smi` read 40.4, 79.7, 120.3 and 160.0 W
for 40/80/120/160 W targets. CPU: `loadgen` at 4 threads about 57 W, 8 threads about 105-110 W.
`loadgen cpu <threads> <seconds> [duty] [period_ms]` runs in bursts when a duty is given (light
levels use 0.5 and 2000 ms). Not yet measured on the laptop: the power the two light levels reach,
and the read rate ioload really achieves on the two SSDs.

    python3 tools/autotune.py --plan            # print levels, ladder and limits; changes nothing
    python3 tools/autotune.py --check-load 30   # hold each level 30 s, fans untouched
    python3 tools/autotune.py --preset quick --no-io    # a quick run without SSD reads, to compare
    python3 tools/ioload.py --mbps 400 --seconds 60     # the SSD reads alone
    python3 -B -m unittest discover -s tools

**Tray icon** (`ui/fan_tray.py`). The panel puts the ROG logo that asusctl installs in the
system tray. The logo is loaded by icon name and not copied here. Its colour shows the service
state, and the window icon follows the same colour. The menu launcher and the login entry use
the red logo (`asus_notif_red`), as does the window when the tray icon is off:

| Colour | Meaning |
|---|---|
| Green | Automatic control, no drops |
| Yellow | Fans boosted after USB drops, or ramping back down (up to about 2.5 minutes) |
| Orange | Sensor fallback: a sensor is missing and the fans are held at safe floors |
| Red | USB audio dropping packets now (start-up skips excluded), or the service stopped, stale or unreadable |
| Blue | Off, a manual preset, calibration in control, or a profile the service does not protect |
| White | Service not installed or state unknown |

- **Tooltip:** floors, GPU power, board temperature and USB drops, plus the stall monitor's rate while it runs.
  In a profile the service does not protect it reads "Paused: Quiet profile" (or Balanced), because
  rog-fand stands down there. Services from 0.3.0 and older protect Performance only.
- **Menu:** open or hide the panel, fan mode, start or stop the stall monitor, update check and
  install, the Settings tab's switches (except the tray icon itself), **Settings…** and Quit.
  In any profile other than Performance, **Switch to Performance profile** runs
  `asusctl profile set Performance` (asusd does this for the desktop user, no password).
- **Notifications:** each kind at most once per 5 minutes, for:
  - a USB drop boost, with the drop rate;
  - the service stopped, stale or unreadable for two polls in a row, running again, or restarted;
  - the sensor fallback starting or ending;
  - a mode change made outside this panel;
  - the power profile changing to one the service does not protect (Fn+F5 or the desktop's power
    settings), and back to a protected one. An unprotected Quiet profile caps the fans, which
    brought the crackle back under load. A switch between protected profiles needs no notice. A
    paused notice right after a resumed one always shows, so the last one never says all is well.
- **Background:** closing the window hides it to the tray. While hidden, only a 2 s read of
  `/run/rog-fand/status.json` keeps running. Use **Quit** in the tray menu to exit. If the stall
  monitor is running, hiding the window says so, because the monitor keeps the internal speakers
  in use. `--tray` starts hidden (used at login); `--no-tray` restores the old behaviour.

**Settings tab** (`ui/panel_settings.py`). One place for the panel's settings; the tray menu shows
the same switches and both stay in step.

| Setting | Default | Effect |
|---|---|---|
| Show the tray icon | on | Off removes the icon at once; closing the window then quits |
| Keep running in the tray when the window is closed | on | Off makes closing quit (needs the tray icon) |
| Show desktop notifications | on | All tray notifications (needs the tray icon) |
| Start at login | off | Writes `~/.config/autostart/rog-panel-qt.desktop`: the panel starts in the tray, or as a window when the tray icon is off |
| Check for updates every 12 hours | on | The automatic check described under Updates |

The Updates box shows the installed version, the newest release and when it was last checked, with
**Check for updates now** and, when a newer release exists, **Install update vX.Y.Z…**. Settings
are stored in `~/.config/rog-fand/rog-panel-qt.conf`. A desktop without a system tray disables the
tray settings.

**Updates** (`service/rog_update.py`). The tray checks GitHub for a newer published release a
minute after it starts and then every 12 hours. The check runs as you, with no root, sends a
generic client name, and can be turned off in the Settings tab or the tray menu. When a newer
release exists, it notifies once per release and shows **Install update vX.Y.Z…** in the Settings
tab and the tray menu.

Clicking that runs the installed, root-owned copy of the updater through `pkexec`, so a
password dialog appears. Nothing installs without it. The updater:

- accepts only a tag; the repository is fixed in the script;
- checks that the tag is a published `vX.Y.Z` release (pre-releases count) and newer than the
  installed `/usr/local/lib/rog-fand/VERSION`, so it never downgrades;
- downloads the release archive and unpacks it with Python's `data` filter, which blocks absolute
  paths, links out of the tree, devices and set-id bits, and refuses an archive that would
  unpack to more than 64 MB;
- requires the release's `VERSION` file to match the tag, every Python file to compile, and every
  file its `install.sh` lists for installation to be present;
- runs that release's `service/install.sh install`, which restarts `rog-fand` (and starts the old
  service again if the install fails part-way).

The panel then restarts itself on the new version (if a run started meanwhile, once it has
finished). Updates are not offered during a calibration, a USB audio fix test or change, while a
fan table is being written or another panel action runs (installing stops `rog-fand`), or when the
installed version is unknown (no `VERSION` file, so installs older than v0.2.0).

    python3 service/rog_update.py latest                  # newest release vs installed, as JSON
    python3 service/rog_update.py install v0.2.0 --dry-run  # download and verify only, no root

Releasing:

1. Set `VERSION` to the release number (`0.2.0`, without `-dev`) and merge to main.
2. Publish a GitHub release tagged `v0.2.0` on that commit.
3. Set `VERSION` on main to the next development version (`0.3.0-dev`), so checkouts installed
   from main stay older than the next release.

Release candidates follow the same steps with `VERSION` set to `0.3.0-rc1`, the tag `v0.3.0-rc1`
published as a GitHub pre-release, and `VERSION` set back to `0.3.0-dev` afterwards. The updater
never offers or installs an `-rcN` tag, so only people who install it from a checkout get it, and
the panel then shows `0.3.0-rc1`. An RC sorts after `-dev` and before `0.3.0`, so the final
release is offered over it.

**Monitor** tab: a live stall monitor (`ui/stall_monitor.py`; plays silence on the internal sound
device while on, so the internal speakers cannot play other sound; chart of stalls/s with the board
sensor temperature), the [USB audio driver fix](#usb-audio-driver-fix-playback_urb_fixup) card, and an
on-demand "Check USB drops" (root, `pkexec`, runs `root-tests/usb-drop-count.sh`).
The [mouse and audio timing check](#checking-the-shared-usb-controller) also runs on demand.

How the panel is put together:
- **One status reader** (`ui/service_watch.py`) reads `/run/rog-fand/status.json` every 2 s for the
  tray, the Overview, the curve locks, the calibration tab and the USB card. It checks the shape
  of the status but not the limits the panel uses for what it writes itself, so a service with a
  longer fan table or wider learning bands still reads fine.
- **One command runner** (`ui/commands.py`) runs every helper as a child process, never on a worker
  thread. Quit stops what can be stopped: a command still at its password dialog, or one running as
  you. A root helper that has already started its work cannot be stopped; quitting waits up to 3 s
  and then leaves it to finish (its output goes to a file, not a pipe to the panel).
- **Signals:** SIGINT, SIGTERM and SIGHUP all quit the same way as the tray's Quit.

Tests (offscreen, dry run only; none touches the fans, the fan service or a password dialog):

    python3 -B ui/test_qt_offscreen.py   # the whole window, tab by tab
    python3 -B ui/test_panel_logic.py    # curve editor rules, status reading, locks, presets, the borrowed mode
    python3 -B ui/test_contract.py       # values the panel repeats from service/rog_fand.py still match
    python3 -B ui/test_sensor_scan.py

Checked on 2026-11-16 with the web panel that came first: every button in `--dry-run`;
for real, re-applying the active fan preset, turning the Jellyfin setting on when already on, and
the "device busy" refusal of the stall test. Not yet exercised for real: the CPU cap and undo
(password dialog), a full stall-test run, switching to a different fan preset, and the launcher.

Fan-curve editor, checked on 2026-11-16 (then in the web panel): charts render for all three fans,
dragging a point moves it and updates the number boxes, typed values update the chart, "Unsaved
edits" and the crackle warning appear, "Reload from saved" restores, presets save and delete, and
Apply in `--dry-run` sends the expected asusctl commands. For real: one apply of the CPU fan's
unchanged saved curve (no change to the live curves). Not yet exercised for real: applying an
edited curve, and editing the Balanced or Quiet profile.

Changed on 2026-12-04 and checked only by the offscreen tests, not yet for real: the editor
following the saved curve, the borrowed fan mode and its recovery after a killed panel, Force stop,
quitting while a helper runs, the hardened `pkexec` commands (CPU cap as an argument), and the
locks for Off, stale status and `pending_restore`.

Native window, checked on 2026-11-16: runs on the KDE desktop from the menu entry. Offscreen self-test
`ui/test_qt_offscreen.py` passes. Real stall-monitor runs: clean readings (about 0.1 stalls/s),
aplay stopped on Stop and on window close, refusal when the internal sound device is busy, and a
clear message when aplay dies on its own. Fixed: the first one or two seconds after Start showed a
false peak (63.5/s) from the stream start-up burst; they are now dropped.
`root-tests/usb-drop-count.sh` reproduces the earlier capture's figures from the saved file
(9.47 % skipped, 84 events/s). Not yet run for real: the USB drop check (needs the password),
any fan or CPU action from the native window.

