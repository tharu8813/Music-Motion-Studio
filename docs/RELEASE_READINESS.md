# 릴리즈 승인 체크포인트

2026-11-30 KST / 기준 main: [`0eef9ceaefa9ce7916d94d06cb4353eb53772c02`](https://github.com/tharu8813/Music-Motion-Studio/tree/0eef9ceaefa9ce7916d94d06cb4353eb53772c02)

**상태: 코드 작업 체크포인트, 배포 승인 보류.** 이 문서는 [로드맵](DEVELOPMENT_ROADMAP.md) Phase 8의 계획 작업을 정리한 것이다. 자동 CI 통과와 실제 사용자 환경 수용 검사는 구분한다. 이 문서 작성 시 소스 버전은 `1.4.1.1`(`app/__init__.py`, RELEASE_DATE 2026-11-18)이며, 새로운 버전/태그/설치 자산/공개 릴리즈는 생성하지 않았다. 공개 릴리즈 상태는 여기서 확인하지 못했다. 다음 배포의 버전과 날짜는 게시 전 명시적으로 결정한다.

## 1. 확인된 자동 검증 근거

아래는 각 PR의 정확한 최종 HEAD에서 확인한 성공 기록이다. 서로 다른 커밋의 기록을 합쳐 현재 후보의 전수 검사로 간주하지 않는다.

| 범위 | PR / 최종 HEAD | 확인된 CI |
| --- | --- | --- |
| 설치·재설치·구버전 업그레이드 | [#359](https://github.com/tharu8813/Music-Motion-Studio/pull/359) `991efc3` | [Windows 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46294730572), [설치 1/1](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46294730658) |
| 업데이트 다운로드 취소 | [#360](https://github.com/tharu8813/Music-Motion-Studio/pull/360) `acdf4e0` | [Windows 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46296044219) |
| 설치 직전 무결성 | [#361](https://github.com/tharu8813/Music-Motion-Studio/pull/361) `46eae56` | [Windows 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46297001687) |
| 프로젝트/프리셋 | [#362](https://github.com/tharu8813/Music-Motion-Studio/pull/362) `baec795` | [Windows 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46298015241) |
| FFmpeg A/V 검사 | [#363](https://github.com/tharu8813/Music-Motion-Studio/pull/363) `0f5e92c` | [Windows 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46299006493) |
| native MP4 최종 검사 | [#364](https://github.com/tharu8813/Music-Motion-Studio/pull/364) `9b757e5` | [Windows 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46300263248), [native packet 1/1](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46300263273) |
| 전체 배포 명세 | [#365](https://github.com/tharu8813/Music-Motion-Studio/pull/365) `1d68a00` | [Windows 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46301147753), [설치 1/1](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46301147762), [Rust 1/1](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46301147788) |

PR #365는 위 기준 main으로 병합되었다. 해당 PR들의 Copilot 리뷰는 quota 부족으로 실행되지 않았다. 코드 리뷰 성공으로 기록하지 않는다. GitHub 호스팅 러너의 패킷 검사나 CPU/mock GL 테스트는 실제 RTX 전체 프로젝트 출력, 실제 GUI 또는 청감 검수를 보장하지 않는다.

## 2. 남은 검증 및 승인 기준

현재 상태는 아래 모두 **미완료 또는 추가 확인 필요**이다. 세부 완료 조건은 로드맵을 따른다.

| 범위 | 실제로 확인할 사항 / 남은 위험 |
| --- | --- |
| Phase 0 | 최종 후보의 최신 HEAD CI와 관련 리뷰·열린 이슈 확인. FFmpeg 9.1 호환성(#255), AAC 시작 샘플 차이(#256) 및 Rust 캐시 측정은 기존 미완료 항목으로 유지. |
| Phase 1 | TTML/LRC/SRT/VTT 짧은 cue·중첩·반복, 탐색·곡 전환 및 preview/FFmpeg/native 동일 시각 상태 비교. |
| Phase 2 | 복사한 실제 대용량 embed/reference 프로젝트, 누락 미디어, 두 프로세스 저장/복구 충돌, 디스크 부족·잠긴 파일·강제 종료 복구. |
| Phase 3 | 동일 입력 cold/warm 오디오 준비 시간 및 캐시, VFR·회전·GPU 실패 폴백, 반복 개폐와 장기 재생. |
| Phase 4 | 대표 두 프로젝트 실제 RTX 1080p60 전체 출력, A/B 비교, PTS·영상·PCM·시각/청감 검수와 취소. |
| Phase 5 | 실제 Ollama/LM Studio/NMT 설치·재연결·장애 복구, 동일 모델 11개 번역 fixture의 사람 평가, DPAPI 및 진단 정보 보호. |
| Phase 6 | 분리된 UI/controller 동작 등가성 및 실제 Windows 디버그·복구·worker 수명. |
| Phase 7 | 한국어/영어 12개 audit 캡처 생성·이미지 확인, 실제 Windows DPI 100/125/150%, 키보드·좁은 창, 프로젝트 재열기. |
| Phase 8 | 아래 설치·업데이트·패키지·내보내기 수용 검사, 최종 후보 CI/버전·릴리즈 문구 동기화 및 배포 승인. |

## 3. 실제 수용 검사 실행 순서

실험은 원본 프로젝트가 아닌 백업 사본, 테스트 계정/VM 및 새 출력 디렉터리로 수행한다. 일반 사용자 PC에서 CI 전용 설치/제거 스크립트를 실행하지 않는다.

### A. 기준 고정 및 패키징 (개발 PC)

[패키징 가이드](../PACKAGING.md)의 Python/Rust/잠금 의존성 환경을 준비한 뒤 승인 대상 커밋을 선택한다. 실제 후보 SHA에 대한 CI의 실행/실패/생략 여부를 기록한다. 문서만 변경하는 PR의 빠른 CI는 최종 빌드의 증거가 아니다.

```powershell
git rev-parse HEAD
git status --short
python -m unittest tests.test_release_contract tests.test_distribution_verification -v
python scripts/rust_prerequisites.py
python -m PyInstaller --noconfirm --clean playlist_canvas.spec
python scripts/verify_distribution.py
& ".\dist\Music Motion Studio\Music Motion Studio.exe" --smoke-test
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" setup.iss
Get-FileHash -Algorithm SHA256 .\output-setup\*-setup.exe
```

작업 트리는 깨끗해야 하며 각 명령의 종료 코드와 로그를 확인한 뒤 다음으로 진행한다. 해시는 실제 승인 대상 Setup 파일에 대응시킨다(이전 빌드의 파일 혼용 금지).

### B. 설치·업데이트 (별도 Windows 11 환경)

- 개발 도구가 없는 새 계정에서 설치/실행, .pvsproj 연결, FFmpeg 다운로드/검증 및 제거. 설정·프리셋·복구본과 사용자 파일이 유지되는지 확인한다.
- 이전 공개 버전에서 사용자 지정 경로 업그레이드, 작업 중 자동 업데이트/UAC 승인 및 거부, 재실행과 복구 확인. 다운로드 손상·취소 시 기존 설치 및 작업이 유지되어야 한다.
- Maintenance 무결성 검사와 강제 재설치는 테스트 복사본에서 확인한다. 배포 명세의 자체 SHA-256은 코드 서명이나 공급망 인증이 아니다. 코드 서명 적용 여부는 별도 결정한다.

### C. UI 및 내보내기 (개발 PC + 실제 GPU PC)

```powershell
python tools/capture_ui_audit.py --phase7-only
$env:PLAYLIST_CANVAS_TEST_FFMPEG = "C:\path\to\ffmpeg.exe"
python -m unittest tests.test_ffmpeg_streaming_integration tests.test_native_gpu_production_finalizer -v
```

캡처 manifest의 오류/누락 및 12개 PNG를 직접 확인한다. 합성 FFmpeg/native mux 테스트와 실제 GPU 인코딩을 구분한다.

[Native GPU A-B-B-A 절차](architecture/2026-11-14-native-gpu-p1-benchmark.md)를 따라 서로 다른 두 대표 프로젝트로 30초 비교를 실행한다. 이는 전체 원본 프로젝트 출력이 아니므로 별도로 앱에서 같은 두 프로젝트를 **전체 길이 1920×1080, 60 FPS**로 FFmpeg 및 Rust GPU 경로에서 각각 출력한다. 오디오, 가사, 레이어 순서, 애니메이션 및 동적 영상의 누락 여부를 확인한다. 준비/인코딩/최종 저장 중 취소 경계와 기존 파일 보존, 임시 파일/프로세스 정리를 확인한다. FFprobe 결과와 시각/청감 검토를 함께 남긴다.

### D. 릴리즈 승인

- [ ] 후보 SHA 및 필요한 CI 실행 결과 고정. 생략·실패·미실행 검사를 성공으로 기입하지 않는다.
- [ ] 설치·업데이트, 실제 프로젝트·UI·GPU 수용 검사 기록.
- [ ] 미해결 이슈/알려진 제한 및 배포 차단 여부 검토. FFmpeg 9.0 고정은 9.1 호환성 해결을 의미하지 않는다.
- [ ] 버전/날짜 확정 후 app, Windows 리소스, Inno Setup, README/PACKAGING 및 릴리즈 노트 동기화. release contract 재검사 및 동일 후보 빌드.
- [ ] 사용자용 노트와 Setup 파일명·SHA-256·GitHub Release 자산 검토. 게시/태그 생성은 별도 명시적 승인 후 진행.

## 4. 검증 기록 양식

검사별 한 행을 작성한다. 실제 측정값을 얻기 전 빈 칸을 추측으로 채우지 않는다.

| 검사 | 후보 SHA / 버전 | OS / GPU / 드라이버 / FFmpeg | 입력 조건 및 명령 | 결과 / 로그 경로 | 상태 |
| --- | --- | --- | --- | --- | --- |
| 설치 및 복구 | 미기록 | 미기록 | 미기록 | 미실행 | 보류 |
| 실제 GPU 전체 출력 | 미기록 | 미기록 | 미기록 | 미실행 | 보류 |
| UI·번역 수용 검사 | 미기록 | 미기록 | 미기록 | 미실행 | 보류 |

## 5. 사용자용 변경 안내 추가 초안

아래는 Phase 7~8의 변경 사항 중 사용자에게 직접 보이는 부분만 정리한 **추가 초안**이다. 전체 릴리즈 변경 기록은 아니며, 기존 [1.4.1.1 노트](releases/1.4.1.1.md)를 덮어쓰거나 게시하지 않는다. 최종 버전과 비교 대상 공개 릴리즈를 확정한 뒤 [릴리즈 노트 작성 원칙](RELEASE_NOTES_GUIDELINES.md)에 따라 중복 제거 및 검수를 수행한다.

### 편집 및 사용성 개선

- 속성 패널에서 원하는 설정을 검색하고 해당 항목으로 바로 이동할 수 있습니다.
- 가사 제작 중 같은 시간에 여러 줄이 배치되거나 시간이 역순으로 입력되면 경고를 표시합니다. 기존 가사 시간은 임의로 바꾸지 않습니다.
- 미리보기의 성능 모니터에 실제 장면 갱신 정보와 미리보기 품질을 더 명확히 표시하고, 한국어·영어 전환 시 설정창의 문구도 함께 바뀌도록 개선했습니다.
- 최근 프로젝트 정보를 읽지 못하거나 복구 대상의 원본 파일을 찾지 못할 때 상태를 안내합니다.

### 오류 수정 및 안정성

- 업데이트 설치 파일이 다운로드 도중 또는 설치 직전에 변경·손상됐을 때 설치를 진행하지 않도록 검증을 강화했습니다.
- 잘못된 사용자 프리셋을 가져올 때 오류를 안내하고, 기존 정상 프리셋을 계속 사용할 수 있도록 개선했습니다.
- 영상 내보내기 결과에서 오디오가 누락되거나 재생 시간이 맞지 않는 경우를 확인하도록 개선했습니다. GPU 내보내기는 최종 파일 검사에 실패하면 완료 파일을 확정하지 않습니다.

### 설치 및 제한 사항

- Windows 64비트용입니다. FFmpeg는 앱 설정에서 별도로 설치할 수 있으며 Rust GPU 엔진은 지원되는 NVIDIA GPU 환경에서 H.264 MP4 출력에 사용합니다.
- 중요한 프로젝트는 업데이트 전 .pvsproj 사본으로 백업하는 것을 권장합니다. 기존 JSON 프로젝트의 직접 열기 경로는 제거된 상태입니다.
- AutoMix는 베타 기능입니다. 실제 출력 성능과 호환성은 프로젝트·PC에 따라 달라질 수 있습니다. 실제 사용자 환경 검수 완료를 주장하지 않습니다.
