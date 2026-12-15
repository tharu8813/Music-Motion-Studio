# Rust 렌더링 전환 인수인계

2026-12-12 · [상위 과제 #469](https://github.com/tharu8813/Music-Motion-Studio/issues/469)

## 시작 시점

- 로컬 main과 fetch한 origin/main 모두 `236d28dc978295341cec1fd3d597cf19dfdd3ae9`. 추적 파일 변경 없음. 원격 `backup/render-236d28dc`의 SHA를 ls-remote로 대조했다. 복구 시 이 브랜치에서 새 브랜치를 만든다. 기존 작업 트리를 초기화하지 않는다.
- 열린 PR 없음. #466 실행 파일·아이콘, #467 미리보기 분석과 막대·원형 반응, #468 가사 순차 이동·적용 후 새로고침 병합. 이 세 변경은 회귀 비교 기준이다.
- 열린 #136 배포·성능, #159 미리보기, #255 FFmpeg 9.1 다중 파이프 EOF, #256 Windows M4A PCM 정렬을 각각 추적한다. 특히 다른 디코더에서 읽은 첫 구간을 동일 오디오라고 가정하지 않는다.
- #468 PR Windows 및 GPU packet CI 성공. main [packet](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/48956724862) 성공, [Windows](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/48956724882)는 조사 시작 시 진행 중. PR마다 해당 HEAD의 검사를 다시 확인한다.
- Windows, RTX 5060 감지. 저장소 .venv의 Python으로 scripts/rust_prerequisites.py 통과. ffmpeg, ffprobe 및 MusicMotionRenderEngine.exe 존재 확인. 설치본·장치 실출력 검증과 구분한다. 저장소 내 SKILL.md 없음.
- [과거 RTX 측정](architecture/benchmarks/2026-11-10-rtx-gpu-local-evidence.md)의 640×360 60 FPS 180프레임 1.0372186초는 반복 입력 인코더 구간만 측정했다. 전체 내보내기 4배 개선 여부는 동일 프로젝트로 재측정해야 한다.

## 2026-12-14 출시 우선 마무리 정책 (사용자 승인)

사용자가 추가 테스트 중심 개발을 줄이고 개발을 완성하도록 요청했다. 이후 작업은 아래 5개 묶음 순서로 진행한다. 기존 STEP 0~11 및 완료 조건은 추적용으로 유지하며, 증거 없이 완료로 변경하지 않는다.

1. **필수 오류 정리**: 최신 누적 후보 CI를 확인하고 P0(충돌, 데이터 손실, 출력 불가) 및 P1(지원 기능 누락, 눈에 띄는 정합성 오류)만 수정한다. 재현되지 않은 극단적 장애와 추가 미세 최적화는 이슈로 보존하고 보류한다.
2. **기능 통합**: #472~#474, #477에서 이미 구현된 코드와 검증 근거를 재사용한다. 실제 누락 기능 및 프로젝트/프리셋/자동저장 왕복 문제만 고친다.
3. **실장치 출시 후보 검증**: 동일 HEAD의 대표 프로젝트에서 1080p/4K, 30/60/120 FPS 지원 조합, 오디오 싱크, 취소 후 재시도, 대표 장시간 렌더링 한 번의 RAM/VRAM/해제 상태를 기록한다. RTX 5060 외 미검증 장치는 명시한다. #475/#478/#479의 필수 증거를 재사용하되 측정값을 꾸며내지 않는다.
4. **레거시 경로 정리**: STEP 1~5 완료 조건 충족 및 확인 전 #476은 보류한다. 조건 미충족 시 기존 경로를 유지한 출시 후보와 제한을 명확히 구분한다. 사용자가 고른 인코더나 기본 엔진을 임의 변경하지 않는다.
5. **최종 통합**: #480/#481의 필수 설치본, 기능/PTS/싱크, 저장 호환성, 최종 CI와 인수인계 확인 후 후보 확정. 버전/태그/릴리스/실제 main 병합은 기존 승인 조건을 따른다.

### 검증 및 개발 중단 기준

- 기존 테스트·실패 검증·임계값·필수 CI 게이트 삭제/완화 금지. P0/P1 수정의 최소 표적 회귀 테스트만 추가하고, 연관 변경은 기능 묶음 단위로 커밋/PR을 구성한다. 사소한 가설만으로 추가 PR을 반복하지 않는다.
- Windows deployment verification, Rust 빌드/합성, 실제 패킷/미디어 정합성, FFmpeg 호환성, 설치본 및 미리보기 안정성은 계속 검증한다. 전체 CI는 기능 묶음 및 최종 후보에서 확인한다.
- 명시적 성능 벤치마크 단계는 workflow_dispatch 또는 PR의 run-performance 라벨로 실행한다. 정합성 회귀 검사와 분리된 실험만 해당한다. 벤치마크 자체가 비교 검증인 native-hash-reuse/video-color-tile 워크플로는 그대로 유지한다. 생략된 벤치마크는 통과로 기록하지 않는다.
- P2/P3(드문 비치명적 오류, 추가 성능 최적화, 리팩터링)는 출시 이후 백로그. 증거가 없는 위험은 제한으로 기록하고, 필수 안전/기능 결함은 숨기지 않는다.
- 새 누적 후보를 만들기 전에 이전 후보의 CI 및 변경 범위를 확인한다. 동일 HEAD의 검증 결과를 재사용하고 여러 중복 후보를 만들지 않는다. 개발 완료와 릴리스 승인은 분리한다.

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

## 2026-12-12 검증 현황

완료한 단계는 STEP 0과 1이다. STEP 2·3·5·8·9에서 일부 구현과 측정을 진행했다. 이후 단계의 부분 결과를 완료로 집계하지 않는다. STEP 6은 보류한다. 저장 형식과 실장치 검증이 남아 있다.

| PR | 작업 커밋 | 확인 사항 |
|---|---|---|
| [#482](https://github.com/tharu8813/Music-Motion-Studio/pull/482) | 209d6d64 | 백업 SHA, Rust 사전 점검, 하위 Issue 12개 |
| [#483](https://github.com/tharu8813/Music-Motion-Studio/pull/483) | 44277713 | 호출자 조사와 AGENTS.md 보존 규칙 |
| [#484](https://github.com/tharu8813/Music-Motion-Studio/pull/484) | 2544c925 | 17종 모델, 최상위 필드 239개, 단일 비디오 반복 경계 |
| [#485](https://github.com/tharu8813/Music-Motion-Studio/pull/485) | 6c872cb9 | 고정 크로스페이드 직렬·병렬 132프레임 및 오디오 비교 |
| [#486](https://github.com/tharu8813/Music-Motion-Studio/pull/486) | bdd9e9c5 | AutoMix 확정 계획과 실제 내보내기 길이, 표지와 PCM 비교 |
| [#487](https://github.com/tharu8813/Music-Motion-Studio/pull/487) | e563cd40 | 24대역 저음과 오버레이 분리, 12개 조합 |
| [#488](https://github.com/tharu8813/Music-Motion-Studio/pull/488) | 86a39f12 | 실제 30 FPS 자막 영역 14개와 전역 시각 검증 |
| [#489](https://github.com/tharu8813/Music-Motion-Studio/pull/489) | 469a5ced | 단일 패킷용 첫 텍스처와 Qt 픽셀 소유자 보존, 실제 D3D11 검사 |

- [아키텍처와 제거 후보](architecture/render-unification.md) · [기능·장치·프로젝트 호환성](architecture/render-coverage.md) · [음악 반응](architecture/render-audio-parity.md) · [성능과 원시 측정값](architecture/benchmarks/2026-12-12-render-abba.md) · [사용자 안내 초안](release-notes/render-preview-draft.md)
- #488까지 반영한 main 8897d3aa의 트리는 A-B-B-A 비교에 사용한 B와 같다. #489는 테스트만 수정한다. 새 버전 번호, 태그, 설치 파일과 GitHub Release는 변경하지 않았다.
- Windows RTX 5060에서 960×540 가사 샘플을 24·30·60·120 FPS로 실제 출력했다. 진행 콜백으로 각 1초 분량을 받은 뒤 취소했다. 대상 파일이 생기지 않았고 동일 경로 재시도에서 영상은 각각 120·150·300·600프레임, 영상·AAC 시작 0초, 길이 5초였다.
- 최초 49개 모듈 검사에서 7개가 D3D11 진단 실행 파일을 요구했다. 별도 실행 시 3개가 실패했다. 자동 프로필의 증분 텍스처를 이전 프레임 없이 읽던 경우와 Qt 버퍼의 소유자를 버린 경우였다. #489에서 같은 시점의 초기 패킷을 만들고 버퍼 소유자를 유지해 18개 재검사에 통과했다. 임계값은 변경하지 않았다.

### 재검사 결과

469a5ced에서 아래 49개 모듈의 540개 테스트가 136초에 통과했다. 실패와 건너뜀은 각각 0개다. 저장소 전체 테스트 수와 구분한다. 현재 체크아웃으로 release 빌드한 MusicMotionRenderEngine.exe와 d3d11_affine_validate.exe가 필요하다.

```powershell
$env:QT_QPA_PLATFORM = "windows"
$env:PLAYLIST_CANVAS_RUN_PREVIEW_SOAK = "1"
$env:PLAYLIST_NATIVE_VIDEO_WORKER = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
$env:PLAYLIST_CANVAS_TEST_NATIVE_GPU_EXE = $env:PLAYLIST_NATIVE_VIDEO_WORKER
$env:PLAYLIST_CANVAS_AFFINE_PROBE = (Resolve-Path native/gpu_export_core/target/release/d3d11_affine_validate.exe).Path
$env:PLAYLIST_CANVAS_TEST_FFMPEG = (Get-Command ffmpeg.exe).Source
python scripts/run_tests.py native_ test_project_ test_export_project_preferences test_media_export_formats test_preview_worker_modules test_text_music_reaction test_tempo_sync test_lyrics_customization test_preview_gpu_compositor test_rust_export_analysis test_pipeline_performance_regressions test_speed_optimizations test_export_timeline test_render_inventory test_automix_ffmpeg_integration test_video_timeline test_cfr_sample_pruning test_gpu_export_ui
```

### 일반 텍스트 래스터

8897d3aa 비교에서 일반 텍스트 관심 영역 MAE는 14.571, 전체 MAE는 0.335였다. 인코딩 전 NV12 Y 관심 영역 MAE는 5.7125였다. 불투명 캔버스의 DirectWrite ClearType과 투명 GPU 타일의 회색 커버리지가 달랐다. 같은 프로세스와 새 프로세스 모두에서 `QFont.NoSubpixelAntialias`는 채널 불균형을 바꾸지 않았다. 일반 텍스트도 가사와 같은 벡터 외곽선을 사용한다. GPU 텍스트 합성은 끄지 않았다.

Windows RTX 5060, 320×180, `d3d11_affine_validate`로 읽은 첫 프레임 NV12 Y는 전체 평균 0.0031, 최대 1, 글자 상자(y 18–158, x 20–300) 평균 0.0045, 최대 1이었다. CPU에서는 한글·영문·일본어·기호·여러 줄·기울임·분수 좌표·2배 출력의 채널 차이가 0이었다. 글자색을 바꾸면 글자 마스크 평균 차이가 20을 넘고, 두 경로의 차이는 0이었다. 시간, 트랙 목록, 지금 재생 중은 GPU 타일로 분리하지 않아 `drawText`를 유지한다.

### 다음 작업

1. [#492](https://github.com/tharu8813/Music-Motion-Studio/pull/492)는 필수 CI가 모두 통과한 뒤 main `f717224e`에 병합했다. MOV·MKV Mux, HEVC 기본 스트림, 인코더 직접 선택을 유지한다. H.264 NVENC는 프로세스 안 고속 경로이고, 그 외 인코더는 같은 GPU 합성 뒤 NV12 파이프를 쓴다. 장시간 A-B-B-A는 측정하지 않았다. QSV·AMF는 구현과 오류 처리만 확인했고 장치 검증은 아니다.
2. [#493](https://github.com/tharu8813/Music-Motion-Studio/pull/493)은 필수 CI 통과 후 main `9983db9e`에 병합했다. 소스마다 파일과 재생 시계를 따로 디코딩하고, 트랙 영상은 화면 전환 시각에 첫 프레임부터 시작한다. 쉬고 있는 디코더는 4개를 넘으면 오래된 것부터 닫는다.
3. 비디오 밝기·대비·정적 회전은 GPU 셰이더에 들어간다. 수식은 미리보기 비디오 셰이더와 같다. 이 PC에서 320×180, 20 FPS NVENC로 확인했다. 밝기 80은 회색 평균을 220 위로 올리고, 대비 -100은 빨강 채널을 180 아래로 모으며, 90도 회전은 원래 상자 위 픽셀을 빨강으로 바꾼다. 효과 없는 배치는 기존 GPU 복사를 유지한다. 미리보기 프레임과 내보내기 프레임을 같은 시각에 맞대어 비교하지는 않았다. 투명도 키프레임은 프레임마다 합성 투명도에 반영된다. 같은 출력에서 0.2초의 영상 픽셀은 배경과 25 이내였고 첫 프레임은 빨강이었다. 위치·크기·회전 키프레임, 블러, 그림자, 테두리, 마스크, 등장·퇴장·반복 애니메이션, 음악 반응은 아직 그리지 않으며 내보내기를 거부한다. 회전한 상자가 캔버스를 벗어나면 잘라 내지 않고 거부한다. VFR, 크로스페이드 실제 영상, 장시간 성능은 아직이다.
4. #473의 실제 변속 TTML·번역 가사와 동적 레이어, 미리보기 품질·탐색·저장 후 캐시를 비교한다. #255와 #256도 별도로 확인한다.
5. #475의 장치별 실출력과 실패 복구, #479의 장기 자원 사용을 검증한다. RTX 5060 외 장치를 보유하지 않아 타사 GPU나 저사양 장치의 지원 여부는 미확정이다. 기존 엔진 선택과 배포 경로를 유지한다.

### 변환·클리핑 후속 작업 (검증 대기)

#494 및 #495 병합 후 원격 `codex/render-02-video-transform-clip`의 미완료 커밋을 인수했다. 공통 키프레임 평가를 사용해 위치·크기·회전·투명도를 계산하고, 음수 위치 및 캔버스 경계는 표시 영역만 클리핑한다. 크기 곡선의 최대값에 맞춘 고정 짝수 디코더 타깃과 프레임별 표시 크기를 분리했다. 홀수 표시 크기도 패킷으로 전달하고, 미디어 시각만 달라질 때 기존 합성 캐시를 유지하며, 시각이 없는 레이어는 활성 asset과 인덱스가 같아도 그리지 않는다. 실제 Windows D3D11, NVENC 및 미리보기 동시 비교는 아직 수행하지 않았다. 크기 최대 범위는 기존 3840×2160 디코더 제한을 유지하며, 고정 해상도 리샘플링의 품질과 비용을 추가 측정해야 한다. STEP 6은 보류한다.

### 비디오 마스크 후속 작업 (실출력 검증 대기)

변환·클리핑 PR #496의 CI 14개 통과를 확인한 HEAD를 기반으로 원형(타원), 캡슐형, 마름모, 삼각형, 아치형 마스크를 별도 구현한다. Qt `mask_path`의 로컬 좌표 의미와 같은 GPU 클리핑을 사용하며 회전·반전·크기와 결합한다. mask 없는 기존 정확 GPU 복사 경로는 유지한다. 육각형·별·하트와 테두리·블러·그림자 등은 여전히 거부한다. 기본 마스크의 패킷 회귀 검사와 실제 인코딩 첫 프레임 대 Qt 비디오 페인터 비교를 추가했다. 경계의 안티앨리어싱은 아직 비교하지 않았으며 라이브 미리보기 시계 및 실장치 출력도 검증 대기다. 레거시 제거를 시작하지 않는다.

### 나머지 비디오 마스크 (검증 대기)

육각형·별·하트도 GPU 셰이더에 구현한다. 기존 Qt 정규 다각형의 방향과 별의 내부 반경 0.45를 유지하고, 하트는 Qt의 4개 베지어 곡선을 대칭성과 단조 x 좌표를 이용해 평가한다. 기존 마스크 8종 모두 패킷 검사 및 실제 GPU 출력 대 Qt 페인터 내부/외부 비교의 대상이다. 경계 안티앨리어싱, 복합 효과, 실시간 미리보기 및 성능은 검증 대기다. #497의 Windows CI는 기존 FFmpeg 날짜 고정 태그 삭제로 404가 발생했다. 별도 #498에서 공식 9.0 월말 보존 아카이브로 교체하고 체크섬 검증을 유지한다. 실제 다운로드 및 전체 미디어 테스트 통과 후 통합 검증한다.

### 비디오 내부 테두리 (후속 구현, 검증 대기)

#498의 FFmpeg 9.0 월말 보존 핀은 CI 13개를 통과해 main에 병합됐다. #497 위에 기존 Qt `frame_geometry`를 이용한 비디오 사각 내부 테두리 폭·안쪽 여백·RGBA를 추가한다. 크기 변환에 맞춰 폭을 평가하고, 색보정 후 및 둥근 영상 클립 복원 후, 소스 마스크 안에서 GPU source-over 처리한다. 효과 없는 영상의 정확 복사 경로 유지. Qt의 개별 draw opacity와 GPU 그룹 opacity는 다를 수 있으므로 테두리와 소스 불투명도 1 미만/투명도 키프레임 조합은 계속 거부한다. 색상의 알파 자체는 전달한다. 단위 패킷 검사 및 Qt 페인터와 실제 인코딩 프레임의 내부/외부/테두리 분류 비교를 확장했다. 경계 안티앨리어싱·반투명 효과 조합·실제 Windows D3D11·성능은 검증 대기. STEP 6 보류.

### 테두리와 투명도 복합 처리 (후속 구현, 검증 대기)

#499의 기존 CI 11개 통과 확인 후 별도 후속 브랜치에서 프레임별 소스 불투명도를 Qt와 같은 개별 source-over 방식으로 평가한다. 기존 Qt 비디오 렌더러는 단색 채우기, 영상, 내부 테두리를 각각 같은 painter opacity로 그린다. GPU에서 세 연산을 premultiplied 값으로 누적한 뒤 straight RGBA로 반환하고 외부 opacity를 1로 전달한다. 테두리 없는 기존 경로는 변경하지 않는다. 테두리와 정적/키프레임 투명도 및 반투명 테두리색의 조합을 검사한다. 그라데이션과 외곽선이 함께 있는 테두리는 여전히 fail closed이며 경계 AA, 실제 D3D11/NVENC 및 성능 검증 대기. 블러는 현재 CPU 필터가 원본/프리뷰 디코드 크기에서 색보정 후 edge-padded separable box blur를 적용하고 540px 작업 해상도로 축소하므로 별도 작업에서 원본 해상도/출력 배율의 의미를 먼저 확인한다. STEP 6 보류.

### 비디오 GPU Box Blur 첫 단계 (검증 대기)

#500 기반. 기존 Qt/NumPy의 ceil→0..40 반경을 공유하며 가로 edge-clamped 합산은 float 중간 텍스처, 세로는 BGRA8에 최종 양자화한다. GPU scratch 한 쌍을 필요할 때만 만들고 재사용한다. 1:1 원본/디코드/표시 크기, 출력 배율 1, 짝수 540px 이하, stretch, 색보정 없음, 크기 키프레임 없음에 한해 구현한다. FFprobe에서 원본 크기 불일치를 거부하며 패킷에서도 반경·크기·색보정 범위를 검사한다. 원본/프리뷰 리사이즈, cover, 540px 초과 작업 해상도, 색보정과의 조합은 아직 지원하지 않는다. 회귀 패킷 및 경계가 있는 영상에서 반경 0/4/12를 Qt 필터와 실제 인코딩 픽셀로 비교하는 테스트 추가. 실제 GPU·성능·라이브 프리뷰 검증 대기. STEP 6 보류.

### HD 비디오 블러 작업 해상도 확대 (검증 대기)

#501 기반. 원본/필터/표시 1:1 일치 및 중립 색보정 조건을 유지하면서 최대 1920×1080까지 확대한다. Qt의 540px 제한 작업 크기 및 반경 반올림을 분리하고 Rust에 동일한 ties-to-even 계산과 공통 검증 벡터를 추가했다. GPU 면적 기반 축소 → 가로/세로 Box Blur → 픽셀 중심 bilinear 복원으로 처리하며, 작은 입력은 기존 2-pass만 사용한다. scratch 1세트를 필요 시 교체한다. 1080p 실제 출력 대 Qt 픽셀 비교 회귀 검사(가로/세로 경계 및 모서리) 추가. GPU 스케일러와 Qt의 고정소수점 보간은 픽셀 단위 차이가 있을 수 있으며, 실장치 검증 및 성능 측정 전 동등성 완료로 보지 않는다. 4K, 초기 해상도 불일치, cover, 색보정 및 크기 애니메이션은 여전히 미지원. STEP 6 보류.

### 비디오 블러 필터 크기와 표시 크기 분리 (검증 대기)

#502 기반. 기존 Qt의 최대 1920×1080 요청 및 QSize KeepAspectRatio를 공통 함수로 분리했다. FFprobe에서 원본 메타데이터에 맞춰 영상 asset별 필터 크기를 계산하며, GPU 디코더는 해당 크기로 변환한 뒤 기존 540px 작업 축소·Box Blur·복원을 사용한다. 최종 표시 영역과 디코더 크기를 분리하여 원본과 다른 종횡비의 stretch, 출력 배율 변경, 최대 3840×2160 표시를 구현했다. 필터 크기는 기존 DXVA의 짝수 8px 이상 제한을 유지한다. cover, 색보정, 크기 키프레임은 여전히 거부한다. 서로 다른 파일의 필터 크기, Qt 실제 필터 크기, 4K 패킷, 실출력 축소/확대/4K 비교 테스트 추가. DXVA와 Qt 초기 리사이즈 및 최종 보간의 오차, 실장치와 성능 검증은 미완료. STEP 6 보류.

### 비디오 블러와 색보정 복합 처리 (검증 대기)

#503 기반. Qt CPU 필터는 RGB byte 단위 대비·밝기 → BT.709 휘도 기반 채도/흑백 → 최종 clamp/truncate → 작업 축소 및 Box Blur 순서다. GPU preview direct color path는 blur>0에서 사용하지 않음을 확인했다. 블러 경로에 필요할 때만 BGRA8 색보정 scratch와 별도 GPU pass를 추가하고, 최종 affine 합성에는 중립 grade를 전달하여 두 번 보정하지 않는다. 중립 블러는 기존 pass 수 유지, 블러 없는 경로의 기존 색보정은 변경하지 않는다. Python/Rust packet 범위 검증 유지. 독립적인 고대비 색상 기대값, 정적 색상/흑백 패킷, 실제 소형/HD 색상 경계 프레임 비교 테스트 추가. DXVA/Qt 입력 색상 차이, float 양자화, 실장치 및 성능은 검증 대기. cover 및 크기 키프레임 조합은 아직 거부. STEP 6 보류.

### 비디오 블러와 Cover 처리 순서 (검증 대기)

#504 기반. Qt paint_image_content는 전체 aspect-preserving 필터 이미지를 먼저 만든 뒤 중앙 Cover 배치/클리핑을 적용한다. VideoRequest의 decoder_crop과 filtered_cover를 분리하여 blur>0일 때 디코더 크롭을 금지하고 affine shader에서 중앙 균일 배율로 최종 텍스처 좌표를 계산한다. 기존 blur=0 Cover 디코더 경로는 유지한다. 마스크·테두리 계산은 표시 좌표에서 수행한다. 패킷/decoder crop 분리 검사 및 원본 가로·세로 종횡비, 색보정, 반전, 크롭 외부 픽셀의 블러 기여를 비교하는 실제 인코딩 회귀 테스트 추가. Qt/DXVA 스케일 보간 차이와 실장치 성능 미검증. 크기 키프레임 조합은 여전히 거부. STEP 6 보류.

### 비디오 블러와 크기 키프레임 (검증 대기)

#505 CI에서 tests.test_gpu_export_ui가 예전 Cover+blur 거부 동작을 기대하여 실패했다. #505에 GPU 진입 허용 및 여전히 미지원인 shadow fallback 검사를 추가하여 수정했다. Qt CanvasKeyframeBinding/CanvasSnapshot의 resolved_source는 scale을 모델에 덮어쓰지 않고 그래픽 아이템 변환으로 적용한다. SourceItem._video_filter_key는 기본 source.scale만 읽으므로 blur_filter_box는 base scale을 유지하고, layer_at의 공유 키프레임 평가로 표시 크기만 변경한다. 이 의미에 맞춰 blur+scale 제한을 해제하며 stretch/cover 모두 기존 asset별 filter extent 및 미디어 시계를 유지한다. 전역/단일 트랙/트랙별, 홀수 표시 크기, seek 및 24/30/60/120fps packet 검사와 Qt SourceItem 필터 크기 검사, 실제 인코딩 vs Qt 기본 필터+변환 비교 테스트를 추가했다. 실장치 출력과 성능 및 선행 PR 통합 검증은 미완료. STEP 6 보류.

### 비디오 도형형 그림자 (검증 대기)

#506의 문법 오류 수정 후 후속 구현. Qt paint_background는 영상 픽셀 기반 Gaussian blur가 아니라 offset된 마스크/둥근 사각형의 경계를 blur_radius×0.18만큼 확대하고 shadow color alpha×opacity를 적용한다. GPU에서 동일한 그림자 도형을 영상 아래에 합성하고, 회전/반전/크기 배율을 포함한 그림자 외곽의 canvas clip을 확장한다. 영상 본체 밖에 그림자만 보이는 경우도 활성화한다. 기존 blur 및 mask 경로와 결합 가능하도록 구현하되 소스 투명도 1 미만/opacity keyframe, 개인 색상·그라데이션·외곽선 조합은 계속 거부한다. 그림자가 없는 GPU 복사 경로 유지. 패킷/클립 검사와 Qt painter 대 실제 인코딩 프레임 비교 테스트 추가. 경계 AA와 실제 GPU/성능은 검증 대기. STEP 6 보류.

### 비디오 그림자와 소스 투명도 (검증 대기)

#506 CI 9/9 통과, #507 배포/해시 검증 통과 후 후속 구현. Qt의 shadow→solid fill→video→inside stroke 개별 source-over를 기존 frame_draw_opacity 계약으로 확장한다. 그림자 자체 alpha(색상 alpha×shadow.opacity)는 packet에 보존하고 shader에서 item opacity를 한 번 적용한다. shadow-only early return도 같은 alpha를 사용하며 외부 layer opacity는 1로 유지한다. 테두리가 없어도 shadow가 활성화되면 단색 fill을 전달한다. 투명도 키프레임/반투명 그림자/마스크/테두리/블러 조합 회귀 테스트와 UI 허용 및 실제 미지원 gradient 거부 검사 추가. 개인 색상/그라데이션/외곽선 조합은 계속 거부. GPU 실출력·경계 AA·성능 검증 전 병합 및 STEP 6 보류.

### 비디오 등장·퇴장 built-in 모션 (검증 대기)

#508 CI 10/10 통과 후 후속 구현. Qt의 resolve_timeline_window_phase / resolve_edge_animation 및 source_motion을 직접 호출하며 키프레임 pose에 dx/dy/rotation을 더하고 scale/opacity를 곱한다. fade, slide 4방향, zoom, zoom_out, pop, rotate, rise, bounce, drop, spin, swing의 균일 변환을 지원한다. 파일별 디코더/필터 크기는 유지하고 표시 클립 및 그림자/테두리 배율만 갱신한다. 등장·퇴장 투명도는 solid fill까지 개별 합성하여 outer opacity 중복을 피한다. 명시적인 timeline window 및 비혼합 트랙 경계를 구현하고 Crossfade/AutoMix의 트랙 경계, flip, custom, loop, 음악 반응, 그라데이션/외곽선/개인 색상 조합은 fail closed. zoom_out/bounce 최대 크기는 보수적인 1.2배 및 반올림 여유로 사전 검사. 단위 pose/clock/seek 및 실제 Qt 페인터 비교용 테스트 추가. 실장치 및 통합 검증 전 STEP 6 보류.

### 비디오 Flip 등장·퇴장 (검증 대기)

#509 CI 9/9 통과 후 후속 구현. source_motion의 scale_x(0.01..1)를 Python/Rust packet에 추가하며 누락 시 1로 해석한다. QGraphicsItem의 centred base transform과 회전의 합성 순서에 따라 회전된 좌표의 화면 가로축 squeeze를 역행렬에 적용한다. 표시 clip은 회전된 영상/그림자 경계 전체를 중심 기준으로 압축해 짝수 영역을 보수적으로 유지한다. 영상 본래 크기, 디코더/필터 크기, cover UV, 마스크, 테두리, 그림자는 local 좌표에서 유지한다. squeeze가 적용되면 정확 복사 경로를 사용하지 않고 cache placement equality에 포함한다. Python packet 및 Qt QGraphicsRectItem mapToScene 비교, Rust inverse 수치 테스트, 실제 인코딩 결과 vs Qt painter 테스트 추가. CI와 실장치 검증 전 동등성/병합 완료로 보지 않는다. Custom, 반복, 음악 반응, 믹스 트랙 경계 및 기타 미지원 조합은 기존대로 거부. STEP 6 보류.

### 비디오 Custom 등장·퇴장 (검증 대기)

#510 실행 CI 10/10 통과 후 후속 구현. 기존 CustomMotionRenderBinding.build를 소스별 한 번 실행하고 motion_windows 및 절대 시간 pose를 재사용한다. Custom intro의 끝 pose 유지, custom outro의 독립 pose, preset outro와의 합성, 전역/트랙 키프레임 조합 및 disabled curve 의미를 유지한다. 기존 GPU affine packet만 사용하며 디코더와 필터 해상도는 고정한다. curve_maximum 및 최대 10배 clamp를 사용해 custom/preset 복합 scale envelope를 사전 검증한다. 자체 timeline window 및 비혼합 트랙 경계만 허용하며 mixed track edge/반복/음악 반응은 기존대로 거부한다. hold/seek/track reset/curve 비활성/scale 거부 및 실제 Qt painter 비교 테스트 추가. Windows GPU 실장치와 main 대상 통합 CI 전 병합 및 STEP 6 보류.

### #511/#512 CI 수정: Custom과 저장된 legacy keyframes

#512 Native packet 271 tests 중 1 failure, 28 skipped; Windows 배포도 동일 실패. Rust compositor/소프트웨어 Vulkan 통과. 기존 keyframes.evaluate는 Custom 활성 시 저장된 legacy curves를 적용하지 않는다. 테스트가 두 opacity를 곱한 값을 기대한 오류를 수정하고, native 사전 검사와 decoder scale envelope 및 animated flags에서도 비활성 legacy curves를 제외한다. Custom 비활성화 시 기존 curves 복원/미지원 필드 거부를 검증한다. 원본 곡선 보존. #512 검증 브랜치에도 동일 수정 커밋 적용. 실장치 검증 대기.

### 비디오 반복 모션 11종 (검증 대기)

#511/#512 수정 head d491c204의 워크플로 10/10 통과 후 후속 구현. Qt와 동일한 source_loop_pose를 절대 timeline 초로 평가하고 기존 Custom hold/edge pose와 합성한다. Float, Breathe, Pulse, Sway, Spin, Drift, Wobble, Orbit, Shake, Nod, Blink를 지원한다. 기존 affine packet, 별도 fill/texture/stroke/shadow opacity 및 고정 디코더/필터 크기를 재사용한다. Breathe/Pulse/Wobble 최대 배율과 Custom/preset 최대 배율을 합성해 사전 검사한다. 11종 pose/clip/media clock/seek/decoder 고정 및 배율 한계 회귀 테스트 추가. 비디오의 BPM sync는 기존 Source 모델에서 비지원이며 음악 반응, 혼합 트랙 경계의 등장/퇴장, 미지원 색상 조합은 그대로 제한한다. 이 변경의 CI와 실제 GPU 픽셀·성능 검증은 아직 완료되지 않았으며 STEP 6, 릴리스, legacy 변경은 보류한다.

### 비디오 혼합 트랙 경계 애니메이션 (검증 대기)

#513/#514 head 5f4bf3dd 워크플로 10/10 성공 후 후속 구현. 기존 frame_window의 시각 소유권 선택에서 segment를 함께 반환하고 segment_junction을 native frame state에 전달한다. 비디오 track-edge pose가 Qt resolve_edge_animation의 동일 junction과 animation_fit_mix를 사용하며 명시적 자체 timeline window는 그대로 독립 평가한다. Custom binding은 기존 visual_segments 기반 hold 및 ramp clock을 재사용한다. Crossfade 및 trim/ramp AutoMix의 중간점 전후, fit-mix on/off, 영상 asset/PTS/고정 decode size, seek, Custom hold/reset 회귀 테스트를 추가한다. 새 CI와 실 GPU 출력 검증 대기. 기존 비디오 Source 모델은 BPM sync 및 음악 반응을 지원하지 않으므로 이 PR에서 제품 기능을 확장하지 않는다. STEP 6/legacy/release 변경 없음.

### 비디오 복합 효과 회귀 및 실장치 비교 준비 (검증 대기)

#515/#516 head 615b661의 CI 10/10 성공 후 테스트 전용 후속 변경. Custom hold, Flip 퇴장, Wobble/Blink, Crossfade 시각 소유권, Cover, heart mask, blur, grade, 반전, 내부 테두리와 그림자를 동시에 적용한 30/60/120fps 패킷 검사 추가. 공통 시간의 패킷 동등성, handover 전후 asset/PTS와 파일별 고정 필터 크기, 별도 draw opacity, 저장된 legacy keyframe 비활성 및 seek를 검증한다. 실제 DXVA/NVENC 실행 시 Qt CPU 필터 및 페인터 결과와 합성된 인코딩 프레임의 내부 픽셀을 비교하는 테스트도 추가한다. 경계 AA와 리샘플링/인코더 오차는 bit-exact 검증에서 제외한다.

Windows 실장치에서 기존 Rust 개발 환경 및 FFmpeg 설정을 완료한 뒤 저장소 루트에서 실행:

```powershell
$env:PLAYLIST_NATIVE_VIDEO_WORKER = (Resolve-Path 'native/gpu_export_core/target/release/MusicMotionRenderEngine.exe').Path
python scripts/run_tests.py native_video_layers
```

GPU 없는 hosted CI에서 opt-in 실장치 테스트가 skip되면 통과로 계산하지 않는다. 새 CI와 실출력 비교/성능 측정은 아직 대기 중. 구현 로직과 main, legacy, release는 변경하지 않는다. STEP 6 보류.

### 비디오 디코더 캐시 수명 통계 및 장시간 검증 (검증 대기)

기존 GPU 보고서는 종료 시 남은 디코더만 합산해 중간에 퇴거되거나 설정이 바뀌어 닫힌 디코더의 decoded/converted/seeks를 누락했다. 퇴거·재설정 시 인스턴스 통계를 누적하고 마지막 live 인스턴스와 합쳐 전체 수명을 보고한다. decoder_opens, decoder_configuration_resets, retained_decoders_at_finish, peak_retained_decoders, placement_draws/reuse_hits를 추가한다. 기존 peak_open_decoders는 퇴거 직전 최대값을 의미하고, peak_retained_decoders는 퇴거 후 최대값이다. 활성 디코더가 4개를 초과하면 활성 디코더를 우선 보존하므로 4는 절대 상한이 아닌 idle 캐시 목표다. peak_video_output_bgra_bytes_estimate는 canvas 크기×4×퇴거 전 최대 디코더 수로 산정한 논리적 출력 텍스처 크기 추정이며 DXVA 표면, scratch, 드라이버 할당 및 실제 VRAM 사용량은 포함하지 않는다.

Rust에서 7,200 프레임의 반복 asset residency 시뮬레이션과 퇴거/재개방 인스턴스 합산 테스트 추가. Windows 실장치 opt-in 60초/30 FPS, 6개 10 FPS H.264 반복 영상의 실제 출력 테스트로 1,800 프레임, decoder eviction 및 reuse, 카운터 정합성을 확인한다. 기존 실제 GPU 검증 명령에 추가 환경 변수를 설정한다.

```powershell
$env:PLAYLIST_NATIVE_VIDEO_WORKER = (Resolve-Path 'native/gpu_export_core/target/release/MusicMotionRenderEngine.exe').Path
$env:PLAYLIST_NATIVE_VIDEO_STRESS = '1'
python scripts/run_tests.py native_video_layers
```

새 CI와 실제 GPU 성능/VRAM 측정은 대기 중이며 렌더링 결과·캐시 정책·main·legacy·release는 변경하지 않는다.

### GPU 블러 scratch 수명 진단 (검증 대기)

기존 블러는 하나의 scratch layout을 유지하며 다른 원본/작업 크기가 들어오면 교체한다. 동일 layout의 radius/grade 변경은 기존 scratch를 재사용하며 grade BGRA8만 필요할 때 한 번 할당한다. 여러 해상도의 비디오가 매 프레임 교차하면 반복적인 GPU allocation이 발생할 수 있으나 실제 비용은 아직 측정하지 않았다. 기존 캐시 정책/필터 픽셀 결과는 변경하지 않고 종료 시 scratch를 명시적으로 해제한다.

native report의 d3d11_video_blur_scratch에 filter_calls, shader_passes, layout_allocations/reuses/replacements, grade_allocations, texture_allocations/releases, retained_textures_at_finish, retained_bytes_at_finish_estimate, peak_retained_bytes_estimate를 추가한다. 논리적 크기는 horizontal RGBA32F 16B/pixel + vertical BGRA8 4B/pixel, 필요 시 reduced/restored/grade BGRA8을 합산한다. peak은 교체가 끝난 뒤 유지하는 텍스처의 payload만 의미하며 교체 중 잠시 공존하는 이전/새 texture, pitch/alignment, GPU driver/DXVA 및 실제 VRAM은 포함하지 않는다. 성공한 export의 종료 시 allocations와 releases가 동일하며 retained는 0이어야 한다.

Rust 순수 테스트의 7,200회 서로 다른 layout 교체, 지연 grade allocation 및 재사용, HD 논리 크기 계산을 추가했다. opt-in Windows GPU의 동일 해상도/HD/서로 다른 두 비디오 해상도 테스트에서 실제 통계와 기존 픽셀 회귀 검사를 확인한다. CI 및 실장치 검증 전에는 캐시 메모리 누수 여부나 성능 향상을 확정하지 않는다. 별도 다중-layout 캐시 도입은 실제 재할당 비용과 메모리 예산 측정 후 결정한다. main/legacy/release 변경 없음.

### #521/#522 Windows 배포 회귀 수정 (재검증 대기)

a3ff443 누적 main 검증의 Windows deployment run 49014747277에서 other-modules-2 95/96 모듈 통과, test_bounded_export_pipeline의 test_finish_pumps_wait_callback_while_consumer_drains만 실패(callback_calls=0). 기존 Timer(0.08)로 consumer를 풀어주던 테스트는 Windows scheduler가 늦게 실행하면 finish callback 전에 consumer가 끝날 수 있다. 두 finish callback 테스트를 이벤트 핸드셰이크로 변경하여 실제 callback이 consumer를 해제하도록 하고, 큐가 찬 EOS 경로와 join 대기 경로를 분리해 확인한다. 제한된 timeout, 실패 시 정리, consumer 종료 및 처리 순서 검사는 유지한다. bounded_pipeline 프로덕션 코드, 블러 필터 및 캐시 정책은 변경하지 않았다. 동일 수정 head를 #522 검증 브랜치로 fast-forward하고 CI 재검증한다. 실 GPU/VRAM 검증 및 STEP 6, main/legacy/release는 계속 보류.

### GPU 비디오 중단·실패 후 복구 회귀 검증 (검증 대기)

#521/#522 수정 head 33c1f98의 워크플로 11/11 성공 확인 후 테스트 전용 후속 변경. 실제 Windows subprocess를 Python protocol worker로 대체해 schema 5 video_source, blur, zero-byte 명령을 확인하고 첫 ACK 이후 취소 또는 다음 프레임에서 비정상 종료시킨다. serial/pipelined 양쪽에서 worker 종료, 3개 pipe close, generator finally 1회, 소유 staging 삭제, finalizer 미호출 및 기존 출력/입력 보존을 검사한다. 실제 GPU를 사용하지 않는 transport 검증이다.

opt-in Windows DXVA/NVENC 테스트는 블러/마스크 영상의 첫 5개 ACK 이후 취소하고 audio/render 임시 디렉터리 및 출력 미생성, 소스 모델 보존을 검사한다. 같은 프로젝트와 출력 경로를 새 cancel event로 재시도해 60프레임, 영상 중앙 픽셀, 성공 종료 scratch 카운터를 검증한다. 실제 GPU 실행 및 취소 직후 VRAM 회수량 측정은 아직 미완료다. 프로덕션 코드 및 캐시 정책은 변경하지 않았다. #522 검증 기록 보존, main/legacy/release 및 STEP 6 보류.

### 누적 GPU 비디오 통합 및 실장치 검증 게이트 (2026-12-13 KST)

#523/#524 head e786263의 등록 워크플로 10/10 성공. Windows native packet run [49017208995](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/49017208995)에서 새 video_packet_cancel_and_worker_failure_release_owned_resources가 ok였으며, main 대상 Windows deployment [49017209009](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/49017209009)의 모든 job이 성공했다. 실제 RTX 출력은 이번 원격 작업에서 실행하지 않았다.

#### 병합 대기열 (자동 병합 금지)

2026-12-13 조회 시 아래 21개 구현/회귀 PR 모두 열린 Draft이며 각 하위 PR의 base branch와 부모 HEAD가 일치했다. #496의 base metadata는 a24da0e, 누적 #524는 main c0cb709f로 보고되어 첫 PR의 최신 main 재검증이 필요하다. #498은 이미 병합된 CI 의존성 수정으로 대기열에 포함하지 않는다.

- 변환·마스크·테두리: #496 → #497 → #499 → #500
- 블러·색·Cover·scale: #501 → #502 → #503 → #504 → #505 → #506
- 그림자·모션: #507 → #508 → #509 → #510 → #511 → #513 → #515
- 회귀·진단·복구: #517 → #519 → #521 → #523
- 검증 전용 #512, #514, #516, #518, #520, #522, #524는 병합하지 않는다. 모든 이력 보존.

새 실장치 게이트 PR도 마지막에 추가되므로 실제 병합 전 전체 목록과 HEAD를 다시 확인한다. 현재 main에 대한 정확한 누적 HEAD CI, 실장치 결과 및 승인 후에만 순차 병합을 검토한다. 각 PR을 최신 main 대상으로 재검증하고 동일 diff만 반영되는지 확인한다. squash 방식이면 부모 커밋이 main의 조상이 되지 않으므로 단순 base 변경으로 기존 변경이 중복 포함되지 않는지 반드시 확인하고 필요하면 자식의 고유 커밋을 새 branch에서 재적용한다. 재검증 실패, 충돌 또는 예상 외 diff가 있으면 중단한다. 브랜치 삭제, 릴리스, STEP 6 진행은 금지한다.

#### 실장치 실행 (검증할 정확한 HEAD의 별도 깨끗한 Windows worktree)

기존 작업 중인 checkout을 변경하지 않는다. 현재 검증 HEAD를 별도 worktree에서 체크아웃하고 해당 checkout의 개발 환경과 Rust Python wheel을 준비한다. FFmpeg 및 FFprobe PATH를 확인한다. 이전 빌드의 exe를 그대로 재사용하지 않는다.

```powershell
git status --short
git rev-parse HEAD
python scripts/rust_prerequisites.py
cargo build --locked --release --manifest-path native/gpu_export_core/Cargo.toml --bin MusicMotionRenderEngine
if ($LASTEXITCODE -ne 0) { throw "Worker build failed" }
$env:QT_QPA_PLATFORM = 'windows'
$env:PLAYLIST_NATIVE_VIDEO_WORKER = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
$env:PLAYLIST_NATIVE_VIDEO_STRESS = '1'
Get-FileHash $env:PLAYLIST_NATIVE_VIDEO_WORKER -Algorithm SHA256
Get-Command ffmpeg.exe, ffprobe.exe
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv
python scripts/run_tests.py native_video_layers --require-no-skips --verbose --timeout 1800 --report "$env:TEMP/mms-native-video-hardware-results.json"
if ($LASTEXITCODE -ne 0) { throw "Native video hardware gate failed or incomplete" }
```

게이트의 video export 호출 25곳은 encoder_selection="nvenc"로 지정해 자동 FFmpeg 인코더 대체가 NVENC 성공으로 집계되지 않도록 한다. 새 --require-no-skips는 positive test count 및 일반 unittest OK를 요구하며 skip, expected failure, 누락 summary, zero tests를 실패 처리한다. 일반 CI는 옵션을 지정하지 않으므로 기존 skip 정책을 유지한다. 결과 JSON, 정확한 Git SHA, worker hash, GPU/driver, FFmpeg 버전 및 실패 로그를 증거로 기록한다. 이 명령은 NVENC+DXVA 비디오 테스트의 실행/정합성 게이트일 뿐이며 QSV/AMF/소프트웨어 인코더, 실제 VRAM·RAM 장시간 A/B, live preview, 저장 왕복 및 STEP 2~5 전체 완료를 증명하지 않는다. 별도 측정 및 승인 전 다중 layout scratch 캐시 도입/레거시 제거/릴리스는 보류한다.

### STEP 7 GPU 비디오 프로젝트 저장 호환성 (검증 대기)

#525/#526 head a8e63df의 등록 워크플로 10/10 성공 확인. 실제 ProjectService의 .pvsproj 참조/내장 저장 및 두 번의 저장·재개방을 통과하는 복합 영상 회귀 검사를 추가했다. 두 트랙 crossfade, Custom intro, Flip outro, wobble, 보존되어야 하는 기존 keyframe, heart mask, Cover, blur, 색상, shadow, frame, opacity 및 rotation을 포함한다. 30/60/120 FPS 각각 7개 경계 시점의 총 21개 video_source 명령을 최초 상태와 정확히 비교한다. 트랙 ID, 소스 속성, 영상/오디오 원본 bytes와 최초 모델의 비변경을 검사한다. 내장 파일 경로가 바뀌어도 fixture 내용으로 mock probe 결과를 일치시킨다. 실제 미디어 디코딩, GPU 픽셀 및 이전 버전의 실제 사용자 파일, 자동저장/복구까지 검증했다는 의미는 아니다. 프로젝트 저장 형식 및 프로덕션 렌더링은 변경하지 않았다. STEP 6, main/legacy/release 보류.

### #527/#528 저장 회귀 실패 수정 (재검증 대기)

5684cec의 등록 CI 7/10 성공, Native packet 49019540711과 Windows deployment 49019540956/49019532327 실패. 신규 test_video_project_package_roundtrip_preserves_cfr_commands의 reference/embed 양쪽 소스 속성 비교 실패였다. 테스트 fixture가 keyframe registry PROPERTIES에 없는 brightness curve를 직접 생성했다. KeyframeAnimation.from_dict의 normalize_curves는 미등록 속성을 의도적으로 제외한다. 정적 brightness는 유지하고 유효한 rotation curve로 fixture를 수정했다. 저장 전 Source.from_dict(...).keyframes의 정확 비교를 추가하고 로드 이후 각 소스 필드 및 keyframes를 비교한다. 기존 21개 CFR command, media bytes, track IDs, 반복 저장/로드 검증은 그대로 둔다. 프로덕션 loader의 정규화 정책은 변경하지 않는다. 재검증 전 실제 프로젝트 데이터 유실 또는 수정 성공으로 단정하지 않는다.

### STEP 7 구버전 패키지 및 비디오 자동 저장 복구 (검증 대기)

#527/#528 수정 head ac45db6의 최초 확인에서 9/10 workflow 성공, 이전 실패 3개 모두 성공, Windows installer 1개 진행 중. 실제 사용자 구버전 파일 대신 기존 reference 패키지 manifest를 v1 및 공유 animation_duration 형태로 바꾼 합성 fixture를 실제 ProjectService.load로 읽는다. 현재 version으로의 마이그레이션, 폐기된 mix_animation 필드 제거, 21개 CFR 명령 및 소스 속성 보존, 원본 패키지 비변경, 재저장/재개방을 검사한다.

내장형 프로젝트의 blur/wobble 및 트랙 제목을 저장하지 않고 편집한 상태를 AutosaveService에 저장한다. 존재하지 않는 전용 테스트 경로로 추출 미디어 손실을 모의하여 새로운 AutosaveService 인스턴스에서 복구하고, 실제 ProjectService.restore_recovery_media로 영상·오디오를 재연결한다. 기존 캐시를 삭제하지 않는다. 편집된 소스 필드·21개 CFR 명령·미디어 bytes·base revision·dirty 상태·원본 패키지 보존 및 다음 autosave fsync 실패 시 이전 snapshot 보존을 검사한다. 미디어 probe는 모의 처리하며 실제 GUI 크래시, GPU 출력, 모든 과거 버전 및 실제 사용자 파일의 호환성을 증명하지 않는다. 프로덕션 코드, 포맷 버전, main/legacy/release 변경 없음. 실장치 및 STEP 6 보류.

### STEP 4 비디오 시계 및 가시 구간 공통화 (검증 대기)

#529/#530 head b5b27ac 최초 확인 시 9/10 workflow 성공, Windows installer 진행 중. ExportPreviewDialog, MotionPreviewMedia, NativeVideoSource 준비 경로의 중복된 소스 가시 구간 계산을 app/video/timeline.py의 video_source_window로 통일한다. 미리보기 두 경로는 video_source_elapsed로 track/timeline 시계를 계산하며, track 시작값은 호출자가 공급하는 visual handover 기준을 유지한다. 종료 경계는 반열린 구간 [start,end), duration 0은 제한 없음, 소스 시작 전의 음수 미디어 시각은 기존 resolver에 전달한다. native occurrence의 1e-6초 빈 구간 정책, track inactive/gap, 미리보기 프록시 및 비동기 probe, decoder/cache, animation 및 legacy FFmpeg 렌더링 정책은 변경하지 않는다. 유효한 비음수 타임라인 값을 대상으로 구간 교집합, 시작/종료 경계, 시각적 인계 시점의 track clock reset 및 timeline clock 연속성, 재생 속도와 looping occurrence 정합성 테스트를 추가했다. 실제 장치 픽셀 및 전체 STEP 4 완료는 별도 검증이며 STEP 6/main/legacy/release는 보류한다.

### STEP 4 소스 등장·퇴장 상태 선택 공통화 (검증 대기)

#531/#532 head 572569e 최초 확인 11/12 workflow 성공, installer 진행 중. CanvasSnapshot 실제 그리기, ExportCanvasCapturer 프레임 coalescing key, NativeVideoSource edge pose에서 중복 선택하던 source window vs track/mix edge를 resolve_source_edge_animation으로 통일한다. 기존 resolve_timeline_window_phase/resolve_edge_animation을 그대로 사용하며 명시적 window는 그 내부에서 motion이 없는 경우에도 track/mix edge보다 우선한다. 미디어 시계, Custom binding/hold, preset 합성 순서, loop 및 음악 반응, native의 compiled frame state 누락 거부는 유지한다. fade/flip window 경계와 duration 0, handover, fit-mix, none, native pose 비교를 추가했다. legacy 제거, 픽셀 실측 및 전체 STEP 4 완료는 별도 검증이다.

### STEP 4 Custom 및 preset 모션 합성 공통화 (검증 대기)

#533/#534 head 6740247 등록 workflow 13/13 성공. CanvasSnapshot과 native video edge pose의 Custom hold 및 preset 합성 정책을 app/animation/custom_motion.py의 compose_source_edge_pose로 공유한다. compiled binding이 Custom phase/hold를 소유하고, isolated capture는 직접 Custom phase를 평가하며 preset exit 아래에는 entrance hold를 적용한다. 편집기 override는 identity pose라도 전체 edge보다 우선한다. 기존 Canvas의 idle/reactive base에 Custom→preset 순서로 합성하는 방식, native의 edge 계산 뒤 idle 합성 순서, native binding 누락 오류, 키프레임 및 decoder/cache 정책을 유지한다. 서로 다른 부동소수점 결합 순서를 강제로 바꾸지 않는다. 3×3 entrance/exit 조합, 3개 구간, compiled/isolated/override 및 모델 비변경 검사를 추가했다. 실장치 픽셀, 전체 STEP 4 및 성능 검증은 별도이며 main/legacy/release 보류.

### STEP 4 키프레임 기본 변환 및 트랙 활성 시계 공통화 (검증 대기)

#535/#536 head 88ff6ed 등록 workflow 13/13 성공. keyframes.evaluate의 기존 보간 정책은 그대로 유지한다. resolve_keyframe_transform은 위치, 크기, 회전, 투명도에서 활성 키가 없는 값을 저장된 Source로부터 가져오며 편집 Canvas, CanvasSnapshot, native video가 공유한다. Qt의 기존 상대 위치/크기/회전 연산 순서, 키프레임 opacity의 소스 임시 변경 및 복원, native packet 회전 wrapping과 opacity clamp, Custom 활성 시 legacy curves 비활성 정책을 유지한다. active_track_keyframe_seconds는 Canvas painting, ExportCanvasCapturer coalescing, native translated texture cache의 기존 반열린 활성 구간 조건을 통일한다. NativeVideoSource의 호출자 제공 media/track clock은 변경하지 않는다. global curves는 gap에도 평가하며 per-track은 비활성 구간에서 base fallback. 부분 키, 다른 트랙, local None, 회전 범위, Custom 정책, 시작/끝/음수/gap 경계 회귀 테스트를 추가했다. 실제 GPU 픽셀과 성능, 전체 STEP 4 완료는 별도. main/legacy/release 보류.

### STEP 4 일반 키프레임 + idle + preset edge의 실제 Canvas 상태 비교 (검증 대기)

#537/#538 head 12e78e3 등록 workflow 13/13 성공. 신규 test_keyframes_and_idle_motion_match_actual_canvas_capture_state는 기존 공유 evaluator만 재호출하는 대신 실제 CanvasSnapshot.capture_track의 render_prepared_band callback에서 SourceItem의 준비된 위치/크기/회전/opacity 및 squeeze를 읽고 NativeVideoSource.layer_at와 비교한다. global/single_track/per_track × wobble/blink/spin × 30/60/120 FPS × 8개 요청(visual handover 전후 및 역방향 재요청 포함), 총 216 frame-state 비교. Qt subpixel과 native 정수 content box는 1px 허용, 회전은 modulo 360 및 opacity/squeeze는 8자리 정합성, media asset/time 및 outer opacity는 정확 비교한다. source/graphics transform 복원을 확인한다. track 영상, crossfade, fit-mix, flip intro/fade outro, frame/shadow가 함께 있는 fixture이며 Qt media decoder 초기화 및 ffprobe는 모의 처리한다. 실제 픽셀, DXVA/NVENC, clip 전체 정합성 또는 GPU 성능을 증명하지 않는다. 새 테스트 CI 대기. 프로덕션 코드 변경 없음, main/legacy/release 및 STEP 6 보류.

### 2026-12-13 · RTX 5060 로컬 인수 및 영상 검증

- main c0cb709f, 구현 #496→#497→#499–#511→홀수 #513–#539. #512와 이후 짝수 #514–#540은 main 대상 누적 검증용이다. #539/#540 HEAD 3c9234507a306f05e2b5ee73918f874db6338990, 인수 시 Actions 13/13 성공, 각각 PR 검사 30/30 성공. main에만 있는 커밋 3개와 HEAD의 가상 병합은 충돌 없음. 실제 병합하지 않았다. 기존 별도 worktree와 미푸시 브랜치는 그대로 두었다.
- [#541](https://github.com/tharu8813/Music-Motion-Studio/pull/541) codex/render-05-rtx5060-local → #539 브랜치. 구현 HEAD 00f2c1ea. 96e579bf에서 마지막 ACK 뒤 stdout을 고정 크기로 비운다. 변경 전 6프레임과 4,234바이트 보고서를 기록한 뒤 두 칸짜리 ACK 큐가 막혀 실행을 중단했다. 파일 보고서와 ACK 순서 검사는 유지한다. 256 KiB 진단 출력을 모의 재현했다.
- 957d8eef로 24/30/60/120 FPS × 9조합 × 14회 = 504회 상태 비교 통과. 역방향 및 비순차 탐색 포함. Qt 준비 상태는 실제이며 미디어와 probe는 모의다.
- 최초 완주 검사에서 실패 4건. cover 2건 및 복합 모션 1건은 Qt paint_background가 이미 적용한 반전 또는 불투명도를 fixture가 중복 적용했다. 두 번 반전만 수정하면 복합 효과의 최대 오차가 47에서 32로 남았고, 장면에는 모션 불투명도만 넘겨 해결했다. 허용 오차 유지.
- 나머지 1건은 DXVA가 마지막 PTS를 표시 종료로 처리해 10→30 FPS 변환 시 매초 두 프레임씩 영상이 사라졌다. 00f2c1ea에서 클립의 배타적 종료까지 마지막 표면을 유지한다. 6개 영상 60초 실출력에서 1680→1800회 합성, 600회 변환, 배치 재사용 1080→1200회. 매 프레임 중앙 색상 순서도 검사한다. 디코더 60회 열기, 56회 퇴출, 종료 집계 시 4개 보유, 순간 최대 5개, seek 0, CPU readback 0. 수시간 메모리 누수 검사는 별도다.
- Windows RTX 5060 8151 MiB, 드라이버 621.01, Python 3.14.10, PySide6 6.11.1, Rust/Cargo 1.99.1, FFmpeg 9.0.2. 빌드 SHA256은 최초 DF099C8365AA84D87FC8407215DB2EF17A91FCBC5D08A8DBAED3A58DBEC3F545, DXVA 수정 후 C443A3B2DDFEC1709BA277309CB966E2C23BDDC1B1256AD2A67E3FE4C3208BB6.

~~~powershell
. .\.venv\Scripts\Activate.ps1
python scripts/rust_prerequisites.py
cargo build --locked --release --manifest-path native/gpu_export_core/Cargo.toml --bin MusicMotionRenderEngine
cargo test --locked --manifest-path native/gpu_export_core/Cargo.toml --lib
$env:QT_QPA_PLATFORM = "windows"
$env:PLAYLIST_NATIVE_VIDEO_WORKER = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
$env:PLAYLIST_NATIVE_VIDEO_STRESS = "1"
Get-FileHash $env:PLAYLIST_NATIVE_VIDEO_WORKER
python scripts/run_tests.py native_video_layers native_gpu_stream --require-no-skips --verbose --timeout 1800 --report "$env:TEMP/mms-539-rtx-D.json"
~~~

#### 중단 시점 및 다음 검증

- 00f2c1ea 기준 #541 CI는 1개 성공, 8개 진행 중이었다. 문서 푸시 후 최신 검사 상태를 다시 확인한다. Rust lib 73개 통과, 별도 실행 CPU 벤치마크 2개 ignored.
- 마지막 전체 실행 C는 불투명도 fixture 수정 전에 시작했다. 96개 중 실패 1개, skip 0. 남은 복합 효과 검사는 수정 후 아래 단독 실행으로 통과했다. 최종 코드 전체 재실행 D는 미완료다. 위 명령의 D 보고서 경로는 다음 실행용이다.
- python -m unittest tests.test_native_video_layers.NativeVideoLayerTests.test_real_gpu_combined_video_motion_mask_blur_and_shadow_match_qt
- 예비 측정 1회만 완료했다. 1280×720, 30 FPS, 10초, 640×360 testsrc2 영상 두 개, blur 4, automatic, NVENC. 전체 3.369초, FFprobe 300프레임, 필터 600회, 레이아웃 할당 1회·재사용 599회, 추정 보유량 최대 4,861,440바이트. 실제 VRAM과 구분한다. 초기 측정 도구의 Windows 자식 프로세스 중복 실행 결과는 제외했다. 중단 요청으로 혼합 크기 및 전후 비교는 완료하지 않았다. 캐시 정책 변경 없음.
- 다음 작업은 전체 검사 재실행, 혼합 크기 병목과 장기 메모리 측정, 실시간 Qt 디코더 및 AutoMix·임의 순서 재생 실출력 확인이다. STEP 4·5·9는 검증 중이며 STEP 6, main 병합과 릴리스는 승인 전 보류한다.

### STEP 5 로컬 수정 인수 후 종료 프로토콜 회귀 보강 (검증 대기)

#541 HEAD 04875067 (코드 00f2c1ea) 인수. 최신 문서 커밋의 pull_request workflow 조회 시 Windows installer/deployment 2개 진행 중이었다. #539/#540 13/13 성공은 로컬 인수 기록 기준이다. RTX 5060에서 보고한 1800/1800 합성 및 단독 복합 효과 테스트 성공은 보존하되 최종 전체 D 재실행은 아직 수행하지 않았다.

96e579bf의 마지막 ACK 뒤 stdout 고정 크기 drain을 실제 Python mock subprocess로 추가 검증한다. serial, pipeline, shared early ACK 3경로 × 1/6프레임 요청, 256 KiB pretty JSON 출력, ACK 순서/flush 호출/결과 프레임 수/공유 매핑 확인. flush부터 30초 watchdog을 적용하여 회귀 교착 시 테스트가 180초 finalization timeout까지 기다리지 않도록 한다. 정상처럼 보이는 stdout이 손상된 JSON/프레임 수 불일치/누락 report 파일/비정상 exit를 성공으로 바꾸지 못하는지 4가지 검사를 추가하고 enriched publication 미호출을 확인한다. 기존 thread leak 검사 유지. 프로덕션 로직, GPU 캐시 정책, 저장 형식 변경 없음. 새 Windows CI와 실제 GPU 최종 D 검증은 별도. main/legacy/release 및 STEP 6 보류.

### STEP 5 DXVA 표시 시각 경계의 장치 독립 회귀 검증 (검증 대기)

#541 HEAD 04875067 등록 pull_request workflow 2/2 성공. #542/#543 HEAD 9717152 최초 확인 12/13 성공, Windows installer acceptance 49032660161 진행 중. 실제 RTX 최종 D 재실행은 미완료.

00f2c1ea에서 수정한 exclusive media_limit 및 기존 microsecond PTS 비교 조건을 video_sample_clock.rs의 순수 함수로 분리하고 실제 d3d11_video_source.frame_with_limit에서 사용한다. 기존 음수 요청 거부, seek/convert, timestamp rounding, decode budget 및 EOF 유지 동작은 변경하지 않는다. 10 FPS 원본 × 24/30/60/120 FPS × 음수/0/양수 first PTS, 마지막 표시 표면의 시간 구간, 종료 100ns 전/정각/이후, 같은 microsecond에 반올림되는 trim 외부 sample 거부, 순서 독립적인 시각 선택 및 unlimited request를 Rust lib 테스트로 검증하도록 추가했다. 비 Windows에서도 순수 테스트를 컴파일할 수 있다. 실제 decoder seek/EOF/표면 수명이나 GPU 출력 픽셀의 증명은 아니며 실장치 검증을 대체하지 않는다. 캐시 최적화 및 main/legacy/release/STEP 6 보류.

### STEP 9 동일/혼합 해상도 블러 벤치마크 재현 도구 (검증 대기)

#544/#545 HEAD bdd54fb 최초 확인 13/14 workflow 성공, 추가 installer 49033844338 진행 중. 새 scripts/benchmark_video_blur_layouts.py는 실제 Windows DXVA/NVENC를 강제하고 서로 같은 픽셀 수의 640×360 + 640×360 / 640×360 + 360×640 두 workload를 1280×720 30 FPS, blur=4, automatic에서 교차 순서로 최소 2회 반복한다. 기본 3회, 10초. FFmpeg synthetic source 생성/FFprobe 프레임 검사, Qt Windows, multiprocessing main guard, 새 출력 디렉터리, clean checkout 확인, 정확한 Git SHA/worker SHA256/GPU driver/FFmpeg 버전을 기록한다. 단, hash 기록 자체가 worker의 build provenance를 증명하는 것은 아니므로 실행 전 해당 HEAD 빌드가 필수다.

각 실행의 원본 native JSON, frame count, wall seconds/FPS, decode/placement/scratch counters, median summary를 저장한다. NVENC fallback, frame loss, CPU video transfers, scratch accounting/종료 retained 오류는 실패 처리한다. 테스트 fixture와 검증 로직의 CPU 단위 테스트를 추가했다. 실제 RTX 실행은 원격 환경에서 수행하지 않았다.

~~~powershell
$worker = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
python scripts/benchmark_video_blur_layouts.py --worker $worker --output-dir "$env:TEMP/mms-blur-layouts-$(Get-Date -Format yyyyMMdd-HHmmss)" --seconds 10 --repeats 3
~~~

이 비교는 layout churn 관찰용이며 다른 영상 배치/방향에 의한 비용 차이도 포함한다. 최적화 전후 동일 workload A/B가 아니며 GPU 성능 개선, 출력 픽셀 동등성, 실제 VRAM/장시간 메모리 누수에 대한 증거가 아니다. 다중 scratch 캐시 도입 전에 이 baseline을 확보하고 같은 fixture로 A/B해야 한다. 캐시 정책/프로덕션 코드/main/legacy/release/STEP 6 변경 없음.

### STEP 9 제한된 다중 레이아웃 scratch cache 후보 (검증 대기)

#546/#547 HEAD 76e49ef 최초 확인 12/13 workflow 성공, installer 49035146180 진행 중. 신규 video_blur_cache.rs는 장치 독립 generic owning cache로 최대 2 layouts, 32 MiB logical reserved payload의 실험 후보를 구현한다. 이 값은 실측으로 확정된 제품 정책이 아니다. layout key는 source size/work size이며 radius/grade 값 자체는 key에 넣지 않는다. 기존 필터 텍스처 형식의 실제 payload 공식을 사용하고 lazy full-size grade BGRA8까지 사전 예약해 이후 grade 생성에도 예약 용량이 늘지 않도록 한다. 실제 VRAM, driver alignment, D3D11 command queue의 참조 및 다른 렌더링 자원은 포함하지 않는다.

LRU 순서 갱신, entry count/byte budget 양쪽 제한, 새 할당 전에 오래된 항목 drop, oversized 요청의 기존 항목 보존, allocation 실패 후 예약 일관성 및 clear를 검증한다. 160×80/80×160의 교차 7200 요청 시 single-entry 정책의 예상 할당 7200/재사용 0과 two-entry 후보의 예상 할당 2/재사용 7198을 순수 Rust 테스트로 비교한다. 두 HD layout의 예약 총합이 예산을 넘으면 entry limit보다 먼저 퇴거한다. 이 수치는 synthetic cache test의 기대값이며 실제 D3D11 allocation/성능 결과가 아니다.

현재 D3D11 AffineLayerRenderer는 기존 단일 scratch 경로 그대로다. 이 모듈을 실제 텍스처 소유 구조와 연결하기 전에 baseline 및 동일 workload A/B 실험 경로, 성공/실패 lifetime accounting, output texture 외부 참조 수명 및 픽셀 검증을 확보해야 한다. 이 환경에는 로컬 Rust toolchain/RTX가 없어 새 CI와 실장치 검증 대기. main/legacy/release/STEP 6 변경 없음.

### STEP 9 실험용 D3D11 다중 scratch 연결 (검증 대기)

#548/#549 head e979290 등록 workflow 14/14 성공. 기본 single layout 경로를 유지하고 NativeGpuOptimizations.experimental_video_blur_cache=False (모든 기존 profile 기본값)로 opt-in을 추가했다. True일 때만 stream에 --experimental-video-blur-cache 1을 전달하며 worker export 시작 시 최대 2 layouts / 32 MiB 예약 LRU를 생성한다. D3D11 scratch 생성 및 기존 shader/grade/resize pass 순서, placement 및 decoder 정책은 동일하다. 각 place_video는 필터 결과 texture clone을 즉시 draw에 사용하고 반환 시 drop하며 다음 filter call까지 보관하지 않는다. GPU driver/queued commands가 보유하는 참조 및 실제 VRAM은 논리적 cache budget 밖이다.

신규 native report cache_mode, peak_cached_layouts, peak_reserved_bytes_estimate (실험 모드만 예약, single은 0)를 추가한다. 성공한 export의 전체 resident scratch payload/allocations/releases 및 LRU eviction을 집계하며 clear 시 양쪽 cache의 보유 자원을 해제한다. GPU 실패 export의 부분 할당 통계를 measured로 보고하지 않는다. Rust lifetime counter 테스트와 기존 실제 GPU alternating layout 테스트의 single vs bounded_lru 비교를 추가한다. 같은 10-frame fixture의 2-layout allocation/reuse/peak payload/zero retained 및 디코딩 RGB 배열을 atol=3으로 비교한다. 실제 장치에서 실행하지 않았고 인코더 재구성 오차 범위도 추가 검증 필요.

동일 HEAD에서 matching worker를 빌드한 후 아래 두 모드를 각각 새 디렉터리에 측정한다. 기존 --cache 미지정은 single. 요청 모드와 report 불일치 시 실패한다.

~~~powershell
$worker = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
python scripts/benchmark_video_blur_layouts.py --worker $worker --output-dir "$env:TEMP/mms-blur-single-$(Get-Date -Format yyyyMMdd-HHmmss)" --cache single --seconds 10 --repeats 3
python scripts/benchmark_video_blur_layouts.py --worker $worker --output-dir "$env:TEMP/mms-blur-lru-$(Get-Date -Format yyyyMMdd-HHmmss)" --cache bounded_lru --seconds 10 --repeats 3
~~~

두 실행의 thermal/driver 상태 차이와 실제 VRAM은 별도 확인한다. 최종 RTX D 및 실제 A/B 실행, CI, 기본값 전환 승인 전 최적화 성과로 간주하지 않는다. main/legacy/release/STEP 6 보류.

### STEP 9 실험용 scratch grade 공유 및 HD 예산 퇴거 회귀 (검증 대기)

#550/#551 head 760989c 최초 확인 12/14 workflow 성공, Windows installer acceptance 49037551882/49037542296 진행 중. 기본 4개 optimization profile이 실험 플래그 False임을 확인하고 실제 Python mock worker에서 False→True→False 세 export의 CLI flag 격리를 검사한다.

실장치 test_real_gpu_blur_cache_grade_and_hd_budget_match_single를 추가했다. shared-grade fixture는 160×80 neutral/graded 두 소스와 80×160 graded 소스, 480×180 canvas, 10 FPS 4 frames. 두 scratch layout, grade lazy allocation 2회, 예상 6개 texture allocation 및 10 layout hits, 총 614400 bytes reserved를 검사한다. hd-budget fixture는 1920×1080 및 1600×900 graded clip, 3520×1080 canvas, 10 FPS 4 frames. 32 MiB reserve 한도 때문에 두 layout 동시 보관 불가, 예상 8 alloc/7 evictions/40 texture allocations, peak layout 1 및 최대 reserve 20528640 bytes를 확인한다. 두 fixture 모두 실제 single vs bounded_lru 동일 프로젝트를 NVENC로 내보내고 4프레임 전체 RGB(프레임 단위 차이, atol=3), shader pass count, 모든 layer 합성, 모델 불변, allocation/release 일치 및 zero retained를 검사하도록 작성했다. 이 수치는 테스트 기대값이며 GPU 실측이 아니다. 실제 driver와 NVENC reconstruction 오차는 실행 후 검증한다.

프로덕션 코드 및 기본 cache mode는 변경하지 않았다. 새 CI, RTX D 전체 재실행, GPU A/B 시간/실제 VRAM 측정 및 기본 활성화 승인 대기. main/legacy/release/STEP 6 보류.

### STEP 9 장시간 블러 benchmark 메모리 telemetry (검증 대기)

#552/#553 head fb0ee87 최초 확인 12/13 workflow 성공, installer 49038600108 진행 중. scripts/video_blur_memory_sampler.py를 신규 추가하고 benchmark_video_blur_layouts.py --memory-interval(0.5..60초) opt-in과 연결했다. 개발 전용 psutil을 명시적으로 별도 설치하며 앱 배포 requirements는 변경하지 않는다. export 전/중/직후의 monotonic sample timestamp, sampling cost, root+recursive child RSS 합계/프로세스 수, nvidia-smi UUID별 whole-device memory.used/total MiB를 수집한다. RSS는 공유 페이지 중복 계산 가능, GPU는 다른 프로세스를 포함하는 전체 장치 사용량이며 worker 전용 VRAM이나 D3D11 논리 texture budget과 다르다. 샘플 사이 peak 및 단명 프로세스는 놓칠 수 있다. telemetry subprocess에는 5초 timeout을 적용하며 export 종료/예외 시 sampler thread stop/join 후 after sample을 수집한다. 측정 자체의 CPU 비용이 export 시간에 영향을 줄 수 있어 성능 A/B는 동일 sampling 조건 또는 별도 비활성 run을 사용한다.

각 export .memory.json에 원본 sample과 baseline/peak/final 및 baseline 대비 변화량을 기록한다. export 실패에도 finally에서 원본 telemetry를 보존한다. 오류/장치 UUID 또는 capacity 변화/중간 sample 부재는 측정 완료로 처리하지 않는다. parser/summary/optional dependency/exception cleanup을 실제 GPU 없이 모의 데이터로 검증하는 테스트를 추가했다. --seconds 최대 1800, --repeats 1..10; 10초 초과 workload는 최대 10초 synthetic clip을 loop_one으로 재생해 장시간 fixture 생성을 제한한다. 출력은 실제 전체 길이이며 disk space와 실행 시간은 별도 확보해야 한다. 긴 clip looping 및 실제 memory sampling은 아직 장치에서 실행하지 않았다.

~~~powershell
python -m pip install psutil
$worker = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
python scripts/benchmark_video_blur_layouts.py --worker $worker --output-dir "$env:TEMP/mms-blur-soak-lru-$(Get-Date -Format yyyyMMdd-HHmmss)" --cache bounded_lru --seconds 600 --repeats 1 --memory-interval 2
~~~

같은 HEAD/worker, 같은 workload 및 sampling 조건으로 --cache single도 별도 새 디렉터리에 실행한다. 1회는 soak 관찰용이며 반복 성능 결론에 충분하지 않다. 두 mode 및 장기 trace를 비교하고, 이후 일정한 부하의 시간 구간별 추세/여러 반복과 충분한 cooldown으로 누수 여부를 별도 검증한다. 현재 출력은 leak 판정기가 아니다. production/default cache/main/legacy/release/STEP 6 변경 없음.

### STEP 9 동일 workload A/B 결과 검증 및 비교 (CI 대기)

#554/#555 HEAD 49c63a0 등록 workflow 13/13 성공. 신규 benchmark schema 2는 GPU UUID/driver/Python 버전/원본 audio+4 video SHA256을 기록한다. 기존 schema 1 결과와 혼합 비교하지 않는다. scripts/compare_video_blur_benchmarks.py는 완료된 single/bounded_lru 디렉터리의 metadata, summary, 개별 sample/raw native JSON 및 원본 fixture 해시를 대조하고, 같은 worker SHA/Git SHA/환경/샘플링 설정/프레임 및 decode/placement/filter workload일 때만 비교한다. 원본 memory trace summary도 다시 계산하고 GPU UUID 일치를 확인한다. 실제 출력 파일의 픽셀이나 FFprobe를 재실행하는 도구는 아니므로 기존 실제 GPU parity gate는 별도 필요하다.

각 same/mixed case별 wall seconds 중앙값/범위, speedup ratio(single/lru), allocation/reuse/eviction/논리적 payload 변화 및 RSS/전체 GPU device memory의 baseline/peak/final/delta 중앙값과 범위를 JSON으로 기록한다. 메모리 trace의 during sample이 8개 이상이고 시간 중간점 기준 양쪽 4개 이상일 때 early/late 중앙값 차이를 기술적으로 집계한다. 이는 메모리 누수 판정이 아니다. 반복 3회 미만은 경고하며 환경 차이 및 별도 실행의 thermal/background load bias는 자동 제거하지 않는다. 자동 기본 활성화 없음. CPU fixture 단위 테스트에서 환경 불일치, 원본 fixture 변경, 보고서 누락/변경, workload 불일치 및 추세/0 분모를 검증하도록 작성했다.

~~~powershell
# 같은 clean HEAD에서 새 worker 빌드 후 동일 조건으로 두 모드를 실행
python scripts/compare_video_blur_benchmarks.py --single "$env:TEMP/mms-single" --lru "$env:TEMP/mms-lru" --output "$env:TEMP/mms-blur-comparison.json"
~~~

출력 JSON은 새 파일만 허용한다. 현재 RTX 실제 결과 없음; 최종 D, pixel parity, 짧은 반복 A/B 및 장기 memory trace 실행 필요. production/default cache/main/legacy/release/STEP 6 변경 없음.

### STEP 5/9 로컬 GPU 검증 일괄 실행 (CI 대기)

#556/#557 HEAD 5f58fb5 등록 workflow 13/13 성공. 신규 scripts/run_local_gpu_validation.py는 clean checkout에서 Windows Qt/실제 native worker 경로 및 stress flag를 지정하고 기존 encoder/compositor/reuse/pipeline 실험 환경 변수를 제거한다. prerequisite → locked release worker build (명시적 target-dir) → Rust lib → native_video_layers/native_gpu_stream strict no-skip → short single/LRU 각 3회 이상 및 비교 → 장시간 single/LRU memory trace 및 비교를 순서대로 실행한다. Python strict report는 두 모듈 coverage, 양의 테스트 수, skip=0 및 clean summary까지 확인한다. Rust lib는 기존 ignored benchmark를 강제로 실행하지 않는다. 각 stage 명령/로그/반환 코드 및 소요 시간, Git HEAD와 worker SHA256을 validation.json에 기록하며 매 단계 전후 checkout/worker 불변성을 검증한다. 실패 시 다음 단계 진행 중단, 생성된 증거 보존. 자동 설치/삭제/merge/release/기본 cache 승격 없음. --skip-soak는 partial로만 기록한다. 명시적 worker build는 Cargo의 정상 incremental build를 허용한다. 강제 프로세스 종료나 전원 손실 시 running 상태의 증거는 미완료로 취급한다. 모든 단계 완료도 manual review 대상이며 전체 STEP 1~5 또는 타 GPU 호환성 보장을 의미하지 않는다.

~~~powershell
# 기존 작업과 uncommitted 변경 보존 후 별도 clean worktree에서 실행
. .\.venv\Scripts\Activate.ps1
python -m pip install psutil
python scripts/run_local_gpu_validation.py --output-dir "$env:TEMP/mms-gpu-validation-$(Get-Date -Format yyyyMMdd-HHmmss)" --short-seconds 10 --repeats 3 --soak-seconds 600 --memory-interval 2
~~~

출력 디렉터리는 신규 경로이고 checkout 밖이어야 한다. 기존 native Python wheel/Rust/FFmpeg/FFprobe/NVIDIA driver 및 충분한 disk space가 필요하다. 단계별 로그에 실제 stderr/stdout을 보존하므로 오류 시 validation.json 및 해당 .log를 함께 확인한다. 이 실행기는 실제 GPU가 없는 환경에서 stage plan/strict coverage/failure 기록을 모의 테스트로 검증하도록 추가했다. 아직 새 CI 및 RTX 장치 실행은 미완료. main/legacy/release/STEP 6 보류.

### STEP 7 생성 정보 없는 구버전 프로젝트 내보내기 설정 격리 (CI 대기)

#558/#559 HEAD c042726 최초 확인 12/13 workflow 성공, installer 49042013263 진행 중. ProjectDocument.from_dict는 구버전의 누락된 created_at을 의도적으로 빈 문자열로 유지한다. 기존 project_export_preferences는 created_at의 SHA256을 QSettings key로 사용하여 생성 정보가 없는 서로 다른 프로젝트가 동일한 로컬 export 설정을 공유했다. 해당 경우 로컬 QSettings key를 생성/조회하지 않고 문서 자체의 export_preferences만 읽고 갱신한다. 이전 버전의 충돌 key는 어떤 프로젝트의 것인지 판별 불가능하므로 삭제하거나 이전하지 않고 무시한다. 알려진 생성 시간의 기존 key 동작은 유지한다. 파일 버전/생성 메타데이터/엔진 기본값 및 기존 engine key는 변경하지 않는다.

구버전 두 문서에 서로 다른 ffmpeg/native_gpu와 FPS를 넣고 기존 공용 key가 있는 상황에서 격리, 설정 갱신, 모델 roundtrip, 빈 생성 정보 및 전역 기본값 보존을 검증하는 테스트를 추가했다. 생성 시간 없는 프로젝트는 파일을 저장하지 않고 종료하면 로컬 영속 설정이 남지 않는 의도적인 제한이 있다. 저장 후에는 프로젝트 내부 값이 유지된다. 같은 유효 created_at을 공유하는 프로젝트 복제본의 기존 로컬 key 정책 및 실제 구버전 사용자 파일/패키지 테스트는 별도 범위다. 신규 CI 대기, main/legacy/release/STEP 6 변경 없음.

### STEP 7 구버전 내보내기 설정 패키지 및 자동 복구 회귀 (CI 대기)

#560/#561 HEAD 087d444 등록 workflow 13/13 성공. 합성 v1 reference-mode .pvsproj 두 개를 생성 정보 없이 직접 ZIP manifest로 작성하고 실제 ProjectService.load_with_revision으로 연다. 기존 공용 QSettings 충돌 키가 있어도 각 문서의 ffmpeg/native_gpu, FPS 및 출력 형식을 독립적으로 읽고 내보내기 설정(FPS/NVENC CQ/preset 포함)을 갱신한다. 실제 AutosaveService.save/load_snapshot으로 별도 복구 파일, 원본 project path, base_revision, dirty 상태 및 전체 설정 snapshot을 검증한다. 복구 문서는 별도 신규 .pvsproj에 expected_revision=None으로 저장해 다시 열며 원본 SHA256 불변, 생성 정보 미생성, 설정 보존 및 QSettings 미접근을 확인한다. 실제 사용자 구버전 파일이 아닌 synthetic fixture이며 UI crash/autosave scheduling 또는 미저장 종료까지 실행한 테스트는 아니다. 이번 변경은 테스트/문서만 추가한다. 생성 정보가 없는 프로젝트에서 설정만 변경했을 때 UI dirty/autosave가 예약되는지는 별도 검토 대상이다. 실제 RTX D/A/B 및 신규 CI 대기; main/legacy/release/STEP 6 보류.

### STEP 7 구버전 내보내기 설정 변경 추적 (CI 대기)

#562/#563 HEAD ff4ae92 최초 확인 12/13 workflow 성공, installer 49044166919 진행 중. export_controller의 confirmed preferences 저장 직후에는 기존 history/autosave 변경 추적 호출이 없었다. 생성 정보가 없는 legacy 문서는 #560에서 로컬 QSettings를 격리했기 때문에 문서 내 설정 갱신이 실제로 발생한 경우 remember_export_preferences가 True를 반환하고 ExportOrchestrator가 기존 window._schedule_history()를 호출한다. HistoryController.schedule의 기존 ready/tracking/open guard, change_serial, dirty, history timer 및 autosave debounce를 그대로 사용한다. 동일 설정의 반복 확인은 중복 dirty/undo 예약을 만들지 않으며 정상 created_at 프로젝트의 즉시 QSettings 정책은 그대로 둔다. 실제 render dispatch보다 먼저 처리하므로 렌더링 실패 여부와 설정 변경 추적은 독립적이다. mock subtitle dispatch + 실제 ExportOrchestrator/HistoryController/ProjectSession을 사용한 테스트에서 최초 변경, 반복 설정, 추가 변경, 이전 save serial 완료 시 dirty 유지, known/unknown identity 분리를 검증하도록 작성했다. 실제 Qt timer firing/crash recovery UI는 별도이며 서비스 수준 recovery는 #562 참조. main/legacy/release/STEP 6 보류.

### STEP 7 디자인 프리셋 렌더링 속성 및 그룹 참조 호환성 (CI 대기)

#564/#565 HEAD da6a637 등록 workflow 13/13 성공. v1 디자인 프리셋은 Source 목록만 저장하고 LayerGroup 정의는 저장하지 않는다. 기존 save/builder는 원래 프로젝트 group_id를 남겨 _apply_preset의 SourceStore.replace(groups=()) 이후 orphan group이 발생하여 ProjectDocument 검증/저장 실패가 가능했다. v1 source-only format의 범위대로 신규 저장 및 기존 preset builder에서 group_id를 None으로 정규화하고 source id는 기존처럼 새로 생성한다. 원본 소스/기존 preset 파일은 수정하지 않으며 그룹 구조 자체의 이식은 지원하지 않는다. 새 그룹 형식/버전이나 track-keyframe ID remapping은 별도 설계 대상이다.

비디오 source의 색상 보정/블러/마스크/flip/opacity/Custom intro/일반 keyframes/loop motion/shadow 및 external media reference를 사용한 synthetic legacy preset import/export/reimport, repeated builder 독립성, 동일 캔버스 적용 helper 및 실제 ProjectService save/load roundtrip 테스트를 추가했다. group_id와 새 source ID 외 serialized property 동일성, 원본 불변성 및 package cache 격리를 검사한다. 실제 UI 적용/렌더링 픽셀/사용자 preset 파일은 검증하지 않았다. 다른 비율의 좌표/모션 scaling 및 기존 track-specific keyframe 참조는 별도 검토 대상. 신규 CI 대기. main/legacy/release/STEP 6 보류.

### STEP 7 프리셋/캔버스 비율 변경 시 Custom 이동 거리 변환 (CI 대기)

#566/#567 HEAD 21c0099 최초 확인 12/13 workflow 성공, installer 49046506230 진행 중. MainWindow._adapt_sources_to_canvas는 기존 x/y centre ratio와 균일 source size factor=min(x_ratio,y_ratio), 일반 keyframe 모든 bank의 transform_positions를 사용하지만 Custom 상대 pixel dx/dy를 변환하지 않았다. app/animation/custom_motion.py의 scale_motion_translation은 동일 uniform size factor를 legacy MotionPoint 및 명시적 dx/dy property curve에 적용한다. 사용자 정의 시간, easing, Bezier handles, custom_segments, disabled curve 및 보관된 값, scale/rotation/opacity는 유지하며 MOTION_FIELDS 범위에서 clamp한다. 재샘플링/curve 활성화/원본 수정 없음. factor 1은 unchanged, None 유지. shared adaptation helper에서 intro/outro 양쪽 호출하여 preset과 scale_content canvas resize에 동일 적용한다. scale_content=False는 기존 동작 유지. 좌표의 relative pixel travel을 source 크기에 맞추는 설계 선택이며 canvas 축별 비균일 이동을 사용하지 않는다.

단위 테스트는 .5/2 factor, legacy/explicit, disabled stored keys, custom markers, 범위 clamp/invalid scale 및 여러 progress pose를 검사한다. synthetic video preset 800x400→400x800에서 global/single-track/per-track bank x/y, intro/outro pose, disabled curve, 원본 및 serialization roundtrip 검증 추가. 기존 일반 keyframe 위치/크기 정책은 변경하지 않는다. track ID remapping, 실제 사용자 파일, Qt UI/GPU 출력 검증은 별도. 신규 CI 대기; main/legacy/release/STEP 6 보류.

### STEP 7 디자인 프리셋 트랙별 키프레임 참조 호환성 (CI 대기)

#568/#569 HEAD 0aab3ec 최초 확인 12/13 workflow 성공, installer 49047656159 진행 중. v1 source-only preset은 트랙 목록을 저장하지 않으며 기존 track-specific curve bank를 보존한다. evaluate는 정확한 track ID만 선택하고 누락/다른 ID에서는 base pose를 유지한다. app/animation/keyframes.py missing_active_track_ids는 enabled, mode, Custom 우선 정책을 따르며 현재 선택된 single-track 또는 per-track의 nonempty bank에 대해 미존재 ID를 찾는다. MainWindow._apply_preset은 기존 playlist와 source 교체 후 해당 ID의 고유 개수를 한국어/영어 상태 메시지에 표시하고 8초 표시한다. 기존 정상 적용 메시지와 undo 경로는 유지한다. 곡명/순번으로 자동 매핑하지 않고 저장된 curve와 target ID, 원본 preset 및 playlist를 그대로 유지한다. 현재 곡이 없는 경우 애니메이션을 다른 곡으로 적용하지 않는 것은 기존 평가 정책이다.

synthetic preset, exact-ID 평가, global/disabled/Custom 우선/empty bank 제외, 일치/불일치 혼합, 실제 apply handler의 모의 window 및 양 언어 상태 메시지, 원본 불변을 검사하도록 테스트 추가. 신규 프로젝트 생성 dialog의 preview 및 startup 적용 경로에 별도 알림을 붙이지 않았다. 사용자 지정 track ID remapping UI 및 native preflight의 보수적인 전체 bank 검사 완화는 별도 범위다. 실제 사용자 파일 및 RTX 픽셀 미검증, 신규 CI 대기; main/legacy/release/STEP 6 보류.

### STEP 7 자동 저장 중 신규 변경의 debounce 재예약 (CI 대기)

#570/#571 HEAD 5e99051 최초 확인 12/13 workflow 성공, installer 49048693432 진행 중. 기존 단발 4초 debounce가 recovery worker 실행 중 만료되면 autosave() guard에서 반환하고 다음 30초 주기까지 신규 변경 snapshot이 지연될 수 있었다. AutosaveController는 worker에 대응하는 캡처 시점 change_serial을 보관한다. 정상 finished callback에서 해당 worker를 해제한 후 더 최신 serial의 dirty 문서가 추적 가능하고 열린 상태이며 수동 save/load 및 이미 활성 debounce가 없을 때만 기존 timer를 재예약한다. 명시적 drain 및 stale finished callback은 기존 guard를 유지하고 captured serial을 해제한다. 같은 serial의 실패를 무한 재시도하지 않으며 기존 periodic retry 정책을 유지한다.

실제 MainWindow, Qt QTimer/event loop, AutosaveWorker, AutosaveService를 사용하는 headless 회귀를 추가했다. renderer dispatch만 모의 처리하고 첫 recovery write를 Event로 지연하여 두 번째 export 설정 변경(60→120 FPS)의 debounce가 worker 실행 중 실제 만료되게 한다. periodic timer를 중지하여 재예약 자체를 검증하고 최신 recovery 파일의 FPS, 생성 정보, engine 및 close cancel 이후 파일 불변성을 확인한다. bounded test waits 및 finally drain으로 worker 정리를 보장하도록 작성했다. 강제 프로세스 종료 및 실제 사용자 파일/디스크 장애는 미검증이며 신규 CI 대기. 기존 main/legacy/release/STEP 6 보류.

### STEP 7 자동 복구 원자적 게시 경계에서 프로세스 강제 종료 (CI 대기)

#572/#573 HEAD 39f5a1e 등록 workflow 13/13 성공. Windows deployment job 150875863453에서 tests.test_main_window_project 모듈 PASS 확인. 신규 tests/test_autosave_process_termination.py는 격리된 temporary directory의 synthetic reference-mode .pvsproj 및 두 session의 recovery를 생성한다. 동일 session ID를 test-only로 자식에 전달하고 실제 AutosaveService.write_document_data의 JSON encode/flush/fsync 이후 Path.replace 직전 또는 실제 replace 직후 경계에서 child를 대기시킨다. 부모가 ready marker와 child 생존 여부를 확인한 뒤 직접 생성한 child만 kill/wait한다. 재시작된 AutosaveService.scan_recoveries로 이전(60 FPS) 또는 신규(120 FPS) 완전한 snapshot, source name, original project path/base_revision/dirty, 빈 생성 정보 및 독립 session 복구본과 원본 project SHA256 불변을 검사한다. 교체 전 남는 완전한 .tmp는 정상 recovery 목록에서 제외되며 자동 삭제/승격하지 않는다. 교체 후 .tmp가 없어야 한다. bounded ready/exit wait, finally child cleanup, child log 사용. production code 변경 없음.

이 검증은 실제 OS process termination을 사용하지만 전체 GUI 프로세스 종료, 파일 쓰기 중간의 모든 시점, 전원 차단, 파일시스템/디스크 장애 및 실제 사용자 파일은 검증하지 않는다. test-only publication boundary hook이며 새로운 CI 결과 미확인. main/legacy/release/STEP 6 보류.

### STEP 7 재검증 및 STEP 8 GPU benchmark preflight 보강 (CI 대기)

#574/#575 HEAD 4e2edb9 workflow 12/13 성공. Windows deployment 49050825559 / main-window-3 job 150879274571에서 test_legacy_export_edit_rearms_expired_autosave_debounce_and_close_cancel_keeps_recovery만 실패(newer settings were not autosaved after first worker). 이전 #572 CI에서는 통과했으므로 간헐적 실패이며 실제 원인은 아직 확정되지 않았다. 별도 job 150879274569에서 tests.test_autosave_process_termination 및 tests.test_export_project_preferences PASS, 150879274524에서 tests.test_user_preset_compatibility PASS 확인.

AutosaveController를 GUI-affine QObject로 만들고 worker.finished를 명시적 queued Slot으로 연결한다. sender/현재 worker identity guard와 explicit drain 유지, change_serial은 document snapshot 직전에 캡처한다. Qt regression의 대기는 processEvents + Python sleep으로 GIL을 명시적으로 양보하며 bounded 10초, captured FPS/serial/dirty/timer/worker/status 진단 및 두 완료 callback의 GUI thread 확인을 추가한다. 재예약/최신 파일/종료 취소 assertions 유지. 수정 후 실제 CI 재검증 필요.

STEP 8: 실제 NativeGpuOptimizations.for_profile("automatic")은 기존부터 gpu_video=True이며 cpu_parallel도 유효하다. 모델 imports, fill_color, loop_one, export_project_document의 ffmpeg/fps/scale/optimizations 인자는 실제 source와 일치함을 확인했다. benchmark project factory 및 explicit GPU video options helper를 추출해 CLI와 CPU test가 공유하도록 하고 두 layout에 production preflight를 실행한다. loop_one + unlimited를 명시, A/B 사이 cache flag 외 옵션 동일. validate_report에서 production_complete_playlist와 uint64 adapter_luid 요구, partial/invalid report 및 comparator fixture 테스트 갱신. 실제 DXVA/NVENC 및 long-run/pixel parity 미측정, GPU cache 기본값 변경 없음. main/legacy/release/STEP 6 보류.

### STEP 7 Windows 복구 게시 경합 방어 및 STEP 8 실제 GPU adapter 비교 (CI 대기)

#576/#577 HEAD 61e2705 최초 10/13 성공, 이후 deployment 49052113435 main-window-3 job 150883424722 재실패. 진단 captured=[60,120], serial=3, dirty=True, timer=False, worker_present=False. 두 번째 writer는 실행됐으므로 타이머 재예약 자체가 실패한 것은 아니다. 기존 regression은 완료 대기 중 recovery를 반복해서 열었고 Windows atomic replace와 경합 가능성이 있다. 실제 OS 오류는 기존 로그에 남지 않아 원인 확정은 아직 불가하다. 테스트는 worker 해제 이후에만 recovery를 열고 writer 예외를 직접 보관하여 진단에 표시한다. 최신 120 FPS/두 write/GUI thread/close cancel 검증 유지.

AutosaveService._publish_snapshot에서 Win32 PermissionError winerror 5/32/33에 한해 최대 5회 대기(25/50/100/200/400ms, 총 775ms) 후 재시도한다. 매 시도 atomic replace 직전 lock 및 expected_generation 재검사, 대기 중 lock 해제, 원본 unlink 금지, 다른 오류는 기존처럼 전달한다. transient 성공/영구 실패 보존/clear supersession 회귀 테스트 추가. 실제 Windows 파일 핸들 경합 및 수정 후 CI는 별도 검증 필요.

GPU A/B comparator는 raw native report의 adapter_luid를 모든 case/repeat 및 두 cache mode 사이 동일하게 요구한다. nvidia-smi inventory 일치만으로 동일 adapter를 사용했다고 간주하지 않는다. 결과에 actual_adapter_luid, peak_cached_layouts, peak_reserved_bytes_estimate 비교를 포함한다. synthetic reports로 run 내/간 adapter 불일치, cache metrics 및 zero-baseline percentage 검증을 추가했다. LUID는 Windows 세션 내 비교용이며 동일 GPU 재부팅 후 비교를 거부할 수 있다. 실제 RTX 측정/픽셀 정합성/장시간 안정성 미검증. main/legacy/release/STEP 6 보류.

### STEP 9 로컬 GPU 검증 단계별 실행 시간 제한 및 중단 기록 (CI 대기)

#578/#579 HEAD a222fd8 workflow 13/13 PASS. Windows deployment job 150886578172에서 tests.test_main_window_project PASS, shard 총 86 tests/0 skipped 확인. 이전 간헐적 recovery 실패의 실제 OS 오류 자체는 확인되지 않았으나 수정 후 해당 모듈이 통과했다.

scripts/run_local_gpu_validation.py stage_timeout으로 prerequisites 300s, rust-build 3600s, rust-lib 1800s, strict-gpu 3900s(각 module 1800s 및 여유), 비교 300s, short A/B 각각 max(600,2*clip_seconds*repeats*12+300), soak A/B 각각 max(900,2*clip_seconds*12+300)의 벽시계 예산을 적용한다. 해당 수치는 측정 성능 보장이 아닌 보수적인 watchdog 정책 선택이다. run_owned_process는 별도 process group으로 실행하고 timeout/KeyboardInterrupt 발생 시 직접 시작한 PID의 tree만 Windows taskkill /PID /T /F로 정리 시도, root kill/wait fallback을 사용한다. POSIX test path는 process group SIGKILL. 이름 기준 일괄 종료 없음. 이미 종료/분리된 descendants의 정리를 보장하지 않으며 taskkill 실패는 log에 기록한다. 실행 기록은 timeout_seconds/status(timeout/interrupted/failed)/error/seconds 및 부분 log를 보존하고 이후 단계로 넘어가지 않는다. 기존 checkout/worker identity 및 strict gate 유지.

테스트는 양 cache mode 예산 동일, 단계 timeout/interrupt manifest 및 log 보존, 실제 Python child timeout, KeyboardInterrupt cleanup 호출을 추가했다. 새 CI 대기. 실제 RTX 장시간 부하 및 Windows descendant 종료 완전성은 미검증. main/legacy/release/STEP 6 보류.

### STEP 9 장시간 메모리 추세 구간 분석 (CI 대기)

#580/#581 HEAD 0560255 전체 13/13 workflow 성공 및 Windows deployment job 전부 성공 확인. 기존 memory_trend의 early/late median은 유지한다. 실제 raw telemetry를 load_run에서 분석하기 전 before/during/after 순서, 유한하고 엄격히 증가하는 elapsed_seconds, 비음수 sample_seconds/RSS, 양의 process_count, GPU UUID와 유효한 memory capacity를 확인한다. 기존 summary 재계산/일치 및 GPU identity 검사 유지.

추가 time_windows는 during 첫/마지막 측정 시각 사이를 4개 동일 시간 폭 구간으로 나누고 각 구간에 최소 3개 표본이 있을 때만 median, early_change, late_change, first_to_last_change 및 마지막 두 구간 median timestamp 간격으로 계산한 late_change_per_minute를 RSS bytes와 GPU used MiB별로 제공한다. 표본 수와 최대 sampling gap을 별도 기록하며 불충분하면 metrics=null(기존 early/late 통계도 부족하면 trend=null). 초기 할당 후 plateau와 지속 증가의 synthetic fixture, 잘못된 raw sample, sparse coverage, 실제 persisted A/B report 연결 테스트를 추가했다. 구간 수/최소 표본 수는 개발자 정책이며 누수 판정 threshold가 아니다. whole-device VRAM 및 summed RSS의 한계 유지. 실제 GPU 장시간 측정/메모리 누수 판정/신규 CI는 미검증. main/legacy/cache default/release/STEP 6 보류.

### STEP 9 메모리 분석 CI 수정 및 검증 증거 무결성 인덱스 (CI 대기)

#582/#583 HEAD 3915744 11/13 workflow 성공, 두 Windows deployment 실패(49058188212/49058182657). 두 other-modules-2 job에서 test_time_windows_distinguish_early_allocation_and_late_growth의 GPU별 dict 조회가 GPU-a UUID를 누락하여 KeyError. 나머지 comparator tests(실제 persisted A/B 포함)는 통과. 세 assertion을 GPU-a로 인덱싱하도록 수정, 분석 수치/생산 로직 변경 없음.

run_local_gpu_validation.py는 요청된 stage plan의 성공 상태, returncode, 로그 이름, strict test count를 재검사하고 expected artifact set을 도출한다. 기본 3 repeats의 full scope 94개 파일(인덱스 자체 제외), skip-soak scope 60개. 입력 미디어/출력 영상/로그/metadata/sample/native/soak memory/comparison/validation.json의 byte count 및 SHA-256을 evidence.json에 기록한다. 누락/예상 외 파일, 비어 있는 non-log 파일, linked files/junction, 해시 중 크기/mtime/inode 변경을 거부한다. index 기록 실패는 validation 실패로 처리한다. Windows local GPU 없이도 다음 명령으로 이미 생성한 index를 읽기 전용 검증할 수 있다:

```powershell
python scripts/run_local_gpu_validation.py --output-dir "<evidence directory>" --verify-evidence
```

완료 scope와 partial scope, missing/extra/modified files 및 incomplete stage synthetic tests 추가. 인덱스는 서명되지 않은 일관성 확인 자료이며 모든 파일과 인덱스를 함께 바꾸는 조작, 실제 GPU 실행 여부, 픽셀 정합성, 누수 부재 또는 release 승인 자체를 증명하지 않는다. Hashing 장시간 영상에는 추가 I/O 시간이 필요하다. 신규 CI, 실제 RTX 하드웨어 측정 및 legacy 프로젝트 실검증은 미완료. main/legacy/cache default/release/STEP 6 보류.

### STEP 9 로컬 GPU 검증 결과 읽기 전용 검토 보고서 (CI 대기)

#584/#585 HEAD f7f2884 Windows deployment 2개 성공, 전체 12/13 PASS, installer acceptance 진행 중으로 확인했다. scripts/review_local_gpu_validation.py는 evidence.json 해시/coverage를 검증한 후 raw benchmark reports를 load_run/compare로 재계산하고 저장된 comparison과 정확히 대조한다. 각각의 git HEAD, worker SHA-256, seconds/repeats/memory interval을 validation.json과 비교하고 short/soak 사이 adapter LUID 및 공통 실행 환경 일치를 검사한다. Markdown 보고서에는 scope/strict tests, stage wall time, median wall seconds/speedup, layout allocations/peak LRU reservation, soak late RSS/whole-device VRAM MiB/min 및 insufficient sample 표시를 포함한다. 부분 scope에는 soak 미실행 안내를 표시한다.

```powershell
python scripts/review_local_gpu_validation.py --evidence-dir "<evidence directory>" --output "<outside evidence directory>/review.md"
```

--output을 생략하면 stdout으로 출력한다. 기존 결과 또는 index를 수정하지 않으며 output은 evidence directory 외부의 새 파일만 허용한다. synthetic full/partial persisted evidence, reindexed but inconsistent comparison, worker mismatch, short/soak adapter mismatch 테스트를 추가했다. 실제 hardware 실행을 증명하는 서명이 아니며 저장된 데이터의 일관성을 재검사하는 용도다. 해시/비교 재계산 비용이 있고 검토 중 외부 동시 변경 방지까지 보장하지 않는다. 실제 GPU 측정 및 신규 CI 미검증. main/legacy/cache default/release/STEP 6 보류.

### STEP 10 설치본 렌더링 엔진 검증 및 사용자 안내 초안 (CI 대기)

#586/#587 HEAD 304b976 전체 workflow 13/13 성공 확인. STEP 9 검증 도구의 CI 결과와 실제 RTX 성능 측정은 구분한다. AGENTS.md와 RELEASE_NOTES_GUIDELINES.md를 읽고 native_project_export, native_project_support, native_project_video, video_encoder_service, 설치 검증 스크립트와 비교했다.

설치된 frozen 앱의 --smoke-test에서 production resolve_native_executable()을 호출하여 _MEIPASS/native/MusicMotionRenderEngine.exe를 실제 찾는지 확인한다. 깨끗한 설치, 동일 버전 재설치 및 공개 1.4.0.1에서 업그레이드한 설치 디렉터리의 worker에 verify_render_engine_branding.ps1을 적용한다. 버전 리소스와 그룹 아이콘을 실제 설치 파일에서 검사하고 PowerShell 반복 호출의 Add-Type 중복을 방지한다. static contract test 추가. 기존 installer의 데이터 보존/연결 프로그램/무결성 검사 유지. 실제 GPU 실행 또는 소비자 PC 검증을 대신하지 않는다.

사용자 안내 초안의 낡은 단일 영상/H.264 MP4 제한을 현재 구현(MP4/MOV/MKV, H.264/HEVC, 여러 소스 및 파일, 조건부 영상 효과)과 맞췄으며, 미지원 효과/음소거/전환 빈 구간, 장치별 인코더 제약, FFmpeg 필요, 베타 및 백업 주의, 실측 미완료를 명시했다. 확정 출시 노트가 아니다. STEP 10 신규 CI 및 실제 Windows/RTX 출력 검증 대기. STEP 1~5 미완료로 STEP 6 보류, 버전/태그/릴리스/설치본 공개/기본 엔진 변경 및 main 병합 없음.


### STEP 10 엔진 전환 동의 및 인코더 표시 (CI 대기)

#588/#589 HEAD 00118c9 기준. GPU 동기 사전 검사 및 비동기 하드웨어 초기화/렌더 실패 시 legacy FFmpeg 전환은 Yes/No(기본 No)로 확인한다. 거절 시 작업 종료, 취소·기존 파일 충돌 시 재시도 금지. 승인한 재시도는 해당 실행에만 적용하고 engine combo 및 저장된 프로젝트 엔진 선호값을 바꾸지 않는다. 자동 인코더는 probe 전 확인 중, 이후 worker가 선택한 실제 codec 및 FFmpeg pipe 옵션으로 표시한다. 명시 인코더는 기존 실제 인코딩 옵션을 표시하며 Rust GPU 합성 및 인코더 자동 선택 정책 자체는 변경하지 않는다. GPU 오류 원문은 로그에 남기고 재시도 질문은 선택 언어로 표시한다. UI mock 회귀를 갱신했다. 신규 CI 및 실제 Windows/RTX 출력은 미확인; main/legacy/release/version 변경 없음.


### STEP 10 내보내기 설정 화면의 실제 인코더 및 컨테이너 선택 (CI 대기)

#590/#591 HEAD a1a5803: workflow 12/13 success, installer acceptance 진행 중으로 확인. Rust GPU 설정 화면의 고정 NVENC 콤보와 MP4 강제를 제거하여 공통 실제 인코더 선택값 및 MP4/MOV/MKV를 표시한다. Rust GPU + auto/h264_nvenc에만 native CQ/P1·P3·P5를 사용하고, 명시적 HEVC NVENC/CPU/QSV/AMF에는 기존 FFmpeg pipe의 CRF 계열 값과 preset을 노출한다. CQ/CRF/ICQ/QP 라벨 및 auto에서 P preset은 NVENC 전용이라는 안내를 제공한다. 기존 선택한 codec과 format을 엔진 전환·번역·권장 화질 초기화 시 유지한다. 해상도 경고는 GPU 합성 엔진 기준 유지. 오디오/자막 모드 및 두 계열의 저장 설정을 유지하며 렌더 알고리즘/기본 engine/codec 값은 변경하지 않는다. UI 회귀 테스트 갱신, 신규 CI 및 실제 Windows/RTX 출력 미확인. main/legacy/version/release 변경 없음.


### STEP 10 출력 코덱 검증 및 HEVC 컨테이너 회귀 (CI 대기)

#592/#593 HEAD 2f145c5: workflow 12/13 success, installer acceptance 진행 중 확인. 기존 Rust GPU finalizer는 게시 전에 실제 bitstream codec, AAC, CFR, frame count, container/timing 등을 엄격하게 검증한다. 공통 FFmpeg metadata 검증에 optional expected video/audio codec을 추가해 실제 bitstream h264/hevc 및 AAC를 비교하고 mismatch 또는 미확인 값을 경고한다. ExportPolicy에서 현재 선택된 concrete encoder의 codec family를 매핑하며 장치/vendor 실행 자체를 ffprobe가 입증하지 못함을 구분한다. 레거시 metadata 검증의 advisory 정책(파일 보존), probe 취소 및 native strict publication은 유지. synthetic codec matrix와 실제 FFmpeg 기반 HEVC mux 회귀의 MP4/MOV/MKV 및 AAC/frame rate/count 검사를 확장했다. 테스트 실행 결과는 신규 CI 대기, 실제 RTX/NVENC/QSV/AMF는 미검증. main/legacy/version/release 변경 없음.


### STEP 10 출력 검증 CI 회귀 수정 및 fallback 취소 경계 (CI 대기)

#592/#593 HEAD 2f145c5 workflow 13/13 success. #594/#595 HEAD 0f74e2a workflow 12/14 success, Windows deployment 49066960279/49066952763 실패. jobs 150931507530/150931449641 모두 test_visualizer_streaming.test_staged_video_validation_precedes_publication(outcome=pass)만 실패(97/98 modules, 1083 tests, 2 skips). 기존 WAV 직접 전달은 production AAC copy 계약과 달라 새 codec warning이 정상 발생할 수 있다. 테스트 정상 경로는 실제 prepare_playlist_audio의 AAC를 사용하고 별도 codec_warning에서 WAV 직접 전달 및 advisory warning/게시/임시 파일 정리를 검증한다. 기존 취소·late cancel·기존 파일 보존 assertions 유지. GPU fallback 확인창의 nested event loop 중 취소되거나 승인 후 queued retry 직전에 취소되면 다시 시작하지 않도록 guard를 유지한다. mock UI regression 추가. 신규 CI 미확인, 실제 GPU 미검증. main/legacy/version/release 변경 없음.


### STEP 10 fallback 승인 스냅샷 및 파일 충돌 경계 (CI 대기)

#596/#597 HEAD c79016f: workflow 13/14 success, installer acceptance 진행 중. 이전 Windows deployment 두 실패 해결 확인. GPU 시작 시 immutable AppSettings 및 확정 출력 경로로 별도 retry snapshot을 캡처하고, 비동기 FFmpeg fallback이 닫힌 Qt dialog에서 설정/경로를 다시 읽지 않도록 변경. 강제 fallback은 사용자/프로젝트 기본값을 저장하지 않음. queued retry 구간에 취소 guard로 export slot을 예약, close/cancel이 오면 재시도하지 않고 정상 cleanup/close 경로를 사용. 기존 exclusive publication과 retry 시 output exists 검사는 유지. 동의 중 외부 파일 생성, 승인 설정 변경, forced retry에서 설정 저장/GPU 재진입 금지 회귀 추가. native CQ/P와 legacy CRF/preset은 별도의 인코더 설정 계열로 유지하며 실제 값의 동등성은 보장하지 않는다. 신규 CI 대기, 실제 GPU 미검증. main/legacy/version/release 변경 없음.


### STEP 11 / #256 로컬 M4A 국소 오차 엄격 검증 옵션 (CI 대기)

#599 1ba8dcb 14/14 workflow success 유지. Windows PCM job 150937939392의 합성 AAC matrix에서 aggregate pass와 localized reference fail이 공존하며 24/32 kHz stereo 실험은 계속 보류. scripts/verify_m4a_timeline.py에 additive strict_localized_passed/strict_localized_failed_checks와 --strict-localized CLI를 추가한다. aggregate, localized timeline/reference, full-reference regions 모두 성공해야 strict 성공. 기존 default CLI/MAE 0.002/production decoder/recovery format/experimental qualification 기준은 동일하다. source-changed/누락 필드는 strict success로 해석하지 않으며 두 CLI flag를 함께 써도 experimental qualification을 우회하지 않는다. 기존 실제 verifier의 mock localized error fixture 및 CLI exit regression 추가. 개발자 로컬에서 `python -m scripts.verify_m4a_timeline "<copy-of-user-track.m4a>" --ffmpeg ffmpeg --strict-localized`로 실행하고 anonymized JSON만 공유한다. PNS 원인 확정, 청감/실제 사용자 음원/RTX/전체 STEP 11 검증은 미완료. #599 고정 후보, main/legacy/default/version/release 변경 없음.


### STEP 11 / #256 다중 음원 로컬 검증 수집기 (CI 대기)

#601/#602 51ab467 등록 workflow 14/14 success 확인. scripts/verify_m4a_batch.py는 명시적으로 선택한 1~32개 M4A에 기존 strict-localized verifier를 독립 subprocess로 순차 호출한다. source index, 상태, format, presentation frame count, 제한된 수치/실패 check/region/window만 JSON으로 기록하고 파일명/경로/child raw stdout·stderr/오디오를 출력하지 않는다. exit 0=all strict pass, 1=검증 불일치, 2=실행/결과 오류 포함. timeout/launch/error 이후 다음 파일 진행, schema/exit/gate 불일치는 fail closed. 기본 900초 per-file timeout은 verifier 직접 process에 적용하며 Windows descendant 완전 종료까지 보장하지 않는다. 실험 stereo promotion, decoder/threshold 변경 없음. 예: `python -m scripts.verify_m4a_batch "<copy1.m4a>" "<copy2.m4a>" --ffmpeg ffmpeg`. 결과 JSON의 format/frame count 등은 여전히 메타데이터이므로 공유 전에 검토한다. 실제 사용자 음원 및 RTX 실측 없음. #599와 #602 검증 후보, main/legacy/default/version/release 보존. 신규 CI 대기.


### STEP 11 M4A 일괄 검증 timeout/interrupt 프로세스 정리 (CI 대기)

#603/#604 9ecbd12 최초 조회 13/14 success, installer acceptance 49074031985 진행 중. 일괄 verifier를 독립 process group + 임시 stdout 파일 기반 Popen/wait로 전환한다. timeout/interrupt 시 Windows는 소유 PID에 한정한 taskkill /T /F, POSIX는 소유 process group SIGKILL, direct child kill/wait를 적용한다. cleanup 명령 실패/시간 초과/부모 종료로 tree 확인 불가능 시 cleanup-incomplete 및 나머지 case not-run-after-cleanup-failure를 기록, exit 2. raw stderr는 보존하지 않으며 256 KiB를 초과한 보고서는 성공으로 파싱하지 않는다(임시 파일 자체 write 크기 제한은 아님). 기존 검사 수치/정책/기본 엔진 변경 없음. 실제 Python child 정상/oversized/timeout, mock PID scope/failure/interrupt, Windows 실제 grandchild 종료 회귀 추가. taskkill은 이미 분리된 descendant까지 보장하지 않으며 Windows 강제 종료/전원 손실/실제 FFmpeg tree 검증은 별도. 신규 CI/실제 사용자 음원/RTX 미검증. main/legacy/default/version/release 보류.


### STEP 11 자동 NVENC→CPU 전환 작업 모드 보존 (CI 대기)

#605/#606 fd6fdc7 14/14 CI 성공 및 #607 문서 CI 성공 이후 원격 소스 리뷰. resolve_render_settings에서 자동 encoder NVENC 실패 후 사용자 승인 CPU 재검사 시 이미 선택한 workload work_mode를 원래 requested_app_settings로 되돌리는 결함을 확인했다. CPU encoder만 effective settings에서 replace하여 work_mode/해상도/FPS/CRF/preset/audio bitrate를 보존한다. 기존 사용자 저장 요청은 원래 automatic preference를 유지하며 명시 encoder 정책은 변경하지 않는다. controller mock preflight regression 두 workload cases 추가. 실제 장치·성능 개선 미입증, 기존 후보 보존, main/legacy/default/version/release 변경 금지.


### STEP 11 GPU 실패 후 FFmpeg 재시도 소유권 및 종료 경쟁 수정 (CI 대기)

#608/#609 3b49d29 최초 조회 10/14 success, 4 진행 중. GPU terminal callback이 finished() 전 cancel reservation을 해제하고 이후 재설정하던 구간을 제거. 승인된 retry에는 기존 cancel token을 terminal cleanup 동안에도 유지한다. 별개 Qt zero-delay release/retry 순서에 의존하지 않고 재시도 콜백에서 양 lifetime signal이 끝난 동일 worker만 해제, replacement worker는 건드리지 않으며 cancel 또는 replacement 존재 시 retry 하지 않는다. 실제 ExportTerminalCoordinator를 연결한 mock hardware 테스트에서 타이머를 역순 실행하고 cleanup 중 close 요청을 모사한다. 실제 창/물리 GPU 결과는 별도. 이전 후보 및 main/legacy/default/version/release 보존.


### STEP 11 중단된 FFmpeg 준비 단계 독립 정리 (CI 대기)

#608/#609 14/14 success, #610/#611 최초 조회 13/14 success. export_video의 준비 단계 실패/취소 4개 분기에 공통 cleanup_aborted_preparation을 적용한다. render worker 시작 전이며 기존 session 취소가 완료된 경우에만 사용. audio/frame staging, progress dialog, timing/activity, UI unlock의 개별 예외는 terminal logger로 남기고 후속 정리를 시도한다. preparation token은 정리 및 UI callback이 끝날 때 해제한다. 실제 임시 audio/frame 파일, 원본 sentinel 및 네 가지 fault injection 회귀 추가. 파일 삭제 자체의 OS 오류를 해결하거나 running encoder 종료를 보장하는 변경은 아님. 신규 CI 및 실기기 미검증. main/legacy/default/version/release 보존.


### STEP 11 최종 FFmpeg 작업자 시작 실패 정리 (CI 대기)

#612/#613 97116dd 최초 조회 13/14 success. non-piped video export capture 완료 후 final worker 생성/signal wiring/start가 준비 예외 처리 밖에 있던 결함 수정. capture session 참조 해제, preparation reservation을 start 성공까지 보존, 시작 전 취소 또는 factory/wiring/start 오류 시 미실행 worker 해제 및 독립 staging/UI cleanup. start 호출 후 예외라도 worker running/finished이면 terminal signal 경로에 정리 소유권을 유지하고 cooperative cancel 시도; 실행 중 staging 삭제 금지. 실제 임시 파일과 mock fault injection 4종 및 started-then-raise 회귀 추가. 실제 QThread/FFmpeg/GPU 오류 재현 미실행. 신규 CI 대기, 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 오디오 전용 작업자 시작 안전성 (CI 대기)

#614/#615 a0ac69d 14/14 success. 영상 final worker handoff를 audio_only/before_start 공통 start_prepared_worker로 확장, 시작 전 cancel signal 유지 후 성공 시 disconnect. audio dialog 생성/설정부터 reservation을 두고 setup 오류는 공통 abort_unstarted_worker로 전달한다. storage monitor/show/start 오류와 show 중 cancel, 정상/started-then-raise의 mock 회귀 6종. 실제 running worker에는 정상 terminal cleanup 소유권을 남기며 강제 종료/사용 중 파일 삭제 금지. 실제 오디오 인코딩/장치 실패 재현은 미실행. 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 Rust GPU 초기화 실패 및 frame source lifetime (CI 대기)

#616/#617 7c351fa 14/14 success. GPU preflight 승인 이후 bridge/worker/dialog 생성, signal 연결, UI lock 오류를 별도 보호한다. 아직 시작하지 않은 bridge는 GUI thread에서 close 후 release하고 공통 abort 경로를 사용한다. dialog 표시 전후 cancel 확인; start 예외라도 worker running/finished이면 기존 두 lifetime signals를 기다리며 cooperative cancel, bridge premature close 금지. 시작 전 일반 start 오류의 기존 사용자 동의 fallback 유지, 새 초기화 오류는 오류 안내 후 중단. mock bridge/worker/dialog/lock fault injection 및 started-then-raise/show-cancel 회귀 추가. 실제 GPU/OS 자원 실패 미재현; 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 live pipe 실패 정리 및 outcome gate 수명 (CI 대기)

#618/#619 1702739 최초 조회 13/14 success. live final worker 소유권을 signal wiring 전에 등록, discard와 cooperative cancel 후 stream cleanup을 진행하며 stream cleanup 예외라도 final worker stop/join을 finally에서 시도한다. cleanup 예외는 fallback을 허용하지 않고 전파. 미사용/폐기 gate와 정상 finished gate는 deleteLater로 parent window 누적 방지. 최종 handoff에서 cancel token을 worker에 전달한 뒤 해제. 실제 MainWindow 기반 mock join/stream fault, wiring fault, no-pipe gate tests 및 기존 live export test gate release assertion 추가. OS stream cleanup 실패 자체 해결 또는 join timeout 보장 아님. 신규 CI/실제 GPU 미검증. 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 자막 cascade 설정 미리보기 viewport 및 timeline parity (CI 대기)

#620/#621 b570415 14/14 success. 기존 일반 cascade는 공유 CanvasSnapshot/renderer 및 cue clock을 사용하며 tail 지연 계산은 이미 보정되어 있다. 설정 dialog의 preview_count Auto에서 explicit context인 경우 synthetic viewport를 쓰던 부분을 실제 source width/height로 통일한다. wrap extent/가로 이동 거리/anchor에 영향을 주는 차이를 줄이고 manual sample count demo는 유지. 4방향 fixed context geometry 회귀, 4방향×2 stagger order 짧은 cue/멀티라인/역방향 seek의 Canvas preview vs export capture pixel equality 회귀 추가. 샘플 가사는 합성이므로 사용자 원본 재생 시간/폰트/설정 및 실제 encoded/Rust GPU 픽셀 불일치 해결을 단정하지 않음. 신규 CI 대기. 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 짧은 TTML cascade 이전 가사 blur 복원 clock (CI 대기)

#622/#623 fe60173 14/14 success. 기존 순차 이동은 다음 cue 시작 전 duration을 줄이고 짧은 isolated TTML cue 종료 후 held scroll을 계속하는 정책 유지. 이전 종료 그룹 blur_restore는 active_indices가 사라지면 즉시 초기화되던 결함을 수정. held cascade 중에도 같은 motion_duration으로 복원, 다음 cue 이전 복원 완료. 일반 효과와 grouped overlap의 기존 clock 유지. 0.1초 cue, 다음 시작 간격 0.25/1초, track/source offset, 역 seek 및 동일 timestamp preview/capture parity 회귀 추가. 가사 timing 변경 없음. 실제 사용자 영상/물리 GPU 미검증, 신규 CI 대기. 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 짧은 간주 표시 종료 clock (CI 대기)

#624/#625 29cff7b 최초 조회 13/14 success. 기존 opening marker cap 유지; midtrack instrumental marker exit도 다음 timed anchor 및 시작 직후 짧은 TTML end 이전에 완료하도록 _interlude_exit_duration 적용. measured quiet span이 lyric 시작 이전 끝날 때도 남은 gap으로 제한. 진입 animation duration, 실제 가사/word timing 및 measured spans 불변. 0.581/0.34초 incoming, offset ±1.25초, measured early exit, 4방향 reverse seek preview/capture parity 테스트 추가. 실기기/실제 음원 미검증. 신규 CI 대기. 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 연속 가사 구간 global CFR grid (CI 대기)

#626/#627 846d8ce 14/14 success. 기존 cue start/end transition은 이미 global PTS grid; TTML word/intro/interlude/horizontal prefetch interval은 구간별 균등분할이라 fractional track start/offset에서 CFR grid와 어긋났다. _lyric_frame_range로 endpoint 유지 및 내부 global frame grid 적용, lyric animation/word/marker가 활성화된 grid sample은 기존 0.5ms nudge 생략. 30/60/120FPS×4 종류 fractional fixture의 내부 emitting sample PTS, positive durations, total duration, 원본 보존 회귀. event boundary의 half-frame rounding, compiled/tempo mapping, 실제 encoded PTS 및 물리 GPU 검증은 별도. 신규 CI 대기. 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 AutoMix canonical source clock regression (CI 대기)

#628/#629 9811eec 12/14: Windows deployment verification 2건 failure. 누적 run 49087600503 job 150996676156 로그의 tests.test_mix_visual_transitions.test_ramped_final_ttml_preview_pixels_match_scheduled_export_after_seeks가 60 FPS up/left t=5.0625에서 pixel mismatch. 다른 12개 workflow 및 Windows installer acceptance success. _iter_compiled sparse sample에서 source->timeline 역변환 후 원래 source timestamp를 유지하는 경로를 preview와 동일한 window.source_at(timeline)으로 재평가하도록 수정. 원래 pixel assertion, ownership/duration/seek assertions 유지하고 exact source clock assertion 추가. float roundtrip 원인 가설은 신규 CI로 확인해야 함. 일반 lyric CFR grid 변경 유지, AutoMix global grid 자체 재설계/물리 GPU 검증 미완료. 기존 #627 green 후보/main/legacy/default/version/release 보존.


### STEP 11 compiled lyric-only single-picture PTS (CI 대기)

#630/#631 0cd3576 최초 조회 13/14, 두 Windows deployment success (이전 60FPS pixel regression 통과). _iter_compiled에서 lyric-only band (whole-source in/out 없음, 가사 동적 기능 활성)만 원래 순서/합산/half-frame rounding을 따르는 output clock 추적. sparse sample이 정확히 1 frame 생산하고 nominal PTS가 해당 visual owner segment 안이면 canonical window.source_at(PTS)로 재평가. zero/multi-frame hold, dense endpoint, other-source band, duration 및 handoff 보존. 기존 ramp+TTML up/left exact pixel/seek/ownership 테스트 30/60/120FPS로 확장, single-picture PTS exact assertion 추가. mixed-source/whole-source animation/physical encoded PTS 및 GPU 미검증. 새 CI 필요. 기존 후보/main/legacy/default/version/release 보존.


### STEP 11 AutoMix static companions in lyric bands (CI 대기)

#632/#633 c0e834c 최초 조회 13/14, Windows deployment 2건 success. _can_retime_lyric_band allows conservative static shape, non-CD album cover, color/non-ambient non-crossfading album-art background alongside dynamic lyrics. Reject independent whole-source motion, loop/keyframe/bass reaction, timed companion visibility, CD, video, progress, time, visualizer or unknown companion. Existing lyric-only rules and duration/owner/rounding/dense endpoint behavior retained. Existing independent tempo reference + exact PTS + pixel/seek fixture additionally renders same-band background/cover/shape at 30/60/120FPS, retains isolated lyric cases, asserts model state. Eligibility tests for excluded dynamic sources. Cover fixture may use fallback artwork; real media/GPU and mixed dynamic sources remain unverified. New CI pending; prior candidates/main/legacy/default/version/release preserved.


### STEP 11 AutoMix deterministic moving artwork companions (CI 대기)

#634/#635 87247b7 14/14 success. Expand compiled lyric single-picture PTS eligibility to rotating CD covers (source clock) and non-crossfading ambient album artwork (global clock). Preserve exclusions for independent source motion/keyframes, bass reaction, timed visibility, crossfade, video/visualizer and whole-source entrance/exit. Existing ramped TTML parity fixture now generates asymmetric PNGs per track and checks isolated/static/moving mixed bands at 30/60/120 FPS, exact source clock/PTS/owner/duration/pixel/reverse seek/model state. Generated image fixture not user media; new CI pending, encoded/GPU results and other dynamic source types remain unverified. Prior candidates/main/legacy/default/version/release preserved.


### STEP 11 AutoMix numeric keyframes and loop companions (CI 대기)

#636/#637 65dd943 14/14 success. Permit numeric keyframes and deterministic loop poses for already allowed Canvas companions (shape, cover, eligible background) in compiled lyric single-picture PTS retiming. Canvas uses global and active track-local clocks for keys, shared source_loop_pose for loops. Preserve existing timed visibility, bass reaction, whole-source entrance/exit, crossfade, video/visualizer exclusions and sparse/multi-picture/dense endpoint policy. Extend ramped TTML pixel/PTS/owner/reverse seek fixture with global x/opacity keys and per-track x keys plus floating cover, 30/60/120 FPS. Existing isolated/static/artwork motion fixtures retained. Tests use generated art, no beat-synced tempo analysis or physical encoded/GPU validation. New CI pending; prior candidates/main/legacy/default/version/release preserved.


### STEP 11 AutoMix audio-reactive Canvas companions (CI 대기)

#638/#639 e03d52d initial 13/14 success, both Windows deployment verification passed. Permit background bass reaction and plain reactive text alongside lyrics in compiled single-picture PTS path. Existing source-time envelope sampling, offsets, duration/owner/rounding and exclusions for timed visibility, whole-source endpoints, template clocks, crossfade, separate visualizers/video unchanged. Extend ramped TTML fixture with distinct generated per-track bass/profile envelopes at fixed 50Hz, positive/negative source offsets, real preview/export level lookup and pixel/seek comparison at 30/60/120FPS up/left. Synthetic envelope parity only, not actual FFT extraction, mismatched preview/export analysis rates, mix-audio envelope blending or encoded GPU validation. New CI pending; prior candidates/main/legacy/default/version/release preserved.


### STEP 11 Canvas reaction fixed analysis clock (CI 대기)

#640/#641 675671e 14/14 success. Existing preview uses 60Hz; FFmpeg export and native project Canvas reaction analysis previously used output FPS. Share CANVAS_REACTION_FPS=60 for production per-track FFT/envelope creation and lookup (including worker capture config, native prepared/unprepared paths); mixed visualizer analysis and frame generation retain output FPS. Synthetic PCM real FFT regression compares legacy envelope arrays at 30/60/120 outputs with 60Hz reference; native preparation routing and legacy capturer rate assertions. Preview default rate unchanged, decoder/FFT parity with user media, nondefault preview analysis rate and hardware not proven. New CI pending; main/legacy/default engine/version/release preserved.


### STEP 11 fixed reaction clock parity fixture repair (CI 대기)

#642/#643 6407be4: 12/15 success, 3 failure (native reactive Canvas GPU packet smoke 49095523909 and both Windows deployment). Logs agree on test_production_frames_match_existing_canvas_capture_for_music_lyrics_and_particles at line 206 exact Canvas pixel comparison. Production prepares 60Hz envelopes, fixture still read them as 15Hz. Update independent reference: separately decode actual generated WAV and FFT at CANVAS_REACTION_FPS, assert native arrays exactly equal and 60 samples, mixed visualizer 15 samples, reference capture at 60Hz. Existing exact base/particle bytes and 15 output frames assertions preserved. No production change in this repair; CI needed to verify diagnosis. Decoder parity of different backends still outstanding. #641 last green candidate/main/legacy/default/version/release preserved.


### STEP 11 Canvas reaction decoder consistency (CI 대기)

#644/#645 f849bcb initial 13/14 success, prior 3 failures resolved. When FFmpeg is available, reactive preview uses the same original-track mono PCM decoder as both export engines. Preserve native-only previews, native stereo meter path (separate reaction FFT where stereo mean would differ), prepared-mix and output audio encoding. Tag analyzed payload and invalidate non-FFmpeg cached reaction layouts on enabling reactions even if 24 bands match. No silent decoder substitution after FFmpeg failure. Regression with independent simulated mono/stereo PCM and actual FFT/envelope computation checks both paths. Actual user audio and hardware parity, performance cost of extra stereo+mono decode, and native-only fallback parity remain unverified. New CI pending; main/legacy/default/version/release preserved.


### STEP 11 reuse compatible completed preview reaction envelopes (CI 대기)

#646/#647 324b604 initial 14/15 success; installer pending. Legacy/native export may reuse the existing bounded two-entry preview envelope cache only with matching track/file fingerprint, FFmpeg executable fingerprint, analysis FPS, complete required profiles and proven FFmpeg mono provenance captured before/after analysis. Lock cache access across GUI/render worker; preserve historical get() tuple interface and fallback/repeated-track behavior. No extra FFT/PCM retention or persistent cache. Regression asserts both export paths skip decode on compatible hit; reject incompatible rate/profile/decoder/file/untagged results. No real performance benchmark or physical GPU verification. File metadata identity is not a content hash. New CI pending; prior candidates/main/legacy/default/version/release preserved.


### STEP 11 bounded reaction cache and preview analysis teardown (CI 대기)

#648/#649 58558a7 initial 13/14 success, installer pending. Add 32MiB retained envelope payload budget alongside existing two-entry shared cache; count backing NumPy arrays conservatively (deduplicate within entry), reject oversized/unsupported entries, evict oldest until both limits hold. Oversized replacement discards previous result. Preview close releases dialog-owned track/mixed/idle analysis references; queued track-analysis signals cannot repopulate closed dialog/shared cache. Shared cache intentionally retained for export, in-flight workers retain inputs until done. Tests cover backing slices, shared arrays, eviction/replacement, closed-dialog delivery. Budget is not whole-process memory or RSS; no physical long-run GPU benchmark. New CI pending; prior candidates/main/legacy/default/version/release preserved.


### STEP 11 attempt all export shutdown steps (CI 대기)

#650/#651 019b260 initial 14/15 success, installer pending. Fix ExportSession.cancel_streams short-circuit on a single cancellation exception. Attempt every intermediate encoder, Canvas pipe (including independent connection bookkeeping), and PNG pipeline, log failures, retain failed resource entries, raise nonrecoverable RenderError rather than retrying with unconfirmed shutdown. Controller only detaches active session after successful shutdown; final worker cancel callback failure no longer skips session cleanup and join. Regression injects first-attempt failures in encoder, pipe, PNG; verifies all attempted, successful entries removed, failed entries retained, repeat cancellation completes, connection status retained. Persistent OS/process shutdown errors still need dedicated recovery UX; no claim that underlying cancel methods guarantee every child exit. No actual GPU/hardware soak. New CI pending; prior candidates/main/legacy/default/version/release preserved.


### STEP 11 intermediate FFmpeg confirmed shutdown (CI pending)

#652/#653 e283d8b 14/14 success. Intermediate static stream encoder previously suppressed termination/kill failures and closed pipes even when process might still be alive. Escalate terminate failure or timeout to kill, check poll after both, raise explicit StaticVideoStreamError and preserve process/pipes if still alive. Propagate bounded writer timeout instead of treating it as ordinary cancelled consumer; check stderr thread join. Existing session retains failed encoder and blocks unsafe fallback. Regression injects termination/kill OS errors, timeout, successful later retry and writer timeout vs normal cancellation. No hardware/process fault injection on user PC; spawned Canvas process and persistent controller recovery remain separate outstanding paths. Main/legacy/default/version/release unchanged; CI pending.


### STEP 11 confirmed parallel Canvas worker shutdown (CI pending)

#654/#655 ac29dab 14/14 success. Separate shutdown requested from shutdown complete in CanvasProcessStream; reject new jobs immediately, attempt join/terminate/kill with bounded waits and confirm process exit before closing queues. Retain live child and queues if shutdown fails, independently attempt both queue shutdowns and verify job feeder exits before marking closed. Retry remains possible through session-owned resource. Tests inject persistent termination errors then recovery, and live feeder then recovery. Real spawned worker tests retained. Persistent startup-constructor cleanup ownership, shared status locks and controller recovery UX remain outstanding; no physical hardware fault injection. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 capture preparation shutdown recovery (CI pending)

#656/#657 7228fb0: 14/14 workflow runs successful. Preparation abort now retains session, staging and UI reservation when stream shutdown raises. Progress dialog exposes explicit bounded cleanup retry; repeated failures retain ownership and re-enable retry, confirmed shutdown follows the ordinary aborted preparation path. PNG cancellation retains the pipeline reference until cancel succeeds. Added regression coverage for repeated failures, staging retention, final UI unlock and PNG retry. Constructor startup ownership, final worker join failures and physical hardware fault injection remain outstanding. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 retain parallel Canvas startup ownership (CI pending)

#658/#659 d6c4f89: 14/14 workflow runs successful. ExportSession constructs CanvasProcessStream without starting it, registers it in _pipes, then explicitly starts the process and submits configuration. Failed spawn/configuration submission leaves the owner reachable for cancel_streams retries; cleanup failure prevents fallback. Startup is single-attempt and cancelled deferred workers never spawn. Standalone eager construction remains compatible; its own cleanup may still raise. Build configuration before allocating multiprocessing primitives. Tests cover cancellation before spawn and injected startup packet failure with persistent child shutdown failure, then successful retry. Final-worker join ownership, shared status locks and physical hardware validation remain outstanding. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 retain final live render worker on failed shutdown (CI pending)

#660/#661 8407d02: 14/14 workflow runs successful. Move live final render ownership from run_piped_export's local list into the controller until successful handoff or confirmed shutdown. Cooperatively cancel workers, independently close streams, bound each QThread wait to 5000 ms before existing Qt deletion; retain failed joins and route retry through capture preparation recovery. Retain capture session/staging and refuse fallback while shutdown cannot be confirmed. Also stop on failed handoff signal setup; suppress discarded outcome gate events. Regression tests cover timeout then retry, staging/UI preservation, and deletion helper error retry. Scope is pre-handoff live final workers, not all QThread shutdown paths; underlying FFmpeg child-process verification, shared status locks and physical GPU validation remain separate. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 CI fixture repair and lock-free Canvas watchdog state (CI pending)

#662/#663 62edfcd: 11 successful workflow runs, 2 Windows deployment failures, installer acceptance still running at inspection. Both failing jobs reported test_export_session.test_cleanup_attempts_all_streams_and_retries_only_failed_resources AttributeError for missing _pending_live_workers on a SimpleNamespace fixture. Initialize the new controller attribute in the fixture without weakening existing assertions. Replace synchronized multiprocessing Array watchdog fields and Event stop signal with RawArray and single-writer one-way RawValue byte; parent reads independent advisory metrics, sets cancellation without acquiring a lock a terminated child could leave held. Real completion still uses reply/process-exit checks. Regression asserts the absence of shared locks and status/cancel semantics; existing real spawned worker tests retained. This is not a general lock-free guarantee: multiprocessing queue internals, noncoherent telemetry, other thread/process shutdown paths and physical GPU fault injection remain separate risks. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 confirm common FFmpeg child shutdown (CI pending)

#664/#665 74b9d58: 14/14 workflow runs successful; previous Windows fixture failure repaired. Common app/ffmpeg/process.py now escalates terminate or wait OS failures to kill, checks poll after each attempt, and retains caller ownership until the child really exits. Persistent stop failures log once and retry at 250 ms intervals between bounded 3-second attempts; no false cancellation or premature staging cleanup. Wait for output reader threads to finish before closing their text streams, avoiding a close/read I/O lock race. Regression tests cover wait OS error, repeated kill denial/timeout, and delayed reader exit; real subprocess lifecycle tests retained. Deliberate tradeoff: persistent OS denial or a permanently blocked reader keeps the calling render worker alive, and synchronous callers/ordinary terminal paths still need dedicated recovery UX. No generic process-tree kill, native worker/probe changes or physical hardware fault injection. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 cancellation elapsed time and delayed shutdown guidance (CI pending)

#666/#667 ee6349f: 14/14 workflow runs successful. ExportProgressDialog now stops showing render ETA immediately on cancellation, reports cleanup elapsed time and unavailable shutdown ETA, and shows a one-time delayed-shutdown explanation at 10 seconds. Existing explicit cleanup failure/retry prompt has priority and is not overwritten by timer ticks or late render progress. Tests cover Korean/English elapsed and delay transition, log deduplication, retry priority and timer shutdown. The timer describes observed elapsed time, not confirmed OS process state; it does not force close, unlock or terminate an unknown process. GUI-thread blocking cleanup remains a separate issue, as do persistent worker recovery, queue internals, native/probe shutdown and physical GPU validation. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 responsive bounded final-worker join (CI pending)

#668/#669 20a138a: 14/14 workflow runs successful. Add wait_for_qthread_bounded for retained/gated final render workers, splitting the existing 5000 ms join budget into at most 50 ms waits and servicing Qt events with ExcludeUserInputEvents between slices. Timeout leaves ownership unchanged; existing verified deletion helper is only invoked after a successful join. Guard live cleanup against reentrant calls and reset the guard on exceptions. Tests use real QThreads to verify timer delivery and timeout ownership, plus controller reentrancy and adapted retry regression. This improves only the final-worker join portion; synchronous Canvas/PNG/intermediate cleanup, event handlers that themselves block, and ordinary non-live shutdown paths remain separate. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 responsive parallel Canvas shutdown waits (CI pending)

#670/#671 ce98144: 14/14 workflow runs successful. Parallel Canvas child and feeder joins now optionally use 50 ms wait slices within their existing individual 2-second budgets. The GUI export session supplies a dedicated ExcludeUserInputEvents pump; do not call the capture/pipe watchdog from shutdown. Standalone/headless callers retain the original blocking join behavior. Stream and session cleanup guards reject reentrant cleanup without relinquishing ownership. Tests exercise callback isolation, reentrant stream and session cleanup, and retained existing failure/retry assertions. Scope is parallel Canvas process/feeder join only; synchronous serial pipe, PNG and intermediate FFmpeg cleanup and queue-internal blocking remain outstanding. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 serial Canvas writer shutdown ownership and UI pump (CI pending)

#672/#673 29edc9f: 14/14 workflow runs successful. PipedCanvasStream cancellation now distinguishes ExportPipelineTimeoutError from normal joined consumer cancellation/failure, retaining its endpoint until writer shutdown can be confirmed. Session supplies the dedicated shutdown-only GUI callback to bounded pipeline finish (existing 5-second limit); capture watchdog is not called during shutdown. Reject reentrant cancellation and make successful endpoint closure idempotent. Tests cover timeout, retry, callback isolation and reentrancy. Scope is serial pipe writer join, not a guarantee about all OS handle close failures or blocked queue/PNG/intermediate FFmpeg cleanup. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 PNG staging shutdown ownership and bounded cleanup (CI pending)

#674/#675 d58083e: 13/14 workflow runs successful. One Windows deployment failed at packaged application smoke timeout (30 seconds); all isolated Python tests, distribution verification, other Windows deployment and installer acceptance passed. Failed jobs rerun requested without changing smoke threshold. Cause not confirmed. PNG staging now separates input finished from confirmed shutdown, retains unjoined writers on timeout, cancels all remaining writers on failed drain, and retries only pending writers using 5-second per-writer bounded finish and dedicated shutdown GUI pump. Normal drain checks cancellation on wait; controller retains PNG pipeline until successful finish/cancel, preventing premature staging deletion. Tests cover timeout/retry, drain cancellation and controller ownership. Remaining limitations: normal noncancelled drain may wait indefinitely on blocked filesystem, constructor partial-start failure and persistent OS-level I/O remain separate. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 intermediate FFmpeg responsive shutdown and pipe ownership (CI pending)

#674/#675 d58083e: 14/14 after rerunning failed packaged smoke job without threshold changes. #676/#677 4809491: 13/14 successful, installer acceptance in progress at inspection. Intermediate StaticVideoStreamEncoder now owns all cancellation explicitly rather than stopping FFmpeg from the pipeline cancellation callback. Stop process before joining writer, join writer and stderr before closing streams, retain all resources if shutdown is unconfirmed. GUI shutdown callback supports <=50 ms process/diagnostic join slices with existing 3-second stop, 5-second writer, 1-second stderr limits; normal producer drain detects cancellation. Guard reentrant cancellation and idempotent successful shutdown. Tests cover writer/stderr timeout retries, callback isolation/reentry and cancellation during normal drain. Remaining risks include OS calls or buffered stream close blocking, constructor partial-start, queue internals, probe/native paths and physical GPU validation. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 PNG partial writer startup ownership (CI pending)

#678/#679 4277cf0: 14/14 workflows successful; #676/#677 4809491: 13/14 successful with installer acceptance still reported in progress. PNG staging supports deferred start so the GUI controller registers ownership before any worker starts. Track attempted writers only, reject submission/drain before successful startup, keep the pipeline reachable on partial failure, and use existing bounded cleanup/retry. Eager standalone startup still starts immediately and attempts rollback; if rollback cannot be confirmed, PngFrameStagingStartupError exposes the owned pipeline for retry. Tests cover deferred partial failure/retry, real first thread reaped on second start failure, eager failed rollback ownership, pre-cancelled startup and controller retention. No broader thread creation policy or OS I/O guarantee. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 isolate parallel Canvas reply IPC from GUI (CI pending)

#680/#681 8dbd784: 14/14 workflow runs successful. Replace child reply multiprocessing Queue with a one-way Pipe and a parent-owned dedicated receiver thread. GUI polls only a local thread-safe Queue with get_nowait; a partial message can no longer strand the GUI in recv. Close parent send endpoint after spawn; drain final replies before declaring missing result, with a 2-second grace after child exit. On cleanup, confirm child exit and receiver thread exit before closing its receive endpoint, retain failed resources for retry. Tests cover final reply race, blocked receive and retained endpoint, bounded drain, transport error, and actual child crash cleanup. Job transport remains multiprocessing.Queue and retains its existing feeder cleanup; native/FFprobe paths and actual GPU verification remain outstanding. Main/legacy/default/version/release unchanged. CI pending.

### STEP 11 Windows early-crash reply reader recovery (CI pending)

#682/#683 29f49b0: 12/14 successful, both Windows deployments failed solely in test_worker_crash_is_reported_instead_of_blocking (Canvas reply reader is still running); installer and normal parallel output comparisons passed. The observed reader hang is consistent with an early Windows spawn exit leaving a duplicated sending handle open, although the exact OS handle lifetime is not proven. Make idle reply reads interruptible using poll(0.05) and a parent-local stop event, set only after confirmed child exit during cleanup. Retain the receive endpoint if the thread is actually stuck in recv, preserving the earlier partial-message safety. Keep existing 2-second join limit and actual crash regression unchanged; add deterministic no-EOF idle reader regression and adapt mocks to exercise recv. Job transport redesign deferred until this CI is green. Main/legacy/default/version/release unchanged. CI pending.


### STEP 11 Windows reply polling EOF compatibility (CI pending)

#681 8dbd784 14/14 success remains green candidate. #684/#685 32773a6: 11/14 success, both Windows deployment runs and FFmpeg 9.0/9.1 queue diagnostic workflow failed. Windows deployment logs report repeated Reply transport failed: BrokenPipeError [WinError 109] in actual parallel final-frame/MP4 parity tests; queue diagnostics reported compatibility_passed=False, common cause not yet confirmed. Treat Windows ERROR_BROKEN_PIPE only from idle poll as EOF, still require a complete done reply in _poll; errors during recv remain transport errors. Add regression for complete final reply followed by broken poll, broken poll with no final reply, and broken recv. Preserve existing real Windows and FFmpeg tests unchanged. Hypothesis requires new CI; no local execution or physical GPU verification. Main/legacy/default/version/release unchanged.


### STEP 11 explicit Canvas job queue endpoint cleanup (CI pending)

#688/#689 59b15bf: latest inspection 8/14 successful, 6 pending, no failure reported; #681 remains last green candidate. Standalone CPython experiment confirmed Queue.close() leaves both connection endpoints open when the feeder was never started. After confirmed child and feeder shutdown, explicitly close both job queue endpoints independently (also handles an EPIPE-aborted feeder that did not run its close callbacks). Preserve endpoints if feeder join fails or remains alive, aggregate close failures and retain session ownership for retry. Regression covers a real unused multiprocessing queue, injected endpoint close failure and retry, and extends existing live feeder retention assertions. Existing EOF and Windows frame tests unchanged. CPython primitive behavior reproduced locally; full app tests and Windows/physical GPU validation not executed. Job transport redesign and OS I/O guarantees remain separate. Main/legacy/default/version/release unchanged.


### STEP 11 confirmed common probe shutdown (CI pending)

#688/#689 59b15bf: 14/14 workflow runs successful; #690/#691 8cc0eda: 13/14 successful, installer acceptance still in progress at inspection. Common cancellable_subprocess.run_probe previously killed once and waited unboundedly, and started readers outside its cleanup guard. Retry bounded kill/wait attempts after OS errors or timeouts until poll confirms exit; retain owning worker/staging on persistent denial, log once. Guard scoped child registration and reader startup, join only started readers before Popen context closes, use bounded join slices with warning on persistent reader activity. Preserve output limit, cancellation/timeout exception behavior and caller APIs. Two regression tests cover injected kill denial/wait timeout and actual child cleanup after second reader start failure. Tests added but not executed locally; existing real process tests retained. This does not guarantee prompt completion under persistent OS failure or cover all native render/proxy subprocess paths. Main/legacy/default/version/release unchanged.


### STEP 11 confirmed native GPU stream process and IO thread shutdown (CI pending)

#690/#691 8cc0eda and #692/#693 2758b5b both 14/14 workflow runs successful. Native GPU stream _abort_worker previously could return on ProcessLookupError or unwind on kill/wait failure while the child was still alive. Confirm exit via poll, escalate terminate errors/timeouts to kill, retry bounded 4-second attempts with one warning and 250 ms pause while shutdown remains unconfirmed. Final cleanup now waits for actual sender/stdout/stderr thread exit in 1-second slices before releasing pipes/shared mappings, skips unstarted sender, and logs persistent delay once per thread. Retain ownership on persistent OS/IO failure rather than false cancellation or fallback; no guaranteed completion time under such failure. Three helper regression tests cover kill denial/timeout/race, already-exited process, and delayed/unstarted threads. Existing real subprocess transport tests retained; no local full test execution or physical GPU validation. Partial reader/executor startup before the main try, ordinary error diagnostics and other native parallel workers remain separate follow-ups. Main/legacy/default/version/release unchanged.


### STEP 11 native stream partial startup rollback and CI fixture repair (CI pending)

#694/#695 956d618: 11/14 workflows successful. All three failed logs report only NativeShutdownTests.test_abort_retries_os_errors_and_wait_timeout_until_confirmed_exit (kill call count 2 != 3). The mock exhausted its scripted poll results before the third kill; replace poll-count coupling with exit state published by the successful wait, keep assertions for 3 kills, 2 waits and 2 retry pauses. Production shutdown logic unchanged by fixture repair. Register native worker cleanup on the existing ExitStack immediately after Popen, before staging child registration, reader start or executor creation. Initialize optional resources before spawn; cleanup confirms child and started threads exited, shuts down existing executor and closes owned pipes before shared mapping release. Same cleanup now covers normal completion and partial initialization; no competing output deletion. Add Windows Python-child regression with three injected startup failures (first reader, second reader, executor), preserving existing tests. CI pending; no physical GPU validation. Persistent OS failure may retain ownership indefinitely; native parallel frame workers remain separate. Main/legacy/default/version/release unchanged.


### STEP 11 confirmed native parallel frame worker shutdown (CI pending)

#696/#697 a77aa99: 13/14 successful, installer acceptance in progress at inspection; all three prior failed workflows now pass. Native ParallelProjectFrameSource registers each constructed worker before spawn. On close, signal all workers, join and escalate terminate/kill with verified is_alive checks, retry bounded 5-second joins and log once on persistent denial. Only after all child exits are confirmed release parent shared views and close channels, then mark closed. Unstarted workers skip process join; existing fallback cannot proceed while shutdown remains unconfirmed. Three deterministic helper/source tests cover escalation with OS errors, unstarted worker, and ordering of all worker exits before storage release/idempotent close. No local app test execution; Windows CI pending. Scope excludes partial Queue allocation before worker construction, explicit feeder/endpoint confirmation, result Queue partial-message stalls and deferred external shared views. Persistent OS denial can keep render owner alive indefinitely by design. Main/legacy/default/version/release unchanged.


### STEP 11 native parallel queue endpoint and allocation ownership (CI pending)

#696/#697 a77aa99 and #698/#699 652b29d both 14/14 workflows successful. Register a partial parent worker before allocating any queue/process; track each queue immediately and skip absent process/channel in rollback. After spawn each peer closes unused pipe ends; sending queues ignore EPIPE on peer exit. After confirmed child exit close parent queues, drop unused read end on producer queue, join its feeder until confirmed stopped (one-second slices with one warning), explicitly close both endpoints even for never-started queues. Prevent fallback while a feeder remains active. Tests cover real unused queue, delayed feeder ownership, second/third queue allocation failure with real queues, and extend existing cleanup order assertions. Full CI pending; no physical GPU test. Existing Queue result reception can still block on partial messages, persistent OS/feeder failure can delay shutdown indefinitely, and process spawn internals/close errors require separate review. Main/legacy/default/version/release unchanged.


### 출시 우선 묶음 1: 부분 결과 수신 중 내보내기 멈춤 방지 (CI pending)

#701 14/14, #702 10/13 successful, no failures at inspection (Windows deployment/installer, Rust compositor pending). The existing multiprocessing.Queue.get(timeout) can block beyond its timeout after a partial IPC message arrives. Isolate receives in one bounded-mailbox reader per worker; the render consumer now waits on a local queue with the existing timeout and cancellation. Preserve frame order, startup-only fallback and error reporting, bounded slots, and wait for reader exit after child shutdown before closing queues. Counter collection also uses the local mailbox; no extra benchmarking or unrelated optimization. Two targeted regressions model blocked partial receive and ordered frame/transport failure. Full app CI and physical RTX validation pending. Persistent OS failures still retain resources by design. Main/legacy/default/version/release unchanged.


### 출시 우선 묶음 2: 영상 소스 컨테이너 통합 (CI 및 실장치 검증 대기)

#702 and #703 both 13/13 workflow runs successful, optional benchmark policy retained. Existing video import and track dialogs accept MOV and M4V, but the native Python and Rust decoder entry points only accepted MP4. Permit local MP4/MOV/M4V case-insensitively in both layers, matching Microsoft Media Foundation MPEG-4 File Source documentation (https://learn.microsoft.com/en-us/windows/win32/medfound/mpeg-4-file-source). Preserve all existing codec, pixel format, timing, dimensions, color, progressive SDR checks and DXVA/NV12 requirements. No remux, silent encoder fallback or default engine change. Add one preflight regression and extend the existing actual GPU repeat/PCM/pixel test to generate real MOV/M4V containers when the physical worker is available. Do not claim other codecs/containers or actual MOV/M4V GPU output verified yet. Existing legacy engine remains available. No local full app tests or real Windows GPU test. Main/legacy/default/version/release unchanged.


### 출시 우선 묶음 2: 영상 지원 범위와 사용자 안내 동기화 (CI pending)

#704 13/13 workflow runs successful, including Windows installer acceptance. Update bilingual in-app guide for actual MP4/MOV/MKV output, H.264/H.265 encoder selection, video input containers and motion support; preserve pending physical GPU evidence and existing version. Native preflight reports rejected setting names without changing supported combinations; localized fallback prompt lists affected visible video sources. Reuse existing rejection regression and help suite; no new benchmark, default changes, or release. Remaining actual gaps include non-H.264 input, unsupported effect combinations and hardware validation. Do not claim all original STEP 2–5 conditions satisfied. No local full application test.


### 출시 우선 기능 통합 후보와 실장치 검증 준비

#705 (2cd9b82) 13/13 workflow runs successful. Reuse existing project/recovery, media and GPU regressions; do not repeat speculative development. New scripts/run_release_gpu_matrix.py drives the existing full-project production CLI once per 1080p/4K × 30/60/120 combination, preserving native and ffprobe evidence and exact source/worker hashes; docs/RENDER_RELEASE_ACCEPTANCE.md adds the minimal actual PC review. Automated matrix is not yet run, does not approve release, and does not replace manual parity, cancellation, recovery, memory and installer evidence. Unsupported effects/codecs and unverified devices remain restrictions; existing STEP 1–5 gates and legacy path remain. No production runtime change or new CI tests in this bundle.


### 1.4.3.0 출시 후보 최종 검증 정리 (2026-12-15)

후보 2530f0f1 GitHub Actions 14/14, PR 검사 24/24, 설치 acceptance run 49165342352 성공. main 가상 병합 tree가 후보 tree와 같아 main 전용 변경(#498 FFmpeg CI 기준선)이 보존된다. 9b4aac74 실제 RTX 5060 장시간 1080p60/4K60 결과는 렌더링 엔진 변경이 없어 소스 검증으로 재사용하고, 설치본 결과와 구분해 [RENDER_RELEASE_ACCEPTANCE.md](RENDER_RELEASE_ACCEPTANCE.md#4-143-0-출시-후보-결과-2026-12-15)에 기록했다. #600/#607 체크리스트는 과거 후보용으로 대체되었다. AMD/Intel, 장치 손실, 일부 코덱·효과 미지원, 120 FPS 제외, Rust GPU 베타 및 FFmpeg 레거시 유지. STEP 1~5 전체 완료 처리 안 함. Main/legacy/default/version/tag/release unchanged.
