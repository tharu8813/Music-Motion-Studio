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
