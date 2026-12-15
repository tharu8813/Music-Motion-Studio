# MotionCore 렌더링 엔진 단일화 설계 및 로드맵

작성일: 2026-12-16 · 기준 커밋: `07319fb3` (`release/1.4.3.0`) · 연계 이슈: [#469](https://github.com/tharu8813/Music-Motion-Studio/issues/469)

## 1. 목표 및 브랜드 명칭

Music Motion Studio의 기존 Rust GPU 렌더링 엔진을 **MotionCore**로 제품화·브랜딩하고, 장기적으로 독립적인 FFmpeg 레거시 렌더링 엔진을 안전하게 제거하여 단일 렌더링 엔진 체제(목표 버전 `1.5.0.0`, 중간 전환 후보 `1.4.4.0`)로 전환한다.

- 엔진 이름: **MotionCore**
- 전체 명칭: **MotionCore Rendering Engine**
- 브랜드 문구: **Music Motion Studio, powered by MotionCore.**
- 한국어 표기: **MotionCore 렌더링 엔진**
- 내부 구현 언어인 Rust는 기술 문서·개발 환경 안내에만 유지하고, 일반 사용자에게 표시되는 제품 명칭으로 사용하지 않는다.

### 상표 및 명칭 충돌 조사 (STEP 1 사전 검토)

공개 브랜드 적용 전 웹 조사에서 다음 기존 명칭 사용 사례가 확인되었다.

1. **MotionCore (Blender Add-on)**: Superhive(구 Blender Market)에 등록된 3D 영상 애니메이션·모션 디자인용 Blender 애드온. (가장 유사한 영상/모션 제작 소프트웨어 영역)
2. **MotionCore (AI 연구)**: 물리 기반 제어 가능 비디오 생성 연구 프레임워크 명칭.
3. **MotionCore (임베디드/산업 제어)**: Movea의 과거 반도체 IP 상표, Parker Hannifin의 산업용 모션 제어 API 및 시뮬레이터 스위트 등.

> **권고**: 1.4.4.0/1.5.0.0 정식 공개 및 상표/패키지 메타데이터 반영 전, 특히 Blender 애드온(영상 모션 도구)과의 명칭 혼동 및 상표 등록 가능성에 대해 사용자의 최종 확인이 필요하다.

---

## 2. STEP 0: 1.4.3.0 출시 후보 보호 현황

- 브랜치/PR: `release/1.4.3.0` (`07319fb3`), PR #706 (`codex/render-release-hardware-acceptance` → `main`), `MERGEABLE`, GitHub Actions 14/14 · PR 검사 24/24 성공.
- 검증된 설치 파일: `release-candidate\1.4.3.0\Music Motion Studio-1.4.3.0-setup.exe`
  - SHA-256 일치 확인: `1f2068b15c3509e10e989a7214ed5b46625498646447e4603ed63f65c1701feb`
- 1.4.3.0 릴리스 노트([docs/releases/1.4.3.0.md](../releases/1.4.3.0.md)), 인수인계 문서([docs/RENDER_HANDOFF.md](../RENDER_HANDOFF.md), [docs/RENDER_RELEASE_ACCEPTANCE.md](../RENDER_RELEASE_ACCEPTANCE.md)) 보존 완료.
- 1.4.3.0 후보에는 MotionCore 브랜딩이나 레거시 삭제를 섞지 않으며, 본 작업은 별도 누적 개발 브랜치 `feat/motioncore-unification`에서 진행한다.
- `main` 병합, 태그(`1.4.3.0`) 생성, GitHub Release 공개는 사용자 승인 후 진행한다.

---

## 3. STEP 1: MotionCore 브랜딩 변경 대상 조사

| 영역 | 대상 파일 | 초기 적용 범위 (안전) | 후속 단계 (검증 후) |
|---|---|---|---|
| 내보내기 설정 UI | `app/dialogs/export_settings_dialog.py` | `MotionCore (베타)` / `MotionCore (Beta)`, 툴팁, 해상도 경고, 품질 안내 | STEP 8에서 엔진 선택 콤보 제거 |
| 렌더링 컨트롤러/오류 | `app/controllers/export_controller.py` | 진행 창 엔진 요약, 시작 불가/오류 메시지(`MotionCore 렌더링 오류` 등) | 내부 로그·예외 클래스 호환 유지 |
| 렌더링 진행 표시 | `app/renderer/render_worker.py`, `app/dialogs/export_progress_dialog.py` | 진행 문자열 `MotionCore: {done}/{total} frames`, 파서 하위 호환(`MotionCore\|Rust GPU`) | STEP 8에서 장치/처리방식/인코더 표시 확장 |
| 프로그램 정보 | `app/dialogs/about_dialog.py` | `Music Motion Studio, powered by MotionCore.` 및 렌더링 엔진 정보(검토 후) | 진단 텍스트에 어댑터/엔진 정보 포함 |
| 도움말(한/영) | `app/dialogs/help_content.py` | 엔진 비교·진행 단계·영상 요소·성능 안내를 MotionCore 기준으로 갱신(검색어 양쪽 유지) | STEP 10 이후 레거시 항목 정리 |
| README / 개발 문서 | `README.md`, `PACKAGING.md` | 사용자 제품 표기 분리, Rust 개발 환경 기술 표기 유지 | STEP 11에서 최종 정리 |
| 실행 파일/PE 리소스 | `native/gpu_export_core/Cargo.toml`, `build.rs`, `scripts/verify_render_engine_branding.ps1`, `playlist_canvas.spec`, `setup.iss`, CI | **초기 단계 유지** (`MusicMotionRenderEngine.exe` 및 탐색/종료 경로 보존) | STEP 11에서 `MotionCore.exe` 전환 및 업그레이드 정리 검증 |
| 과거 릴리스 노트 | `docs/releases/*.md`, `docs/release-notes/*.json` | **변경 금지** (역사적 명칭 보존) | 유지 |

---

## 4. STEP 2: 기존 렌더링 구조 분석 및 레거시 기능 호환성 매트릭스

기존 로드맵 [#469](https://github.com/tharu8813/Music-Motion-Studio/issues/469) (STEP 0~11)와 본 MotionCore 전환 계획을 연결하여 실제 코드 기준으로 분류한다.

### 상태 범례
- **MotionCore 구현 완료**: 코드 구현 및 핵심 자동화/실장치(RTX 5060) 검증 완료
- **구현 완료, 검증 필요**: 코드 구현됨, 실장치·미리보기 정합성·조합 회귀 검증 필요
- **부분 지원**: 일부 조합·코덱·조건만 지원하며 미지원 시 fail-closed
- **레거시 전용**: 현재 FFmpeg 레거시 경로에서만 지원
- **미구현**: MotionCore 및 공통 경로에 아직 없음
- **제거 가능한 중복 구현**: 단일화 완료 후(STEP 10~11) 제거 대상

### 기능 호환성 매트릭스

| 기능 영역 | 현재 상태 | 코드 근거 (`app/` · `native/`) | 비고 / #469 연결 |
|---|---|---|---|
| 렌더링 진입점·오케스트레이션 | **MotionCore 구현 완료** | `export_controller.py`, `render_worker.py`, `native_project_export.py` | `native_gpu` / `ffmpeg` 분기 공존 (#471) |
| 정적/동적 Canvas 프레임 합성 (GPU) | **MotionCore 구현 완료** | `native_project_frames.py`, `native_parallel_frames.py`, `native_layer_cache.py`, `d3d11_qt_canvas_stream_export.rs` | D3D11 하드웨어 어댑터 전용; RTX 5060 장시간 검증 (#474, #479) |
| CPU 대체 화면 합성 (비-D3D11/무-GPU) | **구현 완료, 검증 필요** (1차 WARP 경로) | `d3d11_nv12.rs` (`new_warp`), `d3d11_ffmpeg_encoder.rs` (`new_bgra`), `d3d11_qt_canvas_stream_export.rs` (`--compositor-backend auto\|gpu\|warp`) | Windows 11 실측: WARP는 `VIDEO_SUPPORT`/DXVA 미지원(`0x887A0004`) → HLSL 셰이더(`AffineLayerRenderer`+`CanvasLayerFlattener`)로 BGRA 합성 후 FFmpeg BGRA 파이프→`libx264` 15프레임 실출력·디코딩 검증 완료. WARP+비디오 레이어 SW 프레임 공급 및 1080p 정합성 추가 검증 필요 |
| 정적 소스 (image, logo, watermark, background, album_cover, shape, progress_bar) | **MotionCore 구현 완료** | `native_project_support.py`, `native_canvas_layer_packets.py` | 표지 교체·음악 반응 조합 지속 검증 (#472) |
| 텍스트·시간·트랙 목록·현재 재생 중 | **MotionCore 구현 완료** | `native_text_layers.py` | 일반 텍스트 벡터 외곽선 적용, 시간/목록/재생 중은 Canvas 합성 (#473) |
| 가사 렌더링 및 순차 이동(Cascade) | **MotionCore 구현 완료** | `export_timeline.py`, `frame_state.py`, `lyrics_renderer.py` | 30 FPS 14개 프레임 정합성 확인; 변속 TTML/번역 실출력 추가 확인 (#473) |
| 동적 오디오 레이어 (비주얼라이저·파형·레벨 미터·파티클) | **MotionCore 구현 완료** | `native_dynamic_layers.py`, `native_bar_layers.py`, `native_radial_layers.py`, `native_particle_layers.py` | 24대역 저음과 오버레이 분리 완료 (#472, #474) |
| Canvas 음악 반응형 효과 | **MotionCore 구현 완료** | `app/models/source.py` L477, `canvas_snapshot.py` L1626-1645, `native_dynamic_layers.py` | 코드 정밀 조사 결과 기존 앱(레거시 포함)에서도 `BACKGROUND`, `TEXT`, `LYRICS`만 음악 반응을 지원(`IMAGE`/`ALBUM_COVER`/`SHAPE` 미존재) → MotionCore가 기존 기능 100% 지원 |
| 비디오 입력 컨테이너·코덱 | **부분 지원** (SDR 8-bit SW 디코더 이관) | `native_video_sw_decoder.py`, `native_project_video.py`, `native_project_export.py` | SDR 8-bit H.264 MP4/MOV/M4V는 무변환 DXVA 고속 경로 유지. 비-H.264(HEVC/VP9/AV1/MPEG-4 등)·추가 컨테이너(MKV/WebM/AVI 등)·VFR·회전·비-4:2:0 SDR은 FFmpeg SW 디코더로 임시 스테이징 CFR 정규화 이관. **HDR/10-bit는 색공간·톤매핑 파이프라인 별도 구현 전까지 명시적 거부(fail-closed)** |
| 비디오 변환·키프레임·마스크·테두리·블러·그림자·모션 | **구현 완료, 검증 필요** | `native_project_video.py` L61-302 | 위치·크기·회전·투명도 키프레임, 마스크 8종, 내부 테두리, Box Blur, 도형형 그림자, built-in/Flip/Custom 등장·퇴장, 반복 모션 11종, 일반 `contain` fit mode 구현 완료. 단, **비디오 + 그라데이션/외곽선/개인색상 조합, `contain`+마스크/테두리/블러/그림자 조합, 기타 키프레임 필드는 레거시 전용** (`video_muted`는 레거시에서도 오디오를 섞지 않음) |
| 오디오 믹싱·효과·볼륨/EQ | **MotionCore 구현 완료** | `ffmpeg_renderer.py` (`prepare_playlist_audio`) | 양쪽 엔진 공통 사용; STEP 10에서도 보존 |
| 곡 전환 (Gapless / Crossfade / AutoMix) 및 빈 구간 | **MotionCore 구현 완료** | `native_project_transitions.py`, `native_project_support.py` | Gapless·Crossfade·AutoMix 및 **곡 사이 빈 구간(presentation gap)** 프레임 해석(`ExportTimelinePlanner` 동일 규칙) 이관 완료 |
| 프리셋 및 프로젝트 호환성 | **구현 완료, 검증 필요** | `project_export_preferences.py`, `models/project.py` | `native_gpu`/`ffmpeg` 키 및 CQ/CRF/QP/ICQ 마이그레이션 계층은 STEP 7에서 완성 (#477) |
| 자막(LRC/SRT) 및 오디오 전용(MP3/M4A/WAV/FLAC/OGG) 내보내기 | **MotionCore 구현 완료** (공통) | `export_controller.py`, `ffmpeg_renderer.py` | 독립 유지, 레거시 영상 경로 제거 대상 아님 |
| 영상 인코딩 및 컨테이너 Mux | **부분 지원** | `native_gpu_stream.py`, `native_ffmpeg_encoder.py`, `native_gpu_export.py` | MP4/MOV/MKV 및 H.264/HEVC 지원. **NVIDIA NVENC(H.264/HEVC)와 CPU(libx264/libx265)만 실측 완료; AMD AMF·Intel QSV는 구현 완료, 실장치 미검증** (#475) |
| 출력 해상도·비율 제약 | **부분 지원** | `native_gpu_limits.py`, `export_controller.py` L1627 | 짝수 64×64~3840×2160 및 캔버스 동일 비율만 허용; 그 외 해상도·비율은 레거시 전용 |
| 출력 검증 (FFprobe)·작업 취소·장애 복구·임시 파일 정리 | **MotionCore 구현 완료** | `native_gpu_export.py`, `native_gpu_stream.py`, `native_parallel_frames.py`, `cancellable_subprocess.py` | 강제 종료 주입 및 취소·재시도 검증 완료; **실제 GPU 장치 손실(DXGI_ERROR_DEVICE_REMOVED)은 미검증** (#475, #481) |
| 레거시 파이프/중간영상 영상 렌더링 경로 | **제거 가능한 중복 구현** (STEP 10) | `preview/export_session.py`, `canvas_process_stream.py`, `canvas_pipe.py`, `png_frame_staging.py`, `static_video_stream.py`, `ffmpeg_renderer.py`의 영상 필터/파이프 분기 | STEP 3~9 완료 및 사용자 최종 승인 전까지 보존 (#476) |

---

## 5. STEP 5: CPU 대체 렌더링 경로 기술 설계

> **핵심 원칙**: CPU 소프트웨어 인코딩(`libx264`/`libx265`)과 CPU 화면 합성은 별개다. 현재 `d3d11_nv12.rs`는 소프트웨어 어댑터(WARP)를 명시적으로 거부하므로, Direct3D 11 하드웨어 가속이 없는 PC에서는 `libx264`가 있어도 MotionCore로 렌더링할 수 없다.

### 대안 비교

| 대안 | 성능 | 호환성 | 유지보수성 | 출력 정합성 | 개발 비용 | 평가 |
|---|---|---|---|---|---|---|
| **A. D3D11 WARP 소프트웨어 렌더링** (`D3D_DRIVER_TYPE_WARP` 허용) | 중 (CPU 멀티코어 SIMD 셰이더 실행, 1080p 가능) | 높음 (Windows 10/11 기본 내장, GPU/드라이버 불필요) | **매우 높음** (기존 HLSL 셰이더·패킷·파이프·인코더 100% 재사용) | **매우 높음** (GPU 경로와 동일 셰이더·수식 사용) | **낮음** | **1차 권장 경로** (단, 비디오 디코딩 DXVA 미지원 시 소프트웨어 디코더 경로 결합 필요) |
| **B. Qt Canvas 기반 CPU 합성 공통화** | 중~하 (프레임당 QPainter + Python/NumPy 합성) | 매우 높음 (D3D11 자체가 깨진 환경에서도 동작) | 중 (Canvas/오버레이 코드는 이미 존재, 비디오·동적 레이어 통합 필요) | 높음 (미리보기 CPU 폴백과 동일 코드) | 중 | **2차 최후 안전망** (WARP마저 불가하거나 셰이더/D3D11 초기화 실패 시) |
| **C. Rust CPU 소프트웨어 합성기 신규 구현** | 중~상 | 매우 높음 | 낮음 (GPU 셰이더와 별개로 마스크/블러/그림자/색보정 이중 유지보수) | 중 (수식 미세 오차 지속 관리 필요) | 매우 높음 | 비권장 (중복 구현 비용 과다) |
| **D. GPU/CPU 혼합(하이브리드) 렌더링** | 상 (가능한 단계만 GPU, 실패 시 WARP/CPU) | 높음 | 중~높음 | 높음 | 중 | **최종 권장 구조 (A + 비디오 SW 디코딩 + B 안전망)** |

### 권장 아키텍처 (MotionCore 통합 파이프라인)

```text
Music Motion Studio
  └─▶ MotionCore Rendering Engine (단일 진입점)
        ├─▶ 1. 렌더링 계획 및 기능 호환성 검사 (Preflight)
        ├─▶ 2. 장치·인코더 탐지 (렌더링 장치와 인코딩 장치 분리)
        │       ├─ 렌더링 백엔드 선택:
        │       │    ① D3D11 Hardware GPU (NVIDIA / AMD / Intel)
        │       │    ② D3D11 WARP Software Adapter (GPU 가속 불가 시, 명시적 CPU 합성 모드)
        │       │    ③ Qt/CPU Software Compositor (D3D11 초기화 자체 불가 시 최종 안전망)
        │       ├─ 비디오 디코딩 백엔드:
        │       │    ① DXVA / Media Foundation (지원 SDR H.264 MP4/MOV/M4V)
        │       │    ② FFmpeg 소프트웨어 디코더 파이프 (비-H.264/VFR/HDR/WARP 환경)
        │       └─ 인코더 선택 (사용자 명시 선택은 절대 자동 변경 금지):
        │            ① H.264 NVENC (워커 내 고속 경로)
        │            ② NVENC HEVC / Intel QSV / AMD AMF / MF (NV12 파이프 + 짧은 실인코딩 프로브)
        │            ③ CPU libx264 / libx265 (하드웨어 인코더 불가 시 자동 선택)
        ├─▶ 3. 오디오 믹싱(공통 prepare_playlist_audio) 및 컨테이너 Mux (MP4/MOV/MKV)
        └─▶ 4. 최종 출력 검증 (FFprobe 프레임/PTS/오디오 싱크) 및 임시 파일 정리
```

### 구현 핵심 요구사항
1. **명시적 모드 분리**: `d3d11_nv12.rs`에서 기본값은 계속 하드웨어 어댑터를 우선하되, `--compositor-backend auto|gpu|warp` 옵션을 도입해 하드웨어 측정과 WARP 소프트웨어 합성을 엄격히 분리·기록한다(`native_report`에 실제 사용된 `compositor_backend`와 `adapter_name` 명시).
2. **비디오 디코딩 연동**: WARP 모드 또는 비-H.264/VFR 입력에서는 DXVA 디코더 대신 FFmpeg 소프트웨어 디코더에서 NV12/BGRA 프레임을 공급해 동일 합성 파이프라인으로 통과시킨다(STEP 3의 레거시 코덱 이관과 자연스럽게 통합).
3. **안전한 실패 처리**: GPU 합성 실패 시 기존 작업자·임시 파일·출력 파일 보호를 완전히 마친 뒤, 사용자 동의 정책에 따라 WARP/CPU 경로로 재시도하거나 중단한다.

---

## 6. 단계별 구현 계획 및 검증 기준 (STEP 1~12)

| 단계 | 핵심 작업 | 검증 기준 |
|---|---|---|
| **STEP 1** | 사용자 UI·오류·진행·도움말을 MotionCore로 브랜딩 (내부 키·실행 파일명 유지) | UI/도움말/진행률 표적 테스트 통과, `1.4.3.0` 후보 무변경, 상표 조사 보고 |
| **STEP 2** | 호환성 매트릭스 확정 및 #469 연결 | 본 문서 작성 완료, 코드 근거 일치 |
| **STEP 3** | 레거시 전용 기능 이관 (비-H.264/VFR 디코딩, 나머지 음악 반응 Canvas, 비디오 그라데이션/외곽선/contain, 곡 사이 빈 구간) | 이관 기능별 단위·실출력 회귀 테스트 통과, 미지원 조합 fail-closed 유지 |
| **STEP 4** | 렌더링 장치·인코더 탐지 분리, 복수 GPU 선택, 짧은 실인코딩 프로브, 사용자 선택 인코더 불변 보장 | NVENC·libx264/265 실출력, 미지원 인코더 거부 테스트, AMD/Intel 실장치 결과 또는 미검증 명시 |
| **STEP 5** | D3D11 WARP CPU 대체 합성 경로 및 SW 비디오 디코딩 연동 구현 | GPU 하드웨어 가속 비활성 환경에서 1080p 출력 성공, 프레임·PTS·오디오 검증 |
| **STEP 6** | 미리보기↔내보내기(GPU/CPU) 대표 기능 정합성 검증 | 가사·키프레임·반복·비주얼라이저·전환·AutoMix ROI 비교 및 허용 오차 기록 |
| **STEP 7** | `.pvsproj`·프리셋·QSettings·자동저장 마이그레이션 (멱등성, CQ/CRF 분리 유지, 최대 60 FPS) | 구버전 프로젝트 왕복·자동저장 복구·반복 마이그레이션 테스트 통과 |
| **STEP 8** | 렌더링 UI 통합 (장치/처리방식/인코더/FPS/속도/ETA 표시, 단일화 완료 시 엔진 선택 제거) | UI/번역 테스트 통과, 기존 고급 설정 유지 |
| **STEP 9** | 취소·재시도·기존 파일 보호·자식 프로세스·임시 파일·메모리 정리 보존 검증 | 장애 주입·취소·재시도 회귀 통과, 실제 장치 손실 미검증 명시 |
| **STEP 10** | 사용자 승인 및 백업 브랜치 생성 후 독립 FFmpeg 레거시 영상 경로 제거 (공통 FFmpeg 유지) | 전제 조건 체크리스트 100% 충족 + 사용자 승인 |
| **STEP 11** | 미사용 코드·UI·도움말·패키징 정리, `MotionCore.exe` 전환 검토 및 업그레이드 정리 검증 | 배포/설치/업그레이드 CI 통과, 기존 테스트 무력화 금지 |
| **STEP 12** | 최종 실사용 검증(1080p60/4K60, 설치·업데이트, GPU/CPU) 및 `1.5.0.0` 출시 승인 요청 | 전체 필수 CI 100% 통과 + 실장치 증거 정리 |
