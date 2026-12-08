# SVCR 2.0 — 멀티스레드 다채널 DeckLink 녹화 서버

**한국어** | [English](README.en.md)

`svcr2026` 를 처음부터 다시 만든 버전입니다. 1080i59.94 SDI 입력(DeckLink)을 채널마다 ffmpeg 하나로 녹화하고,
WebRTC 프리뷰, dBFS 레벨미터, NAS 전송, 예약 녹화, 외부 제어(HTTP/OSC), 여러 호스트를 묶는 Gang 제어를 제공합니다.

## 무엇이 바뀌었나 (svcr2026 대비)

| | svcr2026 | SVCR 2.0 |
|---|---|---|
| 동시성 | asyncio 단일 이벤트 루프 | **채널마다 전용 감시 스레드** (+ ffmpeg 파이프 읽기 스레드 2개, 전송 스레드 1개) |
| 장애 격리 | 한 채널의 블로킹이 루프 전체에 영향 | 한 채널이 멈추거나 죽어도 **그 스레드만** 영향. 죽은 스레드는 supervisor 가 다시 띄움 |
| 채널 상태 | stream / rec+stream | **정지 / 입력확인(체크박스) / 녹화** |
| 프리뷰 경로 | ffmpeg → RTSP push (MediaMTX 가 죽으면 녹화도 죽음) | ffmpeg → **UDP MPEG-TS → MediaMTX pull**. MediaMTX 가 재시작돼도 녹화는 계속됨 (실측 확인) |
| 코덱 | XDCAM HD422 MXF | XDCAM50 MXF, XDCAM EX MP4, ProRes MOV(HQ/422/LT), ProRes MXF, MPEG-2 TS 25M(AC3 4ch ×2) |
| 전송 | 바이너리 복사 / bmxtranswrap | 전송 방식을 끼워 넣는 구조. binary copy(기본, MXF partition 재동기화)와 bmx(bmxtranswrap 재포장) 중 선택 |
| 설정 | config.json 직접 수정 | **웹 설정 UI** (채널 추가/삭제/사용, DeckLink 선택, 코덱, 경로, 파일명 규칙, 세그먼트) |
| 외부 제어 | 내부 API | **REST(OpenAPI) + 단순 GET 제어 + Tally + OSC** — Stream Deck/ESP32 용 |
| sysinfo | CPU/RAM | CPU/GPU/RAM/NIC 막대+시간 그래프(겹쳐 그리기), 디스크 남은 공간과 **남은 녹화 시간 추산** |
| Gang | 별도 앱 | 같은 서버의 `/gang` 페이지. 각 호스트 sysinfo 와 채널 상태 표시, 일괄 제어 |

## 구조

```
svcr/
  engine.py      채널 스레드 관리, supervisor(죽은 스레드 재생성), 제어 명령 처리
  channel.py     채널 감시 스레드: 상태 머신 + 워치독 + 파일/전송 이벤트
  proc.py        ffmpeg 프로세스 + stdout(progress)/stderr(log) 읽기 스레드, 정상 종료('q')
  ffcmd.py       ffmpeg 명령 생성 (순수 함수, 테스트 대상)
  codecs.py      코덱 프로파일 (확장자, 전송 허용 여부, 비트레이트)
  transfer/      전송 방식 (base 인터페이스, copy = binary copy, bmx = bmxtranswrap 재포장)
  mediamtx.py    MediaMTX 경로 자동 등록 (API) / 연결 확인
  sysinfo.py     시스템 상태 (CPU 를 적게 쓰도록: nvidia-smi 상주 프로세스 하나, 디스크는 경로마다 probe 스레드)
  scheduler.py   예약 녹화 (1회/매주, 자정 넘김 지원, 자기가 시작한 녹화만 정지)
  gang.py        다른 호스트 상태 수집(호스트마다 스레드) + 명령 동시 전송
  osc.py         OSC UDP 서버 + 상태 push
  api.py         FastAPI (동기 핸들러 → 스레드풀에서 실행, 명령은 큐에 넣기만 함)
  web/           index(녹화) / settings(설정) / gang 페이지
```

채널 한 개의 동작:

```
            ┌─────────── channel thread (ch<N>) ───────────┐
 HTTP/OSC ─▶│ command queue → intent(record/monitor/test/  │
 scheduler  │   transfer) → reconcile → ffmpeg start/stop   │
 gang       │ watchdog: progress timeout, file growth,     │
            │   error burst, disk full → 재시작/정지        │
            └──────┬─────────────────────────┬─────────────┘
                   │ Popen                   │ segment opened/closed
             ffmpeg (1 process)        transfer thread (copy)
             ├─ 녹화 파일 (codec)              rec_path → target_path
             └─ UDP MPEG-TS ×5 ──▶ MediaMTX ──▶ WebRTC(WHEP) → 브라우저 (프리뷰 + 8ch 미터)
```

## 설치 / 실행

```bash
cd svcr2026_allnew
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.json config.json     # 또는 빈 상태로 시작해서 웹 설정 화면에서 채널 추가
.venv/bin/python -m svcr -c config.json
# → http://<host>:8100   (설정: /settings, Gang: /gang, API 문서: /docs)
```

필요한 것: Linux, Python 3.10+, DeckLink 지원 ffmpeg, [MediaMTX](https://github.com/bluenviron/mediamtx) (API 사용 `api: true` 권장),
(선택) NVIDIA GPU(프리뷰 NVENC).

### ffmpeg 패치: NTP 동기 녹화 시작 (`patches/ffmpeg-decklink-wait_for_ntp.patch`)

현재 설치된 ffmpeg 은 DeckLink 입력에 `-wait_for_ntp "HH:MM:SS.fff"` / `-wait_for_ntp_timeout <초>` 옵션이 있는 빌드입니다.
시스템 시계(NTP/PTP)가 그 시각에 이를 때까지 영상·소리를 함께 버리다가 그 시각에 가장 가까운 프레임부터 캡처합니다
(프레임 시각은 DeckLink 하드웨어 시계로 계산). 빌드·설치·되돌리기는 `decklink-wait-for-ntp` skill 문서와 `~/ffmpeg-backup/` 참고.
예전 `wait_for_signal` 패치(녹화 시작 컬러바 제거)는 되돌렸고(`patches/ffmpeg-decklink-wait_for_signal.patch` 보관),
NTP 시작 대기가 신호 lock 전의 컬러바 프레임도 함께 버립니다(시작 여유 1.5초 이상일 때).

**설정 → 녹화/파일명 → "NTP 동기 녹화 시작"** (`recording.ntp_start`, 기본 꺼짐):
- REC 명령을 받으면 시작 시각 = `지금 + 시작 여유(ntp_lead_sec, 기본 2초)` 를 `시각 단위(ntp_align_sec, 기본 1초)` 로 올림 (예: 12:00:03.000)
  을 정하고 `-wait_for_ntp 12:00:03.000 -wait_for_ntp_timeout <대기 + 대기 한도>` 로 ffmpeg 을 시작합니다.
  **NTP 대기 한도**(`ntp_timeout_sec`, 기본 3초, 0.5~20): 시작 시각이 지나도 그 시각의 프레임이 오지 않으면(신호 없음, lock 안 됨, 시계 점프)
  시작 시각 이후 이만큼 더 기다린 뒤 경고와 함께 그냥 녹화합니다. ffmpeg 값은 입력을 연 순간부터 세므로 svcr 가 남은 대기 시간을 더해 넘깁니다.
- 한 번의 명령으로 시작하는 채널은 모두 같은 시각을 씁니다: REC ALL(순차 모드면 `채널 간 지연 × (채널 수-1)` 을 여유에 더함), 예약 녹화,
  Gang(Gang 호스트가 정한 시각을 `/api/v1/batch` 의 `start_at` 으로 모든 호스트에 보냄 — 각 호스트도 이 옵션이 켜져 있어야 적용).
  시각은 epoch 로 전달하고 각 호스트가 자기 시간대로 바꾸므로 호스트 시간대가 달라도 됩니다.
- MXF 타임코드와 녹화 경과 시간도 그 시각 기준. 기다리는 동안 카드는 "START … NTP 시작 HH:MM:SS.fff 대기", 워치독은 그 시각까지 판정하지 않음.
- 워치독 재시작·세그먼트 전환·TEST 신호에는 적용하지 않음(바로 시작). 시작 시각이 이미 지났으면 경고 후 바로 시작.
- 서버 시작 시 ffmpeg 이 옵션을 지원하는지 확인(`DeckLink wait_for_ntp supported` 로그)해서 지원할 때만 붙입니다. 지원하지 않거나
  시스템 시계가 NTP 동기화되지 않았으면(timedatectl) 설정 화면과 메인 화면 "NTP 시작 ⚠" 표시로 경고합니다.
- 프레임 단위로 맞추려면 입력이 genlock 되어 있고 호스트 시계가 LAN NTP(chrony) 또는 PTP 로 1 ms 이내로 맞아야 합니다.

### 시간 동기 (chrony) — `/timesync` (설정 화면 상단 "시간 동기 (chrony)")
- **상태**: `chronyc tracking / sources / sourcestats` 를 5초마다 읽어 시계 품질을 계산합니다.
  정밀도 = |offset| + RMS offset + 기준 소스 std dev → 우수 ≤ 0.5 ms · 양호 ≤ 2 ms · 보통 ≤ 8 ms · 불량, 그 밖에 미동기 / 로컬 기준.
  UTC 기준 최대 오차(root delay/2 + root dispersion)는 따로 표시합니다(같은 소스를 따르는 호스트끼리의 오차는 이보다 훨씬 작음).
- 같은 품질 표시가 메인 화면 시스템 구역의 **CLOCK** 타일(클릭 → `/timesync`), Gang 화면 호스트 줄의 **CLK** 배지, NTP 시작 설정 옆에 나옵니다.
- **clock source 설정**: 호스트 IP/이름 + iburst / prefer / minpoll / maxpoll. "테스트" 는 적용 전에 NTP 질의 1회(stratum·offset·왕복 지연).
  svcr 는 `<sourcedir>/svcr.sources` 와 `<confdir>/svcr-server.conf` 두 파일만 씁니다. "다른 시간 소스 끄기" 는 sourcedir 의 다른
  `*.sources` 를 `*.sources.svcr-off` 로 바꿔 끄고, 끄면 되돌립니다(chrony.conf / conf.d 안의 server·pool 줄은 건드리지 않음).
- **NTP 서버 역할**(격리 환경): allow 대역, `local stratum N [orphan]` — 상위 소스가 없어도 이 호스트가 기준 시계가 됩니다.
  소스 변경은 `chronyc reload sources`, 서버 역할 변경은 chrony 재시작으로 적용. "지금 즉시 맞추기" = `chronyc makestep` (녹화 중이면 확인 후).
- 쓰기는 root 로 실행 중인 서버(svcr2.service)에서만 가능합니다. API: `GET/PUT /api/v1/timesync`, `POST /api/v1/timesync/probe`, `POST /api/v1/timesync/makestep`.

MediaMTX 경로(`svcr_<채널>_v/a12/a34/a56/a78`)는 API 로 **ffmpeg 이 돌고 있는 채널만** 등록하고, 채널이 멈추면 지웁니다
(멈춘 채널의 UDP 소스가 10초마다 `read udp …: i/o timeout` 을 찍지 않도록). 연결 확인도 API 호출로 합니다.
MediaMTX API 를 쓸 수 없으면 `GET /api/v1/mediamtx/yaml` 결과(모든 채널)를 mediamtx.yml 의 `paths:` 에 넣으면 됩니다.

서비스 등록: `deploy/svcr2.service` (설치 방법은 파일 머리말). 기존 `svcr2026.service` 와 `Conflicts=` 로 묶여 있어 동시에 실행되지 않음.

## 채널 상태와 제어

- **입력확인 체크박스**: 녹화하지 않을 때도 ffmpeg 을 띄워 프리뷰와 레벨미터를 보여줍니다. 녹화 중에는 항상 보입니다.
- **REC**: 녹화 시작. 입력확인 중이었다면 ffmpeg 을 녹화 모드로 다시 시작합니다(DeckLink 는 한 프로세스만 열 수 있으므로 1~2초 끊김).
- **STOP**: 녹화를 정지합니다. 입력확인이 켜져 있으면 입력확인 상태로 돌아갑니다.
- **REC ALL / STOP ALL / 입력확인 ALL**: 확인 없이 바로 실행. 채널 사이 간격은 설정의 **채널 일괄동작**으로 고릅니다.
  `delayed`(기본): 채널마다 `채널 간 지연`(기본 300 ms) 간격으로 순서대로 → 여러 DeckLink 를 동시에 열 때의 부하 분산.
  `synchronized`: 모든 채널이 동시에 (svcr2026 의 `delayedsync: false` 와 같음). Gang·OSC·HTTP 일괄 명령에도 똑같이 적용됩니다.
- **파일명 태그**: 카드의 입력칸에 쓰고 Enter(또는 "태그 적용"). 파일명 규칙의 `{tag}` 자리에 들어가며 다음 녹화부터 적용됩니다. 예약 녹화는 예약 제목이 우선합니다.
  상단의 "태그 일괄 적용 (#1 → 전체)" 버튼은 #1 채널 카드의 태그 입력칸 내용(적용 전이라도 입력된 값)을 모든 채널에 적용합니다(비어 있으면 모든 채널 태그 삭제). 한글 입력 중 Enter 도 조합이 끝난 값으로 적용됩니다.
- **Take 번호** (설정 → 녹화/파일명 → "Take 번호", 기본 켜짐): 파일명의 태그 뒤에 `[N]` 이 붙습니다 — `태그_[3]_채널_날짜_시각` (태그가 없으면 `[3]_채널_…`, 규칙에 `{take}` 를 넣으면 그 자리).
  채널마다 STOP 할 때마다 1 씩 늘고(세그먼트 전환·워치독 재시작은 그대로), 카드의 태그 칸 앞에 `TAKE [N]` 으로 표시됩니다.
  **RESET TAKE** 버튼(녹화 화면: ⚙ 설정 왼쪽 = 모든 채널, Gang: TEST ALL 왼쪽 = 선택한 채널 또는 전체)으로 1 부터 다시 시작합니다.
  녹화 중에 RESET 하면 지금 파일은 그대로 두고 다음 녹화가 `[1]` 입니다. 번호는 `state.json` 에 저장되어 서버를 재시작해도 이어집니다. API 동작: `take_reset`
- **TEST**: DeckLink 대신 테스트 신호를 씁니다(컬러바 + 1 kHz, 1080i59.94 TFF, 8ch).
- **전송**: 녹화하면서 target_path 로 복사합니다. TS / MOV / MP4 코덱(MPEG-2 TS, ProRes MOV, XDCAM EX MP4)은 전송 방식이 `copy`(binary copy)일 때만 전송할 수 있습니다(bmx 는 MXF 전용).
  - 녹화 중에는 전송을 **켤 수만** 있고 끌 수는 없습니다(HTTP/OSC/Gang 도 409 로 거부). 녹화를 멈춘 뒤 끄세요.
    이때 카드의 전송 체크박스는 잠기고 초록색 "전송 ON 🔒" 으로 표시됩니다.
  - 녹화가 시작된 뒤에 켠 전송은 이미 녹화된 부분을 따라잡아야 하므로 `recording.transfer_limit_mbps`(기본 300 Mbps, 0 = 제한 없음)로 속도를 제한합니다. 카드에 "제한 300 Mbps" 로 표시됩니다.
  - 전송 결과 표시는 다음 REC 를 시작할 때 지워집니다(이전 녹화의 결과가 남지 않음).
- 서버를 재시작해도 각 채널의 녹화/입력확인/TEST/전송 상태가 `state.json` 에서 그대로 복구됩니다.

예약 녹화 (메인 화면의 "예약 녹화" 카드):
- 채널 / 타이틀(파일명 태그) / 전송 / 시작·종료 / 1회 날짜 또는 반복 요일 / **정지 전용**(종료 시각에 수동 녹화도 정지)
- 표: 열 제목을 눌러 정렬, 상태(진행중/예약됨/완료/중지됨), 동작(중지·재개, +10분, 삭제), 완료된 예약 모두 삭제
- 같은 채널의 시간이 겹치는 예약은 거부합니다. 연속된 예약(A 종료 = B 시작)은 B 타이틀로 새 파일을 시작합니다.
- 진행 중인 예약을 중지하거나 삭제하면, 그 예약이 시작한 녹화도 정지합니다(수동 녹화는 건드리지 않음).

Media browser (sVCR) — 파일 탐색기 (메인 화면, 예약 카드와 로그 사이, 접기/펼치기):
- 위/아래 두 창: 위 = 녹화 경로(rec_path), 아래 = **즐겨찾기**(표시 이름 + 경로, 추가/편집/제거, 서버 config `files.favorites` 에 저장).
  가운데 막대를 끌어 위/아래 비율, 맨 아래 손잡이를 끌어 탐색기 전체 높이를 바꿉니다(브라우저에 기억)
- 파일 목록, 폴더 만들기, 다른 폴더로 이동(같은 디스크 안), 삭제(폴더는 비어 있을 때만), 이름 바꾸기
- 정렬: 최근/오래된 순, 이름, 크기 (폴더가 항상 위). 열 제목(이름·크기·수정 시각)을 누를 때마다 오름/내림이 바뀌고, 정렬 중인 열에 ▲(오름) / ▼(내림)가 표시됩니다. 2초마다 자동 갱신
- 키보드(목록을 클릭한 뒤): ↑↓ PgUp/PgDn Home/End 이동, Shift+↑↓ 범위 선택, Space 선택, Enter 폴더 열기, Backspace 상위 폴더, Delete 삭제, F2 이름 바꾸기, Ctrl+A 전체, Esc 선택 해제
- **필터 / 검색** (두 창 모두, 목록 위 줄):
  - 이름 필터: 입력하는 대로 지금 목록을 거릅니다. 공백으로 나눈 단어가 모두 들어 있어야 하고(대소문자 무시), `*` `?` 가 들어간 단어는 이름 전체에 맞추는 와일드카드입니다
    (예: `news 0930`, `*.mxf`, `CH1_2026-11-30*`). 종류(폴더 / 파일 / 녹화·전송·복사 중 / 확장자별)와 기간(오늘 / 24시간 / 7일 / 30일)도 고를 수 있습니다.
    필터가 걸린 칸은 주황 테두리, 오른쪽에 "표시 n / 전체 m". 필터에 가려진 항목은 선택에서 빠집니다(안 보이는 파일이 복사·삭제되지 않도록).
    다른 폴더로 가면 이름 필터는 지워지고 종류·기간은 유지됩니다.
  - **하위 폴더 검색**: Enter 또는 "🔍 하위 폴더 검색" → 지금 폴더와 그 아래 모든 폴더를 서버에서 검색합니다(같은 조건). 결과에는 이름 옆에 상대 폴더가 붙고,
    복사·RDD9 변환·다운로드·삭제·이동·이름 바꾸기·재생(끌어다 놓기)이 그대로 됩니다. 결과를 더블클릭/Enter 하거나 폴더 표시를 누르면 그 폴더로 가서 해당 항목에 커서를 둡니다.
    최대 1000건 / 5초까지만 찾고(넘으면 "일부만" 표시), 숨김 폴더와 심볼릭 링크 폴더는 들어가지 않습니다. 검색 결과는 2초 자동 갱신하지 않습니다("새로고침" = 다시 검색).
  - 키보드: 목록에서 `/` = 필터 입력, 필터 칸에서 Enter = 검색, ↓ = 목록으로, Esc = 필터/검색 해제 (목록에서 Esc 는 선택이 있으면 선택 해제, 없으면 필터 해제)
- **재생**: 클립을 mpv / VLC 창으로 끌어다 놓으면 HTTP 로 바로 재생합니다(Range 지원 → 구간 탐색 가능). "재생 URL 복사" 로 주소를 받아 붙여넣어도 됩니다.
  주소: `http://<host>:<port>/api/v1/files/raw/<절대경로>` (예: `mpv http://10.0.0.5:8100/api/v1/files/raw/mnt/raid0/K2/clip.mxf`)
  **녹화 중인 파일은 open end 로 재생**됩니다: 열 때의 크기에서 멈추지 않고, 녹화가 진행되는 만큼 계속 재생합니다(길이가 계속 늘어남, 구간 탐색 가능).
  서버가 길이를 알리지 않고(Content-Length 없음) 새로 기록되는 데이터를 이어서 보내다가, 녹화가 끝나고 10초 동안 더 쓰이지 않으면 응답을 끝냅니다.
- **다운로드**: 파일을 고르고(여러 개 가능, Ctrl+클릭·Shift+↑↓·체크박스) "⬇ 다운로드" → 이 브라우저로 내려받습니다(파일마다 하나씩, 폴더·녹화 중인 파일 제외).
  여러 개를 받을 때 브라우저가 "여러 파일 다운로드" 허용을 한 번 물으면 허용하세요. 다운로드는 감사 로그에 남습니다.
- **RDD9 변환 (위 창 → 아래 창)**: 녹화가 끝난 XDCAM HD422 MXF(MPEG-2 422P@HL Long GOP)를 골라 "▼ RDD9 변환" → `bmxtranswrap -t rdd9` 로 다시 감싸서(재인코딩 없음)
  아래 창(즐겨찾기)의 현재 폴더에 같은 이름으로 저장합니다. 버튼은 고른 파일이 모두 변환 가능한 MXF 이고 서버에 bmxtranswrap 이 있을 때만 켜집니다
  (파일 머리의 picture essence coding label 로 판단, 비활성일 때 이유를 툴팁으로 표시). 복사와 같은 작업 목록에서 하나씩 진행(진행률 = 출력 크기 / 원본 크기, 취소 가능).
  결과 파일은 본문 파티션이 하나라 HTTP 로 열 때 ffmpeg 가 만든 원본(약 8.5초마다 파티션)보다 훨씬 빨리 열립니다.
- **복사 (위 창 → 아래 창)**: 위 창에서 파일/폴더를 고르고 "▼ 아래로 복사"(또는 F5), 또는 아래 창으로 끌어다 놓으면 아래 창의 현재 폴더로 복사합니다.
  복사는 서버에서 하나씩 차례로 진행하고, 탐색기 아래 "복사 작업" 목록에 진행률·속도·남은 시간·파일 수가 표시됩니다(취소 가능, 페이지를 닫아도 계속).
  같은 이름이 있으면 덮어쓰지 않고 거부, 녹화/전송 중인 파일은 복사 불가, 여유 공간이 모자라면 거부합니다.
  복사 중인 파일은 숨김 임시 이름(`.<이름>.svcr-part`)으로 쓰고 끝나면 이름을 바꿉니다(수정 시각 유지). 취소/실패 시 임시 파일만 지우고, 이미 끝난 파일은 남습니다.
  속도 제한: 설정 → 녹화/파일명 → "Media browser 복사 속도 제한"(`files.copy_limit_mbps`, 기본 0 = 제한 없음)
- 기록 중인 파일은 표시하고 선택·이동·삭제·이름 바꾸기를 막습니다 (재생은 open end). 전송 중인 파일도 막습니다
  - **● 녹화중** (빨강): 이 호스트의 채널이 녹화하는 파일. 녹화가 끝날 때까지 계속 표시
  - **⇣ 수신중** (파랑, 깜빡임): 다른 호스트/프로그램이 쓰는 파일 (예: 다른 호스트가 samba 공유 폴더로 bmxtranswrap 전송).
    목록을 볼 때마다 크기·수정 시각을 기억해, 마지막 변화 후 `files.growing_hold_sec` 초(기본 10, 설정 → "Media browser 기록 중 판정 유지") 동안 수신중으로 봅니다.
    bmxtranswrap `--gf-delay 2` 는 약 2초마다 몰아서 쓰고 SMB 는 수정 시각이 늦게 바뀌어, 예전의 "수정 시각 2초 이내" 판정은 표시가 켜졌다 꺼졌다 했습니다.
    전송이 끝나고 이 시간이 지나면 표시가 사라집니다
- **USB 저장장치** (아래 창 머리의 "💾 USB"): USB 로 연결된 디스크와 파티션을 보여주고 마운트 / 꺼내기를 합니다.
  - FAT32(vfat) / exFAT / NTFS(커널 ntfs3, 안 되면 ntfs-3g) / HFS+ / HFS 를 **읽기/쓰기**로 `files.usb_mount_base`(기본 `/media/svcr`)`/<볼륨 이름>` 에 마운트합니다
    (`rw,nosuid,nodev,noexec,noatime,umask=000`, 파일 이름 UTF-8). 마운트된 볼륨은 아래 창 목록에 `💾 이름 (USB)` 로 나타나 복사·RDD9 변환 대상이 됩니다.
  - 꺼내기(⏏): sync 후 언마운트. 채널의 rec/target 경로, 녹화 중인 파일, 진행 중인 복사·변환이 그 볼륨을 쓰면 거부합니다.
    언마운트 없이 뽑은 볼륨은 "⚠ 분리됨" 으로 나오고 "정리" 로 지웁니다(lazy umount).
  - 읽기 전용으로 붙으면 이유를 알려줍니다: 저널링 HFS+ (리눅스 커널은 쓰기 불가 — macOS 에서 저널링 끄기), Windows 빠른 시작/안전 제거 안 한 NTFS(마운트 거부 → Windows 에서 chkdsk).
  - **SAN 대비**: 수백 개의 블록 장치가 있어도 `/sys/block` 링크만 읽어 USB 컨트롤러 아래의 디스크만 고르고(다른 장치는 열거나 조사하지 않음),
    lsblk 는 그 USB 디스크만 지정해 실행합니다(시간 제한 5초, USB 디스크 32개 · 디스크당 파티션 32개까지). 장치 목록은 창을 열었을 때만 2초마다 읽고,
    마운트 요청은 서버에서 다시 확인해 USB 파티션이 아니면(SAN LUN, 시스템 디스크, RAID/LVM 구성원) 거부합니다.
  - 서버가 root 가 아니면 `udisksctl` 로 마운트합니다(위치는 udisks 가 정함). API: `GET /api/v1/usb`, `POST /api/v1/usb/mount`, `POST /api/v1/usb/unmount`
- 전송·복사·변환 진행 막대에는 작업이 도는 동안 왼쪽에서 오른쪽으로 빛이 지나가는 효과가 있습니다.

화면 공통:
- 메인·설정·Gang 화면 머리에 **실행 중인 백엔드 버전**(git commit 해시 · 커밋 날짜/시간)을 표시합니다. 서버를 시작할 때 소스 트리에서 읽으므로,
  재시작 후 최신 코드가 반영됐는지 바로 확인할 수 있습니다. 시작 시점에 커밋되지 않은 변경이 있었으면 "수정됨"(주황)이 붙고, 마우스를 올리면 commit 전체·제목·서버 시작 시각이 보입니다.
  Gang 화면은 등록된 각 호스트의 버전도 호스트 이름 옆에 표시합니다. API: `/api/v1/info` 의 `build`, `/api/v1/status` 의 `host.build`
- 메인 화면 왼쪽 위에 호스트 이름을 큰 배지로 표시합니다.
- 메인 화면은 시스템 · 채널 · 예약 녹화 · Media browser · 로그 구역마다 배경색과 머리 줄 색을 조금씩 달리해 구역을 쉽게 구분합니다.

Gang 화면:
- 채널 카드: 녹화 경과 시간을 크게(26px), 카드 폭은 이전보다 25% 넓게(최소 238px).
- **라이브 뷰** 체크박스(일괄 제어 머리, 브라우저에 기억): 켜면 각 채널 카드 아래에 프리뷰 영상과 8채널 오디오 레벨미터(가는 가로 막대, 왼쪽 1~4 · 오른쪽 5~8,
  dBFS log 스케일 -60~0, 녹색/노랑/빨강 + 피크 홀드)를 붙입니다. 카드 폭은 그대로이고 세로로만 길어집니다.
  영상·소리는 각 채널이 있는 호스트의 MediaMTX(WHEP, 호스트의 `whep_port`)에서 바로 받습니다. 입력확인/녹화 중인 채널만 나오며, 채널마다 WebRTC 연결 5개를 엽니다.
- 서버는 rec_path 와 즐겨찾기 밖의 경로는 다루지 않습니다. 시스템 폴더(/, /etc, /usr, /proc …)는 즐겨찾기로 등록할 수 없습니다

설정 화면:
- 항목마다 "이름 | 값" 한 줄로 표시하고, 설명은 이름 옆 **?** 아이콘에 마우스를 올리거나 누르면 풍선으로 보입니다.
- 입력 포맷(format_code)의 ? 는 그 채널 DeckLink 모델이 지원하는 포맷 전체 목록을 보여줍니다(`ffmpeg -list_formats`, 캡처를 열지 않음). 입력칸에서도 목록으로 고를 수 있습니다.
- API 문서(/docs) 버튼은 설정 화면 상단에 있습니다.

Gang:
- 상단 🎨 버튼으로 화면 테마를 순환합니다: WHITE → DARK → PINK → BROWN → YELLOW (브라우저에 기억)
- target path 일괄 변경: 기준 호스트의 폴더를 탐색해서 고르면, 선택한 채널(없으면 모든 호스트의 전체 채널)에 적용합니다. 그 폴더가 없는 호스트는 경고로 알려줍니다
- 태그 일괄 적용: 태그 입력 → 선택한 채널(없으면 전체)에 적용. 타일에 현재 태그 표시 (긴 태그는 흘러가며 표시)
- **채널 선택은 gang 서버에 저장되어 공유** 됩니다. 모든 Gang 화면·OSC·Companion 이 같은 선택을 쓰고, 다른 곳에서 바뀌면 바로 반영 + 알림.
  상단 배지가 명령 대상("선택 N채널 — 명령 대상" / "선택 없음 — 전체")을 보여주고, 바뀌지 않은 채 30분이 지나면 자동 해제됩니다
  (설정 → 제어 → Gang 선택 자동 해제, 0 = 해제 안 함). 호스트 머리의 `#1`, `#2` 는 OSC `/svcr/gang/<번호>/...` 에 쓰는 호스트 번호입니다
  ([CONTROL_API 7.2](docs/CONTROL_API.md#72-공유-선택과-osc-gang-제어))
- 입력확인 / 전송 / TEST 는 체크박스 하나씩(ALL). 섞여 있으면 '−' 표시, 녹화 중인 채널은 전송을 끄지 않음

로그: 녹화가 시작될 때마다 실행한 ffmpeg 명령 전체가 로그 창에 남습니다. FOLLOW(새 로그 자동 스크롤 켬/끔), COPY(화면의 로그 전체를 클립보드로), 지우기(화면만).
채널 카드의 "로그" 버튼으로 여는 ffmpeg 로그 창에도 "📋 복사" 버튼이 있습니다(명령줄 + 최근 300줄).

녹화 카드 상단에 DeckLink 장치 이름이 표시됩니다(TEST 신호 사용 중이면 취소선).

폴더 선택(설정, Gang target path)은 고른 폴더에 실제로 테스트 파일을 만들었다 지워서 쓰기 가능 여부를 보여줍니다.
Gang 의 target path 일괄 변경은 기준 호스트에서 쓰기 불가면 적용하지 않고, 대상 호스트마다 다시 확인해서 쓸 수 없는 호스트는 제외하고 알려줍니다.
CPU 타일: 전체 사용률 시간 그래프 뒤에 코어별 사용률을 세로 막대로 겹쳐 표시합니다(70% 이상 주황, 90% 이상 빨강).

프리뷰: 입력확인 ↔ 녹화 전환이나 자동 재시작으로 ffmpeg 가 바뀌면, 브라우저가 바로 다시 연결합니다(잠깐 "전환 중…" 검은 화면 → 1~2초 안에 영상).

자동 복구: ffmpeg 종료, progress 끊김, 파일 크기 정체, 에러 폭주, **실시간을 못 따라감**(CPU 부족) → 정지 후 재시작.
- 실시간 판정: 서버가 최근 5초 동안 인코딩된 시간(out_time)으로 속도를 직접 잽니다. ffmpeg 의 `speed=` 는 시작부터의 평균이라 긴 녹화 중 느려져도 거의 안 변하기 때문입니다. 카드에 `speed 1.00x` 로 표시되고, 느리면 빨간색과 `느림 Ns`.
- `slow_speed`(기본 0.97x)보다 느린 상태가 `slow_timeout_sec`(기본 20초) 계속되면 재시작. 시작 직후 10초와 세그먼트 전환 직후 15초는 판정하지 않습니다.
- 재시작 대기: `restart_hold_sec`(기본 3초)에서 재시작할 때마다 2배(3 → 6 → 12 → …), `max_backoff_sec` 에서 멈춤.
- `realtime_reset_sec`(기본 60초) 동안 실시간으로 돌면 재시작 횟수와 대기 시간을 초기화합니다.
- 녹화 중 워치독이 재시작한 횟수(ffmpeg 비정상 종료 포함)는 따로 누적됩니다.
  - 표시: 카드 머리에 빨간 `⚠ 재시작 N` 배지가 뜨고, 카드 테두리가 초당 3회 붉게 깜빡입니다.
  - 해제: 배지를 누르면 마지막 재시작 시각과 사유가 나오고, "확인 (경고 해제)" 로 0 이 됩니다(API `wd_reset`).
  - 위의 대기 시간 초기화와 달리, 운영자가 확인할 때까지 남습니다.
- 긴 MXF 녹화(10시간 이상)의 정지와 세그먼트 전환은 워치독과 부딪히지 않습니다.
  - 마무리(footer + header 갱신) 실측: 1프레임 ~ 108만 프레임(10시간분)에서 0.14 ~ 0.36초. 인덱스는 본문 partition 마다 나눠 기록되므로 길이에 비례해 늘지 않습니다.
  - 정지할 때는 채널 스레드가 ffmpeg 종료를 기다리는 동안 워치독이 돌지 않고, `graceful_stop_sec`(20초) 뒤에야 SIGTERM 을 보냅니다.
  - 세그먼트 전환은 progress 판정이 8초인데, 전환 뒤 15초는 판정 기준을 3배로 늘립니다.
rec_path 여유 공간이 `min_free_gb` 아래로 떨어지면 녹화를 정지하고 ERROR 상태로 표시합니다(재시작하지 않음).

## 코덱

| 코덱 | 컨테이너 | 비디오 | 오디오 | 전송 |
|---|---|---|---|---|
| XDCAM HD422 50 | MXF (OP1a) | MPEG-2 4:2:2 50 Mbps CBR, GOP 15 closed GOP(strict), bt709, interlaced — svcr2026 운영 파라미터와 동일 | PCM 24bit ×8 mono | copy, bmx |
| XDCAM EX 35 | MP4 | MPEG-2 4:2:0 35 Mbps, interlaced | PCM 16bit ×8 mono | copy |
| ProRes 422 HQ/422/LT | MOV | prores_ks, 10bit 4:2:2, interlaced | PCM 24bit ×8 mono | copy |
| ProRes 422 HQ/422/LT | MXF | prores_ks | PCM 24bit ×8 mono | copy, bmx |
| MPEG-2 TS 25M | TS (muxrate 30M) | MPEG-2 4:2:0 25 Mbps CBR | **AC3 4ch ×2 스트림 = 8ch** | copy |

파일명 규칙(설정 → 녹화/파일명): `{prefix}{tag}{name}_{date}_{time}` (토큰: `{prefix} {tag} {name} {id} {host} {codec} {date} {time} {take}`).
세그먼트 녹화를 켜면 `{date}/{time}` 은 세그먼트마다 새 시각으로 바뀝니다.

채널별 선택 옵션(설정 → 채널):

| 옵션 | 기본값 | 설명 |
|---|---|---|
| 오디오 입력 비트 (`audio_depth`) | 16 | DeckLink 오디오를 16bit 또는 32bit로 받음. 32bit로 받으면 SDI 24bit 오디오가 PCM 24bit 녹화에 손실 없이 들어감. 소스가 16bit 정밀도면 결과가 같음 |
| fMP4 / fMOV (`fragmented`) | false | MP4/MOV 코덱만 해당. 켜면 1초 조각으로 저장해서 ffmpeg 가 비정상 종료(kill -9, 정전)돼도 직전까지 재생됨. 끄면 일반 MP4/MOV 라서 호환성이 가장 좋지만 비정상 종료 시 그 파일 전체를 열 수 없음. 일부 편집기(특히 Avid)는 fragmented 를 못 읽을 수 있음 |

알려진 제약: ffmpeg muxer 특성상 MOV/MP4 의 필드 순서 메타데이터가 `tb` 로, ProRes-MXF 는 `progressive` 로 표시됩니다(비트스트림 자체는 TFF interlaced).

## 전송 (transfer)

- 전송 방식은 `config.recording.transfer_method` 로 전역 선택합니다(설정 → 녹화 → 전송 방식). `copy`(binary copy, 기본) 또는 `bmx`.
  바꾸면 다음 파일부터 적용되고, 이미 진행 중인 전송은 원래 방식으로 끝까지 갑니다.
- `copy`: 녹화 중인 파일을 따라가며 복사하고, 세그먼트가 닫히면 muxer 가 다시 쓴 영역을 다시 복사합니다.
  다시 복사하는 영역은 파일 앞 8 MiB, 그리고 MXF 인 경우 RIP 에 적힌 모든 partition pack 입니다. 마지막으로 크기를 확인합니다.
  MXF/TS/MOV/MP4(일반·fragmented) 모두 원본과 바이트 단위로 같은 것을 확인했습니다(테스트 포함).
  MOV/MP4 는 ffmpeg 가 닫을 때 파일 앞부분(mdat 크기)을 고치고 moov 를 끝에 붙이므로, 위의 앞 8 MiB 재복사 + 꼬리 복사로 같아집니다.
- `bmx` (bmxtranswrap): 녹화 중인 MXF 를 bmxtranswrap 이 따라 읽으면서 target 에 새 OP1a MXF 로 재포장합니다(XDCAM HD422 50, ProRes MXF).
  - 왜 필요한가: ffmpeg MXF muxer 는 약 8.5초마다 body partition(+인덱스 조각)을 만들고, ffmpeg/mpv 는 닫힌 MXF 를 열 때 이것을 전부 따라갑니다.
    7시간 파일(partition 2967개)을 HTTP 로 열면 요청이 2971번이고, 서버는 열 때마다 약 2 GB 를 읽습니다.
    bmx 결과물은 partition 이 4개(header, body, index, footer)라 길이와 상관없이 바로 열립니다.
  - 명령: `bmxtranswrap -t op1a --gf --gf-retries 30 --gf-delay 2 [--rt N] -o <target> <source>`.
    세그먼트(파일)마다 프로세스 하나를 3~6초 간격을 두고 띄웁니다(여러 채널이 동시에 몰리지 않게).
  - 끝내기: ffmpeg 가 파일을 닫으며 쓴 footer 를 읽으면 bmx 가 스스로 끝납니다. ffmpeg 가 footer 없이 죽었으면 60초(30 × 2초) 동안 더 기다린 뒤, 거기까지의 프레임으로 끝납니다.
  - 검증: 끝나면 ffprobe 로 원본과 결과의 길이를 비교합니다(차이 1초 이하). 맞지 않거나 rc ≠ 0 이면 카드에 오류로 표시합니다.
  - 녹화 중에 켠 전송: `transfer_limit_mbps` 를 원본 데이터 속도 대비 배속으로 바꿔 `--rt` 로 제한합니다(최소 1.2배속).
  - 결과는 원본과 바이트가 다른 새 파일입니다(같은 영상·오디오, 다른 MXF 구조). 카드의 % 는 원본 대비 출력 크기라 근사치입니다.
  - 서버 종료 시: 닫힌 파일의 재포장은 끝날 때까지(최대 30초) 기다립니다.
  - 서버 시작 시 `bmxtranswrap -v` 를 실행해 확인하고 로그에 남깁니다: `bmxtranswrap available: bmx v1.7.31 (/usr/local/bin/bmxtranswrap)`.
    없거나 실행되지 않으면 `bmxtranswrap NOT available: …` 경고를 남깁니다.
    전송 방식이 `bmx` 인데 쓸 수 없으면(시작 시, 또는 설정을 bmx 로 바꿀 때) 경고를 남기고 binary copy 로 전송합니다.
    이때 메인 화면 상단 표시가 빨간 `전송: bmx ⚠ → binary copy` 로 바뀌고, 설정 화면의 전송 방식 아래에도 경고가 표시됩니다(`/api/v1/info` 의 `transfer_warning`).

## 프록시 인코더 (`svcr/proxy.py`)

- 채널 설정의 **프록시 인코더**(`channels[].proxy`, MXF 코덱 채널만)를 켜면 녹화 파일(세그먼트)마다:
  ```
  <proxy.path 또는 채널 target_path>/<원본 파일명>/<원본 파일명>.mp4   저해상도 H.264 + AAC 스테레오 (+ 원본 타임코드 트랙)
  <proxy.path 또는 채널 target_path>/<원본 파일명>/00012345.jpg        카탈로깅 이미지 (파일명 = 원본의 프레임 번호, 0부터)
  ```
- 녹화 중인 원본 MXF 를 스레드가 따라 읽어 별도 ffmpeg 의 stdin(`-f mxf -i pipe:0`)으로 넘기고, 파일이 닫히면 나머지를 보내고
  파이프를 닫아 끝냅니다(실시간으로 따라가므로 세그먼트가 닫히고 1초 안에 끝남). 전송 켜기/끄기와는 별개입니다.
- 카탈로깅 이미지: 첫 프레임 + 장면 전환(`scene` > 감도, 최소 간격 이상) + 직전 이미지로부터 일정 간격.
  프레임 번호는 `setpts=round(N/FRAME_RATE/TB)` 로 pts 를 원본 프레임 번호로 만들고 `image2 -frame_pts 1` 로 파일명에 씁니다.
- 규격은 설정 → **프록시 인코더** 구역(`proxy`): 저장 경로, 인코더(libx264 / h264_nvenc), 해상도, 비트레이트, 키프레임 간격,
  디인터레이스(yadif), 오디오 트랙(예 `1,2`), fragmented MP4, 이미지 해상도·JPG 품질·장면 전환 감도·최소 간격·일정 간격.
- 프록시 ffmpeg 은 nice 10 으로 실행합니다(녹화 우선). h264_nvenc 는 프리뷰와 같은 NVENC 세션 한도를 나눠 쓰고, 남는 세션이 없으면 libx264.
- 녹화 중에 켜면 지금 파일부터 시작하고, 이미 녹화된 부분은 `transfer_limit_mbps` 속도로 따라잡습니다. 카드에 `PROXY 인코딩 00:12:34 · 이미지 n장` 표시.

## 외부 제어

[docs/CONTROL_API.md](docs/CONTROL_API.md) — HTTP REST / 단순 GET 제어 / Tally / OSC, Stream Deck(Companion) 및 ESP32 예제.

```bash
curl http://rec1:8100/api/v1/ctl/1/rec_start
curl http://rec1:8100/api/v1/tally          # 1=REC 2=MON ...
```

## 테스트

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

통합 테스트는 실제 ffmpeg 을 TEST 신호로 실행합니다(DeckLink/MediaMTX 필요 없음).
세그먼트 녹화, 전송 바이트 일치, 채널 간 장애 격리, 죽은 채널 스레드 재생성을 확인합니다.
