# Rust 렌더링 전환 인수인계

2026-12-12 · [상위 과제 #469](https://github.com/tharu8813/Music-Motion-Studio/issues/469)

## 시작 시점

- 로컬 main과 fetch한 origin/main 모두 `236d28dc978295341cec1fd3d597cf19dfdd3ae9`. 추적 파일 변경 없음. 원격 `backup/render-236d28dc`의 SHA를 ls-remote로 대조했다. 복구 시 이 브랜치에서 새 브랜치를 만든다. 기존 작업 트리를 초기화하지 않는다.
- 열린 PR 없음. #466 실행 파일·아이콘, #467 미리보기 분석과 막대·원형 반응, #468 가사 순차 이동·적용 후 새로고침 병합. 이 세 변경은 회귀 비교 기준이다.
- 열린 #136 배포·성능, #159 미리보기, #255 FFmpeg 9.1 다중 파이프 EOF, #256 Windows M4A PCM 정렬을 각각 추적한다. 특히 다른 디코더에서 읽은 첫 구간을 동일 오디오라고 가정하지 않는다.
- #468 PR Windows 및 GPU packet CI 성공. main [packet](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/48956724862) 성공, [Windows](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/48956724882)는 조사 시작 시 진행 중. PR마다 해당 HEAD의 검사를 다시 확인한다.
- Windows, RTX 5060 감지. 저장소 .venv의 Python으로 scripts/rust_prerequisites.py 통과. ffmpeg, ffprobe 및 MusicMotionRenderEngine.exe 존재 확인. 설치본·장치 실출력 검증과 구분한다. 저장소 내 SKILL.md 없음.
- [과거 RTX 측정](architecture/benchmarks/2026-11-10-rtx-gpu-local-evidence.md)의 640×360 60 FPS 180프레임 1.0372186초는 반복 입력 인코더 구간만 측정했다. 전체 내보내기 4배 개선 여부는 동일 프로젝트로 재측정해야 한다.

## 단계와 완료 조건

| 단계 | 하위 Issue | 완료 증거 |
|---|---|---|
| 0 기준선 및 복구 지점 | [#470](https://github.com/tharu8813/Music-Motion-Studio/issues/470) | main과 백업 SHA 일치, 열린 과제·최근 PR·CI 및 개발 환경 기록 |
| 1 호출 경로와 제거 후보 조사 | [#471](https://github.com/tharu8813/Music-Motion-Studio/issues/471) | UI에서 워커·합성·인코딩까지 추적하고 공통 의존성, 진단 도구, 삭제 전 조건 문서화 |
| 2 소스·속성·출력 지원 비교 | [#472](https://github.com/tharu8813/Music-Motion-Studio/issues/472) | 전체 SourceType 및 모델 필드 목록 자동 추출, 양쪽 경로별 실출력과 제한 비교, 누락 기능 복원 |
| 3 렌더링 정합성 검사 | [#473](https://github.com/tharu8813/Music-Motion-Studio/issues/473) | 설정 변경·저장·재탐색 후 가사 시차, 고급 설정, 효과 적용 오디오, 키프레임 상태 및 ROI 오차 검증 |
| 4 렌더링 상태 공통화 | [#474](https://github.com/tharu8813/Music-Motion-Studio/issues/474) | 동일 타임라인·유효 설정·분석·캐시 키를 소비하는 경로별 상태 일치 및 GPU 비용 검증 |
| 5 장치와 출력 호환성 | [#475](https://github.com/tharu8813/Music-Motion-Studio/issues/475) | D3D11과 인코더 가용성을 분리하여 NVENC·AMD·Intel·소프트웨어 실출력, 장치 손실·취소·저장 실패 복구 확인 |
| 6 레거시 영상 경로 제거 | [#476](https://github.com/tharu8813/Music-Motion-Studio/issues/476) | STEP 1~5 통과 후 전용 UI·분기·패키징 제거, 공통 오디오·Canvas·전송 및 비교 자료 보존 |
| 7 프로젝트 및 설정 호환성 | [#477](https://github.com/tharu8813/Music-Motion-Studio/issues/477) | 기존 프리셋·자동 저장·복구·재저장 왕복과 엔진 키 마이그레이션 멱등성 검증 |
| 8 정합성 회귀 검사 자동화 | [#478](https://github.com/tharu8813/Music-Motion-Studio/issues/478) | 지원 FPS별 예시·CPU·GPU·실제 인코딩 프레임과 영역별 상태를 측정 근거가 있는 기준으로 CI 검증 |
| 9 성능 및 장시간 안정성 | [#479](https://github.com/tharu8813/Music-Motion-Studio/issues/479) | 대표 프로젝트 동일 조건 A/B로 준비·전송·FPS·CPU/GPU·RAM/VRAM·해제 비용과 장시간 안정성 보고 |
| 10 사용자 안내 및 배포 검증 | [#480](https://github.com/tharu8813/Music-Motion-Studio/issues/480) | 인코더·오류·진행 UI, 설치본 엔진 탐색, 아이콘, 빌드 CI, 설명서와 릴리스 초안 확인 |
| 11 최종 통합 검증 | [#481](https://github.com/tharu8813/Music-Motion-Studio/issues/481) | 전체 E2E·PTS·싱크·기능·성능·설치 검증 및 잔여 제한 인수인계. 별도 승인 전 버전 변경 금지 |

각 단계의 PR에 재현 조건, 변경 파일과 동작 영향, 통과·실패·건너뜀, 미측정 항목과 다음 작업을 남긴다. 하위 Issue는 검증이 끝난 뒤에만 닫는다. STEP 1~5 중 하나라도 미해결이면 STEP 6을 시작하지 않는다. 기존 프로젝트 왕복 fixture와 회귀 검사는 제거 전부터 확보한다. 릴리스와 버전 확정은 별도 승인 대상이다.
