# GPU 프레임 전송 계약

## 현재 앱 동작 (2026-11-11)

일반 사용자의 내보내기 창에는 **FFmpeg**와 **Rust GPU · D3D11 + NVENC**
두 렌더 엔진만 제공한다. GPU 최적화 콤보박스는 없다. Rust GPU를 선택하면
하나의 `automatic` 프로필이 작업별로 적용된다.

- 순차 ACK를 유지하면서 프레임 선행 생성, Qt 투명 영역 크롭, Compact ROI,
  binary-v2 이전 프레임 픽셀 재사용을 기본적으로 조합한다.
- QImage를 그리는 Qt GUI 스레드는 유지하고, BGRA 변환만 최대 2개 CPU 작업자에
  선택적으로 분배한다. **1 MiB 미만**의 작은 픽셀 평면은 바로 변환한다.
  두 변환 슬롯이 바쁘면 Qt GUI 스레드에서 즉시 변환하므로 **세마포어 대기로
  프레임 생성이 멈추지 않는다.** 원본 픽셀의 위치·해상도·시간은 바꾸지 않는다.
- 출력이 unsupported 환경이거나 GPU preflight가 실패하면 기존 FFmpeg 폴백
  경로는 그대로 사용한다. 사용자는 FFmpeg 엔진을 직접 선택할 수도 있다.
- `native_report.raster_cache`에는 실제 `qt_canvas_capture_seconds`와
  `qt_canvas_inline_bgra_seconds`, `parallel_bgra_inline_small`,
  `parallel_bgra_inline_busy`, `cpu_parallel_bgra_peak_workers`가 표시된다.
  원본 대조 테스트에서 `native_stream_wall_fps`, 전체 경과 시간 및 영상의
  픽셀·가사·오디오 품질을 검증한 뒤 배포 안정성을 판단한다.

### 병렬 Canvas 생산 + 파이프라인 Rust 수신 (2026-12)

`automatic` 프로필에서 Rust 엔진은 아래 구조로 동작한다. 레거시 FFmpeg
엔진 제거를 대비해 Rust 경로가 CPU/GPU 자원을 충분히 쓰도록 바꾼 리워크다.

```
Qt 워커 프로세스 ×K ──(워커별 공유 메모리 슬롯 3개, SHA-256 사전 계산)──▶
부모: 프레임 순서 복원 · digest 재사용 · zero-copy memoryview 전달 ──▶
공유 패킷 맵 K=2 회전(<name>.0/.1) ──▶ Rust 수신 스레드(복사·구조 검증·조기 ACK)
  ──▶ 검증 스레드 풀(SHA-256·불투명 base) ──순서 보장──▶ GPU 스레드(D3D11 합성 + NVENC)
```

- **병렬 Qt 워커** (`app/renderer/native_parallel_frames.py`): spawn 방식의
  독립 프로세스가 각자 QApplication을 만들고 프레임 `k, k+K, …`를 그린다.
  모든 상태는 절대 프레임 번호로 계산하므로(`frame_start`/`frame_step`) 순차
  생산과 **픽셀이 완전히 같다.** 워커 수는 `canvas_workers=-1`(자동)일 때
  `min(8, (논리 CPU-4)//2)`이며, 가용 메모리의 25% 예산과 4초 미만 영상은
  순차 생산으로 돌린다. 개발용 `PLAYLIST_CANVAS_NATIVE_CANVAS_WORKERS`가
  우선한다(0=끄기). 첫 프레임 전에 워커가 실패하면 순차 생산으로 자동 전환하고
  `parallel_canvas_fallback`에 이유를 남긴다.
- **부모 zero-copy**: 64 KiB 이상 평면은 워커 공유 메모리의 memoryview로 바로
  전송 계층에 넘긴다. 슬롯은 전송 스레드가 그 프레임 쓰기를 끝낸 뒤
  (요청 프레임 N 기준 N-2 이하) 워커에 반환한다. digest·종류·크기가 이전
  프레임과 같으면 이전 평면 참조로 보내고 바이트를 다시 읽지 않는다.
- **Rust 파이프라인 수신** (`--early-packet-ack 1 --shared-packet-slots 2`):
  수신 스레드는 공유 맵에서 소유 버퍼로 복사하고 구조·길이를 검증한 즉시 ACK해
  Python이 다음 슬롯을 쓰게 한다. SHA-256과 불투명 base 검사는
  `Verification::Deferred`로 검증 스레드 풀(논리 CPU/4, 2~4개)에서 프레임
  단위로 병렬 실행한다. GPU 스레드는 프레임을 **순서대로, 검증이 끝난 것만**
  받는다(`is_verified()`가 아니면 내보내기를 중단). 검증 실패 시 해당 프레임은
  GPU에 들어가지 않고 내보내기가 실패한다. 변하지 않은 큰 평면은 이전 프레임
  digest와 대조한 뒤 GPU 스레드에서 이전 프레임 버퍼를 그대로 이동한다.
- 보고서 지표: `raster_cache.parallel_canvas_*`, `parallel_worker_*`,
  `native_report.packet_verifier_threads`, `packet_verify_wait_seconds`,
  `packet_reader_plane_allocations`, `native_stage_seconds.shared_packet_decode`.

개발 CLI에서 워커 수를 고정해 비교할 수 있다(`automatic` 전용):

```powershell
python -m tools.native_gpu_full_export --project .\sample.pvsproj --output .\w4.mp4 --report .\w4.json --fps 60 --scale 1.5 --smoke-seconds 15 --gpu-profile automatic --gpu-canvas-workers 4
```

```powershell
ffmpeg -v error -i .\w4.mp4 -map 0:v -f hash -hash sha256 -
```

동일 프로젝트에서 `--gpu-canvas-workers 0` 결과와 영상·오디오 해시가 같아야 한다.

실측 (2026-12-07, i5-14600KF 20스레드 · RTX 5060, `--scale 1.5 --fps 60
--smoke-seconds 15`, `native_stream_wall_fps`). "리워크 전"은 기존 `automatic`
순차 경로, 나머지는 새 Rust 수신 경로다. 네 프로젝트 모두 워커 0개와 자동
(8개) 결과의 영상·오디오 SHA-256이 같았다.

| 프로젝트 | 리워크 전 | 워커 0 | 자동(8) |
|---|---|---|---|
| giggles | 46 | 53.0 | 72.3 |
| IVY | 44 | 52.4 | 76.9 |
| luv | 43.5 | 42.2 | 59.8 |
| Big Bag | 80 | 83.4 | 91.2 |

남은 병목은 메모리 대역폭이다. 이 테스트 프로젝트들은 전체 화면 base와
전체 화면 오버레이(각 1920×1080 BGRA 8.3 MB)가 매 프레임 바뀐다. 워커가
늘수록 복사·GPU 업로드가 함께 느려진다(업로드: 4개 3.1초 → 8개 6.8초).
더 빨라지려면 그런 요소를 GPU에서 직접 그려 전송 바이트를 줄여야 한다.

아래의 예전 `standard`/`accelerated`/`cpu_parallel` 프로필과
`PLAYLIST_CANVAS_NATIVE_*` 환경변수 설명은 **개발·회귀 테스트 및 과거
실험 기록**이다. 일반 앱의 GPU 최적화 선택 UI에서는 제공하지 않는다.

### 배포 전 실측 검증 (개발 CLI 전용)

`tools.native_gpu_full_export`는 `--gpu-profile automatic` 또는
`--gpu-profile accelerated`를 명시할 수 있다. 이 인수는 **앱의
최적화 UI가 아니라 개발자 A/B 검증 인수**다. 동일 프로젝트의 동일한
30초 첫 곡, 해상도, FPS를 사용하고 **서로 다른 MP4/JSON 경로**에 저장한다.

```powershell
python -m tools.native_gpu_full_export --project .\sample.pvsproj --output .\auto.mp4 --report .\auto.json --fps 60 --scale 1.0 --smoke-seconds 30 --gpu-profile automatic
python -m tools.native_gpu_full_export --project .\sample.pvsproj --output .\legacy.mp4 --report .\legacy.json --fps 60 --scale 1.0 --smoke-seconds 30 --gpu-profile accelerated
```

`native_stream_wall_fps`, `frame_transport_bytes`, `raster_cache.qt_canvas_capture_seconds`,
`raster_cache.qt_canvas_inline_bgra_seconds`, `parallel_bgra_inline_small/busy`,
최종 프레임·오디오·가사 타이밍을 비교한다. 출력 배율은 실제 프로젝트 크기에
맞추고 동일 해상도 유지가 필수다. `automatic` 모드가 느리거나 영상
차이가 발견되면 해당 결과를 기준으로 내부 정책을 다시 조정한다.


앱의 `native_project_export → render_native_gpu_playlist → stream_native_canvas_h264`
경로는 현재 `automatic` 모드에서 `--input-format binary-v2`를 사용하며,
같은 레이어의 픽셀이 이전 프레임과 같을 때 재전송을 생략한다.
프레임별 BGRA 파일과 manifest 파일은 만들지 않는다. 이전 작업자 바이너리는
binary-v2를 지원하지 않으므로 실행 파일에 새 Rust 코드가 포함되어야 한다.
과거 `binary-v1` 및 manifest 진단 방식은 개발 회귀 테스트에서 계속 지원한다.

### 개발 진단용 이전 binary-v1 계약

바이너리 프레임은 little-endian `<4sIQIQ>` 28바이트 헤더, UTF-8 JSON,
Z 순서의 BGRA plane으로 구성한다. 헤더는 `MMSB`, 버전 `1`, 0부터 순차 증가하는
CFR 프레임 index/PTS(u64), JSON 바이트 수(u32), 전체 plane 바이트 수(u64)다.
JSON은 기존 `mms_canvas_bgra_layers_v1` 스키마이며 file 필드는 진단용 이름이고
실제 파일을 읽지 않는다. 각 plane의 길이, SHA-256, opacity, stream key,
Z 순서, 불투명 base 검증은 파일 입력과 같은 Rust packet 파서를 사용한다.

JSON은 최대 64 KiB, 레이어는 1..8개, 크기는 짝수 최대 3840x2160이다.
plane당 최대 33,177,600바이트, 프레임당 최대 265,420,800바이트다.
Rust는 헤더 한도를 검사한 뒤 JSON을 할당하고, 검증된 레이어 크기만 순차로
할당한다. Python은 plane 복사 없이 memoryview로 partial write를 반복한다.
전송 중 한 프레임만 진행하며 OS pipe의 bounded buffer와 제출 ACK로 backpressure를 건다.
이는 GPU texture/pool 및 Qt 캡처 자체 메모리를 포함한 전체 프로세스 한도가 아니다.

`MMS_FRAME_ACCEPTED index`는 기존과 같이 CPU packet 검증, D3D11 texture upload,
GPU 제출 뒤 출력된다. NVENC 완료는 기존 frame pool/PTS clock이 별도로 검증한다.
ACK 이전에 다음 프레임을 요청하지 않는다. 정확한 프레임 수 뒤 stdin EOF로 종료하며
조기 EOF, 잘린 헤더/plane, 잘못된 버전/길이/순서, 초과 프레임은 실패한다.
NV12 GPU→CPU readback 경로는 추가하지 않는다.

Python의 입력 pump는 막힌 write 중에도 취소/시간 초과/작업자 종료를 감시한다.
실패 시 작업자를 terminate/kill 후 기다리고 pump와 출력 reader를 정리하며
source iterator를 닫는다. ACK 제한 시간에는 쓰기와 ACK 대기를 모두 포함한다.
기존 출력 거부와 `.h264.part` 정리를 유지한다.

최종 보고서의 `frame_transport_bytes`는 헤더·JSON·BGRA를 포함한 실제 Python 쓰기
바이트 수, `frame_transport_seconds`는 프레임 쓰기 시작부터 ACK까지의 누적 시간이다.
Rust `frame_receive_seconds`는 입력 대기·검증·해시를 포함한다.
`bgra_disk_bytes=0`은 binary 경로만 해당한다. 이 수치는 전체 내보내기 속도 향상의
증거가 아니며 같은 프로젝트의 준비부터 mux 종료까지 별도 A/B 측정해야 한다.

## CPU/GPU 유휴 상태 진단 (2026-11)

개발 CLI `--report`에 저장되는 `native_report`는 다음 **벽시계 경과 시간**을 포함한다.
이 타이밍은 CPU 사용률이나 GPU 점유율이 아니라, 병목 단계의 위치를 분리하기 위한 계측이다.

| 필드 | 설명 |
| --- | --- |
| `frame_production_seconds` | Qt/Python Canvas producer의 `next(frame)` 소요 시간 누적 |
| `frame_production_max_seconds` | 가장 느린 단일 프레임 준비 시간 |
| `frame_pipe_write_seconds` | Python thread 생성부터 pipe 쓰기/완료까지 누적 (Rust 입력·검증에 따른 backpressure 포함) |
| `frame_ack_wait_seconds` | pipe 쓰기 종료부터 `MMS_FRAME_ACCEPTED` ACK를 받기까지 누적 |
| `frame_transport_seconds` | 기존 write+ACK 총 소요 시간 (새 2개 카운터와 거의 같음) |
| `native_worker_finalize_seconds` | 모든 프레임 전송 후 NVENC 완료/작업자 종료/보고서 읽기까지 |
| `native_stream_elapsed_seconds` | native subprocess 시작부터 complete report 수집까지 벽시계 시간 |
| `native_stream_wall_fps` | `frames_encoded / native_stream_elapsed_seconds`, 사용자가 관찰하는 end-to-end 전체 FPS와 다름 |

Rust 자체 `frame_receive_seconds`는 입력을 읽고 검증하는 시간이고 `elapsed_seconds`는 native worker의 전체 처리 시간이다.
`audio_prepare_seconds`, `completed_wall_seconds`는 Python export 서비스의 측정값이다.
CLI에서 약 5초 분량의 영상 프레임이 완료될 때 출력하는 observed FPS는 **실제 경과 시간 기준**
수치이므로 프로젝트 FPS와 다를 수 있다.

진단 규칙: producer 시간이 대부분이면 단일 Qt/Python 래스터화 경로를 조사한다.
pipe write 시간이 대부분이면 BGRA 바이트 수·SHA-256·pipe backpressure·Rust packet validation을 조사한다.
ACK 대기가 길면 D3D11 upload/submit, NV12 slot availability, NVENC sync를 조사한다.
마지막 finalize 시간이 길면 encoder drain/flush를 조사한다.

현재 전송은 **프레임마다 Python source → write → ACK의 직렬화**를 유지한다.
이 보고서만으로 다중 프레임 prefetch나 worker parallelism이 안전하다고 결정하지 않는다.
Qt는 GUI thread 수명 제약이 있고, 무제한 frame buffering은 4K에서 과도한 메모리/취소 지연을 유발한다.
Windows 작업 관리자의 GPU 전체 사용률은 NVENC의 `Video Encode` 엔진 사용량과 구분해 확인한다.

**진행 중인 작업은 이 변경으로 계측되지 않는다.** 보고서 필드를 확인하려면 다음 실행 전
코드를 갱신해야 한다. 이미 실행 중인 Python/Rust 프로세스를 강제 재시작하지 않는다.

## 실험적 1프레임 선행 생성 (2026-11)

Rust worker의 `MMSB binary-v1` 형식, 순차 PTS, 순차 ACK와 NVENC 출력은 바꾸지 않고,
Python에서 **프레임 N을 Rust로 보내고 ACK를 기다리는 동안 Qt 소유 스레드가 프레임 N+1을 생성**할 수 있다.
실행 전 PowerShell에서 다음 환경변수로 명시적으로 활성화한다.

```powershell
$env:PLAYLIST_CANVAS_NATIVE_PIPELINED = "1"
# 동일한 명령으로 A/B 테스트한 뒤 기존 동작으로 복귀:
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PIPELINED
```

기본값은 기존 직렬 처리다. 실험 모드에서도 writer는 단 하나이며,
이전 프레임 ACK를 수신하고 난 뒤에 다음 프레임의 binary write를 시작한다.
Qt scene, 가사, 소스는 항상 **기존 호출 스레드**에서만 갱신한다. Qt 객체를 writer 스레드로 옮기지 않는다.
한 번에 최대 2개 native frame packet만 살아 있고, 메모리 사용량은 기존 1개보다 늘어날 수 있다.
4K 화면에서 각 BGRA packet 크기를 고려하고, 취소·에러가 나면 subprocess를 종료한 다음 writer를 join하고
원본 frame iterator를 닫는다. 프로토콜 순서와 원본/최종 MP4 검증은 그대로 유지한다.

새 보고서의 `frame_pipeline_enabled=true`, `max_outstanding_frame_packets=2`,
`timing_scope=one_frame_qt_production_overlaps_native_write_and_ack`로 실험을 식별한다.
이 모드에서는 producer와 binary pipe/ACK 시간이 동시에 진행되므로 세 단계 누적시간을 더해 전체 경과 시간과
비교하면 안 된다. 서로 다른 실험을 비교할 때는 동일 프로젝트·구간·해상도·FPS를 고정하고
`native_stream_wall_fps`와 `native_stream_elapsed_seconds`를 먼저 비교한다.

**주의:** 이 방식은 검증용 opt-in이다. 하드웨어에서 시간·화질·가사 타이밍·취소를 비교하기 전에는
기본 엔진으로 승격하거나 전체 장시간 내보내기에서 속도 향상을 보장한다고 표현하지 않는다.

## 실험: 투명 Canvas Z 밴드의 부분 렌더링

`PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS=1`을 설정하면, 네이티브 GPU 내보내기의
**두 번째 이상 투명 Z 밴드**를 `CanvasSnapshot`의 기존 부분 렌더링 방식으로 칠한다.
시각 요소가 차지하는 면적이 전체 캔버스의 90% 미만이고 위치/크기 keyframe 등의
불확실한 요소가 없을 때만 투명 영역 주변을 먼저 그린다. 좌표를 최종 출력 픽셀
그리드에 정렬한 뒤 동일한 크기의 투명 BGRA 프레임으로 다시 합성하므로
Rust `MMSB binary-v1` 형식, GPU 레이어 순서 및 알파 혼합은 바뀌지 않는다.
기본값은 **비활성화**다.

```powershell
$env:PLAYLIST_CANVAS_NATIVE_PIPELINED = "1"
$env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS = "1"
# 단일 30초 RTX 프로젝트 smoke를 기존 환경변수 OFF 결과와 비교
# 작업 완료 뒤 기본값 복귀
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PIPELINED
```

진단 보고서 `native_report.raster_cache` 필드:
- `partial_band_enabled`: 새 부분 렌더링 옵션 사용 여부
- `partial_band_captures`: 실제로 크롭 후 확대한 투명 레이어 페인트 수
- `scene_render_source_pixels`: Qt가 실제로 칠하도록 요청받은 출력 픽셀 수의 합계(근사)
- `full_frame_source_pixels`: 동일 프레임을 모두 전체 영역으로 렌더링할 때의 픽셀 수

`scene_render_source_pixels < full_frame_source_pixels`라도 GPU 전송 바이트 수는
**그대로 유지**된다. 이 실험은 CPU/Qt 렌더링 부하를 줄이는 것이며 GPU input
payload 압축/축소는 후속 별도 변경 대상이다. 정확한 효과는 동일 프로젝트, 60FPS,
해상도, 시작 구간에서 FPS와 `frame_production_seconds`를 비교한다. 빠르지
않거나 픽셀 불일치가 관찰되면 옵션을 끄고 원래 경로로 되돌린다.

## 실험: 작게 그린 Canvas 영역만 Rust로 전송 (2026-11-10)

기존 `PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS=1`은 Qt가 작은 ROI를 그려도
Python에서 전체 크기의 투명 BGRA 이미지로 다시 확장해 매번 전송했다.
새로운 **별도 opt-in** `PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS=1`은 이 확장을
생략하고, 투명 Canvas 밴드의 원본 크기 BGRA 픽셀과 정확한 출력 좌표를
이미 지원 중인 **schema-v2** 형태로 보낸다.

- 맨 아래 불투명 base는 항상 전체 해상도. 다른 band도 크롭이 불가능하면 기본 전체 크기로 전송
- `inverse_transform=(1,0,0,1,-x,-y)`와 `clip=(x,y,x+w,y+h)`: 위치만 지정하며 이미지 확대·축소/리샘플링 없음
- Rust D3D11은 이 **정확한 정수 이동**을 식별하면 투명한 전체 GPU 타깃을 초기화하고,
  `CopySubresourceRegion`으로 픽셀을 그대로 붙임. 임의의 회전·확대·키프레임
  역변환은 기존 affine shader 경로 유지
- 오디오, 가사 타임스탬프, 프레임 수, native worker의 순차 ACK, 기존 직렬/병렬
  선택은 동일. 화면 속 가사 렌더링은 여전히 Qt CPU
- ROI 모드와 compact 모드는 기존 내보내기에서는 모두 OFF. 시험 결과가 좋더라도
  장시간 안정성·영상 시각 비교 전까지 기본값으로 활성화하지 않는다

```powershell
git switch main
git pull --ff-only
# Rust의 새 정수 GPU 복사 경로를 포함하도록 반드시 재빌드
cargo build --release --manifest-path native/gpu_export_core/Cargo.toml --bin d3d11_qt_canvas_stream_export
$env:PLAYLIST_CANVAS_NATIVE_PIPELINED = "1"
$env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS = "1"
$env:PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS = "1"
# 원래와 동일한 project, fps, scale, --smoke-seconds 30 CLI로 실측 A/B
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PIPELINED
```

`native_report.raster_cache`의 `compact_band_captures`는 실제 작은 BGRA 레이어 횟수,
`compact_canvas_bytes_saved`는 **전체 화면 투명 평면으로 보냈을 때와 비교한 절약 바이트 수**다.
`frame_transport_bytes`는 실제 모든 레이어(오디오 reactive 이미지 포함)와
MMSB 메타데이터까지 합산한 전송 바이트 수이므로 수치가 동일하지 않다.
Rust `d3d11_exact_roi_gpu_copies`는 실제 정수 GPU 복사 횟수다.
`native_stream_wall_fps` 및 `native_stream_elapsed_seconds`가 핵심 성능 비교 지표다.

실험 모드 전후의 BGRA 및 NV12 픽셀 일치, 프레임 순서·오디오·가사·재생 길이를
검증하고, 결과가 느려지거나 오류/화질 문제가 있다면 이 compact 옵션을 끈다.

## Experimental previous-frame pixel reuse (binary-v2)

\`PLAYLIST_CANVAS_NATIVE_LAYER_REUSE=1\` opts into the native \`--input-format binary-v2\`
worker. The default **remains binary-v1**. Both protocols share the same
28-byte \`<4sIQIQ>\` header and same original Canvas manifest schema
(\`mms_canvas_bgra_layers_v1\` or \`v2\`). Binary-v2 uses header version \`2\`
and adds one JSON boolean per Z layer: \`reuse_previous_frame\`.

- \`false\`: this layer's entire BGRA plane follows the JSON, validated by
  declared length, SHA-256, geometry, Z order, and opaque base.
- \`true\`: **no BGRA bytes** are transmitted for the layer. The worker
  copies the same plane from its **immediately previous completed packet**
  only if stream key, byte size and dimensions match, then the common
  parser independently recalculates and checks SHA-256.
- Per-frame opacity, affine inverse, clip and Z order are always provided
  anew. Transparent/compact ROI geometry is not frozen just because its
  BGRA pixels are unchanged.
- A fully reused frame is legal with a **zero byte payload** in v2 only.
  No prior frame, mismatched checksum, wrong declared size, missing flags,
  truncated input or changed stream order fails closed.
- Python keeps **only previous digests and dimensions**, never previously
  sent pixel buffers. Rust retains at most the previous decoded frame
  while materializing the next one. No global disk cache, no cross-export
  cache state, no additional frame/presentation timestamp is invented.
- Python writer and Rust still apply per-frame acknowledgement and the
  existing bounded 1-frame overlap, cancellation and NVENC drain.

In PowerShell, after building the updated worker:

\`\`\`powershell
$env:PLAYLIST_CANVAS_NATIVE_PIPELINED = "1"
$env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS = "1"
$env:PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS = "1"
$env:PLAYLIST_CANVAS_NATIVE_LAYER_REUSE = "1"
# Run the exact same 30 second project as previous benchmarks.
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_LAYER_REUSE
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PIPELINED
\`\`\`

The native report adds \`frame_reuse_enabled\`, \`frame_reused_planes\`,
\`frame_reused_bytes\`, and \`frame_transport="binary-v2"\`.
Check actual \`frame_transport_bytes\` and \`native_stream_wall_fps\`:
a source with frequently changing lyrics and visualizers can have relatively
few reuse hits, and additional SHA-256 verification may even slow it down.
The experiment does **not** automatically become the production default.

## 실험: GPU 내보내기의 CPU QImage 변환 병렬화 (2026-11-11)

기존 `accelerated` 프로필은 유지한다. 새 `cpu_parallel` 프로필을 선택하면
GPU 내보내기의 **Qt Canvas·오디오 반응 이미지가 완전히 그려진 후** BGRA 픽셀
변환만 독립적인 CPU 작업자(최대 2개)에서 진행한다.

- 내보내기 설정 → Rust GPU → **고속 + CPU 병렬 (실험)**으로 선택
- Qt `QGraphicsScene`, `QPainter`, 가사·키프레임·Canvas 원본은 반드시 GUI
  스레드에서 실행하며 작업자에 공유하지 않는다. 작업자에는 완성된 `QImage`
  읽기 전용 복사본과 변환 함수만 전달한다
- PNG/JPEG 중간 파일은 생성하지 않으며, 기존 BGRA8 직선 알파,
  native layer Z 순서, per-frame PTS·ACK, Compact ROI·binary-v2 참조 규칙을 유지한다
- 프레임 N의 변환을 기다리는 동안 기존 1프레임 선행 생성 기능으로 GUI가 N+1을
  그릴 수 있다. BGRA 작업자는 최대 2개, 기존 native outstanding frame 최대 2개로 제한
- 이미 GPU 가속 모드를 쓰던 프로젝트에는 **자동 활성화되지 않는다**.
  CPU 변환 스레드가 빨라져도 메인 Qt 페인트가 지배적인 프로젝트라면 처리 FPS는
  개선되지 않거나 오히려 느릴 수 있으므로 실측 A/B가 필요하다
- 안전한 롤백: UI의 `고속 (실험)`으로 돌아가거나 개발 CLI에서 아래 옵션을 제거

```powershell
# 개발 CLI 테스트의 경우만: GUI에서는 환경변수 변경 금지
$env:PLAYLIST_CANVAS_NATIVE_PIPELINED = "1"
$env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS = "1"
$env:PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS = "1"
$env:PLAYLIST_CANVAS_NATIVE_LAYER_REUSE = "1"
$env:PLAYLIST_CANVAS_NATIVE_PARALLEL_BGRA = "1"
# 동일한 프로젝트·해상도·fps에서 30초 또는 60초 내보내기 테스트 실행
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PARALLEL_BGRA
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_LAYER_REUSE
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS
Remove-Item Env:PLAYLIST_CANVAS_NATIVE_PIPELINED
```

보고서 `native_report.cpu_parallel_bgra_frames`는 비동기 BGRA를 포함한
프레임 수, `raster_cache.cpu_parallel_bgra_submissions`는 작업자에게
위임한 Canvas/동적 레이어 수를 의미한다.
`raster_cache.cpu_parallel_bgra_peak_workers`는 실제 동시 작업자 최대 수(0~2),
`raster_cache.cpu_parallel_bgra_work_seconds`는 병렬 작업자별 변환 시간의 합계다.
작업자 시간은 다른 렌더링과 겹칠 수 있으므로 전체 경과 시간에 더하지 않는다. 실제 성능 비교 기준은
`native_stream_wall_fps`, `native_stream_elapsed_seconds`,
전체 메모리 사용량과 동등한 BGRA/NV12 출력이다.

이 작업은 **CPU 기반 전체 Qt 페인트 병렬화가 아니다**. 여러
`QGraphicsScene`을 하나의 GUI 스레드 밖으로 무작정 이동시키지 않으며,
GPU 직접 가사·도형 페인팅은 후속 별도 단계로 취급한다.
