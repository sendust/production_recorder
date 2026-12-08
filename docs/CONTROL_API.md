# SVCR 외부 제어 API / 프로토콜

**한국어** | [English](CONTROL_API.en.md)

## 1. 프로토콜 제안

| 용도 | 프로토콜 | 이유 |
|---|---|---|
| **기본 제어/상태 (모든 장치)** | **HTTP REST + JSON** (OpenAPI 3) | 어디서나 쓰는 표준. `/openapi.json` 으로 스키마가 자동 생성되어 문서·클라이언트 코드 생성 가능. Stream Deck(Companion *Generic HTTP*), ESP32 `HTTPClient`, curl, 다른 서버 모두 그대로 사용 |
| **버튼/택트 스위치 (저지연, 피드백)** | **OSC 1.0 over UDP** | 방송/공연 업계 사실상 표준 제어 프로토콜. Bitfocus Companion, QLab, TouchOSC 기본 지원, ESP32 용 라이브러리(CNMAT OSC) 존재. 연결 없이 패킷 하나로 동작 → MCU 에 가볍고 빠름. 구독하면 상태(tally) 를 push 받음 |
| **웹 UI / 대시보드 실시간 상태** | **Server-Sent Events** (`/api/v1/events`) | HTTP 그대로, 브라우저 기본 지원, 자동 재연결 |
| **Gang (호스트 간)** | HTTP REST (`/api/v1/status`, `/api/v1/batch`), 외부에서는 gang 서버의 `/api/v1/gang/command` 또는 OSC `/svcr/gang/...` | 같은 API 를 재사용 → 별도 프로토콜 불필요. 채널 선택은 gang 서버에 저장되어 모든 화면·OSC 가 공유 ([7.2](#72-공유-선택과-osc-gang-제어)) |

나중에 확장할 수 있는 표준 프로토콜:
- **Ember+** (Lawo, 방송 장비 제어 표준), **NMOS IS-05/IS-07** (IP 방송 연결/이벤트·tally): 방송국 통합 제어 시스템(VSM, Cerebrum 등)과 연동할 때
- **MQTT**: ESP32 다수를 브로커 하나로 묶을 때 (토픽 `svcr/<host>/ch/<id>/state`)

> 보안: 현재 인증이 없으므로 **제작 LAN 안에서만** 사용합니다. 외부망에 노출하지 마세요.

## 2. 공통 개념

- 채널 id: 화면 카드의 `#번호` (정수)
- 채널 상태(`state`): `STOPPED`, `MONITOR`(입력확인), `RECORDING`, `STARTING`, `STOPPING`, `RETRY`(자동 재시작 대기), `ERROR`
- 운영자가 바꾸는 값(intent): `record`, `monitor`(입력확인 체크박스), `test`, `transfer`
- 동작(action):

| action | 의미 |
|---|---|
| `rec_start` / `rec_stop` / `rec_toggle` | 녹화 시작/정지/토글 (`value` = 이번 녹화 파일명 태그, 선택) |
| `monitor_on` / `monitor_off` / `monitor_toggle` | 입력확인 (녹화 안 할 때도 프리뷰/레벨미터) |
| `test_on` / `test_off` / `test_toggle` | 테스트 신호 (컬러바+1 kHz). 녹화 중 변경은 다음 녹화부터 적용 |
| `transfer_on` / `transfer_off` / `transfer_toggle` | target path 전송 (TS / MOV / MP4 코덱은 전송 방식이 binary copy(`copy`)일 때만 허용, `bmx` 는 MXF 전용) |
| `set_target_path` | `value` = 새 target 절대 경로 (다음 세그먼트부터 적용) |
| `set_tag` | `value` = 기본 파일명 태그 |
| `take_reset` | take 번호를 1 로 (녹화 중이면 지금 파일은 그대로, 다음 녹화부터 1). STOP 할 때마다 1 씩 증가 |
| `wd_reset` | 워치독 재시작 경고 해제 (누적 재시작 횟수 0, 카드 깜빡임 멈춤) |

제어 명령은 모두 서버 로그에 보낸 쪽 IP 와 함께 남습니다. 거부된 명령도 사유와 함께 남습니다.
예: `ch1 rec_start (http, client 10.0.0.21)`, `ch1 transfer_off refused (http, client 10.0.0.21): …`.
OSC 는 `osc:<ip>`, gang 은 원격 서버 로그에 `gang:<host>/<브라우저 IP>` (OSC gang 명령은 `gang:<host>/osc:<ip>`) 로 남습니다.
gang 서버 로그에는 `gang rec_start -> {...} (client ...)` 와 선택 변경 `gang selection add ... by <ip> -> N selected` 가 남습니다.

`transfer_off`(와 전송을 끄는 `transfer_toggle`)은 그 채널이 녹화 중이면 409 로 거부됩니다. 녹화 중 `transfer_on` 은 허용되고, 이미 녹화된 부분은 `recording.transfer_limit_mbps` 로 속도를 제한해 복사합니다.

여러 채널에 `rec_start`, `monitor_on` 을 한꺼번에 보내면 DeckLink 초기화 부하를 나누려고 `control.batch_stagger_ms` (기본 300 ms) 간격으로 순서대로 시작합니다.

## 3. HTTP

인터랙티브 문서는 `http://<host>:8100/docs` 에 있습니다.

### 3.1 단순 제어 (Stream Deck / ESP32 / 브라우저 북마크)

```
GET|POST /api/v1/ctl/<target>/<action>[?value=...]
  target = 채널 id | "1,3,4" | all
  응답 text/plain:  "OK rec_start 1\n"   또는   "ERR <message>\n" (HTTP 4xx)
```

```bash
curl http://rec1:8100/api/v1/ctl/1/rec_start
curl "http://rec1:8100/api/v1/ctl/1/rec_start?value=NEWS9"
curl http://rec1:8100/api/v1/ctl/all/rec_stop
curl http://rec1:8100/api/v1/ctl/2/monitor_toggle
```

### 3.2 Tally (MCU 용 최소 상태)

```
GET /api/v1/tally            ->  text/plain   "1=REC\n2=MON\n3=STOP\n"
GET /api/v1/tally?format=json -> {"1":"REC","2":"MON","3":"STOP"}
값: REC | MON | STOP | WAIT(시작/정지/재시도 중) | ERR
```

### 3.3 JSON API

| method | path | body | 설명 |
|---|---|---|---|
| GET | `/api/v1/info` | | 호스트 이름, 버전, `build`(실행 중인 백엔드 git commit/날짜, 수정 여부, 서버 시작 시각), NVENC, MediaMTX, bmx, OSC 포트 |
| GET | `/api/v1/status` | | 간단한 호스트+채널 상태 (gang 이 사용) |
| GET | `/api/v1/channels` | | 채널 전체 상세 상태 |
| GET | `/api/v1/channels/{id}` | | 채널 하나 |
| POST | `/api/v1/channels/{id}/{action}` | `{"value": ...}` (선택) | 채널 하나 제어 |
| GET | `/api/v1/gang/selection` | | Gang 공유 선택 `{"keys": ["<host>\|<ch>", ...], "by", "ts", "timeout_min", "expires_at"}` → [7.2](#72-공유-선택과-osc-gang-제어) |
| POST | `/api/v1/gang/selection` | `{"op": "set\|add\|remove\|toggle\|clear", "keys": ["<host>\|<ch>"]}` | 공유 선택 변경 (SSE `gang_sel` 로 모든 화면에 반영) |
| POST | `/api/v1/gang/command` | `{"action": "...", "value": ..., "targets": [{"host": "<gang 에 등록한 URL>", "channel": 1}, ...]}` | 여러 호스트의 채널 제어 (gang 서버를 거침). rec_start/rec_toggle 이면 모든 호스트에 같은 `start_at` 을 보냄 → [7.1](#71-여러-호스트-동시-녹화-시작-gang-start) |
| POST | `/api/v1/batch` | `{"channels": [1,2] \| "all", "action": "...", "value": ..., "start_at": 1764390003.0}` | 여러 채널 제어. `start_at`(선택, epoch 초): NTP 동기 시작 시각 — rec_start/rec_toggle 에서, 이 호스트의 NTP 시작이 켜져 있을 때 모든 채널이 이 시각의 프레임부터 녹화 (Gang 이 사용) |
| GET | `/api/v1/channels/{id}/ffmpeg-log` | | ffmpeg 명령 + 마지막 로그 |
| GET | `/api/v1/events?topics=channels,sysinfo,log,schedules,gang,gang_sel,filecopy` | | SSE 스트림 |
| GET / PUT | `/api/v1/config` | config 전체 | 설정 읽기/저장 (검증 실패 시 400) |
| GET | `/api/v1/devices/decklink` | | DeckLink 입력 목록 |
| GET/POST/PUT/DELETE | `/api/v1/schedules[/{id}]` | | 예약 녹화 |
| GET | `/api/v1/sysinfo`, `/api/v1/sysinfo/history` | | 시스템 상태 |
| GET | `/api/v1/mediamtx/yaml` | | MediaMTX API 를 못 쓸 때 쓰는 고정 경로 설정 |

### 3.4 파일 재생 / 즐겨찾기

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET/HEAD | `/api/v1/files/raw/<절대경로>` | 클립 스트리밍 (HTTP Range, 206). rec_path·즐겨찾기 안의 파일만. `?download=1` 이면 `Content-Disposition: attachment` (브라우저 다운로드, 감사 로그) |
| GET | `/api/v1/files/search?path=<폴더>&q=<단어들>&type=dir\|file\|active&ext=mxf&since=<epoch>&limit=1000` | 하위 폴더까지 이름 검색. `q` 는 공백으로 나눈 단어 모두 일치(대소문자 무시, `*` `?` 와일드카드). 응답은 `files/list` 와 같은 모양이고 `name` 은 `path` 기준 상대 경로, `search` 에 `count`·`truncated`(1000건 / 5초 초과)·`dirs`·`elapsed` |
| GET | `/api/v1/files/favorites` | 즐겨찾기 목록 `[{name, path, exists}]` |
| PUT | `/api/v1/files/favorites` | 목록 통째로 교체 `[{"name": "NAS", "path": "/mnt/nas"}]` |
| GET | `/api/v1/devices/decklink/formats?device=<이름>` | DeckLink 모델이 지원하는 입력 포맷 |
| POST | `/api/v1/files/copy` | 복사 작업 추가 `{"paths": ["/rec/a.mxf", "/rec/dir"], "dest": "/mnt/nas/x"}`. 덮어쓰기 없음(409), 녹화/전송 중 파일 거부(409), 공간 부족 507 |
| GET | `/api/v1/files/copy` | 복사 작업 목록 (진행률 `pct`, `rate_mbps`, `eta`, `files_done/files_total`, `state`: queued/copying/done/error/cancelled). SSE 토픽 `filecopy` 로도 받음 |
| POST | `/api/v1/files/rdd9` | RDD9 변환 작업 추가 `{"paths": ["/rec/a.mxf"], "dest": "/mnt/nas/x"}`: `bmxtranswrap -t rdd9` 로 다시 감싸 dest 에 같은 이름으로 저장. MPEG-2 422P@HL Long GOP MXF 만(400), bmxtranswrap 없으면 503, 같은 이름 409. 복사와 같은 작업 목록(`kind: "rdd9"`) |
| POST | `/api/v1/files/copy/<id>/cancel` | 복사 / 변환 취소 (진행 중이던 파일만 지움) |
| POST | `/api/v1/files/copy/clear` | 끝난 작업 목록 지우기 |
| GET | `/api/v1/usb[?force=true]` | USB 디스크/파티션 목록 (`devices[].parts[]`: `dev`, `fs`, `label`, `size`, `mounted`, `mountpoint`, `ro`, `supported`, `reason`), 언마운트 없이 뽑힌 마운트 `stale`. USB 로 연결된 장치만 조사 |
| POST | `/api/v1/usb/mount` | `{"dev": "/dev/sdb1"}` → `<files.usb_mount_base>/<볼륨 이름>` 에 읽기/쓰기 마운트 (FAT32/exFAT/NTFS/HFS+/HFS). USB 파티션이 아니면 404, 이미 마운트 409. 응답 `mountpoint`, `ro`, `warning` |
| POST | `/api/v1/usb/unmount` | `{"mountpoint": "/media/svcr/CARD"}` → sync 후 언마운트. 채널 경로·녹화·복사 작업이 쓰고 있으면 409 |

파일 작업(폴더 만들기·이름 바꾸기·이동·삭제·복사 추가/완료/실패/취소·목록 지우기·즐겨찾기 변경)은 모두 감사 로그로 남습니다. 각 줄에 대상 경로와 요청한 클라이언트 IP 가 들어가고, 거부된 요청은 사유와 함께 WARNING 으로 남습니다.
예: `files: delete /mnt/raid0/a.mxf (client 10.0.0.21)`, `copy #3 done: … -> /mnt/nas (client 10.0.0.21)`.
재생(`files/raw`) 요청은 플레이어가 구간마다 요청을 보내므로 기록하지 않습니다(`?download=1` 다운로드만 기록).

**녹화 중인 파일 (open end)**: 아직 기록 중인 파일(채널의 현재 파일, 또는 `files.growing_hold_sec`(기본 10초) 안에 바뀜)은 열 때의 크기에서 끝나지 않게 보냅니다.

| 요청 | 응답 |
|---|---|
| Range 없음 / `bytes=0-` | `200`, Content-Length 없음, `Accept-Ranges: bytes`. 녹화가 늘어나는 만큼 계속 보내고, 녹화가 끝나고 10초 동안 더 쓰이지 않으면 끝 |
| `bytes=N-` (N>0, 구간 탐색) | `206`, `Content-Range: bytes N-(2^50-1)/2^50`. 전체 크기 자리에 `*` 를 쓰면 ffmpeg(mpv)가 크기 0 으로 읽고 바로 멈추므로 큰 값을 씀. 본문은 마찬가지로 녹화가 끝나면 끝 |
| `bytes=N-M` (닫힌 구간) | 지금 파일 기준 일반 206 |
| HEAD | `200`, Content-Length 없음 |

mpv 로 확인: 열 때 1.5초 분량이던 파일이 녹화를 따라 끝까지 재생되고, `duration` 이 계속 늘어나며, 앞/뒤 탐색도 됩니다.

## 4. OSC (UDP, 기본 포트 9000)

| 주소 | 인자 | 동작 |
|---|---|---|
| `/svcr/ch/<id>/rec` | `i 1` 시작 / `i 0` 정지 / 인자 없음 = 토글, `s` = 파일 태그(선택) | 녹화 |
| `/svcr/ch/<id>/stop` | | 녹화 정지 |
| `/svcr/ch/<id>/monitor` | `i 1/0` 또는 없음(토글) | 입력확인 |
| `/svcr/ch/<id>/test` | `i 1/0` 또는 없음 | TEST |
| `/svcr/ch/<id>/transfer` | `i 1/0` 또는 없음 | 전송 |
| `/svcr/all/rec`, `/svcr/all/monitor` | `i 1/0` | 전체 채널 |
| `/svcr/all/stop` | | 전체 정지 |
| `/svcr/status` | | 보낸 쪽 IP:포트로 전체 상태 응답 |
| `/svcr/subscribe` | `i <port>` (선택, 기본: 보낸 포트) | 10분 동안 상태 변화 push (계속 받으려면 주기적으로 다시 보냄) |

> **인자 타입 주의:** 시작/정지 값은 **정수(`i`)** 로 보내야 합니다. 문자열 `"1"` 은 파일 태그로 해석되고 값이 없는
> 것으로 처리되어 **토글** 이 됩니다 (녹화 중에 보내면 정지되고, 파일명 앞에 `1_` 이 붙음).
> Companion 에서는 *Send string* 이 아니라 *Send integer* 를 쓰세요.

상태(feedback) 메시지:

```
/svcr/ch/<id>/state     s  REC|MON|STOP|WAIT|ERR
/svcr/ch/<id>/rec       i  0|1
/svcr/ch/<id>/monitor   i  0|1
/svcr/ch/<id>/test      i  0|1
/svcr/ch/<id>/transfer  i  0|1
/svcr/ch/<id>/time      s  HH:MM:SS (녹화 시간)
/svcr/ch/<id>/name      s  채널 이름
```

여러 호스트를 한꺼번에 제어하는 `/svcr/gang/...` 주소는 [7.2](#72-공유-선택과-osc-gang-제어) 에 있습니다.

## 5. Stream Deck (Bitfocus Companion)

**OSC (권장, 버튼 색과 녹화 시간까지 표시)** — *Generic: OSC* 모듈 기준

1. **Connection** (Connections → *Generic: OSC* 추가)

   | 항목 | 값 |
   |---|---|
   | Target Hostname or IP | 녹화 서버 |
   | Target Port | `9000` |
   | Protocol | UDP |
   | **Listen for Feedback** | 켜기 |
   | **Source Port** | 예: `12321` (받는 포트이자 보내는 포트) |

2. **구독 Trigger**: 이벤트 *Time interval 30초* + *Startup* → action *Send message without arguments*,
   path `/svcr/subscribe`. 인자가 없으면 svcr 가 보낸 포트(= Source Port)로 상태를 보냅니다. 구독 직후 모든 채널의
   현재 상태를 한 번 받고, 이후에는 바뀐 값만 받습니다 (녹화 중 `/svcr/ch/<id>/time` 은 매초). 구독은 10분 뒤 끝나므로
   주기적으로 다시 보내야 합니다.
3. **녹화 버튼**: action *Send integer* → path `/svcr/ch/1/rec`, value `1` (정지 버튼은 `0`).
   *Send string* 으로 `"1"` 을 보내면 토글이 됩니다 ([4장](#4-osc-udp-기본-포트-9000) 참고).
4. **버튼 색**: feedback *Listen for OSC messages (String)* → path `/svcr/ch/1/state`, value `REC`, `=` → 빨간 배경.
   (`WAIT` / `ERR` 도 같은 방식으로 색을 줄 수 있음)
5. **녹화 시간(타임코드) 표시**: 버튼의 **Local variables** 에 feedback *OSC message value* 추가 →
   path `/svcr/ch/1/time`, Argument Index `0`, 이름 예: `tc` → 버튼 Text `CH1\n$(local:tc)`.
   녹화 중에는 `00:12:34`, 아니면 `--:--:--`. 채널 이름은 `/svcr/ch/1/name` 으로 같은 방법으로 표시할 수 있습니다.

- 버튼 Local variables 는 Companion 4.x 기능입니다. 3.x 의 `$(osc:latest_received_args)` 는 **마지막으로 받은 메시지
  하나** 의 값이라 여러 메시지가 섞여 타임코드 표시에 쓸 수 없습니다.
- 호스트가 여러 대면 호스트마다 Connection 을 만들고 Source Port 를 다르게 줍니다 (`12321`, `12322` …). 각 버튼의
  feedback / local variable 은 해당 호스트의 Connection 것을 고릅니다.
- 여러 호스트를 같은 프레임에서 시작하는 버튼은 [7.1](#71-여러-호스트-동시-녹화-시작-gang-start) 참고.

**HTTP (간단)**
- Connections → *Generic: HTTP* → 버튼 action *GET* → `http://rec1:8100/api/v1/ctl/1/rec_toggle`

## 6. ESP32 예제 (Arduino)

### HTTP — 버튼 하나로 REC 토글 + tally LED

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

### OSC — 연결 없이 UDP 패킷 하나 (CNMAT OSC 라이브러리)

```cpp
#include <WiFiUdp.h>
#include <OSCMessage.h>
WiFiUDP udp;
void rec(int ch, int on) {
  OSCMessage m(("/svcr/ch/" + String(ch) + "/rec").c_str()); m.add((int32_t)on);
  udp.beginPacket("192.168.0.10", 9000); m.send(udp); udp.endPacket(); m.empty();
}
```

## 7. Gang 제어

Gang 페이지(`/gang`)가 있는 서버가 등록된 각 호스트에 `GET /api/v1/status` 를 1초마다 보냅니다(호스트마다 스레드 하나).
명령은 호스트별로 `POST /api/v1/batch` 한 번씩, 모든 호스트에 동시에 보냅니다. 그래서 다른 제어 프로그램도 같은 API 로 gang 기능을 만들 수 있습니다.

```bash
# 두 호스트의 1,2번 채널 target path 일괄 변경
for h in rec1 rec2; do
  curl -s -XPOST http://$h:8100/api/v1/batch -H 'Content-Type: application/json' \
       -d '{"channels":[1,2],"action":"set_target_path","value":"/mnt/nas/2026-11-26"}'
done
```

### 7.1 여러 호스트 동시 녹화 시작 (gang start)

여러 호스트의 채널을 **같은 프레임** 에서 시작하려면 gang 서버(Gang 페이지에 호스트를 등록한 서버)의
`POST /api/v1/gang/command` 를 부릅니다. gang 서버가 NTP 시작 시각을 **하나** 정해 모든 호스트의
`/api/v1/batch` 에 `start_at` 으로 함께 보내므로, 각 호스트가 따로 시각을 계산할 때 생길 수 있는 1초
(`ntp_align_sec`) 어긋남이 없습니다.

- 조건: 모든 호스트에서 *설정 → 녹화 → NTP 동기 녹화 시작* 이 켜져 있고, 시계가 NTP 로 맞춰져 있어야 합니다
  (꺼져 있으면 `start_at` 없이 즉시 시작).
- `host` 는 Gang 페이지에 등록한 URL 과 **글자까지 같아야** 합니다 (`GET /api/v1/gang` 의 `config.hosts[].id`).
  등록되지 않은 host 는 조용히 무시됩니다.
- 채널을 추가/삭제하면 targets 목록도 고쳐야 합니다.

```bash
# rec1 이 gang 서버. rec1 의 1~5번, rec2 의 1~2번 채널을 같은 프레임에서 시작
curl -s -XPOST http://rec1:8100/api/v1/gang/command -H 'Content-Type: application/json' -d '{
  "action": "rec_start",
  "targets": [
    {"host": "http://rec1:8100", "channel": 1}, {"host": "http://rec1:8100", "channel": 2},
    {"host": "http://rec1:8100", "channel": 3}, {"host": "http://rec1:8100", "channel": 4},
    {"host": "http://rec1:8100", "channel": 5},
    {"host": "http://rec2:8100", "channel": 1}, {"host": "http://rec2:8100", "channel": 2}]}'
# 정지: 같은 요청에서 "action": "rec_stop"
```

응답은 호스트마다 `{"host", "ok", "result": {"results": [...]}}` 입니다. 확인은 로그로 합니다.

```
gang 서버:   svcr.gang: gang rec_start -> {...} (client ...) NTP start 11:45:14.000
각 호스트:   svcr.ch1: [이름] NTP start: recording begins on the frame at 11:45:14.000 (in 2.83s)
```

**Bitfocus Companion 버튼으로 등록**

1. Connections → *Generic: HTTP Requests* 추가 → Base URL = `http://rec1:8100` (gang 서버)
2. REC 버튼 Press action: *POST* → URL `/api/v1/gang/command`, Header `Content-Type: application/json`,
   Body = 위 JSON (`"action": "rec_start"`)
3. STOP 버튼: 같은 POST, Body 의 action 만 `"rec_stop"`
4. 버튼 색(tally): 호스트마다 *Generic: OSC* 연결을 만들고 `/svcr/subscribe` 를 30초마다 보내 `/svcr/ch/<id>/state`
   피드백을 받습니다 ([5장](#5-stream-deck-bitfocus-companion)).

**대안 — 호스트마다 OSC:** 한 버튼에 호스트별 *Generic: OSC* action 을 넣고 각각 `/svcr/all/rec` (integer `1`)
을 보내도 됩니다. 이때는 각 호스트가 시작 시각을 따로 정하므로, 두 패킷이 정각(`ntp_align_sec`) 경계를 사이에 두고
도착하면 호스트끼리 1초 어긋날 수 있습니다. 프레임 단위로 맞춰야 하면 위의 gang command 를 쓰세요.

### 7.2 공유 선택과 OSC gang 제어

**공유 선택.** Gang 화면의 채널 선택은 브라우저가 아니라 **gang 서버에 저장** 됩니다 (`gang_sel.json`, 재시작 후에도 유지).
모든 Gang 화면, OSC, Companion 이 같은 선택을 보고 씁니다.

- 다른 곳에서 선택이 바뀌면 바로 반영되고 "Gang 선택이 다른 곳에서 바뀌었습니다 (IP)" 알림이 뜹니다.
- 상단 배지: 선택이 있으면 **"선택 N채널 — 명령 대상"**, 없으면 "선택 없음 — 일괄 적용 대상: 전체 N채널".
- **자동 해제:** *설정 → 제어 → Gang 선택 자동 해제 (분)* 동안 선택이 바뀌지 않으면 해제됩니다 (기본 30, 0 = 해제 안 함).
  잊고 둔 선택 때문에 "전체" 로 생각한 명령이 일부 채널에만 가는 것을 막기 위함입니다.
- 클릭 하나가 채널 하나의 add / remove 로 저장되므로, 두 사람이 동시에 눌러도 서로 덮어쓰지 않습니다.
- 녹화 시작 / 정지 버튼은 선택한 채널에만 동작합니다. 입력확인 / 전송 / TEST ALL, RESET TAKE, 태그, target path 는
  선택이 없으면 전체 채널에 적용됩니다.

**OSC gang 주소** — gang 서버(호스트를 등록한 서버)의 OSC 포트로 보냅니다. `<h>` 는 Gang 화면의 **호스트 번호**
(등록 순서, 1부터. 호스트 머리글의 `#1`, `#2` 배지).

| 주소 | 대상 |
|---|---|
| `/svcr/gang/<verb>` | 등록된 모든 호스트의 전체 채널 |
| `/svcr/gang/sel/<verb>` | 공유 선택 (선택이 없으면 **아무것도 하지 않음**) |
| `/svcr/gang/<h>/<verb>` | 호스트 `<h>` 의 전체 채널 |
| `/svcr/gang/<h>/ch/<id>/<verb>` | 호스트 `<h>` 의 채널 `<id>` |

| verb | 인자 | 동작 |
|---|---|---|
| `rec` | `i 1` 시작 / `i 0` 정지 / 없음 = 토글 (채널 하나일 때만), `s` = 파일 태그 | 녹화. 시작은 모든 호스트가 같은 NTP 시각 → 같은 프레임 |
| `stop` | | 녹화 정지 |
| `monitor`, `test`, `transfer` | `i 1/0` (토글은 채널 하나일 때만) | 입력확인 / TEST / 전송. `transfer 0` 은 녹화 중인 채널을 건너뜀, `transfer 1` 은 전송 가능한 채널만 |
| `take_reset` | | take 번호 → 1 |

선택 바꾸기:

| 주소 | 인자 | 동작 |
|---|---|---|
| `/svcr/gang/sel/clear` | | 선택 해제 |
| `/svcr/gang/<h>/sel` | `i 1/0` 또는 없음(토글) | 호스트 `<h>` 의 전체 채널 선택 / 해제 |
| `/svcr/gang/<h>/ch/<id>/sel` | `i 1/0` 또는 없음(토글) | 채널 하나 선택 / 해제 |

상태(feedback) — `/svcr/subscribe` 한 번으로 기존 메시지와 함께 받습니다:

```
/svcr/gang/state              s  REC (모두 녹화) | PART (일부) | STOP (없음)   — 온라인 호스트의 전체 채널 기준
/svcr/gang/rec_count          i  녹화 중인 채널 수
/svcr/gang/ch_count           i  전체 채널 수 (온라인 호스트)
/svcr/gang/sel/count          i  선택한 채널 수
/svcr/gang/sel/state          s  REC | PART | STOP   — 선택한 채널 기준
/svcr/gang/<h>/online         i  0|1
/svcr/gang/<h>/label          s  호스트 이름
/svcr/gang/<h>/ch/<id>/state  s  REC|MON|STOP|WAIT|ERR, 호스트 오프라인이면 OFF
/svcr/gang/<h>/ch/<id>/rec    i  0|1
/svcr/gang/<h>/ch/<id>/time   s  HH:MM:SS (녹화 시간)
/svcr/gang/<h>/ch/<id>/name   s  채널 이름
/svcr/gang/<h>/ch/<id>/sel    i  0|1 (선택 여부)
```

**Companion 예** (gang 서버에 *Generic: OSC* 연결 하나, [5장](#5-stream-deck-bitfocus-companion) 설정과 같음):

- 전체 녹화 버튼: *Send integer* `/svcr/gang/rec` `1`, 색 = *Listen for OSC messages (String)* `/svcr/gang/state` = `REC`
- 채널 지정(arm) 버튼: *Send message without arguments* `/svcr/gang/2/ch/1/sel`, 색 = *Listen for OSC messages (Integer)* `/svcr/gang/2/ch/1/sel` = `1`
- 지정 채널 녹화 버튼: *Send integer* `/svcr/gang/sel/rec` `1`, 텍스트 = local variable (*OSC message value* `/svcr/gang/sel/count`) 로 "REC N채널"
- 채널 녹화 시간: local variable *OSC message value* `/svcr/gang/2/ch/1/time`

OSC gang 명령은 HTTP 응답을 기다리지 않고 바로 다음 패킷을 받습니다. 실패(오프라인 호스트, 거부된 채널)는 gang 서버 로그에
`OSC gang ...` 경고로 남습니다.
