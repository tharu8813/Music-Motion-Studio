# MotionCore STEP 10 레거시 제거 사전 판정 및 STEP 11~12 실행 계획

작성일: 2026-12-16 · 브랜치: `feat/motioncore-unification` · 누적 Draft PR: [#707](https://github.com/tharu8813/Music-Motion-Studio/pull/707)

---

## 1. STEP 10 레거시 엔진 제거 사전 판정 체크리스트

| # | 항목 | 판정 | 근거 및 비고 |
|---|---|---|---|
| 1 | 레거시 전용 주요 기능 이관 | **PARTIAL** | 곡 사이 빈 구간(presentation gap), 비-H.264/추가 컨테이너/VFR/회전/비정상 `start_time` SDR 8-bit 및 SDR 10-bit SW 정규화, 일반 `contain` fit mode, 전체 키프레임(15종)·Canvas 음악 반응 이관 완료. **잔여 제한**: 실제 HDR(PQ/HLG/BT.2020) 입력은 전용 톤 매핑 구현 전까지 fail-closed(기존 레거시도 톤 매핑 없이 단순 8-bit 변환), 비디오+그라데이션/외곽선/개인색상 및 `contain`+마스크/테두리/블러/그림자 조합, 짝수 64×64~3840×2160 및 캔버스 동일 비율 외 해상도 |
| 2 | GPU 합성 및 인코딩 검증 | **PASS** (NVIDIA) / **PARTIAL** (AMD·Intel) | RTX 5060에서 1080p60/4K60 장시간(15곡·52분·187,844프레임) + 대표 복합 프로젝트(1080p30/4K60, NVENC·libx264, MP4·MOV) 실출력·디코딩 검증 완료. Intel 내장 그래픽은 사용자 과거 성공 사례만 존재(QSV 미확정), AMD AMF 실장치 미보유로 미검증 |
| 3 | WARP CPU 대체 합성 및 인코딩 검증 | **PASS** | Windows 11 `Microsoft Basic Render Driver` WARP에서 HLSL 합성 + BGRA 파이프 → `libx264`/`libx265` 1080p30/1080p60 MP4·MKV 대표 복합 프로젝트 실출력·디코딩 검증 완료 |
| 4 | 비디오 소프트웨어 디코딩 (`SwVideoSource` + `native_video_sw_decoder.py`) | **PASS** | WARP용 `SwVideoSource`(truncated frame 감지·stderr 교착 방지·시크/반복) + FFmpeg SW 정규화(HEVC/VP9/MPEG-4/MKV/WebM/SDR 10-bit/VFR 패킷 검사/중복 방지/취소 정리) 실측 검증 완료 |
| 5 | 대표 복합 프로젝트 E2E 검증 | **PASS** | 음악 2곡·Crossfade·배경 음악반응·마스크/테두리/블러/그림자/키프레임 비디오·MKV contain SW 정규화 비디오·앨범 아트 반복 모션·32막대 비주얼라이저·가사 복합 프로젝트의 GPU(NVENC/libx264) & WARP(libx264/libx265) 6종 조합 전체 통과 |
| 6 | 프레임 및 오디오 정합성 | **PASS** | 6종 조합 전체 디코딩 종료 코드 0, 프레임 수(105/210) 및 오디오·영상 길이 일치, GPU vs WARP RGB24 비교(t=0.5s 글로벌 MAE 0.754 / 비디오 ROI 0.426 / 가사 ROI 1.419, t=2.2s 글로벌 MAE 0.790 / 비디오 ROI 0.449 / 가사 ROI 1.419) |
| 7 | 프로젝트 및 설정 마이그레이션 | **PASS** | `motioncore_migration.py`를 `project_export_preferences.py`에 실제 연결. `rust_gpu`/`motioncore`/`native_gpu`/`ffmpeg` 키 멱등 정규화, CQ/CRF 분리 유지, 원본 비파괴 확인 완료 |
| 8 | 취소 및 장애 복구 | **PASS** (모의/실프로세스) / **PARTIAL** (실제 TDR) | GPU/WARP 진행 중 취소·미완성 파일 미게시·동일 경로 재시도·작업자/FFmpeg 강제 종료 주입·정규화 취소 정리 검증 완료. 실제 GPU 드라이버 장치 손실(TDR)은 미검증 |
| 9 | 메모리 및 임시 파일 정리 | **PASS** | 6종 연속 대표 E2E 중 Python RSS 92.0→109.9 MiB로 안정 유지(누수 징후 없음), 임시 오디오/비디오 스테이징 디렉터리 종료·취소 시 자동 정리 |
| 10 | 사용자 UI 통합 준비 | **PASS** | 진행 창에 실제 백엔드·장치·인코더(`MotionCore (GPU · NVIDIA GeForce RTX 5060)` / `MotionCore (CPU · WARP)`) 실시간 표시 연결 완료. 엔진 선택 UI는 STEP 10 승인 전 유지 |
| 11 | 기존 버전 업데이트 호환성 | **PASS** (1.4.2.0→1.4.3.0 CI) | PR #707 Windows 빌드 검증 통과; 최종 커밋에 대한 전체 CI 및 설치본 업그레이드 재확인 진행 |
| 12 | 필수 GitHub CI | **IN PROGRESS** | `b2b571fe`에서 발견된 구 테스트 2건(`test_main_window_preview`, `test_native_project_ownership`) 수정 후 최신 커밋 재검증 예정 |

### 레거시 제거 사전 판정 결론

- **판정**: **조건부 승인 가능 (Conditional GO — 사용자 최종 승인 필요)**
- **근거**: MotionCore가 GPU(NVIDIA) 및 무-GPU(Windows D3D11 WARP + SW 비디오 디코딩 + CPU libx264/libx265) 양쪽 환경에서 대표 복합 프로젝트를 1080p30/1080p60 MP4·MOV·MKV로 안정 출력하고 GPU↔WARP 정합성(MAE < 0.8)까지 확보했습니다.
- **사용자 판단 필요 제한 사항**:
  1. AMD AMF / Intel QSV 실장치 미검증 (해당 장치에서도 D3D11 GPU 또는 WARP + CPU 인코딩 경로는 동작 가능하나 하드웨어 인코더 실측은 미완료).
  2. 실제 HDR(PQ/HLG/BT.2020) 영상 입력 및 비디오+그라데이션/외곽선, `contain`+마스크/테두리/블러/그림자 조합은 현재 fail-closed 상태.
  3. 1.4.4.0 중간 출시에서 MotionCore 기본 + 레거시 유지로 실사용자 피드백을 거친 뒤 1.5.0.0에서 레거시를 제거하는 단계적 경로, 또는 바로 STEP 10 제거에 착수하는 경로 중 사용자 결정이 필요합니다.

---

## 2. STEP 11~12 레거시 제거 및 1.5.0.0 출시 실행 계획 (승인 후 착수)

### 2.1 제거 대상 vs 보존 대상 (공유 FFmpeg 코드 엄격 분리)

| 구분 | 대상 모듈 / 경로 | 조치 |
|---|---|---|
| **제거 대상 (독립 레거시 영상 합성 경로)** | `app/preview/export_session.py`, `app/preview/canvas_process_stream.py`, `app/preview/export_canvas_capture.py`, `app/renderer/canvas_pipe.py`, `app/renderer/png_frame_staging.py`, `app/renderer/static_video_stream.py`, `ExportOrchestrator`의 레거시 영상 파이프 분기, `FFmpegRenderer.render`의 `PipedVideoInput` / `PipedStaticOverlayLayer` 전용 영상 필터 그래프 | 백업 브랜치(`backup/pre-legacy-removal`) 생성 후 단계적 제거 |
| **보존 대상 (MotionCore 공유 미디어 계층)** | `app/renderer/ffmpeg_renderer.py`의 `prepare_playlist_audio`(오디오 믹싱·효과·Crossfade·AutoMix), `direct_mux`(`PreparedVideoInput` → MP4/MOV/MKV mux), 오디오 단독 내보내기(MP3/M4A/WAV/FLAC/OGG), 자막 단독 내보내기(LRC/SRT), `app/services/export_validation_service.py`(FFprobe 검증), `app/renderer/render_worker.py`, `app/canvas/*` 및 `app/preview/canvas_snapshot.py`(편집·미리보기·MotionCore 프레임 생성 공용) | **반드시 보존** (필요 시 `app/renderer/media_muxer.py` / `audio_mixer.py`로 책임 분리) |

### 2.2 UI · 설정 · 패키징 · 실행 파일 · 테스트 정리 계획

1. **엔진 선택 UI 제거 (STEP 10 승인 후)**:
   - `ExportSettingsDialog`에서 `engine_combo` 및 `MotionCore (베타)` 베타 표기 제거, `MotionCore Rendering Engine` 단일 표시.
   - 기존 `.pvsproj` / `QSettings`의 `engine: "ffmpeg"` 저장값은 `motioncore_migration.py`에서 데이터 손실 없이 `native_gpu`(MotionCore 자동)로 멱등 변환.
2. **도움말 및 문서 정리**:
   - `help_content.py`의 `export_engines`(엔진 비교) 항목을 `MotionCore 렌더링 엔진 안내`(GPU/CPU 자동 전환, 지원 인코더, 출력 형식)로 통합.
3. **패키징·설치 프로그램·실행 파일명(`MotionCore.exe`)**:
   - 사용자 브랜드 최종 확정 후 `Cargo.toml`, `build.rs`, `native_project_export.py`, `playlist_canvas.spec`, `setup.iss`, `verify_distribution.py`, `verify_render_engine_branding.ps1`, `verify_installer_smoke.ps1`, `verify_installer_upgrade_smoke.ps1`, CI 워크플로를 일괄 전환.
   - Inno Setup `[InstallDelete]`로 업그레이드 시 구 `_internal\native\MusicMotionRenderEngine.exe` 잔존 파일 자동 정리 검증.
   - 설치 파일 크기 변화는 Rust 워커 1개 유지 + 레거시 Python 모듈 제거로 소폭 감소 예상.
4. **테스트 이전 및 삭제 근거**:
   - 레거시 전용 파이프/PNG 스테이징 테스트는 제거 사유를 기록한 뒤 삭제하고, 오디오 믹스·자막·컨테이너 mux·장애 복구·프로젝트 왕복 테스트는 모두 MotionCore 경로로 유지·이전.
5. **롤백 계획**:
   - 레거시 제거 착수 직전 `backup/pre-legacy-removal` 태그/브랜치 생성. 치명적 회귀 발견 시 해당 기준점에서 즉시 복구 가능.
6. **1.5.0.0 최종 릴리스 검증 계획**:
   - 전체 필수 GitHub Actions 통과, RTX 5060 1080p60/4K60 장시간 재검증(렌더링 경로 변경분 반영), WARP 1080p 대표 검증, 1.4.2.0/1.4.3.0→1.5.0.0 설치본 업그레이드 및 자동 업데이트 호환성 확인 후 최종 릴리스 승인 요청.
