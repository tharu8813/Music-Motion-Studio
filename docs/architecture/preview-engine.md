# 실시간 미리보기 엔진 (Rust · Direct3D 11)

`native/preview_engine`은 편집기 **미리보기 전용** 확장 모듈(`music_motion_preview_engine`)입니다.
내보내기 경로(`native/gpu_export_core`, 인코더, Mux)와 코드를 공유하지 않으며 결과 파일에 영향을 주지 않습니다.

## 역할 분담

| 단계 | 담당 | 스레드 |
| --- | --- | --- |
| Canvas·가사·텍스트 래스터화 | Qt (`CanvasSnapshot`, 내보내기와 같은 그리기 코드) | GUI |
| 바뀐 레이어 픽셀 전달 | `app/preview/native_preview_surface.py` | GUI |
| 업로드, YUV 변환, 합성, 확대·축소, 수직 동기 | Rust 엔진 | `preview-engine` (GIL 없음) |

Rust를 고른 이유는 업로드·합성·수직 동기 대기를 GIL과 GUI 스레드 밖으로 옮길 수 있기 때문입니다.
Canvas 그리기까지 옮기면 미리보기와 내보내기의 그림이 달라질 수 있어 Qt에 남겼습니다.

## 폴백

Rust D3D11 → OpenGL(`GpuTexturePreviewSurface`) → CPU. 모듈이 없거나, Windows가 아니거나,
장치를 만들지 못하거나 잃으면 재생을 유지한 채 다음 단계로 넘어갑니다.

## 지켜야 할 조건

- **장면 시각은 `_scene_seconds()`로 읽습니다.** 타임라인 위젯 값은 1/100초 단위라서 그대로 그리면
  초당 100장면에서 막히고, 60 FPS에서 10 ms와 20 ms 간격이 번갈아 나타납니다.
- **재생 중에는 틱 한 번에 한 번만 그립니다.** 비주얼라이저 작업 결과는 다음 틱이 가져갑니다. 도착할 때마다
  갱신하면 같은 순간을 두 번 그리고 품질 모드의 FPS 상한도 넘습니다.
- **표시 영역보다 큰 Canvas를 그리지 않습니다**(`_update_viewport_scale`). 레이어가 화면에 1:1로 놓입니다.
- **네이티브 창은 `_EngineWindow` 하나뿐이어야 합니다.** Qt는 네이티브 위젯의 형제까지 네이티브로 바꾸고,
  그러면 반투명 위젯에 잔상이 남고 마우스 입력이 끊깁니다. 전체 화면 컨트롤, 성능 모니터, 오류 배너는
  `set_overlay_widgets()`로 엔진이 합성하고 입력은 Qt가 그대로 받습니다.
- 엔진의 Win32 창은 `WM_NCHITTEST`에 `HTTRANSPARENT`로 답해 마우스를 편집기 창으로 통과시킵니다.
  창을 비활성으로 만드는 것만으로는 부족하며, `QTest`나 `PostMessage`는 Windows의 창 판정을 거치지 않아 이 문제를 찾지 못합니다.

## 측정

`tools/performance_benchmark.py preview --quality quality --display-refresh`, 창 1800×1000,
RTX 5060, 2560×1440 300 Hz. 초당 새 장면 수이며
2026-12-22에 5초씩 잰 값입니다. 다른 작업이 함께 돌던 PC라 실행마다 차이가 있어 범위로 적습니다.

| 장면 | 이전 | 적용 후 |
| --- | --- | --- |
| 가사 | 77–83 | 119–155 |
| 영상 1개 + 비주얼라이저 + AutoMix + 가사 | 43–44 | 89 |

내보내기가 동시에 돌던 때 번갈아 잰 값은 가사 65 → 100–119, 통합 30 → 50–60입니다(중복 갱신 제거 전).

`균형`(최대 60 FPS, 캔버스 75%, 720p 프록시)은 두 장면 모두 59–60입니다. 이전 `균형`은 30 FPS 제한에 캔버스 55%였습니다.

남은 비용은 대부분 GUI 스레드에서 도는 Qt 가사 그리기입니다.

## 개발

`python scripts/setup_rust_native.py`가 두 확장을 함께 빌드·설치합니다.
`cargo test --release --manifest-path native/preview_engine/Cargo.toml`과
`python -m unittest tests.test_native_preview_engine`으로 확인합니다.
