# 출시 우선 실제 PC 검증

기준 #705 (2cd9b82): 13/13 workflow 성공. 기존 원격 CI 증거를 재사용한다.
이 문서는 개발 종료를 위한 실제 장치 작업 묶음이며 전체 STEP 2–5/7–11 완료 증명이 아니다.
추가 성능 실험 및 미세 최적화는 중단하고 대표 프로젝트에서만 확인한다.

## 1. 준비

- 별도 깨끗한 체크아웃의 정확한 후보 SHA를 기록한다. 기존 작업 트리나 프로젝트를 초기화하지 않는다.
- 해당 HEAD로 Rust worker와 Python 확장을 준비한다. FFmpeg/FFprobe, NVIDIA 드라이버 및 nvidia-smi 확인.
- 기존 프로젝트 파일을 복사하여 짧은 16:9 대표 프로젝트를 준비한다. 실제 음악 2곡 이상, 가사, 표지, 비주얼라이저, 영상 및 실제 사용하는 애니메이션/전환을 포함한다. 영상 소스는 지원되는 H.264 MP4/MOV/M4V를 사용한다. 원본과 외부 미디어는 수정하지 않는다.
- 미지원 조합은 기존 FFmpeg 엔진이 필요하며 별도로 기록한다.

PowerShell (후보 체크아웃 루트, 프로젝트 경로는 실제 사본으로 바꾼다):

```powershell
python scripts/setup_rust_native.py
python scripts/rust_prerequisites.py
cargo build --locked --release --manifest-path native/gpu_export_core/Cargo.toml --bin MusicMotionRenderEngine
$worker = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
$out = Join-Path $env:TEMP ("mms-release-" + (Get-Date -Format yyyyMMdd-HHmmss))
python scripts/run_release_gpu_matrix.py --project "C:\Projects\representative-copy.pvsproj" --worker $worker --output-dir $out
```

기존 production full export CLI로 1080p/4K × 30/60/120 FPS를 각각 한 번 실행한다. 첫 곡만 자르는 smoke 모드나 A/B 실험은 사용하지 않는다. 출력 크기/FPS/디코딩 프레임/오디오 존재와 보고서, 프로젝트/worker 해시를 저장한다. 실패하면 중단하고 부분 결과를 남긴다. native_report의 실제 인코더/adapter 및 PTS/오디오 검증 결과도 확인한다. 자동 선택으로 실행되므로 NVENC를 사용했다고 가정하지 않는다. worker 해시는 빌드 출처 자체를 보장하지 않는다.

## 2. 실제 사용 확인 (한 번씩)

| 항목 | 최소 확인 |
|---|---|
| 영상/가사/반응 | 위 출력물에서 곡 시작, 전환, 가사 순차 이동, 영상 반복/키프레임, 오디오 반응을 미리보기와 같은 시각에 비교 |
| 입력/출력 형식 | MOV/M4V 실제 영상 재생 및 MP4 외 MOV/MKV 출력, 직접 선택한 인코더 유지. HEVC/CPU 인코더는 사용 가능한 경우 확인 |
| 취소 및 재시도 | 실제 UI에서 프레임 처리 중 취소, 대상 파일/임시 파일/작업자 정리, 같은 경로에 재시도 |
| 프로젝트 | 구버전 실사용 프로젝트 사본 열기, 프리셋 적용, 저장/재열기 및 자동 저장 복구 확인; 원본 보존 |
| 장시간 | 대표 실제 프로젝트 한 번 렌더링하며 작업 관리자에서 시작/최대/종료 후 RAM·VRAM 기록, 종료 후 자식 프로세스 확인. 추가 A/B 최적화 금지 |
| 설치본 | 동일 후보로 빌드된 설치 파일에서 실행, Rust 설치 없이 작동하는지 확인, FFmpeg 경로와 내보내기 확인 |

## 3. 판정 및 인수인계

- metadata.json, summary.json, 개별 native/ffprobe JSON과 실제 사용 확인 결과를 남긴다. 자동 output_checked는 전체 정합성 PASS가 아니다.
- P0/P1 실패만 수정하고 관련 검사를 재실행한다. 기존 필수 검증 조건은 그대로다.
- 지원하지 않는 코덱/효과 조합, AMD/Intel/저사양 미검증 환경은 명시한다. STEP 1~5 조건 미충족 시 레거시 제거 금지. 기존 엔진을 유지한 후보와 완전 전환 후보를 구분한다.
- 최종 후보에 대한 필수 CI와 설치 검증 및 별도 승인 전 main 병합, 버전/태그/릴리스 변경 금지.

## 4. 1.4.3.0 출시 후보 결과 (2026-12-15)

원본 증거(개인 프로젝트·미디어 포함)는 저장소 밖에 보관하며 업로드하지 않는다. 아래는 익명화한 수치다.
`120 FPS`는 공식 UI 범위(최대 60) 밖이라 출시 판정에서 제외한다. 이전 `4k120.mem` FileExistsError는 검증 스크립트의 파일 충돌이며 엔진 실패가 아니다.

### 소스 검증 · 9b4aac74 (RTX 5060 8 GB, 드라이버 621.01, FFmpeg 9.0.2)

| 항목 | 1080p60 | 4K60 |
|---|---:|---:|
| 15곡 실제 프로젝트 길이 | 3130.73 s | 3130.73 s |
| 처리/디코딩 프레임 | 187844 / 187844 | 187844 / 187844 |
| 관측 속도 | 207.30 FPS | 40.78 FPS |
| 최대 PTS 오차 | 0 frames | 0 frames |
| 디코딩 종료 코드 | 0 | 0 |
| 곡 시작 오디오 상관 (15곡) | 오프셋 0, 0.989 이상 | 오프셋 0, 0.989 이상 |
| 최대 프로세스 RSS 합계 | 4410 MiB | 7469 MiB |
| 최대 시스템 RAM | 30476 MiB | 32666 MiB |
| 최대 GPU 전체 VRAM | 4016 MiB | 3967 MiB |
| 종료 후 측정 프로세스 RSS | 0 | 0 |

- 장애 복구 51개 테스트 통과. 작업자(MusicMotionRenderEngine)·FFmpeg 강제 종료 주입 시 오류 보고, 최종 파일 없음, 자식 프로세스 없음, 같은 경로 재시도 210프레임 성공.
- 단시간 1080p/4K × 30/60 NVENC, MOV·M4V 입력, HEVC MOV 및 libx264 MKV 출력, 프로젝트 저장·재열기, 프리셋·자동 저장 복구, 미리보기/출력 5개 시점 시각 비교(전 프레임 픽셀 비교 아님), 개발 UI 대화상자의 취소·재시도 확인.
- 메모리 누수가 없다고 단정하지 않는다. GUI 장시간 정체 시 디코더 프레임 대기열 영향은 미검증.

### 재사용 근거

9b4aac74..2530f0f1 변경은 버전, 도움말, 릴리스 노트, 설치 설정(setup.iss, windows_version_info.txt), 설치 CI 스크립트뿐이며 렌더링 엔진·Rust 소스 변경이 없다. 따라서 위 결과는 소스 검증으로 재사용하고 설치본 결과와 구분한다.

### 설치본 검증 · 2530f0f1

- 설치 파일 `Music Motion Studio-1.4.3.0-setup.exe` 187940313 bytes, SHA-256 `1f2068b15c3509e10e989a7214ed5b46625498646447e4603ed63f65c1701feb`, Windows installer acceptance run 49165342352 (head 2530f0f1, 성공). 2530f0f1과 main의 가상 병합 tree가 2530f0f1 tree와 같다.
- 2530f0f1 GitHub Actions 14/14, PR 검사 24/24 성공. Windows CI에서 신규 설치·1.4.2.0 업그레이드·사용자 파일 보존·제거 확인.
- 실제 PC 설치본: 실행, 창 제목, 파일 버전 1.4.3.0, 정상 종료 후 앱·FFmpeg·작업자 프로세스 잔존 없음 확인(자동). 사용자 직접 수행: Rust GPU 1080p60 약 5분 영상 내보내기 성공(관측 약 240 FPS, 약 1.18 GB, 기본 품질 설정).
- 설치본 UI에서 아직 사용자 확인이 필요한 항목: 프로젝트 사본 열기·저장·재열기, 미리보기 재생/정지, 가사 순차 이동과 출력 비교, 렌더링 중 취소와 같은 경로 재시도, FFmpeg (레거시) 내보내기. 동일 엔진 소스·이전 설치 후보에서는 확인되었다.

### 남은 제한

AMD AMF·Intel QSV 실기기 미검증, 실제 GPU 장치 손실·드라이버 장애 미검증, 일부 영상 코덱·효과 조합 미지원(FFmpeg 레거시 필요), 120 FPS 공식 지원 제외, Rust GPU 베타, FFmpeg 레거시 엔진 유지. 전체 STEP 1~5/7~11 완료 조건은 완화하지 않으며 레거시 제거 조건은 충족되지 않았다.

### 이전 인수인계 PR

#600(STEP10, 후보 3963fde5 이전 SHA)과 #607(STEP11, fd6fdc7)의 체크리스트는 이 문서와 위 결과로 대체된다. 해당 PR의 SHA·run 결과는 과거 후보 기록이며 현재 후보 결과가 아니다.
