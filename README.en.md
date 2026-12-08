# SVCR 2.0 — Multithreaded Multi-Channel DeckLink Recording Server

[한국어](README.md) | **English**

A from-scratch rewrite of `svcr2026`. It records 1080i59.94 SDI inputs (DeckLink) with one ffmpeg process per channel and provides
WebRTC preview, dBFS level meters, NAS transfer, scheduled recording, external control (HTTP/OSC), and Gang control across multiple hosts.

The web UI is in Korean. UI labels are quoted below in Korean with an English translation where helpful.

## What changed (vs. svcr2026)

| | svcr2026 | SVCR 2.0 |
|---|---|---|
| Concurrency | single asyncio event loop | **one dedicated supervisor thread per channel** (+ 2 ffmpeg pipe-reader threads, 1 transfer thread) |
| Fault isolation | blocking in one channel affects the whole loop | a stuck or crashed channel affects **only its own thread**; a supervisor recreates dead threads |
| Channel states | stream / rec+stream | **stopped / input monitor (checkbox) / recording** |
| Preview path | ffmpeg → RTSP push (if MediaMTX dies, recording dies) | ffmpeg → **UDP MPEG-TS → MediaMTX pull**. Recording continues across MediaMTX restarts (verified) |
| Codecs | XDCAM HD422 MXF | XDCAM50 MXF, XDCAM EX MP4, ProRes MOV (HQ/422/LT), ProRes MXF, MPEG-2 TS 25M (AC3 4ch ×2) |
| Transfer | binary copy / bmxtranswrap | pluggable transfer methods: binary copy (default, re-syncs MXF partitions) or bmx (bmxtranswrap rewrap) |
| Configuration | edit config.json by hand | **web settings UI** (add/remove/enable channels, DeckLink device, codec, paths, file-name rule, segments) |
| External control | internal API | **REST (OpenAPI) + one-line GET control + Tally + OSC** — for Stream Deck / ESP32 |
| sysinfo | CPU/RAM | CPU/GPU/RAM/NIC bars + overlaid time graphs, free disk space and **estimated remaining recording time** |
| Gang | separate app | `/gang` page on the same server. Shows each host's sysinfo and channel states, batch control |

## Layout

```
svcr/
  engine.py      channel thread management, supervisor (recreates dead threads), command handling
  channel.py     channel supervisor thread: state machine + watchdog + file/transfer events
  proc.py        ffmpeg process + stdout(progress)/stderr(log) reader threads, graceful stop ('q')
  ffcmd.py       ffmpeg command builder (pure functions, unit-tested)
  codecs.py      codec profiles (extension, transfer allowed, bitrate)
  transfer/      transfer methods (base interface, copy = binary copy, bmx = bmxtranswrap rewrap)
  mediamtx.py    MediaMTX path auto-registration (API) / health check
  sysinfo.py     system status (low CPU: one resident nvidia-smi process, one probe thread per disk path)
  scheduler.py   scheduled recording (one-off/weekly, crosses midnight, stops only recordings it started)
  gang.py        collects other hosts' status (one thread per host) + sends commands concurrently
  osc.py         OSC UDP server + status push
  api.py         FastAPI (sync handlers run in a thread pool; commands are only queued)
  web/           index (recording) / settings / gang pages
```

One channel:

```
            ┌─────────── channel thread (ch<N>) ───────────┐
 HTTP/OSC ─▶│ command queue → intent(record/monitor/test/  │
 scheduler  │   transfer) → reconcile → ffmpeg start/stop   │
 gang       │ watchdog: progress timeout, file growth,     │
            │   error burst, disk full → restart/stop      │
            └──────┬─────────────────────────┬─────────────┘
                   │ Popen                   │ segment opened/closed
             ffmpeg (1 process)        transfer thread (copy)
             ├─ recording file (codec)         rec_path → target_path
             └─ UDP MPEG-TS ×5 ──▶ MediaMTX ──▶ WebRTC(WHEP) → browser (preview + 8ch meters)
```

## Install / run

```bash
cd svcr2026_allnew
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.json config.json     # or start empty and add channels in the web settings page
.venv/bin/python -m svcr -c config.json
# → http://<host>:8100   (settings: /settings, Gang: /gang, API docs: /docs)
```

Requirements: Linux, Python 3.10+, ffmpeg built with DeckLink support, [MediaMTX](https://github.com/bluenviron/mediamtx) (`api: true` recommended),
(optional) NVIDIA GPU (NVENC preview).

### ffmpeg patch: NTP-synchronised record start (`patches/ffmpeg-decklink-wait_for_ntp.patch`)

The installed ffmpeg is a build whose DeckLink input has `-wait_for_ntp "HH:MM:SS.fff"` / `-wait_for_ntp_timeout <sec>`.
It drops video and audio together until the system clock (NTP/PTP) reaches that time, then captures from the frame nearest to it
(frame time is computed from the DeckLink hardware clock). For build/install/rollback see `patches/README.md` and `~/ffmpeg-backup/`.
The older `wait_for_signal` patch (removes colour bars at record start) was rolled back (kept as `patches/ffmpeg-decklink-wait_for_signal.patch`);
the NTP start wait also drops colour-bar frames before signal lock (with a start lead of 1.5 s or more).

**Settings → Recording/File name → "NTP 동기 녹화 시작" (NTP-synchronised start)** (`recording.ntp_start`, default off):
- On a REC command the start time = `now + start lead (ntp_lead_sec, default 2 s)` rounded up to `the alignment unit (ntp_align_sec, default 1 s)` (e.g. 12:00:03.000),
  and ffmpeg starts with `-wait_for_ntp 12:00:03.000 -wait_for_ntp_timeout <wait + wait limit>`.
  **NTP wait limit** (`ntp_timeout_sec`, default 3 s, 0.5–20): if no frame for that time arrives (no signal, no lock, clock jump),
  ffmpeg waits this much longer after the start time, then records anyway with a warning. ffmpeg counts from the moment the input opens, so svcr adds the remaining wait.
- All channels started by one command share the same time: REC ALL (in sequential mode `inter-channel delay × (channels-1)` is added to the lead), scheduled recording,
  and Gang (the Gang host picks the time and sends it to every host as `start_at` of `/api/v1/batch` — each host must also have the option on).
  The time is passed as epoch and each host converts it to its own timezone, so hosts may use different timezones.
- The MXF timecode and elapsed recording time are based on that time. While waiting the card shows "START … NTP 시작 HH:MM:SS.fff 대기" and the watchdog does not judge until then.
- Not applied to watchdog restarts, segment changes or the TEST signal (they start immediately). If the start time has already passed, it warns and starts at once.
- At startup the server checks whether ffmpeg supports the option (`DeckLink wait_for_ntp supported` log line) and adds it only if so. If unsupported, or
  the system clock is not NTP-synchronised (timedatectl), the settings page and the main page ("NTP 시작 ⚠") show a warning.
- Frame-accurate alignment needs genlocked inputs and host clocks within 1 ms via LAN NTP (chrony) or PTP.

### Time sync (chrony) — `/timesync` (top of the settings page, "시간 동기 (chrony)")
- **Status**: reads `chronyc tracking / sources / sourcestats` every 5 s and computes clock quality.
  Accuracy = |offset| + RMS offset + reference source std dev → excellent ≤ 0.5 ms · good ≤ 2 ms · fair ≤ 8 ms · poor, otherwise unsynchronised / local reference.
  The maximum error against UTC (root delay/2 + root dispersion) is shown separately (the error between hosts following the same source is much smaller).
- The same quality indicator appears in the **CLOCK** tile of the main page system section (click → `/timesync`), the **CLK** badge in each Gang host row, and next to the NTP start setting.
- **Clock sources**: host IP/name + iburst / prefer / minpoll / maxpoll. "테스트" (test) runs one NTP query before applying (stratum, offset, round-trip delay).
  svcr writes only two files: `<sourcedir>/svcr.sources` and `<confdir>/svcr-server.conf`. "다른 시간 소스 끄기" (disable other sources) renames other
  `*.sources` in sourcedir to `*.sources.svcr-off`, and restores them when turned off (server/pool lines in chrony.conf / conf.d are not touched).
- **NTP server role** (isolated networks): allow ranges, `local stratum N [orphan]` — this host becomes the reference clock even without upstream sources.
  The page shows whether UDP 123 is bound and open in the firewall (ufw / firewalld / nftables).
  Source changes apply with `chronyc reload sources`; server-role changes restart chrony automatically. "지금 즉시 맞추기" (step now) = `chronyc makestep` (asks first while recording).
- Writing is possible only when the server runs as root (svcr2.service). API: `GET/PUT /api/v1/timesync`, `POST /api/v1/timesync/probe`, `POST /api/v1/timesync/makestep`.

MediaMTX paths (`svcr_<channel>_v/a12/a34/a56/a78`) are registered through the API **only for channels whose ffmpeg is running**, and removed when the channel stops
(so stopped channels' UDP sources do not log `read udp …: i/o timeout` every 10 s). Health checks also use the API.
If the MediaMTX API is unavailable, put the output of `GET /api/v1/mediamtx/yaml` (all channels) into `paths:` of mediamtx.yml.

Service: `deploy/svcr2.service` (install instructions in the file header). It is tied to the old `svcr2026.service` with `Conflicts=`, so both never run at once.

## Channel states and control

- **Input monitor checkbox (입력확인)**: runs ffmpeg even when not recording to show the preview and level meters. Always shown while recording.
- **REC**: start recording. If the input monitor was on, ffmpeg is restarted in record mode (a DeckLink input can be opened by only one process, so 1–2 s gap).
- **STOP**: stop recording. If the input monitor is on, the channel returns to monitoring.
- **REC ALL / STOP ALL / monitor ALL**: run immediately without confirmation. Spacing between channels is chosen with **channel batch mode** in settings.
  `delayed` (default): channels in order, `inter-channel delay` apart (default 300 ms) → spreads the load of opening several DeckLinks.
  `synchronized`: all channels at once (same as svcr2026 `delayedsync: false`). Applies equally to Gang, OSC and HTTP batch commands.
- **File-name tag**: type into the card's input and press Enter (or "태그 적용"). It fills `{tag}` in the file-name rule and applies from the next recording (the **?** next to it explains this). Scheduled recordings use the schedule title instead.
  Special characters are made file-name safe: letters, digits, space and `- _ . ( )` are kept, anything else becomes `_` (max 80 chars).
  The "태그 일괄 적용 (#1 → 전체)" button at the top applies the content of channel #1's tag input (even if not yet applied) to all channels (empty clears all tags). Enter during Korean IME composition applies the composed value.
  A long file name scrolls horizontally in the card.
- **Take number** (Settings → Recording/File name → "Take 번호", on by default): `[N]` follows the tag in the file name — `TAG_[3]_channel_date_time` (`[3]_channel_…` without a tag, or wherever `{take}` is in the rule).
  It goes up by one each time a channel is stopped (segment changes and watchdog restarts keep it) and is shown as `TAKE [N]` before the card's tag input.
  **RESET TAKE** (recording page: left of ⚙ 설정 = all channels; Gang: left of TEST ALL = selected channels, or all) starts again from 1.
  A reset during a recording leaves the current file alone; the next recording is `[1]`. The number is kept in `state.json` across server restarts. API action: `take_reset`
- **TEST**: uses a test signal instead of DeckLink (colour bars + 1 kHz, 1080i59.94 TFF, 8ch).
- **Transfer (전송)**: copies to target_path while recording. TS / MOV / MP4 codecs (MPEG-2 TS, ProRes MOV, XDCAM EX MP4) can be transferred only with the `copy` method (bmx is MXF only).
  - While recording, transfer can only be **turned on**, not off (HTTP/OSC/Gang are refused with 409). Stop recording first.
    The card's transfer checkbox is then locked and shown as a green "전송 ON 🔒".
  - A transfer turned on after recording started must catch up with what is already recorded, so it is limited by `recording.transfer_limit_mbps` (default 300 Mbps, 0 = unlimited). The card shows "제한 300 Mbps".
  - The transfer result is cleared when the next REC starts (no leftover from the previous recording).
- After a server restart, each channel's record/monitor/TEST/transfer state is restored from `state.json`.
- Recording channels have a red border rotating clockwise (main page and Gang). The 수동/예약 (manual/scheduled) badge sits right of the "로그" (log) button.

Scheduled recording (the "예약 녹화" card on the main page):
- channel / title (file-name tag) / transfer / start–end / one-off date or weekly days / **stop only** (also stops a manual recording at the end time)
- table: click headers to sort, status (running/scheduled/done/stopped), actions (stop/resume, +10 min, delete), delete all finished
- Overlapping schedules on the same channel are refused. Back-to-back schedules (A end = B start) start a new file with B's title.
- Stopping or deleting a running schedule stops the recording it started (manual recordings are untouched).

Media browser (sVCR) — file explorer (main page, between the schedule card and the log, collapsible):
- Two panes: top = recording path (rec_path), bottom = **favourites** (display name + path, add/edit/remove, saved in server config `files.favorites`).
  Drag the middle bar to change the split and the bottom handle to change the explorer height (remembered in the browser).
- File list, new folder, move to another folder (same disk), delete (folders only when empty), rename.
- Sort: newest/oldest, name, size (folders always first). Each click on a column header (name, size, mtime) toggles ascending/descending, with ▲ (asc) / ▼ (desc) on the sorted column. Auto-refresh every 2 s.
- Keyboard (after clicking the list): ↑↓ PgUp/PgDn Home/End move, Shift+↑↓ range select, Space select, Enter open folder, Backspace parent, Delete delete, F2 rename, Ctrl+A all, Esc clear selection.
- **Filter / search** (both panes, row above the list):
  - Name filter: filters the current list as you type. All space-separated words must be present (case-insensitive); words containing `*` `?` are wildcards matched against the whole name
    (e.g. `news 0930`, `*.mxf`, `CH1_2026-11-30*`). You can also pick a kind (folders / files / recording·transferring·copying / by extension) and a period (today / 24 h / 7 days / 30 days).
    Active filter fields get an orange border, with "표시 n / 전체 m" (shown n / total m) on the right. Items hidden by the filter are removed from the selection (so hidden files are never copied or deleted).
    Moving to another folder clears the name filter but keeps kind and period.
  - **Subfolder search**: Enter or "🔍 하위 폴더 검색" → searches the current folder and all below it on the server (same conditions). Results show the relative folder next to the name, and
    copy, RDD9 conversion, download, delete, move, rename and play (drag) all work. Double-click/Enter on a result or clicking its folder jumps there with the cursor on the item.
    At most 1000 hits / 5 s ("일부만" = partial when exceeded); hidden folders and symlinked folders are skipped. Search results are not auto-refreshed ("새로고침" = search again).
  - Keyboard: `/` in the list = filter input, Enter in the filter = search, ↓ = back to list, Esc = clear filter/search (Esc in the list clears the selection if any, otherwise the filter).
- **Play**: drag a clip onto an mpv / VLC window to play it over HTTP (Range supported → seeking works). Or use "재생 URL 복사" (copy play URL) and paste.
  URL: `http://<host>:<port>/api/v1/files/raw/<absolute path>` (e.g. `mpv http://10.0.0.5:8100/api/v1/files/raw/mnt/raid0/K2/clip.mxf`)
  **Files still being recorded play open-ended**: playback does not stop at the size seen when opened but follows the recording (duration keeps growing, seeking works).
  The server sends no length (no Content-Length) and streams new data as it is written, ending the response once recording has finished and nothing has been written for 10 s.
- **Download**: select files (several allowed: Ctrl+click, Shift+↑↓, checkboxes) and "⬇ 다운로드" → downloads to this browser (one per file; folders and files being recorded are excluded).
  If the browser asks once to allow multiple downloads, allow it. Downloads are recorded in the audit log.
- **RDD9 conversion (top → bottom pane)**: select finished XDCAM HD422 MXF files (MPEG-2 422P@HL Long GOP) and "▼ RDD9 변환" → rewraps with `bmxtranswrap -t rdd9` (no re-encode)
  into the bottom pane's current folder under the same name. The button is enabled only when every selected file is a convertible MXF and bmxtranswrap exists on the server
  (decided from the picture essence coding label in the file header; the tooltip explains why when disabled). Runs one at a time in the same job list as copies (progress = output size / source size, cancellable).
  The result has a single body partition, so it opens over HTTP much faster than the ffmpeg original (a partition every ~8.5 s).
- **Copy (top → bottom pane)**: select files/folders in the top pane and "▼ 아래로 복사" (or F5), or drag into the bottom pane, to copy into its current folder.
  Copies run one at a time on the server; the "복사 작업" (copy jobs) list below the explorer shows progress, speed, time left and file count (cancellable, continues if the page is closed).
  Existing names are refused (no overwrite), files being recorded/transferred cannot be copied, and insufficient free space is refused.
  Files are written under a hidden temporary name (`.<name>.svcr-part`) and renamed when done (mtime preserved). On cancel/failure only the temp file is removed; finished files remain.
  Speed limit: Settings → Recording/File name → "Media browser 복사 속도 제한" (`files.copy_limit_mbps`, default 0 = unlimited).
- Files being written are marked, and select/move/delete/rename are blocked (playback is open-ended). Files being transferred are blocked too.
  - **● 녹화중 (recording)** (red): a file recorded by a channel on this host. Shown until the recording ends.
  - **⇣ 수신중 (receiving)** (blue, pulsing): a file written by another host/program (e.g. another host's bmxtranswrap transfer into a Samba share).
    The server remembers size and mtime each time the list is read and treats a file as receiving for `files.growing_hold_sec` seconds after its last change
    (default 10; Settings → "Media browser 기록 중 판정 유지 (초)", 2–120, applies live).
    bmxtranswrap `--gf-delay 2` writes in bursts about every 2 s and SMB updates mtime late, so the old "mtime within 2 s" rule made the mark blink on and off.
    The mark disappears this long after the transfer ends.
- **USB storage** ("💾 USB" in the bottom pane header): lists disks and partitions attached through USB, with mount / eject.
  - FAT32 (vfat) / exFAT / NTFS (kernel ntfs3, else ntfs-3g) / HFS+ / HFS are mounted **read-write** at `files.usb_mount_base` (default `/media/svcr`)`/<volume label>`
    (`rw,nosuid,nodev,noexec,noatime,umask=000`, UTF-8 file names). Mounted volumes appear in the bottom pane list as `💾 name (USB)` and can be copy / RDD9 targets.
  - Eject (⏏): sync, then unmount. Refused while a channel's rec/target path, a file being recorded, or a running copy/conversion uses the volume.
    A volume pulled out without unmounting shows as "⚠ 분리됨" (detached) and "정리" (clean up) removes it (lazy umount).
  - A read-only result is explained: journaled HFS+ (the Linux kernel cannot write it — disable journaling on macOS); NTFS left by Windows fast startup / without safe removal is refused (run chkdsk on Windows).
  - **SAN safety**: even with hundreds of block devices, only the `/sys/block` links are read to pick the disks below a USB controller (no other device is opened or probed);
    lsblk runs with just those USB disks named (5 s timeout, up to 32 USB disks · 32 partitions each). The device list is read only while the dialog is open (every 2 s),
    and mount requests are re-checked on the server: anything that is not a USB partition (SAN LUN, system disk, RAID/LVM member) is refused.
  - Without root the server mounts through `udisksctl` (udisks picks the mount point). API: `GET /api/v1/usb`, `POST /api/v1/usb/mount`, `POST /api/v1/usb/unmount`.
- Transfer, copy and conversion progress bars have a light sweep from left to right while the job runs.

Common to all pages:
- The main, settings and Gang pages show the **running backend version** (git commit hash · commit date/time) in the header. It is read from the source tree at server start,
  so you can confirm right after a restart that the latest code is live. If there were uncommitted changes at start, "수정됨" (modified, orange) is added; hovering shows the full commit, subject and server start time.
  Gang also shows each registered host's version next to its host name. API: `build` in `/api/v1/info`, `host.build` in `/api/v1/status`.
- The main page gives the system · channels · schedule · Media browser · log sections slightly different background and header colours so they are easy to tell apart.
- The host name is shown as a large badge at the top left.
- The system section shows one REC tile and one TARGET tile; when several paths are registered they cycle, and long paths scroll horizontally.

Gang page:
- The host name of the server you are viewing is shown as a large badge. The top navigation buttons are "녹화페이지" (recording page) and "설정페이지" (settings page).
- Channel cards: elapsed recording time in large type (26 px); cards are 25 % wider than before (min 238 px).
- Each host's REC PATH / TARGET PATH areas cycle through all its paths, scroll long paths, and are at most two card widths wide.
- **Live view** checkbox (batch control header, remembered in the browser): adds a preview video and 8-channel audio meters under each channel card (thin horizontal bars, left 1–4 · right 5–8,
  dBFS log scale −60–0, green/yellow/red + peak hold). Card width stays the same; only the height grows.
  Video and audio come directly from the MediaMTX on each channel's host (WHEP, the host's `whep_port`). Only monitored/recording channels appear; each channel opens 5 WebRTC connections.
- The 🎨 button cycles the theme: WHITE → DARK → PINK → BROWN → YELLOW (remembered in the browser).
- Batch target path change: browse a folder on a reference host and apply it to the selected channels (or all channels of all hosts if none selected). Hosts lacking the folder are reported as warnings.
- Batch tag: enter a tag → applied to the selected channels (or all). Tiles show the current tag (long tags scroll).
- **The channel selection is stored on the gang server and shared.** Every Gang page, OSC client and Companion uses the same selection; a change made elsewhere shows up at once with a notice.
  The badge at the top shows the command target ("선택 N채널 — 명령 대상" / "선택 없음 — 전체"), and the selection is cleared after 30 minutes without a change
  (Settings → control → Gang 선택 자동 해제, 0 = never). The `#1`, `#2` in each host header are the host numbers used in OSC `/svcr/gang/<n>/...`
  ([CONTROL_API 7.2](docs/CONTROL_API.en.md#72-shared-selection-and-osc-gang-control))
- 입력확인 (monitor) / 전송 (transfer) / TEST are one checkbox each (ALL). Mixed states show '−'; transfer is never turned off on a recording channel.
- The server does not touch paths outside rec_path and favourites. System folders (/, /etc, /usr, /proc …) cannot be added as favourites.

Settings page:
- Each item is one "name | value" row; the description appears in a balloon when you hover or click the **?** icon next to the name.
- The ? of the input format (format_code) shows the full list of formats supported by that channel's DeckLink model (`ffmpeg -list_formats`, without opening capture). The input also offers the list.
- The API docs (/docs) button is at the top of the settings page.

Log: every time recording starts, the full ffmpeg command is written to the log window. FOLLOW (auto-scroll on/off), COPY (copy the whole visible log to the clipboard), clear (screen only).
The ffmpeg log window opened with a card's "로그" button also has a "📋 복사" (copy) button (command line + last 300 lines).

The DeckLink device name is shown at the top of each recording card (struck through when the TEST signal is in use).

Folder pickers (settings, Gang target path) create and delete a test file in the chosen folder to show whether it is writable.
Gang's batch target path change is not applied if the reference host cannot write; each target host is re-checked and unwritable hosts are excluded and reported.
CPU tile: per-core usage is drawn as vertical bars over the overall usage graph (≥ 70 % orange, ≥ 90 % red).

Preview: when ffmpeg is replaced (monitor ↔ record switch or automatic restart), the browser reconnects immediately (brief black "전환 중…" screen → picture within 1–2 s).

Automatic recovery: ffmpeg exit, stalled progress, stalled file size, error bursts, **falling behind real time** (CPU shortage) → stop and restart.
- Real-time check: the server measures speed itself from encoded time (out_time) over the last 5 s. ffmpeg's `speed=` is an average since start, so it barely changes when a long recording slows down. Cards show `speed 1.00x`; when slow, red with `느림 Ns` (slow N s).
- Restart when slower than `slow_speed` (default 0.97x) for `slow_timeout_sec` (default 20 s). Not judged during the first 10 s after start and 15 s after a segment change.
- Restart wait: `restart_hold_sec` (default 3 s), doubling with each restart (3 → 6 → 12 → …), capped at `max_backoff_sec`.
- After `realtime_reset_sec` (default 60 s) of real-time running, the restart count and wait reset.
- Watchdog restarts during recording (including abnormal ffmpeg exits) are counted separately.
  - Display: a red `⚠ 재시작 N` (restart N) badge in the card header, and the card border flashes red 3 times a second.
  - Clearing: click the badge to see the last restart time and reason; "확인 (경고 해제)" (acknowledge) resets it to 0 (API `wd_reset`).
  - Unlike the wait reset above, it stays until an operator acknowledges it.
- Stopping and segment changes of long MXF recordings (10 h+) do not collide with the watchdog.
  - Finalisation (footer + header rewrite) measured 0.14–0.36 s from 1 frame up to 1.08 M frames (10 h). The index is written per body partition, so it does not grow with length.
  - On stop, the watchdog does not run while the channel thread waits for ffmpeg to exit, and SIGTERM is sent only after `graceful_stop_sec` (20 s).
  - The progress timeout around segment changes is 8 s; for 15 s after a change the thresholds are tripled.
If free space on rec_path drops below `min_free_gb`, recording stops and the channel shows ERROR (no restart).

## Codecs

| Codec | Container | Video | Audio | Transfer |
|---|---|---|---|---|
| XDCAM HD422 50 | MXF (OP1a) | MPEG-2 4:2:2 50 Mbps CBR, GOP 15 closed GOP (strict), bt709, interlaced — same parameters as svcr2026 production | PCM 24-bit ×8 mono | copy, bmx |
| XDCAM EX 35 | MP4 | MPEG-2 4:2:0 35 Mbps, interlaced | PCM 16-bit ×8 mono | copy |
| ProRes 422 HQ/422/LT | MOV | prores_ks, 10-bit 4:2:2, interlaced | PCM 24-bit ×8 mono | copy |
| ProRes 422 HQ/422/LT | MXF | prores_ks | PCM 24-bit ×8 mono | copy, bmx |
| MPEG-2 TS 25M | TS (muxrate 30M) | MPEG-2 4:2:0 25 Mbps CBR | **AC3 4ch ×2 streams = 8ch** | copy |

File-name rule (Settings → Recording/File name): `{prefix}{tag}{name}_{date}_{time}` (tokens: `{prefix} {tag} {name} {id} {host} {codec} {date} {time} {take}`).
With segmented recording, `{date}/{time}` take the new time for each segment.

Per-channel options (Settings → Channel):

| Option | Default | Description |
|---|---|---|
| Audio input depth (`audio_depth`) | 16 | Capture DeckLink audio as 16- or 32-bit. With 32-bit, 24-bit SDI audio goes into 24-bit PCM recordings losslessly. Identical result if the source has 16-bit precision |
| fMP4 / fMOV (`fragmented`) | false | MP4/MOV codecs only. When on, saves in 1 s fragments so the file is playable up to the last fragment even after an abnormal ffmpeg exit (kill -9, power loss). When off, plain MP4/MOV has the best compatibility, but the whole file is unreadable after an abnormal exit. Some editors (notably Avid) may not read fragmented files |

Known limitation: due to ffmpeg muxer behaviour, the field-order metadata of MOV/MP4 shows as `tb` and ProRes-MXF as `progressive` (the bitstream itself is TFF interlaced).

## Transfer

- The transfer method is chosen globally with `config.recording.transfer_method` (Settings → Recording → transfer method): `copy` (binary copy, default) or `bmx`.
  A change applies from the next file; transfers already running finish with their original method.
- `copy`: follows and copies the file being recorded; when a segment closes, re-copies the regions the muxer rewrote:
  the first 8 MiB of the file and, for MXF, every partition pack listed in the RIP. Finally the size is checked.
  MXF/TS/MOV/MP4 (plain and fragmented) were all verified byte-identical to the source (covered by tests).
  For MOV/MP4, ffmpeg fixes the start of the file (mdat size) and appends moov at the end on close, so the 8 MiB re-copy plus the tail copy make them identical.
- `bmx` (bmxtranswrap): bmxtranswrap follows the MXF being recorded and rewraps it as a new OP1a MXF at the target (XDCAM HD422 50, ProRes MXF).
  - Why: the ffmpeg MXF muxer writes a body partition (+ index segment) about every 8.5 s, and ffmpeg/mpv walk all of them when opening a closed MXF.
    Opening a 7-hour file (2967 partitions) over HTTP takes 2971 requests, and the server reads about 2 GB each time.
    The bmx result has 4 partitions (header, body, index, footer) and opens instantly regardless of length.
  - Command: `bmxtranswrap -t op1a --gf --gf-retries 30 --gf-delay 2 [--rt N] -o <target> <source>`.
    One process per segment (file), started 3–6 s apart (so channels don't pile up).
  - Ending: bmx exits by itself once it reads the footer ffmpeg writes on close. If ffmpeg died without a footer, it waits another 60 s (30 × 2 s) and ends with the frames so far.
  - Verification: afterwards ffprobe compares source and result durations (≤ 1 s difference). A mismatch or rc ≠ 0 is shown as an error on the card.
  - Transfer turned on during recording: `transfer_limit_mbps` is converted into a speed multiple of the source data rate and passed as `--rt` (min 1.2×).
  - The result is a new file whose bytes differ from the source (same video/audio, different MXF structure). The card's % is output size vs. source, so approximate.
  - On server shutdown: rewraps of closed files are waited for (up to 30 s).
  - At server start `bmxtranswrap -v` is run and logged: `bmxtranswrap available: bmx v1.7.31 (/usr/local/bin/bmxtranswrap)`.
    If missing or not runnable, `bmxtranswrap NOT available: …` is logged.
    If the method is `bmx` but unusable (at start, or when switching to bmx), a warning is logged and binary copy is used.
    The main page indicator then turns into a red `전송: bmx ⚠ → binary copy`, and a warning appears under the transfer method on the settings page (`transfer_warning` in `/api/v1/info`).

## Proxy encoder (`svcr/proxy.py`)

- With a channel's **proxy encoder** on (`channels[].proxy`, MXF codec channels only), for each recorded file (segment):
  ```
  <proxy.path or channel target_path>/<source name>/<source name>.mp4   low-res H.264 + AAC stereo (+ source timecode track)
  <proxy.path or channel target_path>/<source name>/00012345.jpg        cataloguing image (file name = source frame number, from 0)
  ```
- A thread follows the MXF being recorded and feeds it to a separate ffmpeg's stdin (`-f mxf -i pipe:0`); when the file closes it sends the rest and
  closes the pipe (it follows in real time, so it finishes within 1 s after the segment closes). Independent of transfer on/off.
- Cataloguing images: first frame + scene changes (`scene` > sensitivity, at least the minimum interval) + a fixed interval since the previous image.
  Frame numbers: `setpts=round(N/FRAME_RATE/TB)` turns pts into source frame numbers, and `image2 -frame_pts 1` writes them into file names.
- Settings → **프록시 인코더** (proxy encoder) section (`proxy`): output path, encoder (libx264 / h264_nvenc), resolution, bitrate, keyframe interval,
  deinterlace (yadif), audio tracks (e.g. `1,2`), fragmented MP4, image resolution, JPG quality, scene sensitivity, minimum interval, fixed interval.
- Proxy ffmpeg runs at nice 10 (recording has priority). h264_nvenc shares the NVENC session limit with previews; with no free session it falls back to libx264.
- Turned on during recording, it starts from the current file and catches up at `transfer_limit_mbps`. The card shows `PROXY 인코딩 00:12:34 · 이미지 n장` (n images).

## External control

[docs/CONTROL_API.en.md](docs/CONTROL_API.en.md) — HTTP REST / one-line GET control / Tally / OSC, with Stream Deck (Companion) and ESP32 examples.

```bash
curl http://rec1:8100/api/v1/ctl/1/rec_start
curl http://rec1:8100/api/v1/tally          # 1=REC 2=MON ...
```

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Integration tests run real ffmpeg with the TEST signal (no DeckLink/MediaMTX needed).
They cover segmented recording, byte-identical transfers, fault isolation between channels, and recreation of dead channel threads.
