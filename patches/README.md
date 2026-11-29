# ffmpeg 로컬 패치 (DeckLink)

녹화 서버의 `/usr/local/bin/ffmpeg`는 FFmpeg `705286a8a7`(N-126481)에 아래 패치를 적용해 직접 빌드한 바이너리입니다.

| 파일 | 상태 | 내용 |
|---|---|---|
| `ffmpeg-decklink-wait_for_ntp.patch` | **현재 적용·설치됨** (2026-11-29) | `-wait_for_ntp`, `-wait_for_ntp_timeout`: 지정한 시스템 시각부터 캡처를 시작 |
| `ffmpeg-decklink-wait_for_signal.patch` | rollback 됨 (보관용) | `-wait_for_signal`: 신호가 lock될 때까지 컬러바 프레임을 버림 |

두 패치는 같은 파일을 수정하므로 **둘 중 하나만** 적용합니다.

---

## 1. wait_for_ntp 기능

### 목적
여러 호스트에서 돌아가는 여러 개의 ffmpeg가 **같은 입력 프레임에서** 녹화를 시작하게 합니다(프레임 단위 동기화).

### 옵션
```
-wait_for_ntp "<시각>"         [YYYY-MM-DD ]HH:MM:SS[.소수]   로컬 시각 (끝에 Z를 붙이면 UTC)
-wait_for_ntp_timeout <초>     기본 5초. 입력을 연 시점부터 계산
```

### 사용 예
```bash
ffmpeg -f decklink -format_code Hi59 -channels 8 \
  -wait_for_ntp "10:00:00.00" -wait_for_ntp_timeout 5 \
  -i "DeckLink Duo (1)" ...
```
지정 시각은 보통 ffmpeg 실행 시점보다 1~2초 뒤로 잡습니다. DeckLink 입력을 여는 데 0.3~1초, 신호 lock에 0.3~1초가 걸립니다.

### 동작
- **대기 중:** 지정 시각이 될 때까지 video와 audio를 **함께** 버립니다.
- **시작 프레임:** 지정 시각에 **가장 가까운 프레임**부터 캡처합니다. 이 프레임이 video와 audio 모두 pts 0입니다.
- **프레임 시각 계산:** 콜백이 호출된 시각을 그대로 쓰지 않습니다. 카드 하드웨어 클럭으로 그 프레임이 실제로 들어온 시각을 역산합니다. 그래서 호스트마다 다른 드라이버·스케줄링 지연이 판정에 영향을 주지 않습니다.
- **예외 처리:**

| 상황 | 동작 |
|---|---|
| 지정 시각이 이미 지남 | 경고 후 첫 프레임부터 바로 캡처 |
| 지정 시각보다 timeout이 먼저 옴 | 경고 후 timeout 시점에 캡처 시작 |
| 시각만 지정했는데 12시간 넘게 지난 시각 | 다음 날 시각으로 해석 (자정 넘김) |
| 잘못된 시각 형식 / `timestamp_align`과 함께 사용 | 오류로 종료 |
| 시작 프레임에 신호가 없음 | 경고 후 그대로 캡처 시작 |

- **컬러바 회피 효과:** lead를 1.5초 이상으로 잡으면, 신호 lock 전에 들어오는 컬러바 프레임도 대기 중에 버려집니다. 그래서 `wait_for_signal`의 역할도 대부분 대신합니다.

### 로그 (호스트 간 비교용)
```
wait_for_ntp: waiting 1.976 s for 2026-11-29 09:18:56.230000
wait_for_ntp: capture start target 2026-11-29 10:00:00.000000, first frame 2026-11-29 10:00:00.004213
  (+4.213 ms, callback latency 8.301 ms), dropped 52 frame(s), timecode 10:00:00:00
```
`-timecode_format rp188any`를 주면 시작 프레임의 timecode도 찍힙니다. 각 호스트 로그의 timecode가 같으면 같은 프레임에서 시작한 것입니다.

### 프레임 단위 동기화의 전제 조건
1. **genlock:** 모든 SDI 소스가 같은 레퍼런스에 맞춰져 있어야 합니다.
2. **시계 동기:** 호스트끼리 시계 오차가 작아야 합니다.
   - 현재 이 호스트는 인터넷 NTP(stratum 3)를 쓰고 있어 호스트 간에 수 ms 차이가 날 수 있습니다.
   - 사내 LAN NTP 서버에 chrony로 붙이면 1 ms 이하로, PTP(ptp4l + phc2sys)를 쓰면 µs 단위로 줄일 수 있습니다.
3. **경계 문제:** 지정 시각이 두 프레임 사이의 정확히 중간쯤에 걸리면, 시계 오차만큼의 확률로 1프레임 어긋날 수 있습니다.
   - 확률은 대략 `2 × 시계오차 / 프레임간격`입니다. 59.94i에서 오차가 1 ms면 약 6%입니다.
4. **같은 지정 시각:** 모든 프로세스에 **똑같은 시각 문자열**을 넘겨야 합니다. 시각대(timezone)도 모든 호스트가 같아야 하고, 아니면 `Z`(UTC) 형식을 씁니다.
5. **녹화 중 시계 step 금지:** 녹화 중에 시계가 한 번에 건너뛰면(step) 시작 시점이 밀립니다. 시계는 slew 방식으로만 맞추게 하세요.

---

## 2. 빌드

### 원래 configure 옵션 (그대로 유지)
```bash
./configure --prefix=/usr/local --enable-gpl --enable-nonfree --enable-version3 \
  --enable-libx264 --enable-libx265 --enable-libvpx --enable-libaom --enable-libsvtav1 \
  --enable-libopus --enable-libmp3lame \
  --enable-libass --enable-libfreetype --enable-libfribidi --enable-libharfbuzz \
  --enable-libsrt --enable-librist --enable-openssl \
  --enable-libdrm --enable-vaapi \
  --enable-decklink \
  --enable-ffnvcodec --enable-cuda-nvcc \
  --enable-indev=alsa --enable-outdev=alsa \
  --extra-cflags='-I/home/sendust/SDK/Linux/include -I/usr/include' \
  --extra-cxxflags=-I/home/sendust/SDK/Linux/include \
  --extra-ldflags=-L/usr/lib/x86_64-linux-gnu
```
- **보관 위치:** 실행 가능한 스크립트와 생성된 `config.h` / `config.mak` / `config.log`가 `~/ffmpeg-backup/build-config-705286a8a7/`에 있습니다.
- **라이선스:** `nonfree` 빌드라서(DeckLink SDK와 CUDA nvcc 때문) **재배포할 수 없습니다.**
- **빌드 환경:** DeckLink SDK 12.4, CUDA 12.4, ffnvcodec 13.1, gcc 15.2.
- **링크 방식:** FFmpeg 라이브러리는 정적으로 링크되므로 `ffmpeg`와 `ffprobe` 두 파일만 교체하면 됩니다.

### 증분 빌드 (configure를 다시 돌리지 않음, 1~2분)
```bash
cd ~/ffmpeg
git status --short          # 패치된 5개 파일만 보이거나, 아무것도 없어야 함
# 패치가 적용되지 않은 상태라면:
git apply ~/svcr2026_allnew/patches/ffmpeg-decklink-wait_for_ntp.patch

nice -n 15 make -j16 ffmpeg ffprobe        # 녹화 중인 호스트라 nice를 붙여 실행
./ffmpeg -hide_banner -h demuxer=decklink | grep wait_for_ntp
```

### 설치 (녹화 채널을 멈춘 상태에서)
```bash
sudo install -m 755 ~/ffmpeg/ffmpeg ~/ffmpeg/ffprobe /usr/local/bin/
sha256sum /usr/local/bin/ffmpeg     # 27a2c354a708b95a525e6c88125b58990eebfc391bbe5fce4df78ca92b85fd9a
sudo systemctl restart svcr2
```

### 되돌리기
```bash
# 원본 바이너리 (패치 전)
sudo install -m 755 ~/ffmpeg-backup/ffmpeg-705286a8a7-orig  /usr/local/bin/ffmpeg
sudo install -m 755 ~/ffmpeg-backup/ffprobe-705286a8a7-orig /usr/local/bin/ffprobe
```

### 처음부터 다시 빌드 (config.mak을 잃어버렸거나 라이브러리를 업그레이드한 경우)
```bash
cd ~/ffmpeg && sh ~/ffmpeg-backup/build-config-705286a8a7/configure.sh
nice -n 15 make -j16 ffmpeg ffprobe        # 10~15분
```

---

## 3. 하드웨어 테스트
해당 카드를 쓰는 녹화 채널을 멈춘 뒤에 실행합니다. DeckLink 입력 하나는 한 프로세스만 열 수 있습니다.
```bash
T=$(date -d '+3 sec' +%H:%M:%S.00)
~/ffmpeg/ffmpeg -hide_banner -f decklink -format_code Hi59 -channels 8 -timecode_format rp188any \
  -wait_for_ntp "$T" -i "DeckLink Duo (3)" -t 2 -c:v mpeg2video -s 320x180 -c:a pcm_s16le -y av.nut 2>&1 | grep ntp
ffprobe -v error -show_entries stream=codec_type,start_time -of compact av.nut   # video와 audio의 start_time이 같아야 함
```
여러 입력이나 여러 호스트를 동기화하려면, 모든 곳에서 같은 `$T`로 실행한 뒤 각 로그의 `first frame` 시각과 timecode를 비교합니다.

## 4. 주의
- 일반(stock) ffmpeg는 `-wait_for_ntp` 옵션을 모르기 때문에 `Option not found`로 시작하지 못합니다. svcr은 `-h demuxer=decklink` 출력에 옵션이 있는지 확인한 뒤에만 넘겨야 합니다.
- 현재 설치된 바이너리에는 `wait_for_signal`이 없습니다. svcr 로그에 `wait_for_signal NOT supported`가 찍히는 것은 정상입니다.
- `make install` 말고 `install -m 755`로 두 파일만 설치합니다.
- apt 업그레이드 후에는 `ldd /usr/local/bin/ffmpeg | grep "not found"`로 깨진 라이브러리가 없는지 확인합니다.
