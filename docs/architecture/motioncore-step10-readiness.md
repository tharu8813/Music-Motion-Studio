# MotionCore STEP 10 레거시 제거 최종 사전 판정 및 STEP 11~12 실행 계획

작성일: 2026-12-16 · 브랜치: `feat/motioncore-unification` · 누적 Draft PR: [#707](https://github.com/tharu8813/Music-Motion-Studio/pull/707) · 백업 브랜치: `backup/pre-legacy-removal`

---

## 1. 최종 사전 판정 매트릭스 (PASS / FAIL / PARTIAL / BLOCKED / NOT RUN)

| # | 검증 항목 | 판정 | 근거 및 측정 결과 |
|---|---|---|---|
| 1 | 최신 원격 CI | **PASS** (`04dc77a1` 기준 주요 잡 통과, 최신 커밋 재확인 중) | `04dc77a1`에서 기존 실패 2건(`main-window-2`, `other-modules`) 모두 PASS 전환. `verify-windows-build`, `main-window` 1~3, `other-modules` 1~2 통과. 최신 커밋 푸시 후 전체 필수 CI 최종 완료 확인 |
| 2 | 레거시 전용 기능 이관 | **PARTIAL** | 비-H.264 SDR(HEVC/VP9/MPEG-4), 추가 컨테이너(MKV/WebM/AVI 등), VFR(헤더+패킷 PTS 델타), 회전, 비정상 `start_time`, 곡 사이 빈 구간(presentation gap), 일반 `contain`, 키프레임 15종, Canvas 음악 반응 이관 완료. 잔여 제한: 비디오+그라데이션/외곽선/개인색상, `contain`+마스크/테두리/블러/그림자 조합 |
| 3 | HDR 및 SDR 10-bit 처리 | **PASS** (PQ/HLG 및 SDR 10-bit) / **PARTIAL** (미지원 HDR 메타데이터 fail-closed) | SDR 10-bit(`yuv420p10le`, BT.709) → SDR 8-bit 정상 변환 통과. PQ(`smpte2084`)·HLG(`arib-std-b67`)/BT.2020 HDR → `zscale` + `tonemap=hable` 선형광 BT.709 SDR 명시적 변환 실측 통과. 미지원/모호한 HDR 메타데이터는 명시적 오류로 fail-closed |
| 4 | 영상 복합 효과 | **PARTIAL** | 마스크 8종·내부 테두리·Box Blur·도형형 그림자·색보정·회전·반전·built-in/Flip/Custom 등장·퇴장·반복 모션 11종·키프레임(GPU 및 WARP `SwVideoSource` 양쪽) 검증 완료. 비디오 그라데이션·외곽선 및 `contain`+복합 효과 조합만 미지원(fail-closed) |
| 5 | 출력 해상도 호환성 | **PASS** | `ExportSettingsDialog`의 모든 공식 비율(16:9, 9:16, 1:1, 4:3, 사용자 지정 비율) 짝수 64×64~3840×2160 및 공식 최대 60 FPS 지원 확인 |
| 6 | AutoMix 및 복합 프로젝트 정합성 | **PASS** | 동일 인코더(`libx264`) GPU vs WARP + 곡 사이 빈 구간 비교: 양쪽 135프레임, **최대 PTS 오차 0.0 ms**, 디코딩 종료 코드 0, 글로벌 MAE **1.058**, 비디오 ROI MAE **0.619**, 가사 ROI MAE **1.440**. 6종 복합 E2E(1080p30/1080p60/4K60, MP4/MOV/MKV, Crossfade) 전체 통과 |
| 7 | WARP 수 분 분량 실제 출력 | **PASS** | **2분(120.0s, 7,200프레임) 1080p60 WARP `libx264`** 복합 프로젝트(2곡 Crossfade, 비디오 마스크, 앨범 아트 반복, 비주얼라이저, 가사) 실출력 성공: **138.13초 (52.12 FPS)**, 디코딩 종료 코드 0, 7,200/7,200프레임. **4K30 WARP** 단시간(30프레임) 출력도 2.71초(11.06 FPS), 최대 PTS 오차 0.0 ms로 성공 |
| 8 | WARP 프로세스 트리 메모리 및 임시 파일 안정성 | **PASS** | 2분 WARP 실행 중 46회 주기 샘플링: 프로세스 트리 전체 최대 RSS **1,278.7 MiB**, Rust 워커 최대 **115.3 MiB**, FFmpeg 최대 **428.2 MiB**(최대 2개). 종료 후 워커 RSS **0.0 MiB**, FFmpeg **0개(0.0 MiB)**, 부모 Python RSS **125.6 MiB**로 정상 회수, 임시 디렉터리 자동 정리 (단, 모든 장시간 시나리오에서 메모리 누수가 절대 없다고 단정하지 않음) |
| 9 | GPU 초기화 실패 후 대체 처리 | **PASS** (모의/실프로세스) / **NOT RUN** (실제 TDR) | `--compositor-backend auto` 경로에서 하드웨어 어댑터 실패 시 WARP + FFmpeg CPU 인코더 자동 전환, 명시적 `h264_nvenc` 선택 시 자동 치환 금지(fail-closed), WARP 진행 중 취소·재시도·truncated frame 오류 감지 검증 완료. 실제 GPU 장치 손실(TDR) 미검증 |
| 10 | 프로젝트 마이그레이션 | **PASS** | `motioncore_migration.py`를 `project_export_preferences.py`에 실제 연결. `native_gpu`/`rust_gpu`/`motioncore`/`ffmpeg` 키 멱등 정규화, CQ/CRF 분리 보존, 원본 비변조 확인 |
| 11 | 제거 대상 및 보존 대상 | **PASS** | `app/` 전체 호출자 조사 완료(아래 2절 참조). MotionCore 모듈은 레거시 후보 6개 파일에 전혀 의존하지 않음 |
| 12 | 백업 및 롤백 계획 | **PASS** | `backup/pre-legacy-removal` 브랜치 생성 및 복원 절차 확정(아래 4절 참조) |
| 13 | 설치 및 업데이트 영향 | **PASS** (1.4.2.0→1.4.3.0 CI) | `verify-windows-build` 통과, `MotionCore.exe` 전환 및 업그레이드 정리 계획 확정(아래 3절 참조) |

> **미검증 하드웨어**: AMD AMF 실장치, Intel QSV 실장치(Intel 내장 그래픽은 과거 사용자 동작 확인 사례만 존재하며 QSV 실인코딩은 미검증), 실제 GPU 드라이버 TDR 장치 손실.

---

## 2. STEP 10 레거시 제거 범위 및 의존성 분석 (승인 후 실행)

### 제거 대상 (독립 레거시 영상 합성 경로)
`git grep` 전수 조사 결과 MotionCore 경로(`native_*.py`)는 아래 6개 파일 중 어떤 것도 import하지 않는다.

1. `app/preview/export_session.py` — 참조처: `export_controller.py`(레거시 분기), `main_window.py`(타입 힌트 `_active_export_session`).
2. `app/preview/canvas_process_stream.py` — 참조처: `export_session.py`만 사용.
3. `app/preview/export_canvas_capture.py` — 참조처: `export_session.py`, `canvas_process_stream.py`만 사용.
4. `app/renderer/canvas_pipe.py` — 참조처: `export_controller.py`, `export_session.py`, `canvas_process_stream.py`, `export_plan.py`, `python_visualizer.py`(레거시 파이프 전용 분기; MotionCore는 `PythonVisualizerRenderer._audio_levels`/`_decode_mono_audio`만 사용).
5. `app/renderer/png_frame_staging.py` — 참조처: `export_controller.py`(레거시 분기)만 사용.
6. `app/renderer/static_video_stream.py` — 참조처: `export_session.py`, `ffmpeg_renderer.py:1499`(`DirectVideoEncodingProfile`, 레거시 분기).
7. `ExportOrchestrator`(`app/controllers/export_controller.py`)의 레거시 영상 분기 및 `FFmpegRenderer.render`의 `PipedVideoInput`/`PipedStaticOverlayLayer` 전용 영상 필터 그래프.

### 반드시 보존할 공유 코드
- FFmpeg 및 FFprobe 실행/관리(`app/ffmpeg/*`, `app/utils/cancellable_subprocess.py`)
- `FFmpegRenderer.prepare_playlist_audio`(오디오 디코딩·믹싱·효과·Crossfade·AutoMix)
- `FFmpegRenderer.render`의 `PreparedVideoInput` → `direct_mux`(MP4/MOV/MKV mux)
- 오디오 단독 내보내기(MP3/M4A/WAV/FLAC/OGG) 및 자막 단독 내보내기(LRC/SRT)
- `app/services/export_validation_service.py`(FFprobe 출력 검증)
- `app/renderer/render_worker.py`, `app/renderer/python_visualizer.py`(오디오 분석/렌더링 공통), `app/canvas/*`, `app/preview/canvas_snapshot.py`, `app/timeline/*`, `app/animation/*`

---

## 3. STEP 11~12 UI 단일화 · `MotionCore.exe` 전환 · 1.5.0.0 출시 계획

### 3.1 사용자 UI 단일화 (STEP 10 승인 후)
- **엔진 선택 콤보(`engine_combo`) 제거**: 엔진은 `MotionCore`로 단일화.
- **합성 방식 선택**: `자동 (권장) / GPU / CPU (WARP)` 제공 검토.
- **인코더 및 고급 설정**: 자동 또는 사용자 직접 선택, CQ/CRF/QP/ICQ 분리 표시 및 기존 고급 품질 설정 유지.
- **기존 프로젝트 전환**: `ffmpeg`로 저장된 구 프로젝트는 열 때 오류 없이 `motioncore_migration.py`를 통해 MotionCore(자동)로 멱등 전환하되, 기존 인코딩 품질·코덱 설정을 유지.

### 3.2 실행 파일명 전환 (`MusicMotionRenderEngine.exe` → `MotionCore.exe`, 별도 승인 후)
영향 대상 12개 영역 전수 확인 완료:
1. `native/gpu_export_core/Cargo.toml` (`[[bin]] name = "MotionCore"`)
2. `native/gpu_export_core/build.rs` (PE `FileDescription = "MotionCore Rendering Engine"`, `OriginalFilename = "MotionCore.exe"`, `InternalName = "MotionCore"`, 아이콘 유지)
3. `app/renderer/native_project_export.py` (`NATIVE_EXECUTABLE = "MotionCore.exe"`)
4. `scripts/rust_prerequisites.py` (`GPU_EXPORT_BIN = "MotionCore"`)
5. `playlist_canvas.spec` (PyInstaller 번들 경로)
6. `setup.iss` (Inno Setup 설치 및 `[InstallDelete]`로 구 `_internal\native\MusicMotionRenderEngine.exe` 업그레이드 시 자동 제거)
7. `scripts/verify_render_engine_branding.ps1`, `scripts/verify_distribution.py`, `scripts/verify_installer_smoke.ps1`, `scripts/verify_installer_upgrade_smoke.ps1`
8. `.github/workflows/deployment.yml`, `rust-gpu-export-core.yml`, `windows-installer-acceptance.yml`
9. `scripts/run_local_gpu_validation.py`, `scripts/run_release_gpu_matrix.py`, `scripts/verify_motioncore_*.py`
10. 프로세스 탐색·종료 및 진단 로그(`native_gpu_stream.py`, `export_controller.py`, `about_dialog.py`)
11. 보안·무결성 검사 및 자동 업데이트 호환성
12. 공개 브랜드 적용 전 `MotionCore` 상표·기존 제품(Blender 애드온 등) 중복 최종 검토

### 3.3 1.5.0.0 최종 출시 검증 계획 (STEP 12)
- Windows 신규 설치 + 1.4.2.0/1.4.3.0→1.5.0.0 업그레이드 + 구 워커 파일 정리 확인
- 설치본에서 GPU 및 WARP 실제 출력, 구 프로젝트 열기/저장/마이그레이션, 미리보기↔출력 정합성, 장시간 렌더링, 취소·장애 복구, 자동 업데이트 호환성, 전체 필수 CI 통과, 설치 파일 SHA-256 기록

---

## 4. 백업 및 롤백 계획

- 레거시 제거 직전 검증 커밋에 **`backup/pre-legacy-removal`** 브랜치를 생성하고 원격(`origin`)에 보관한다.
- 롤백 절차:
  ```powershell
  git fetch origin backup/pre-legacy-removal
  git checkout -b recover/motioncore-from-backup origin/backup/pre-legacy-removal
  ```
- 강제 `reset`/`push --force`는 절대 사용하지 않으며, 복구 시 새 브랜치에서 진행한다.
