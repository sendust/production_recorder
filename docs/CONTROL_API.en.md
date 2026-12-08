# SVCR External Control API / Protocols

[한국어](CONTROL_API.md) | **English**

## 1. Protocols

| Use | Protocol | Why |
|---|---|---|
| **Basic control/status (all devices)** | **HTTP REST + JSON** (OpenAPI 3) | The universal standard. The schema is generated automatically at `/openapi.json`, so docs and client code can be generated. Works as-is from Stream Deck (Companion *Generic HTTP*), ESP32 `HTTPClient`, curl and other servers |
| **Buttons/tact switches (low latency, feedback)** | **OSC 1.0 over UDP** | The de-facto control protocol in broadcast/live events. Supported natively by Bitfocus Companion, QLab and TouchOSC; ESP32 library available (CNMAT OSC). Connectionless, one packet per action → light and fast on an MCU. Subscribers get state (tally) pushed |
| **Web UI / dashboard live status** | **Server-Sent Events** (`/api/v1/events`) | Plain HTTP, native browser support, automatic reconnect |
| **Gang (between hosts)** | HTTP REST (`/api/v1/status`, `/api/v1/batch`); from outside: `/api/v1/gang/command` or OSC `/svcr/gang/...` on the gang server | Reuses the same API → no separate protocol needed. The channel selection is stored on the gang server and shared by every page and OSC ([7.2](#72-shared-selection-and-osc-gang-control)) |

Standard protocols that could be added later:
- **Ember+** (Lawo, broadcast equipment control standard), **NMOS IS-05/IS-07** (IP broadcast connection/events·tally): for integration with broadcast control systems (VSM, Cerebrum, etc.)
- **MQTT**: to tie many ESP32s together through one broker (topic `svcr/<host>/ch/<id>/state`)

> Security: there is currently no authentication, so use it **only inside the production LAN**. Do not expose it to outside networks.

## 2. Common concepts

- Channel id: the `#number` on the card (integer)
- Channel `state`: `STOPPED`, `MONITOR` (input monitor), `RECORDING`, `STARTING`, `STOPPING`, `RETRY` (waiting for automatic restart), `ERROR`
- Operator-set values (intent): `record`, `monitor` (input monitor checkbox), `test`, `transfer`
- Actions:

| action | Meaning |
|---|---|
| `rec_start` / `rec_stop` / `rec_toggle` | start/stop/toggle recording (`value` = file-name tag for this recording, optional) |
| `monitor_on` / `monitor_off` / `monitor_toggle` | input monitor (preview/level meters even when not recording) |
| `test_on` / `test_off` / `test_toggle` | test signal (colour bars + 1 kHz). A change during recording applies from the next recording |
| `transfer_on` / `transfer_off` / `transfer_toggle` | transfer to target path (TS / MOV / MP4 codecs only with the binary copy (`copy`) method; `bmx` is MXF only) |
| `set_target_path` | `value` = new absolute target path (applies from the next segment) |
| `set_tag` | `value` = default file-name tag. Made file-name safe: letters, digits, space and `- _ . ( )` are kept, anything else becomes `_` (max 80 chars). The result's `value` holds the stored tag |
| `take_reset` | take number back to 1 (during a recording the current file keeps its number; the next recording is 1). It goes up by one on every stop |
| `wd_reset` | clear the watchdog restart warning (restart count to 0, card flashing stops) |

Every control command is logged on the server with the sender's IP. Refused commands are logged with the reason.
E.g. `ch1 rec_start (http, client 10.0.0.21)`, `ch1 transfer_off refused (http, client 10.0.0.21): …`.
OSC appears as `osc:<ip>`; gang appears in the remote server's log as `gang:<host>/<browser IP>` (OSC gang commands: `gang:<host>/osc:<ip>`).
The gang server logs `gang rec_start -> {...} (client ...)` and selection changes as `gang selection add ... by <ip> -> N selected`.

`transfer_off` (and a `transfer_toggle` that would turn transfer off) is refused with 409 while that channel is recording. `transfer_on` during recording is allowed; the already-recorded part is copied at the rate limited by `recording.transfer_limit_mbps`.

When `rec_start` or `monitor_on` is sent to several channels at once, the `control.batch_mode` setting decides the spacing:
`delayed` (default) starts them in order `control.batch_stagger_ms` (default 300 ms) apart to spread the DeckLink initialisation load; `synchronized` starts them all at once.

## 3. HTTP

Interactive documentation is at `http://<host>:8100/docs`.

### 3.1 Simple control (Stream Deck / ESP32 / browser bookmark)

```
GET|POST /api/v1/ctl/<target>/<action>[?value=...]
  target = channel id | "1,3,4" | all
  response text/plain:  "OK rec_start 1\n"   or   "ERR <message>\n" (HTTP 4xx)
```

```bash
curl http://rec1:8100/api/v1/ctl/1/rec_start
curl "http://rec1:8100/api/v1/ctl/1/rec_start?value=NEWS9"
curl http://rec1:8100/api/v1/ctl/all/rec_stop
curl http://rec1:8100/api/v1/ctl/2/monitor_toggle
```

### 3.2 Tally (minimal state for MCUs)

```
GET /api/v1/tally             ->  text/plain   "1=REC\n2=MON\n3=STOP\n"
GET /api/v1/tally?format=json -> {"1":"REC","2":"MON","3":"STOP"}
values: REC | MON | STOP | WAIT (starting/stopping/retrying) | ERR
```

### 3.3 JSON API

| method | path | body | Description |
|---|---|---|---|
| GET | `/api/v1/info` | | host name, version, `build` (running backend git commit/date, modified flag, server start time), NVENC, MediaMTX, bmx, OSC port |
| GET | `/api/v1/status` | | compact host + channel status (used by gang) |
| GET | `/api/v1/channels` | | detailed status of all channels |
| GET | `/api/v1/channels/{id}` | | one channel |
| POST | `/api/v1/channels/{id}/{action}` | `{"value": ...}` (optional) | control one channel |
| GET | `/api/v1/gang/selection` | | shared Gang selection `{"keys": ["<host>\|<ch>", ...], "by", "ts", "timeout_min", "expires_at"}` → [7.2](#72-shared-selection-and-osc-gang-control) |
| POST | `/api/v1/gang/selection` | `{"op": "set\|add\|remove\|toggle\|clear", "keys": ["<host>\|<ch>"]}` | change the shared selection (pushed to every page via SSE `gang_sel`) |
| POST | `/api/v1/gang/command` | `{"action": "...", "value": ..., "targets": [{"host": "<URL registered in gang>", "channel": 1}, ...]}` | control channels on several hosts (through the gang server). For rec_start/rec_toggle every host gets the same `start_at` → [7.1](#71-starting-recording-on-several-hosts-at-once-gang-start) |
| POST | `/api/v1/batch` | `{"channels": [1,2] \| "all", "action": "...", "value": ..., "start_at": 1764390003.0}` | control several channels. `start_at` (optional, epoch seconds): NTP-synchronised start time — for rec_start/rec_toggle, when NTP start is enabled on this host, every channel records from the frame at this time (used by Gang) |
| GET | `/api/v1/channels/{id}/ffmpeg-log` | | ffmpeg command + recent log |
| GET | `/api/v1/events?topics=channels,sysinfo,log,schedules,gang,gang_sel,filecopy` | | SSE stream |
| GET / PUT | `/api/v1/config` | full config | read/save settings (400 on validation failure) |
| GET | `/api/v1/devices/decklink` | | DeckLink input list |
| GET/POST/PUT/DELETE | `/api/v1/schedules[/{id}]` | | scheduled recordings |
| GET | `/api/v1/sysinfo`, `/api/v1/sysinfo/history` | | system status |
| GET | `/api/v1/mediamtx/yaml` | | static path configuration for when the MediaMTX API is unavailable |
| GET / PUT | `/api/v1/timesync` | | chrony status / clock source and NTP server role settings (writes need the server to run as root) |
| POST | `/api/v1/timesync/probe`, `/api/v1/timesync/makestep` | | one test NTP query to a source / step the clock now |

### 3.4 File playback / favourites

| method | path | Description |
|---|---|---|
| GET/HEAD | `/api/v1/files/raw/<absolute path>` | clip streaming (HTTP Range, 206). Only files inside rec_path or favourites. With `?download=1`, `Content-Disposition: attachment` (browser download, audit-logged) |
| GET | `/api/v1/files/search?path=<folder>&q=<words>&type=dir\|file\|active&ext=mxf&since=<epoch>&limit=1000` | name search including subfolders. `q`: all space-separated words must match (case-insensitive, `*` `?` wildcards). The response has the same shape as `files/list`, with `name` relative to `path`, and `search` holding `count`, `truncated` (over 1000 hits / 5 s), `dirs`, `elapsed` |
| GET | `/api/v1/files/favorites` | favourites `[{name, path, exists}]` |
| PUT | `/api/v1/files/favorites` | replace the whole list `[{"name": "NAS", "path": "/mnt/nas"}]` |
| GET | `/api/v1/devices/decklink/formats?device=<name>` | input formats supported by the DeckLink model |
| POST | `/api/v1/files/copy` | add a copy job `{"paths": ["/rec/a.mxf", "/rec/dir"], "dest": "/mnt/nas/x"}`. No overwrite (409), files being recorded/transferred refused (409), insufficient space 507 |
| GET | `/api/v1/files/copy` | copy jobs (progress `pct`, `rate_mbps`, `eta`, `files_done/files_total`, `state`: queued/copying/done/error/cancelled). Also via SSE topic `filecopy` |
| POST | `/api/v1/files/rdd9` | add an RDD9 conversion job `{"paths": ["/rec/a.mxf"], "dest": "/mnt/nas/x"}`: rewraps with `bmxtranswrap -t rdd9` and saves under the same name in dest. MPEG-2 422P@HL Long GOP MXF only (400), 503 without bmxtranswrap, 409 on an existing name. Shares the copy job list (`kind: "rdd9"`) |
| POST | `/api/v1/files/copy/<id>/cancel` | cancel a copy / conversion (only the file in progress is removed) |
| POST | `/api/v1/files/copy/clear` | clear finished jobs |
| GET | `/api/v1/usb[?force=true]` | USB disks/partitions (`devices[].parts[]`: `dev`, `fs`, `label`, `size`, `mounted`, `mountpoint`, `ro`, `supported`, `reason`) and `stale` mounts whose device was pulled out. Only devices attached through USB are examined |
| POST | `/api/v1/usb/mount` | `{"dev": "/dev/sdb1"}` → mounted read-write at `<files.usb_mount_base>/<volume label>` (FAT32/exFAT/NTFS/HFS+/HFS). 404 if not a USB partition, 409 if already mounted. Response `mountpoint`, `ro`, `warning` |
| POST | `/api/v1/usb/unmount` | `{"mountpoint": "/media/svcr/CARD"}` → sync, then unmount. 409 while a channel path, a recording or a copy job uses it |

All file operations (mkdir, rename, move, delete, copy added/done/failed/cancelled, list cleared, favourites changed) are written to the audit log. Each line contains the target path and the requesting client IP; refused requests are logged as WARNING with the reason.
E.g. `files: delete /mnt/raid0/a.mxf (client 10.0.0.21)`, `copy #3 done: … -> /mnt/nas (client 10.0.0.21)`.
Playback (`files/raw`) requests are not logged because players send one request per range (only `?download=1` downloads are logged).

File list entries carry `rec_local` (recorded by a channel on this host), `incoming` (written by another host/program) and `recording` (either).

**Files still being written (open end)**: a file still being written (a channel's current file, or one that changed within `files.growing_hold_sec`, default 10 s) is not cut off at the size seen when opened.

| Request | Response |
|---|---|
| no Range / `bytes=0-` | `200`, no Content-Length, `Accept-Ranges: bytes`. Keeps sending as the recording grows; ends once recording has finished and nothing has been written for 10 s |
| `bytes=N-` (N>0, seeking) | `206`, `Content-Range: bytes N-(2^50-1)/2^50`. A large value is used for the total because with `*` ffmpeg (mpv) reads the size as 0 and stops at once. The body likewise ends when the recording ends |
| `bytes=N-M` (closed range) | normal 206 against the current file |
| HEAD | `200`, no Content-Length |

Verified with mpv: a file that held 1.5 s when opened plays along with the recording to the end, `duration` keeps growing, and seeking backward/forward works.

## 4. OSC (UDP, default port 9000)

| Address | Arguments | Action |
|---|---|---|
| `/svcr/ch/<id>/rec` | `i 1` start / `i 0` stop / no argument = toggle, `s` = file tag (optional) | recording |
| `/svcr/ch/<id>/stop` | | stop recording |
| `/svcr/ch/<id>/monitor` | `i 1/0` or none (toggle) | input monitor |
| `/svcr/ch/<id>/test` | `i 1/0` or none | TEST |
| `/svcr/ch/<id>/transfer` | `i 1/0` or none | transfer |
| `/svcr/all/rec`, `/svcr/all/monitor` | `i 1/0` | all channels (toggle without an argument is refused for `all`) |
| `/svcr/all/stop` | | stop all |
| `/svcr/status` | | full status replied to the sender's IP:port |
| `/svcr/subscribe` | `i <port>` (optional, default: sending port) | push state changes for 10 minutes (re-send periodically to keep receiving) |

> **Argument type:** send the start/stop value as an **integer (`i`)**. A string `"1"` is taken as the file tag and
> counts as no value, so the message becomes a **toggle** (it stops a running recording, and the file name gets a `1_` prefix).
> In Companion use *Send integer*, not *Send string*.

Status (feedback) messages:

```
/svcr/ch/<id>/state     s  REC|MON|STOP|WAIT|ERR
/svcr/ch/<id>/rec       i  0|1
/svcr/ch/<id>/monitor   i  0|1
/svcr/ch/<id>/test      i  0|1
/svcr/ch/<id>/transfer  i  0|1
/svcr/ch/<id>/time      s  HH:MM:SS (recording time)
/svcr/ch/<id>/name      s  channel name
```

The `/svcr/gang/...` addresses that control several hosts at once are in [7.2](#72-shared-selection-and-osc-gang-control).

## 5. Stream Deck (Bitfocus Companion)

**OSC (recommended; button colour and recording time too)** — based on the *Generic: OSC* module

1. **Connection** (Connections → add *Generic: OSC*)

   | field | value |
   |---|---|
   | Target Hostname or IP | recording server |
   | Target Port | `9000` |
   | Protocol | UDP |
   | **Listen for Feedback** | on |
   | **Source Port** | e.g. `12321` (the port it listens on and sends from) |

2. **Subscribe trigger**: events *Time interval 30 s* + *Startup* → action *Send message without arguments*,
   path `/svcr/subscribe`. Without an argument svcr replies to the sending port (= Source Port). Right after
   subscribing you get the current state of every channel once, then only changes (`/svcr/ch/<id>/time` every second
   while recording). A subscription ends after 10 minutes, so keep re-sending it.
3. **Record button**: action *Send integer* → path `/svcr/ch/1/rec`, value `1` (`0` for a stop button).
   *Send string* with `"1"` becomes a toggle (see [section 4](#4-osc-udp-default-port-9000)).
4. **Button colour**: feedback *Listen for OSC messages (String)* → path `/svcr/ch/1/state`, value `REC`, `=` → red
   background (`WAIT` / `ERR` can be coloured the same way).
5. **Recording time (timecode) on the button**: in the button's **Local variables** add the feedback *OSC message value*
   → path `/svcr/ch/1/time`, Argument Index `0`, name e.g. `tc` → button text `CH1\n$(local:tc)`.
   Shows `00:12:34` while recording, `--:--:--` otherwise. The channel name (`/svcr/ch/1/name`) works the same way.

- Button local variables are a Companion 4.x feature. In 3.x, `$(osc:latest_received_args)` holds only the **last
  message received**, so the messages get mixed up and it cannot be used for the timecode.
- With several hosts, add one connection per host with different Source Ports (`12321`, `12322`, …) and pick that
  host's connection in each button's feedback / local variable.
- For a button that starts several hosts on the same frame see [7.1](#71-starting-recording-on-several-hosts-at-once-gang-start).

**HTTP (simple)**
- Connections → *Generic: HTTP* → button action *GET* → `http://rec1:8100/api/v1/ctl/1/rec_toggle`

## 6. ESP32 examples (Arduino)

### HTTP — one button toggles REC + tally LED

```cpp
#include <WiFi.h>
#include <HTTPClient.h>
const char* HOST = "http://192.168.0.10:8100";
const int BTN = 0, LED = 2, CH = 1;

void setup() { pinMode(BTN, INPUT_PULLUP); pinMode(LED, OUTPUT);
  WiFi.begin("ssid", "pass"); while (WiFi.status() != WL_CONNECTED) delay(200); }

String get(String path) { HTTPClient h; h.begin(String(HOST) + path); h.setTimeout(1500);
  int c = h.GET(); String r = c > 0 ? h.getString() : ""; h.end(); return r; }

void loop() {
  static uint32_t t = 0; static bool last = HIGH;
  bool b = digitalRead(BTN);
  if (last == HIGH && b == LOW) get("/api/v1/ctl/" + String(CH) + "/rec_toggle");
  last = b;
  if (millis() - t > 500) { t = millis();                       // tally: "1=REC\n2=MON\n"
    String s = get("/api/v1/tally");
    digitalWrite(LED, s.indexOf(String(CH) + "=REC") >= 0); }
  delay(10);
}
```

### OSC — one connectionless UDP packet (CNMAT OSC library)

```cpp
#include <WiFiUdp.h>
#include <OSCMessage.h>
WiFiUDP udp;
void rec(int ch, int on) {
  OSCMessage m(("/svcr/ch/" + String(ch) + "/rec").c_str()); m.add((int32_t)on);
  udp.beginPacket("192.168.0.10", 9000); m.send(udp); udp.endPacket(); m.empty();
}
```

## 7. Gang control

The server hosting the Gang page (`/gang`) sends `GET /api/v1/status` to each registered host every second (one thread per host).
Commands are sent as one `POST /api/v1/batch` per host, to all hosts at the same time. Any other control program can therefore build gang control on the same API.

```bash
# change target path of channels 1 and 2 on two hosts
for h in rec1 rec2; do
  curl -s -XPOST http://$h:8100/api/v1/batch -H 'Content-Type: application/json' \
       -d '{"channels":[1,2],"action":"set_target_path","value":"/mnt/nas/2026-11-26"}'
done
```

### 7.1 Starting recording on several hosts at once (gang start)

To start channels on several hosts **on the same frame**, call `POST /api/v1/gang/command` on the gang server
(the server whose Gang page has the hosts registered). The gang server picks **one** NTP start time and sends it
as `start_at` with the `/api/v1/batch` call to every host, so the hosts cannot end up one `ntp_align_sec` (1 s)
apart, which can happen when each host computes the time on its own.

- Requirements: *Settings → 녹화 (Recording) → NTP 동기 녹화 시작 (NTP synchronised start)* is on on every host and the clocks are NTP-synced
  (when it is off, recording starts immediately without `start_at`).
- `host` must match the URL registered on the Gang page **exactly** (`config.hosts[].id` in `GET /api/v1/gang`).
  Unknown hosts are silently ignored.
- When channels are added or removed, update the targets list.

```bash
# rec1 is the gang server. Start channels 1-5 on rec1 and 1-2 on rec2 on the same frame
curl -s -XPOST http://rec1:8100/api/v1/gang/command -H 'Content-Type: application/json' -d '{
  "action": "rec_start",
  "targets": [
    {"host": "http://rec1:8100", "channel": 1}, {"host": "http://rec1:8100", "channel": 2},
    {"host": "http://rec1:8100", "channel": 3}, {"host": "http://rec1:8100", "channel": 4},
    {"host": "http://rec1:8100", "channel": 5},
    {"host": "http://rec2:8100", "channel": 1}, {"host": "http://rec2:8100", "channel": 2}]}'
# stop: the same request with "action": "rec_stop"
```

The response has one `{"host", "ok", "result": {"results": [...]}}` per host. Check the logs:

```
gang server: svcr.gang: gang rec_start -> {...} (client ...) NTP start 11:45:14.000
each host:   svcr.ch1: [name] NTP start: recording begins on the frame at 11:45:14.000 (in 2.83s)
```

**As a Bitfocus Companion button**

1. Connections → add *Generic: HTTP Requests* → Base URL = `http://rec1:8100` (the gang server)
2. REC button press action: *POST* → URL `/api/v1/gang/command`, header `Content-Type: application/json`,
   body = the JSON above (`"action": "rec_start"`)
3. STOP button: the same POST with `"action": "rec_stop"` in the body
4. Button colour (tally): add one *Generic: OSC* connection per host, send `/svcr/subscribe` every 30 s and use the
   `/svcr/ch/<id>/state` feedback ([section 5](#5-stream-deck-bitfocus-companion)).

**Alternative — OSC per host:** one button can carry one *Generic: OSC* action per host, each sending `/svcr/all/rec`
(integer `1`). Each host then picks its own start time, so if the two packets land on either side of an
`ntp_align_sec` boundary the hosts start 1 s apart. Use the gang command above when the start must be frame-accurate.

### 7.2 Shared selection and OSC gang control

**Shared selection.** The channel selection of the Gang page is stored **on the gang server**, not in the browser
(`gang_sel.json`, kept across restarts). Every Gang page, OSC client and Companion sees and uses the same selection.

- A change made elsewhere shows up at once with the notice "Gang 선택이 다른 곳에서 바뀌었습니다 (IP)".
- Badge at the top: **"선택 N채널 — 명령 대상"** (N channels selected — command target) or "선택 없음 — 일괄 적용 대상: 전체 N채널" (nothing selected — batch target: all N channels).
- **Auto clear:** the selection is cleared when it has not changed for *Settings → 제어 (control) → Gang 선택 자동 해제 (분)*
  minutes (default 30, 0 = never), so a forgotten selection cannot silently narrow a command meant for "all".
- Each click is stored as one add / remove, so two operators clicking at the same time do not overwrite each other.
- The REC start / stop buttons act only on the selected channels. 입력확인 / 전송 / TEST ALL, RESET TAKE, tag and
  target path apply to every channel when nothing is selected.

**OSC gang addresses** — send them to the OSC port of the gang server (the server with the hosts registered). `<h>` is
the **host number** on the Gang page (registration order, from 1; the `#1`, `#2` badge in each host header).

| address | target |
|---|---|
| `/svcr/gang/<verb>` | every channel of every registered host |
| `/svcr/gang/sel/<verb>` | the shared selection (**nothing happens** when nothing is selected) |
| `/svcr/gang/<h>/<verb>` | every channel of host `<h>` |
| `/svcr/gang/<h>/ch/<id>/<verb>` | channel `<id>` of host `<h>` |

| verb | argument | action |
|---|---|---|
| `rec` | `i 1` start / `i 0` stop / none = toggle (one channel only), `s` = file tag | record. A start uses one NTP time for every host → same frame |
| `stop` | | stop recording |
| `monitor`, `test`, `transfer` | `i 1/0` (toggle only for one channel) | input monitor / TEST / transfer. `transfer 0` skips recording channels, `transfer 1` only channels that allow transfer |
| `take_reset` | | take number → 1 |

Changing the selection:

| address | argument | action |
|---|---|---|
| `/svcr/gang/sel/clear` | | clear the selection |
| `/svcr/gang/<h>/sel` | `i 1/0` or none (toggle) | select / deselect every channel of host `<h>` |
| `/svcr/gang/<h>/ch/<id>/sel` | `i 1/0` or none (toggle) | select / deselect one channel |

Feedback — a single `/svcr/subscribe` delivers these along with the per-host messages:

```
/svcr/gang/state              s  REC (all recording) | PART (some) | STOP (none)   — all channels of online hosts
/svcr/gang/rec_count          i  channels recording
/svcr/gang/ch_count           i  channels (online hosts)
/svcr/gang/sel/count          i  selected channels
/svcr/gang/sel/state          s  REC | PART | STOP   — selected channels
/svcr/gang/<h>/online         i  0|1
/svcr/gang/<h>/label          s  host name
/svcr/gang/<h>/ch/<id>/state  s  REC|MON|STOP|WAIT|ERR, OFF when the host is offline
/svcr/gang/<h>/ch/<id>/rec    i  0|1
/svcr/gang/<h>/ch/<id>/time   s  HH:MM:SS (recording time)
/svcr/gang/<h>/ch/<id>/name   s  channel name
/svcr/gang/<h>/ch/<id>/sel    i  0|1 (selected)
```

**Companion examples** (one *Generic: OSC* connection to the gang server, set up as in [section 5](#5-stream-deck-bitfocus-companion)):

- Record-all button: *Send integer* `/svcr/gang/rec` `1`, colour = *Listen for OSC messages (String)* `/svcr/gang/state` = `REC`
- Arm button for a channel: *Send message without arguments* `/svcr/gang/2/ch/1/sel`, colour = *Listen for OSC messages (Integer)* `/svcr/gang/2/ch/1/sel` = `1`
- Record-armed button: *Send integer* `/svcr/gang/sel/rec` `1`, text = local variable (*OSC message value* `/svcr/gang/sel/count`) as "REC N ch"
- Channel recording time: local variable *OSC message value* `/svcr/gang/2/ch/1/time`

OSC gang commands do not wait for the HTTP replies; the next packet is read at once. Failures (offline host, refused
channel) are logged on the gang server as `OSC gang ...` warnings.
