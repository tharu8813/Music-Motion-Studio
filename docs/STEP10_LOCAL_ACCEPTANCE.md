# STEP 10 실제 Windows GPU 최종 검증 체크리스트

2026-12-13 · 상위 #469 / STEP 10 #480 · 검토용, 출시 승인 아님.

## 고정된 후보 및 확인된 CI

- Source HEAD: `1ba8dcbd59fa7079170cd8e99aaafa81eab9ff6f` ([#598](https://github.com/tharu8813/Music-Motion-Studio/pull/598), [#599](https://github.com/tharu8813/Music-Motion-Studio/pull/599)). 두 PR은 Draft이며 병합하지 않았다. 이전 `c79016f`도 등록 workflow 14/14 성공.
- 후보 HEAD 등록 workflow 14/14 success (2026-12-13 조회). Windows deployment [개발](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/49068988260), [통합](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/49068982523), [installer acceptance](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/49068988236) 성공. 설치/재설치/1.4.0.1 업그레이드/제거, Rust worker branding, candidate checksum 및 artifact 업로드 단계 모두 success.
- 해당 installer run의 `music-motion-studio-1.4.1.1-setup-candidate` artifact 및 `windows-installer-acceptance-logs`를 사용한다. 버전 표기는 기존 workflow artifact 이름이며 신규 버전 변경이나 Release 게시가 아니다. 실제 artifact bytes/SHA256 값은 이 문서 작성 중 내려받아 검증하지 않았다.
- 이 문서 이후의 문서 전용 커밋 또는 새로운 코드 후보를 위 CI의 검증 대상이라고 간주하지 않는다. 다른 HEAD에는 새 CI 및 해당 HEAD의 worker/installer 증거가 필요하다.

## 1. 실제 RTX 5060 소스 검증 (STEP 5/9)

작업 중인 로컬 프로젝트와 기존 worktree를 변경하거나 정리하지 않는다. Git fetch 후 새 경로에 고정 HEAD의 detached worktree를 만들고, 그곳에서 별도 Python 환경을 준비한다. 기존 개발 환경을 사용할 경우에도 해당 소스와 Rust wheel 호환성을 확인한다. `AGENTS.md`의 Rust MSVC 및 native wheel 요건을 지킨다. Rust/FFmpeg/FFprobe/NVIDIA driver, PATH, psutil, 여유 디스크가 필요하다.

```powershell
# 기존 저장소 안에서 실행. 경로가 이미 존재하면 중단하고 다른 새 경로를 선택.
git fetch origin codex/render-10-integration-fallback-snapshot
if ($LASTEXITCODE -ne 0) { throw 'Fetch failed' }
$candidate = '1ba8dcbd59fa7079170cd8e99aaafa81eab9ff6f'
$worktree = Join-Path (Split-Path (Get-Location).Path -Parent) 'MMS-validation-1ba8dcb'
if (Test-Path -LiteralPath $worktree) { throw 'Choose a new worktree path' }
git worktree add --detach $worktree $candidate
if ($LASTEXITCODE -ne 0) { throw 'Worktree creation failed' }
Set-Location $worktree
if ((git rev-parse HEAD).Trim() -ne $candidate) { throw 'Wrong candidate' }
```

이후 후보 checkout에 맞는 Python 가상 환경, locked dependencies 및 native wheel을 준비한다 (`python scripts/setup_rust_native.py`, `python scripts/rust_prerequisites.py`). 아래 명령은 준비 완료 후, 해당 Python 환경이 활성화된 PowerShell에서 실행한다. 이미 있는 증거 경로를 재사용하지 않는다.

```powershell
$ErrorActionPreference = 'Stop'
python scripts/rust_prerequisites.py
if ($LASTEXITCODE -ne 0) { throw 'Prerequisites failed' }
if (git status --porcelain) { throw 'Checkout must be clean' }
$evidence = Join-Path $env:TEMP ('mms-1ba8dcb-gpu-' + (Get-Date -Format yyyyMMdd-HHmmss))
python scripts/run_local_gpu_validation.py --output-dir $evidence --short-seconds 10 --repeats 3 --soak-seconds 600 --memory-interval 2
if ($LASTEXITCODE -ne 0) { throw 'GPU validation failed; preserve the logs' }
python scripts/run_local_gpu_validation.py --output-dir $evidence --verify-evidence
if ($LASTEXITCODE -ne 0) { throw 'Evidence integrity failed' }
python scripts/review_local_gpu_validation.py --evidence-dir $evidence --output ($evidence + '-review.md')
if ($LASTEXITCODE -ne 0) { throw 'Evidence review failed' }
```

strict GPU suite는 두 모듈, skip=0, positive test count 및 정상 종료가 필요하다. short/soak는 동일 HEAD, worker SHA, adapter LUID를 확인한다. `--skip-soak`는 partial일 뿐이다. 비교 보고서는 실측 수치를 기록하고 단독으로 성능 향상/누수 부재/픽셀 정합성/출시를 승인하지 않는다. 오류나 중단 시 `validation.json`과 로그를 보존하고 새 경로에서 재실행한다. 전체 D 검증, 사용자 프로젝트, QSV/AMF는 여전히 별개다.

## 2. 설치 후보 확인 (STEP 10)

위 Actions run에서 다운로드한 ZIP을 새 폴더에 풀고 그 안의 Setup과 `installer.sha256`을 대조한다. 실제 설치는 개인 작업 환경과 분리된 테스트용 Windows 환경에서만, 사용자 별도 승인 및 프로젝트/설정 백업 후 진행한다. 기존 사용자 PC의 설치본을 임의로 제거하거나 덮어쓰지 않는다. `verify_installer_smoke.ps1` 및 upgrade smoke는 disposable GitHub Actions 환경 전용이며 CI 환경 변수를 위조해 로컬에서 실행하지 않는다.

```powershell
# 다운로드한 후보 artifact의 압축을 푼 폴더 안에서 실행
$setups = @(Get-ChildItem -LiteralPath . -Filter '*-setup.exe' -File)
if ($setups.Count -ne 1) { throw 'Expected one Setup' }
$line = (Get-Content -LiteralPath installer.sha256 -Raw).Trim()
if ($line -notmatch '^([a-fA-F0-9]{64})\s+(.+)$') { throw 'Invalid checksum file' }
$expected = $Matches[1]
if ($Matches[2] -cne $setups[0].Name) { throw 'Installer filename mismatch' }
$actual = (Get-FileHash -LiteralPath $setups[0].FullName -Algorithm SHA256).Hash
if ($actual -ine $expected) { throw 'Installer checksum mismatch' }
$actual
```

## 3. 실제 GUI 검증 매트릭스

원본 `.pvsproj` 및 미디어의 복사본을 사용하고 모든 출력은 새로운 테스트 폴더/파일명으로 지정한다. 동일 장면, 동일 설정으로 비교하며 예상치 못한 데이터 손실이나 충돌 시 즉시 중단한다. NVIDIA PC에서 AMD/Intel 장치 검증을 성공으로 표시하지 않는다. 다음은 실행할 항목이며 현재 전부 NOT RUN이다.

| ID | 검사 | 합격 조건 | 상태 |
|---|---|---|---|
| G01 | Rust GPU + auto, MP4, 1080p/60 FPS | 실제 해결된 인코더 표시, 영상/AAC 정상 및 저장 | NOT RUN |
| G02 | Rust GPU + H.264 NVENC, MP4/MOV/MKV | 실제 선택 일치, CQ/P preset, 정확한 컨테이너/코덱 | NOT RUN |
| G03 | Rust GPU + H.265 NVENC, MP4/MOV/MKV | 지원 장치에서 HEVC/AAC 정상, 설정과 출력 일치 | NOT RUN |
| G04 | Rust GPU + libx264/libx265, MP4/MOV/MKV | GPU 합성과 CPU 인코더 분리, CRF/preset, 실제 코덱 일치 | NOT RUN |
| G05 | Intel QSV / AMD AMF | 해당 장치에서 H.264/HEVC 실출력; 장치 미보유 시 BLOCKED | NOT RUN |
| G06 | 사용 불가능한 명시적 인코더 (안전한 테스트 환경) | 명시적 인코더를 몰래 변경하지 않음, 안내 후 동의 전 legacy engine 시작 없음 | NOT RUN |
| G07 | fallback 거절 / 승인 (별도 테스트) | 거절 시 중단, 승인 시 기존 FFmpeg로 한 번만 재시도, 저장된 엔진/인코더/형식 불변 | NOT RUN |
| G08 | fallback 확인 중 새 대상 파일 생성 | 기존 파일 hash 불변, overwrite 금지, 사용자 안내 | NOT RUN |
| G09 | 준비/렌더링 중 취소, 새 경로 재시도 | 결과 게시 전 취소 시 신규 대상 없음, staging/worker 정리, 정상 재시도 | NOT RUN |
| G10 | 프로젝트 저장/다시 열기 | 선택한 encoder/format/FPS/품질 설정 보존, 원본 복사본 비교 | NOT RUN |
| G11 | 한국어/영어 및 키보드 조작 | 올바른 현재 인코더 및 품질 라벨, 포커스 이동, 출력 경로 일치 | NOT RUN |
| G12 | 설치본 실제 GPU 내보내기 | worker 탐색 및 실제 GPU 출력; 개발환경 Rust/Python PATH에 의존하지 않음 | NOT RUN |
| G13 | 실제 프로젝트 복합 영상/가사/AutoMix | 레거시 기준과 장면별 비교, PTS·오디오 싱크 및 기존 효과 확인 | NOT RUN |

예상 가능한 장치 미지원은 실패를 재현하는 안전한 조건으로만 사용한다. 드라이버 강제 제거, TDR 유발, 프로세스 강제 종료, 기존 사용자 파일 삭제를 이 체크리스트에서 요구하지 않는다. 별도 실제 장치 손실 복구는 통제된 환경 및 승인 후 검증한다. NVENC CQ/P 설정과 FFmpeg CRF/preset의 수치 동등성을 요구하지 않는다. FFprobe는 비트스트림 코덱을 검증하며 인코더 제조사나 실제 GPU 사용 여부는 worker report/로그로 별도 확인한다.

## 4. 검증 결과 기록

각 검사에 PASS/FAIL/BLOCKED/NOT RUN, 재현 절차, 실행 HEAD/installer SHA256, worker SHA256, Windows 및 GPU/driver, 선택 engine/encoder, 실제 encoder/codec, format, width/height, FPS, frame count, duration, AAC 유무, 관련 로그/출력 경로, 원본 및 충돌 파일 hash, 예상/실제 동작, 오류 후 정리 상태를 기록한다. 개인정보 포함 원본 프로젝트/영상은 원격 저장소에 업로드하지 않는다. 결과 보고서에는 필요 최소한의 재현 가능한 익명화된 증거만 포함한다.

## 5. 승인 게이트

- CI 14/14 성공은 위 고정 후보의 확인된 증거이며 실제 장치 결과는 아직 없음.
- STEP 10 #480 완료 표시는 해당 범위의 실제 설치본 UI/출력 증거와 수동 검토 후에만 결정한다. 전체 STEP 1~5, STEP 7~9 및 STEP 11의 미완료 조건을 덮어쓰지 않는다.
- STEP 6 레거시 제거는 STEP 1~5 검증 완료 및 별도 승인 전 금지. main 병합, 기본 엔진/캐시 승격, 버전/태그/릴리스 변경, 설치본 공개 배포는 이 검증 절차에서 하지 않는다.
