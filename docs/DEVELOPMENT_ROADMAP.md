# Music Motion Studio 안정화 및 성능 개선 로드맵

> 기준: 2026-11-28 KST, main `e00b401be4efc60bee5a2ef5cbcef092ff8cf9c6`  
> 목표: 신규 기능 확대보다 기존 기능의 정확성, 데이터 보호, 성능, 유지보수성 및 배포 신뢰성을 개선한다. 버전 번호와 배포일은 확정하지 않는다.

이 문서는 전체 개발 우선순위와 완료 조건의 기준이다. 세부 측정·검증 진행 기록은 [전체 리뷰 #136](https://github.com/tharu8813/Music-Motion-Studio/issues/136), [미리보기 로드맵 #159](https://github.com/tharu8813/Music-Motion-Studio/issues/159) 및 개별 PR에 기록한다. 이 문서와 기존 이슈가 서로 다른 역할을 가지므로 동일한 작업을 중복 구현하지 않는다.

## 1. 기준 상태

- 기준 트리: 1,012개 파일, Python 테스트 파일 276개(테스트 케이스 수가 아님).
- [기준 main Windows 배포 CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/45535880132): 성공. 실제 소비자 Windows 11 및 RTX 하드웨어의 전체 작업 검증을 대체하지 않는다.
- 정적 코드, 기존 계측 및 CI 로그에 기반한 점검이다. 전체 파일의 줄 단위 감사 또는 실제 사용자 PC 재현은 수행하지 않았다.
- 체크박스는 검증되지 않은 작업을 뜻한다. 병합된 변경도 실기기 확인이 필요한 경우 해당 검증 항목은 별도로 유지한다.

### 열린 PR 정리 (Phase 0 / P0)

2026-11-28 KST 통합 진행 기록 (확인한 main: `afb835860666ace7ec88e019c57bc7befaa331bd`). 변경 시 최신 HEAD와 필수 CI를 다시 조회한다.

| PR | 내용 | 현재 기록 | 후속 작업 |
| --- | --- | --- | --- |
| [#251](https://github.com/tharu8813/Music-Motion-Studio/pull/251) | Cascade 짧은 가사 및 후반 이동 지연 | 4/4 성공, 병합 `b72c236` | 실제 Windows 재생 및 추가 시간축 경계 검증 |
| [#252](https://github.com/tharu8813/Music-Motion-Studio/pull/252) | 로드맵 및 문서 정리 | 3/3 성공, 병합 `4a1a3d6` | 진행 기록 유지 |
| [#249](https://github.com/tharu8813/Music-Motion-Studio/pull/249) | 재생 필수 오디오 우선, 선택 분석 지연 | 3/3 성공, 병합 `a81dae5` | 반응형 장면의 실제 준비 속도 계측 |
| [#250](https://github.com/tharu8813/Music-Motion-Studio/pull/250) | Gapless 단계 및 true-peak limiter 계측 | 4/4 성공, 병합 `bb22929` | 측정 결과를 다음 후보 선정에 활용 |
| [#238](https://github.com/tharu8813/Music-Motion-Studio/pull/238) | 로컬 LLM 설치 확인 | 3/3 성공, 병합 `350fa1b` | 로컬 모델 설치·선택 후속 회귀 유지 |
| [#239](https://github.com/tharu8813/Music-Motion-Studio/pull/239) | 로컬 NMT 모델 명시 선택 보존 | 9/9 성공, 병합 `afb8358` | 모델 설치·선택·언어 방향 후속 검증 |
| [#254](https://github.com/tharu8813/Music-Motion-Studio/pull/254) | Windows CI 병렬화·캐시·FFmpeg 기준 고정·M4A 시간축 | 13/13 성공, 병합 `b986548` | 문서 경량 경로 및 main CI 확인 완료, #255/#256 추적 |

#238의 [기존 실패 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/44570421557/job/135723733613)에서 `test_lmstudio_unchanged_installed_list_is_not_download_success`가 기존 모델을 반환했다. 후속 변경에서 초기 조회 순서, 검증된 목록 비교 및 사용자 입력과 Qt 자동 선택의 구분을 개선했다. [후속 CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46145292695) 3/3 성공 후 병합했다.

Copilot의 리뷰 한도 부족 안내는 승인으로 간주하지 않았다. 병합한 PR은 패치 자체를 검토하고 정확한 HEAD의 검사 결과 및 충돌 여부를 확인했다. 실제 사용자 Windows/RTX 수용 검수는 별개다.

- [ ] 모든 열린 PR의 변경 범위·충돌·리뷰·최신 HEAD 필수 CI를 확인한다. #238 → #239 순서를 준수한다.
- [ ] CI 실패·대기·누락 상태에서는 병합하지 않는다. 기존 main 변경을 보존하고 병합 후 결과를 확인한다.

### CI 검증 최적화 기록

- [x] #254: 6개 격리 Python shard, Rust 캐시 및 새 wheel 설치, FFmpeg 9.0 날짜 고정·SHA-256 검증, 문서 변경 분류와 최종 검증 게이트 구현. [최종 PR CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46151198844) 13/13 성공. 이전 540초 대비 190초(약 65% 감소)는 Python 테스트 자체 비교이며 전체 CI 시간이 아니다. 최종 PR 전체 Windows 검증은 13:45:32~13:52:01 UTC, 약 6분 29초.
- [x] [#253 문서 전용 CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46151893594): 분류 및 최종 게이트 성공, Windows 빌드/격리 테스트는 의도대로 생략. [#254 병합 후 main CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46151827098) 성공. main push·수동 실행·코드 혼합 변경은 전체 검증 유지. 브랜치 보호 규칙 조회 권한이 없어 게이트가 필수 규칙으로 지정됐다고 가정하지 않는다.
- [x] #300 HEAD `6bb6cd9`: [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46220522259) 7/9 성공, main-window shard 및 final gate 실패. [실패 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46220522259/job/141213946047): test_main_window 300초 timeout(마지막 표시: menu bar localization), test_main_window_playlist 173.39초 통과. #299의 동일 모듈 109.6/39.5초 대비 전반적인 runner slowdown 의심(특정 GUI hang 배제 못함). Native packet smoke 성공. GUI 모듈의 bounded timeout만 300→600초, other modules 300초 및 job 35분/모든 test·gate 유지. 최종 HEAD `91fff47` [재검증 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46221861354/job/141218166394)에서 131.5/48.7초, 두 모듈 성공 및 전체 gate 통과. runner slowdown 가설과 일치하나 확정 원인은 아님.
- [ ] Rust 캐시 적중 및 실제 빌드 시간 비교, 중복 빌드 제거 가능성 평가. 검증 축소 없이 실행 시간을 줄인다.
- [ ] [#255](https://github.com/tharu8813/Music-Motion-Studio/issues/255): FFmpeg 9.1 입력 큐 옵션 호환성 해결. 고정 9.0은 CI 기준이며 9.1 해결이 아니다.
  - 후속 진단: 별도 Windows 9.0/9.1 matrix에서 검증된 다운로드, 실제 버전/릴리즈·전체 help, rawvideo queue option 입력 probe와 기존 실제 3-input EOF/취소 테스트 로그·JSON을 수집. 후보 실패는 호환 성공이 아닌 명시적 diagnostic 결과로 기록, 9.0 기준 실패는 CI 실패. 9.1 현재 catalog 선택은 이전 실패 바이너리와 동일하다고 가정하지 않음. production 옵션·queue 크기·timeout 및 추천 버전 변경 없음. 진단 CI 결과 확인 후 원인 수정.
  - [#367](https://github.com/tharu8813/Music-Motion-Studio/pull/367) main `e5dcb27`, HEAD `fc49e48`: [배포 CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46340978197) 9/9, [진단 CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46340978255) 2/2. 9.0 compatibility_passed=True, 9.1=False. [9.1 artifact](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46340978255/artifacts/15342566201) 실제 `n9.1-7-gb19b76de55-20261129`: full help에 thread_queue_size muxer 전용, rawvideo 파일에서 기존 옵션 실패/옵션 미지정 3프레임 성공, live 3-input 35초 timeout, visualizer cancel input option 오류. 대체 입력 큐 옵션은 help에서 확인되지 않음. Copilot quota 부족.
  - [x] [#368](https://github.com/tharu8813/Music-Motion-Studio/pull/368) main `2d12ba8`, HEAD `d89d5f6`: 후속 default queue 실험: 테스트 subprocess에서만 rawvideo input prefix 생략, 기존 live 3-input EOF/프레임 수, visualizer A/V parity/취소, base+alpha 합성/취소 검증. production queue/timeout/추천 버전 변경 없음. FFmpeg 조기 종료 오류 및 timeout 시 stream diagnostics 수집 강화. 실험 성공은 기본 내부 큐 메모리 한도 확인이나 실제 호환성 수정 완료가 아님.
    - [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46342179573) 9/9, [진단 CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46342179588) 2/2. 9.0/9.1 모두 default_queue_experiment_passed=True (각 5/5), 기존 9.1 explicit option 실패 유지. Copilot quota 부족.
  - [x] [#369](https://github.com/tharu8813/Music-Motion-Studio/pull/369) main `44ee850`, HEAD `40d6996`: 실제 호환성 패치: 선택된 executable의 3-frame finite rawvideo probe에서 기존 옵션 거부 오류 확인 및 default probe 성공 시에만 Canvas rawvideo pipe input prefix 제거. legacy/불확실 결과/출력 옵션 유지, probe 취소/timeout 제한, Python/OS queue 크기 변경 없음. 실제 unpatched 통합 5종을 9.0/9.1 각각 필수 CI로 검증. FFmpeg 내부 default queue 메모리 한도 및 1080p/4K 장기 실측 별도; 추천 9.0 유지.
    - [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46344061002) 9/9, [9.0/9.1 production](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46344060641) 2/2 (실제 5종 각각 성공), [overlay](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46344060677) 1/1, [native packet](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46344060635) 1/1. Copilot quota 부족.
  - [x] [#370](https://github.com/tharu8813/Music-Motion-Studio/pull/370) main `4ab48cd`, HEAD `234f42d`: High-resolution pipe acceptance: 동일 진단에서 설치한 각 FFmpeg로 실제 PipedCanvasStream 3개(1080p/4K base, half-size alpha 60/12 FPS), 1080p60 30초·4K60 10초 synthetic MP4 libx264+AAC encode, FFprobe decoded frame count/FPS/size/A/V duration 검증, Windows FFmpeg working-set RSS/peak samples 및 queue policy/stream diagnostics 기록. 실험용 3072MiB peak budget, case timeout 240초, CI job 30분; 소비자 PC 보장 또는 장기 누수/전체 프로젝트 GPU 검증 아님. 9.0 추천 유지. CI 성공.
    - 초기 HEAD `e3c4cb5`: [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46345225446) 9/9, [고해상도 진단](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46345225462) 0/2. 양 버전 기존 production 5/5 통과, 신규 4개 case 240초 timeout. artifact의 sampled peak 1080p 9.0 54,759,424 / 9.1 53,612,544 bytes, 4K 9.0 139,210,752 / 9.1 139,759,616 bytes; 초기 증가 후 정체, 3GiB 초과 아님. 단일 producer가 full-rate queue에 막혀 다른 stream의 다음 sample/EOF 공급을 못 하는 가능성을 수정: synthetic stream별 독립 producer+EOF, controller monitor, 오류 시 cancel/kill 후 join, 실패 stream diagnostics 및 peak 보존. 동일 해상도/길이/limit/timeout 유지. 원인 확정과 실제 앱의 고해상도 capture scheduler 검증은 별도, 재실행 필요.
    - 최종 [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46346799172) 9/9, [FFmpeg CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46346799176) 2/2. 4개 case 출력 검사 성공; peak working set bytes 1080p 9.0=263880704 / 9.1=188092416, 4K 9.0=945467392 / 9.1=647090176. 합성 독립 producer 환경의 관측값이며 실제 앱 scheduler/RTX/장시간 검증 및 권장 버전 변경은 별도. #255 유지. Copilot quota 부족.
- [ ] [#256](https://github.com/tharu8813/Music-Motion-Studio/issues/256): M4A 편집 오프셋 중복 적용 제거 후 길이·탐색 검사 성공. AAC-LC 시작 2,048샘플의 디코더 간 파형 차이는 별도 측정 대상으로 유지. 전체 PCM 길이·전체 음원 MAE·동일 디코더 부분/전체 일치 및 이후 구간 MAE 기준은 유지한다.
  - [x] [#371](https://github.com/tharu8813/Music-Motion-Studio/pull/371) main `7b7577e`, HEAD `efa5e1c`: AAC-LC startup waveform diagnostic: 44.1/48kHz × 즉시 chirp/초기 1024-sample silence, PCM16 원본 WAV 기준 native/FFmpeg 각각 고정 index MAE/RMS/peak error와 첫 3개 AAC block+나머지 구간 출력. native 직접 호출, in-process window/전체 길이 일치 및 seek preroll 경계, 기존 steady-state 0.002 유지. 실제 Windows CI 성공. 초기 2개 block 차이의 원인/음질 판정은 결과 후, decoder 변경 없음.
    - [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46347823946) 9/9. [other-modules-2 결과 artifact](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46347823946/artifacts/15345595092): tests.test_audio_decode 7/7, skip 0, 4.18초; 신규 실제 Windows test 실행 확인. 성공 stdout 폐기로 초기 block 수치 확인 불가. Copilot quota 부족.
  - [x] [#372](https://github.com/tharu8813/Music-Motion-Studio/pull/372) main `b9f042c`, HEAD `436065d`: CI 진단 증거 보존: isolated runner에서 tests.test_audio_decode의 AAC_STARTUP_DIAGNOSTIC 구조화된 synthetic 수치만 allowlist/크기 제한/finite 검증 후 로그와 test-results.json에 보존. 일반 stdout은 기존처럼 폐기, 파일 경로 및 임의 payload 미수집. parser 회귀 테스트 추가. 실제 수치 확인 전 #256 유지, production decoder 및 기존 기준 변경 없음.
    - [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46348892393) 9/9, [Rust CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46348892400) 1/1. Copilot quota 부족. 44.1k immediate 첫 1024 native RMS 0.0028348 / FFmpeg 0.1220855 / original 0.1256855, MAE native-reference 0.1079911. 48k immediate native RMS 0.0029842 / FFmpeg 0.1201675 / original 0.1243031, MAE 0.1064436. 이후 block MAE 약 0.000008~0.000020, full length 일치. 초기 무음 fixture의 첫 block은 native zero. 실제 startup 신호 감쇠를 확인했으나 priming 전달 누락 원인 자체는 미확정.
  - [x] [#373](https://github.com/tharu8813/Music-Motion-Studio/pull/373) main `779cc9d`, HEAD `ca6b511`: AAC priming remux diagnostic: 동일 AAC packet stream을 FFmpeg test-only `-ignore_editlist 1 -c:a copy`로 no-edit M4A/ADTS에 복사. 원본 파일 변경 없음, native 직접 decode 및 FFmpeg 참조를 실제 edit 1024-frame offset으로 비교. remux reference 자체의 동일 timeline 여부와 초기/이후 MAE 각각 0.002로 후보 평가, 실패도 status로 기록. 성공 CI와 후보 회복 성공 구분. allowlisted 측정 결과만 보존, decoder/허용 기준 변경 없음. #256 유지.
    - [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46349918380) 9/9, [Rust CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46349918398) 1/1. 4 fixtures × 2 candidates 모두 comparable/recovered=True, FFmpeg candidate reference MAE=0. 44.1/48k immediate native first MAE 0.107991/0.106444 → 0.000983/0.001311, tail 약 0.000010/0.000019. Copilot quota 부족.
  - [x] [#374](https://github.com/tharu8813/Music-Motion-Studio/pull/374) main `3f9c0d2`, HEAD `424b290`: In-process no-edit copy candidate: production 미연결. 64MiB 제한·취소 가능한 임시 복사본에서 single audio mp4a track의 32-bit edts box type만 free로 변경, 파일 길이/packet offsets/원본 유지. native decoder로 실제 edit offset부터 3072 frames 읽고 기존 FFmpeg reference first/tail MAE 각각 <0.002 필수, 외부 프로세스 금지 및 임시 파일 cleanup 검증. 일반 M4A/복잡한 파일 지원 또는 실제 앱 수정 완료 아님.
    - [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46355447856) 9/9, [Rust CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46355447858) 1/1. 초기 HEAD의 synthetic elst entry_count 누락 수정. 실제 copy-no-edit 4/4, 3072 frames씩, immediate first MAE 0.00098265 / 0.00131096, silence first MAE 0.00000142 / 0.00000138, tail <0.000013. Copilot quota 부족.
  - [x] [#375](https://github.com/tharu8813/Music-Motion-Studio/pull/375) main `459a660`, HEAD `0a919d9`: Production startup recovery: Windows M4A stereo 44.1/48kHz, 정확히 1024-frame media offset, 최소 3072-frame presentation, 단일 mp4a sample description 및 기존 64MiB 제한에 한해 첫 1024 presentation frames의 요청 교집합만 복원. 나머지 PCM과 원래 duration 유지, 겹치는 tail MAE 0.002 미만 확인, 포맷/길이/finite 검사, 불지원·임시 저장 오류 시 기존 native PCM 유지, 취소 전파. Metadata-only 및 이후 window에는 복사 없음. 실제 Windows fixture 시작부터 MAE 0.002, 경계 교차 window 검증. 사용자 파일/성능 검증 대기. #256 유지.
    - [Windows CI #1277](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46357394287) 9/9. 초기 #1275의 stat/fstat 교차 비교 오탐 수정, 동일 API 전후 비교 및 회귀 테스트 통과. Production first MAE 44.1/48k immediate 0.00098265/0.00131096, silence 0.00000142/0.00000138, 이후 모든 block <0.000020. Copilot quota 부족.
  - [x] [#376](https://github.com/tharu8813/Music-Motion-Studio/pull/376) main `618a472`, HEAD `3a7205c`: Additional native AAC format matrix: 24/32kHz mono/stereo 및 44.1/48kHz mono 총 6개 합성 AAC-LC fixture에서 실제 Windows native copy-no-edit 복원 후보를 측정. 1024-frame edit, presentation length, 3072-frame PCM, finite, first/tail MAE <0.002, source bytes 및 cleanup 확인. 실패 상태도 기록하고 성공 CI를 복원 성공으로 간주하지 않음. 기존 4개 production fixture 기준/decoder/64MiB 제한 유지. 별도 bounded allowlist로 측정 결과 보존.
    - [Windows CI #1279](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46363020909) 9/9, [Rust CI #67](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46363020858) 1/1. 후보 4/6 복원 성공: 32k mono/stereo first MAE 0.00087667/0.00181907, 44.1/48k mono 0.00082393/0.00074897; tail <0.000018. 24k mono/stereo 모두 candidate-error, 정확한 오류 원인은 미확인. Copilot quota 부족.
  - [x] [#377](https://github.com/tharu8813/Music-Motion-Studio/pull/377) main `6306fcb`, HEAD `1d799e3`: Enable verified formats: 32k/48k mono 추가, 기존 44.1/48k stereo 유지. 기존 1024-frame edit 및 64MiB 제한 유지. 추가 활성 형식 production 전체 PCM 및 짧은 시작/경계/후반 window vs full/reference MAE <0.002 검증 필수. 24k 및 32k stereo/44.1k mono 복원 비활성 회귀 검사. 기존 지원 형식 회귀 유지. CI 대기. #256 유지.
    - [Windows CI #1281](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46364109979) 7/9: 32k stereo window/reference MAE 0.003211065, 44.1k mono window/full MAE 0.002015381. 전체 PCM 통과, 실패 window 범위 미기록. 해당 두 형식은 production 활성화 보류, test-local allowlist로 동일 5개 window MAE 전체 기록 및 windows_passed 별도 산출. 활성 형식의 기존 기준 유지. 정확한 원인 분석 및 두 형식 재활성화는 후속 검증 필요.
    - [Windows CI #1286](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46365302415) 9/9, [Rust CI #70](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46365302464) 1/1. 활성 32k/48k mono 5/5 window 통과. 32k stereo [0,100) full/window MAE=0, reference MAE=0.003211065 (decoder startup difference); 44.1k mono [88100,88200) full/window MAE=0.002015381, reference MAE=0.002331540 (tail seek discrepancy). 그 외 4개 window 통과. Copilot quota 부족.
  - [x] [#378](https://github.com/tharu8813/Music-Motion-Studio/pull/378) main `f5e7984`, HEAD `ae68310`: Bounded end-of-stream seek preroll: known native duration 기준 마지막 0.25초에서 시작하는 non-ADTS window에 한해 0.5초 대신 2초 preroll; start <=2초이면 초기 위치부터 읽고 기존 sample slicing 유지. 일반 탐색/ADTS/metadata-only 동작 및 production allowlist 유지. 44.1k mono 2초 experimental tail 기존 실패 window와 6초 native tail/near-tail window 정확도 <0.002 필수, Rust 경계 검사. 32k stereo 첫 100프레임의 cross-decoder 차이와 24k candidate-error는 별도 과제. #256 유지.
    - [Windows CI #1288](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46391130902) 9/9, [Rust CI #71](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46391130999) 1/1, [Installer #38](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46391130844) 1/1. 44.1k mono experimental 5/5 windows 통과: last 100 full/window MAE 0.002015381 → 0, reference MAE 0.002331540 → 0.001987775. 6초 near-tail/tail native test 통과. 32k stereo first 100 MAE 0.003211065 유지. Copilot quota 부족.
  - [x] [#379](https://github.com/tharu8813/Music-Motion-Studio/pull/379) main `d970abb`, HEAD `da16020`: Enable 44.1k mono recovery after #378: 32/44.1/48k mono + 44.1/48k stereo 총 5개 형식 활성화, 기존 전체/부분 PCM 및 MAE <0.002 검증 필수. 32k stereo 첫 100-frame channel별 MAE 및 동일 AAC packet을 test-only no-edit M4A/ADTS로 stream-copy한 후보를 실제 edit offset에서 비교, 참조 alignment/first 100/first 1024/tail MAE 기록. 24k candidate-error stage/type 및 선택적 HRESULT만 allowlist 보존, raw message/path 금지. 미검증 형식은 비활성 유지; 64MiB 제한/production native-only 유지. #256 유지.
    - [Windows CI #1290](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46393297092) 9/9, [Rust CI #72](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46393297238) 1/1. 44.1k mono production 5/5 windows 통과. 32k stereo first 100 L/R MAE 0.002406/0.004016, no-edit M4A/ADTS 모두 first 100 MAE 0.003211065, reference alignment MAE 0, 동일 컨테이너 독립 native 차이. 24k mono/stereo 모두 native-decode RuntimeError, HRESULT 미수집. Copilot quota 부족.
  - [ ] Native output negotiation: float PCM 협상 실패 시에만 PCM16 재협상 및 float32 변환, 출력 format 변경/길이/취소 검사 유지. Windows API 오류에 explicit HRESULT 및 단계, 24k original metadata/window와 no-edit candidate 비교 진단, bounded allowlist 보존. Rust PCM16 scale/interleaving 회귀 테스트. 기존 5개 production recovery allowlist 및 MAE 기준 유지; 24k 성공 여부 및 32k stereo 차이 미해결. CI 대기. #256 유지.

## 2. 단계별 계획

### Phase 1 / P0: 가사 및 시간축 안정화

- [x] #251 코드·자동 검증 및 병합 ([병합 커밋](https://github.com/tharu8813/Music-Motion-Studio/commit/b72c236e903e0156d8c347fb9aa8a6f0f5c22677)). 100ms TTML, 연속 짧은 cue, 수동/자동 tail 및 preview/export 회귀 통과. 실제 사용자 프로젝트 검증은 미완료.
- [ ] TTML/LRC/SRT/VTT, 100ms 이하 cue, 연속 짧은 cue, 반복 문구, 중첩·동일 시작/종료, 공백, 다중 줄·번역·줄바꿈을 합성 fixture로 검증한다.
- [ ] 오디오 시간축, 가사 활성 구간, 스크롤, 강조 해제 및 단어 효과의 시계를 분리한다. 마지막 cue와 다음 곡 전환에서 갑작스러운 위치 점프가 없어야 한다.
- [ ] seek/reverse seek, pause/resume, 품질 변경, AutoMix/Gapless 경계에서 같은 시각은 같은 상태를 반환해야 한다.
- [ ] preview/FFmpeg/Rust GPU의 동일 시간·출력 설정에서 가사 상태·픽셀/PTS를 비교한다. 엔진별 미지원 기능을 조용히 누락하지 않는다.

주요 경계: `app/preview/frame_state.py`, `app/preview/canvas_snapshot.py`, `app/canvas/renderers/lyrics_renderer.py`, `app/animation/lyrics.py`, `app/timeline/`, `app/renderer/export_timeline.py`.

완료 조건: 신규 회귀 및 기존 가사/시간축/렌더링 검사 성공, 실제 Windows에서 문제 구간 재생 및 전체 곡 전환 확인. 사용자 프로젝트·음원·가사 전문은 저장소에 넣지 않는다.

### Phase 2 / P0: 프로젝트 데이터 보호 및 복구

2026-11-29 KST 진행 기록 (main `01043d0848a1125788f492227fd833594e241c59`). 아래 표의 CI는 병합 전 정확한 PR HEAD 기준이다. 실기기 수용 검수는 완료되지 않았다.

| PR | 구현 및 자동 검증 | 병합 상태 |
| --- | --- | --- |
| [#257](https://github.com/tharu8813/Music-Motion-Studio/pull/257) | 프로젝트/복구 임시 파일 fsync, 마지막 정상 파일 보존, 저장 중 미디어 변경 감지. [CI 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46153539494) | `8c2da2d` |
| [#258](https://github.com/tharu8813/Music-Motion-Studio/pull/258) | 협력 편집기 저장 잠금, 파일 revision 비교, 충돌 시 별도 저장/취소, 편집 및 복구 데이터 보존. [CI 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46156127317) | `08dd42d` |
| [#259](https://github.com/tharu8813/Music-Motion-Studio/pull/259) | 복구 JSON 32MiB 읽기/쓰기 한도, 손상 격리, 원본 revision 및 업데이트 handoff 보존. [CI 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46157038340) | `012ed77` |
| [#260](https://github.com/tharu8813/Music-Motion-Studio/pull/260) | 여러 복구 세션 선택, 취소·거절 시 파일 보존, 단일 자동 복구 유지. [CI 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46157875595) | `abc5fa5` |
| [#261](https://github.com/tharu8813/Music-Motion-Studio/pull/261) | 읽을 수 없는 복구 파일 경로 및 원인 표시, 정상 복구 지속. [CI 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46158758179) | `97d73c4` |
| [#262](https://github.com/tharu8813/Music-Motion-Studio/pull/262) | 정상 ZIP entry의 부분 복구, reference 프로젝트 사본·보고서 생성, 원본 및 기존 폴더 보호. [CI 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46159697800) | `01043d0` |
| [#263](https://github.com/tharu8813/Music-Motion-Studio/pull/263) | 실패 화면에서 부분 복구 작업자·취소·결과 안내 연결. Qt exec 테스트 모킹 오류 수정 및 종료 race 방어. [CI 9/9](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46161404459) | `2e781df` |

- [x] 임시 파일 flush/fsync와 실패 시 이전 정상 파일 보존의 자동 검사, 저장 중 미디어 변경 검증.
- [x] 협력 편집기 저장 잠금 및 원본 revision 비교, 충돌 후 복사 저장/취소 회귀.
- [x] 복구 파일 크기/JSON 검증, 원본 revision 및 업데이트 인계, 복구 선택과 손상 진단, 정상 ZIP entry 부분 복구 서비스.
- [x] #263 최신 HEAD CI 및 병합.
- [ ] 실제 대용량 복구·취소 및 복구 폴더 참조 유지 검증.
- [ ] 실제 Windows 두 프로세스에서 동일 프로젝트 및 복구 세션을 열고 저장/복구 경쟁, 잠긴 파일·읽기 전용·디스크 부족·강제 종료·임시 파일 정리 검수. 특히 활성 복구 세션 소유권 및 복구 목록 선택 도중 파일 변경/삭제 경계는 별도 확인한다.
- [ ] 구버전 프로젝트/프리셋/언어팩과 embed/reference, 누락 미디어 재연결, 자동 저장 세대 및 worker 수명에 대한 실제 사용자 흐름 검수.

제한: fsync는 모든 파일 시스템/전원 장애에서 디렉터리 메타데이터 보존을 보장하지 않는다. revision은 메타데이터 비교이며 비협력 외부 프로그램에 대한 원자적 compare-and-swap은 아니다. 32MiB 초과 기존 복구 파일은 삭제하지 않으나 일반 복구로 열 수 없다. 부분 복구는 읽을 수 있는 ZIP 중앙 디렉터리와 CRC-valid entry를 전제로 하며 손상 manifest를 재구성하지 않는다. 복구 프로젝트는 reference 모드로 생성되어 미디어 폴더를 함께 보관해야 한다.

Phase 3의 독립적인 계측 및 성능 검토는 병행할 수 있다. Phase 2 전체 완료와 실제 사용자 환경 검수는 남은 체크박스 확인 후에만 선언한다.

경계: `app/services/project_service.py`, `autosave_service.py`, `project_session.py`, `app/controllers/project_controller.py`, `autosave_controller.py`.

완료 조건: 실패 주입 후 기존 파일/편집 내용 보존, 다중 창 충돌 회귀, Windows 실제 저장·복구 검수.

### Phase 3 / P1: 미리보기 및 오디오 준비 최적화

- [x] #249/#250 병합. 재생 필수 준비 중 선택 분석 지연 및 준비 완료/실패 폴백 시 재개, 단계별 계측 도구 반영. 실제 성능 개선 여부는 별도.
- [ ] 기존 #243~#248 포함 전체 오디오 준비·캐시 정확성, 실제 프로젝트 및 장기 동작 검증.
- [ ] cold/warm 준비 시간, 첫 재생 가능 시점, 캐시 적중 및 무효화 조건을 동일 fixture로 측정한다. 정규화·오디오 샘플·Gapless 경계의 정확성을 보존한다.
- [ ] 절전/균형/최상 품질의 정책을 유지하며 최신 프레임 우선, CPU paint/texture upload/디코더 압력과 A/V 오차를 진단한다.
- [ ] 다중 영상/VFR·회전·프록시·탐색·전체화면/Alt+Tab·GPU 실패 후 CPU 폴백을 검증한다.
- [ ] 60초 이상 장기 재생 및 반복 개폐에서 RSS, 작업자·프로세스, 텍스처·캐시 해제 여부를 검사한다. 단일 RSS 증가만으로 누수를 단정하지 않는다.

#### #250 Windows 합성 벤치마크 (2026-11-25)

[실행 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/45536823520/job/138945364643): 8곡 × 60초, WAV/FLAC/MP3/M4A, 각각 cold/warm 3쌍. 실제 첫 소리가 아니라 연속 FLAC으로 Play가 활성화되는 시간의 중앙값이다.

| fixture | cold 준비 | warm 준비 | loudness | FLAC encode |
| --- | ---: | ---: | ---: | ---: |
| Pink noise (linear) | 7.658초 | 0.379초 | 2.221초 | 1.016초 |
| Peaky (limiter) | 10.461초 | 0.342초 | 2.063초 | 3.901초 |

각 fixture의 cold/warm 디코딩 PCM SHA-256 및 재생 길이가 일치하고 warm에서 렌더가 재실행되지 않았다. limiter가 포함된 FLAC 단계의 비용이 큰 관찰값이지만 서로 다른 합성 입력이므로 limiter만의 인과 효과로 단정하지 않는다. #250은 계측 추가이며 런타임 가속이 아니다. 다음 후보는 동일 입력에서 limiter/인코딩 정책을 비교하고 정규화·true peak·PCM 정확성을 유지해야 한다.

#### #265 동일 입력 필터 스레드 비교 (2026-11-29 KST)

[Windows 측정 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46162289638/job/141032053268): 동일 60초 48kHz stereo PCM 및 production normalization filter, ABBA/BAAB 각 설정 4회. 전체 10/10 CI 성공, main `ed660fc`.

| fixture | 자동 null sink | 단일 null sink | 자동 filter + FLAC | 단일 filter + FLAC |
| --- | ---: | ---: | ---: | ---: |
| Linear | 0.0574초 | 0.0584초 | 0.1284초 | 0.1280초 |
| Limiter | 0.4952초 | 0.5752초 | 0.5343초 | 0.5639초 |

두 fixture 각각 모든 실행의 PCM SHA-256 및 2,880,000 sample frame, LUFS/true peak 일치. limiter 출력 -32.8 LUFS/-1.4 dBTP는 기존 필터 결과이며 -1.5 dBTP 엄격 상한을 새로 검증한 것이 아니다. 단일 스레드의 limiter+FLAC 중앙값은 약 5.5% 느려 **기본값 변경 거부**. null sink와 FLAC wall time은 독립 CPU 비용으로 차감/합산하지 않는다. 실제 미리보기 준비 시간이나 RTX 실측으로 해석하지 않는다.

#### #266/#267 다중 오디오 캐시 실측 (2026-11-29 KST)

[#266](https://github.com/tharu8813/Music-Motion-Studio/pull/266) CI 9/9 성공, main `029ca1e`: 세션 LRU 최대 3개, 총 1 GiB 유지. [#267](https://github.com/tharu8813/Music-Motion-Studio/pull/267) CI 10/10 성공, main `b8f3baf`. [Windows 측정 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46164055272/job/141037546622): 동일 8곡 × 60초, A/B(역순)/A 전환, 용량 1/3의 비교 순서를 반전한 2라운드.

| 항목 | 1개 캐시 | 3개 캐시 |
| --- | ---: | ---: |
| A2 준비 시간 중앙값 | 7.642131초 | 0.397398초 |
| A2 캐시 적중 (2회 중) | 0 | 2 |

A2의 준비 대기 약 94.8% 감소. 동일 A의 decoded PCM SHA-256과 480초 재생 계획 일치, 적중 시 렌더 단계 재실행 없음. 일반 단일 재진입 pink 7.426/0.374초, peaky 10.098/0.366초 (cold/warm 중앙값). 합성 offscreen CPU preview의 Play 활성화까지의 시간이며 실제 첫 소리, 프로젝트 파일 전체 열기 또는 최초 cold 준비 가속을 의미하지 않는다. 활성 미리보기의 독립 하드링크는 캐시 예산 밖에 남을 수 있으며 동일 크기 외부 변경은 탐지하지 못한다.

#### 가사 Canvas 상태·래스터 캐시 개선 (2026-11-29 KST)

- [#268](https://github.com/tharu8813/Music-Motion-Studio/pull/268) CI 9/9, main `e7fb88d`: 중첩 그룹 표시 순서를 필요한 행만 계산하는 지연 sequence로 구성. 기존 표시 매핑 회귀 통과.
- [#269](https://github.com/tharu8813/Music-Motion-Studio/pull/269) CI 9/9, main `36e6462`: 프레임별 검색 공유 및 종료 그룹 단일 순회. 중첩 검색은 여전히 선형이며 실시간 가사 편집을 위해 프레임 간 인덱스 캐시는 사용하지 않음.
- [#270](https://github.com/tharu8813/Music-Motion-Studio/pull/270) CI 10/10, main `f8269fd`: 글로우/블러 공통 LRU 96개 및 소스별 예상 32MiB 제한, 정확한 소수점 크기 키. 실제 RAM/VRAM 제한은 아니며 기존 잘못된 크기 재사용이 제거되어 일부 픽셀이 달라질 수 있음.
- [x] [#271](https://github.com/tharu8813/Music-Motion-Studio/pull/271), CI 10/10, main `e1f626b`. 동일 Windows runner 3개 revision, 2,000 TTML cue, 48 frame × 4 조건 × 2회. [측정 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46167658527/job/141048674028). 모든 조건의 192개 프레임 해시가 revision 간 및 반복 실행 간 일치.

| 조건 | 기존 capture 중앙값 ms | 검색 개선 ms | 래스터 개선 ms | 최신 P95 ms (기존) |
| --- | ---: | ---: | ---: | ---: |
| 순차 0.55 | 3.680 | 2.867 | 3.264 | 12.112 (13.419) |
| 순차 1.0 | 4.402 | 4.376 | 4.474 | 14.553 (15.852) |
| 중첩 0.55 | 3.332 | 3.097 | 3.077 | 11.400 (11.847) |
| 중첩 1.0 | 6.191 | 5.983 | 5.985 | 14.048 (14.081) |

중첩 1.0 state setup 0.455→0.262ms, 순차 ghost cache 최대 41,976,640→33,481,088 bytes (약 20.2% 감소, 32MiB 예산 이내). 순차 1.0 전체 중앙값 약 1.6% 증가: 모든 조건의 개선을 주장하지 않는다. 실제 GPU 화면 FPS, 첫 소리, 전역 RAM/VRAM 및 장시간 수용 검수는 별도.

#### 영상 프레임 처리 개선 (2026-11-29 KST)

- [#272](https://github.com/tharu8813/Music-Motion-Studio/pull/272) CI 10/10, main `ebc002f`: 대기 CPU 필터 작업의 generation/PTS/가시성 유효성을 시작 전 재확인. 이미 실행 중인 작업을 중단하지 않으며 기존 timestamp 허용 범위와 GPU 경로는 유지.
- [x] [#273](https://github.com/tharu8813/Music-Motion-Studio/pull/273) CI 10/10, main `4ddc22a`: CPU 채도/흑백 float32 임시 배열 행 타일(262,144픽셀), 동일 RGBA 해시 및 원본 불변. [Windows ABBA 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46169412546/job/141054191790), 6회/방법.

| 채도 fixture | 기존 중앙값 ms | 타일 중앙값 ms | 기존 traced peak bytes | 타일 traced peak bytes |
| --- | ---: | ---: | ---: | ---: |
| 640×360 | 9.566 | 5.837 | 9,251,326 | 5,531,150 |
| 1920×1080 | 86.613 | 51.478 | 82,979,206 | 7,313,310 |
| 3840×2160 | 343.529 | 205.671 | 331,811,206 | 7,313,334 |

흑백 360p/1080p/4K 중앙값 9.749/86.350/343.891→5.770/51.449/205.502ms. 합성 이미지 CPU color stage만 측정; Qt/native allocation, 전체 RSS, VRAM, 실제 디코더 FPS는 별도.
- [x] [#274](https://github.com/tharu8813/Music-Motion-Studio/pull/274) CI 10/10, main `b521e86`: mapped YUV plane 축소 gather의 추가 bytes 복사 제거, 제한된 read-only 좌표 캐시. [Windows ABBA 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46170383011/job/141057216289): 6조건 × 10회/방법, 동일 payload 해시 및 원본 변경 후 독립 소유권 확인.

| 축소 조건 | plane | 기존 중앙값 ms | 개선 중앙값 ms | 기존 traced peak bytes | 개선 traced peak bytes |
| --- | --- | ---: | ---: | ---: | ---: |
| 1920×1080→1056×594 | Y | 1.824 | 1.595 | 1,268,889 | 749,824 |
| 1920×1080→1056×594 | UV | 0.392 | 0.366 | 635,025 | 444,640 |
| 3840×2160→1920×1080 | Y | 5.567 | 5.177 | 4,172,361 | 2,200,768 |
| 3840×2160→1920×1080 | UV | 1.776 | 1.493 | 2,086,641 | 1,163,968 |
| 1919×1079→1055×593 | Y | 1.569 | 1.575 | 1,265,455 | 748,063 |
| 1919×1079→1055×593 | UV | 0.393 | 0.367 | 634,905 | 444,640 |

warm index cache 기준 CPU packing만 측정. 홀수 Y 중앙값 약 0.4% 증가. traced peak는 기존 캐시의 상주 메모리와 Qt/GL 할당을 포함하지 않는다.
- [x] [#275](https://github.com/tharu8813/Music-Motion-Studio/pull/275) CI 10/10, main `c2c1688`: 업로드 완료된 scene의 QVideoFrame 참조 제거, YUV range/matrix uniform 보존. 대기 scene 및 SourceItem 원본 소유권 유지. 실제 GPU 메모리·장기 재생·pause/repaint 검수 별도.
- [x] [#276](https://github.com/tharu8813/Music-Motion-Studio/pull/276) CI 10/10, main `38d4f5c`: GL texture 생성·업로드 실패 시 캐시 등록 전 자원 정리, Y/UV 두 plane 부분 실패 무효화, 파괴된 texture 재사용 금지. 실제 드라이버 오류/CPU fallback 검수 별도.
- [x] [#277](https://github.com/tharu8813/Music-Motion-Studio/pull/277) CI 10/10, main `9088f0a`: 모의 GL 3 session × 180 scene, texture 405개 생성/405개 해제, 실제 MP4 CPU 20초(별도 warmup)·590 accepted frames·pressure drop 0·loop 4회·seek 5회 및 embedded open/pause/seek/resume/close 5회 성공. [Windows 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46175404540/job/141072826169). RSS peak 증가 6,299,648 bytes(soak), 7,966,720 bytes(5회 반복); 실제 GPU/VRAM 측정 아님. 모의 GL의 in-place upload 횟수는 0으로 후속 보강 필요.
- [x] [#278](https://github.com/tharu8813/Music-Motion-Studio/pull/278) CI 10/10, main `0ecb739`: 3 session × 180 scene, 동일 RGB/NV12 장면 재사용과 변경 payload의 in-place 업로드·identity·크기 검증. 270개 생성/270회 갱신/270개 해제, 실제 MP4 CPU 20초·586 accepted frames·pressure drop 0 및 5회 반복 성공. [Windows 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46176427505/job/141076075577). 모의 GL 결과이며 실제 할당 성능 비교 아님.
- [x] [#279](https://github.com/tharu8813/Music-Motion-Studio/pull/279) CI 9/9, main `704e6ef`: GPU backend 실패 후 CPU 전환, callback 반환 후 surface 정리, 중복 오류·늦은 frame signal 무시. 일반/전체 화면 및 close 경합 모의 회귀 통과. [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46177632680). 실제 드라이버 장애/VRAM 및 장시간 재생 검수 별도.
- [x] [#280](https://github.com/tharu8813/Music-Motion-Studio/pull/280) CI 11/11, main `b897574`: GL 초기화 도중 실패한 shader/buffer/VAO 소유권 및 정리, 준비 전 close, 독립 해제 오류에도 나머지 정리 및 context 반환 시도, CPU payload 해제와 반복 정리 회귀 통과. [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46181402911), [CPU soak](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46181402919), [plane benchmark](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46181402920). 실제 드라이버/GL 자원 측정 별도.
  - #280 첫 HEAD `c268d44`: Windows 빌드/패키징, CPU soak 및 plane packing benchmark 성공. [전체 화면 idle timer 회귀 실패](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46179680152/job/141086222397)로 deployment gate 실패. stationary cursor 조건 고정 및 최대 1초까지 실제 timer 결과 확인, GPU fallback 시험의 QWidget stub에 실제 사용 API를 추가하고 subtest별 close. 원인이 시간/환경 의존성이라는 가설은 재검증 필요. 제품 timer 간격은 변경하지 않음.
- [x] [#281](https://github.com/tharu8813/Music-Motion-Studio/pull/281) CI 10/10, main `c6190ee`: 실제 MP4 CPU 60초, keyframe fixture 4 sources, 1,755 accepted frames/2 pressure drops/1,781 paint events, presentation interval P95 42.93ms/max 75.84ms, heartbeat P95 117.86ms, player clock 절대 오차 P95 151ms (549 samples). RSS peak 증가 8,798,208 bytes, embedded 반복 10회 peak 증가 15,994,880 bytes. [Windows 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46183188449/job/141097173154). 누수 부재, 실제 스피커 지연, GPU/VRAM, 또는 A-B-B-A 성능 개선을 입증하지 않는다.

경계: `app/dialogs/export_preview_dialog.py`, `app/controllers/preview_controller.py`, `app/preview/`, `app/video/`. 세부 단계와 기준은 [#159](https://github.com/tharu8813/Music-Motion-Studio/issues/159)를 따른다.

완료 조건: 같은 품질·환경 A-B-B-A, A/V와 프레임 P95·RSS 등 측정, 실제 Windows 장기 재생 및 오류 복구 성공. 미리보기 품질이 최종 출력 설정을 바꾸면 안 된다.

### Phase 4 / P1: FFmpeg 및 Rust GPU 내보내기 안정성·성능

기존 RTX 5060 기록(2026-11-14, 1080p60/30초/1,800프레임): CLI 44.557초, native 42.09fps, Qt capture 29.002초(상태 준비 8.700초/paint 19.291초), SHA-256 CPU 19.524초, Rust 패킷 디코딩 14.255초, NVENC 3.833초. 중첩 타이머이므로 합산 금지. 최신 main 측정값이 아니다.

- [ ] 대표 프로젝트 2종 이상에서 동일 조건으로 기준/후보 A-B-B-A를 측정한다.
- [x] [#282](https://github.com/tharu8813/Music-Motion-Studio/pull/282) CI 10/10, main `49df447`: A-B-B-A GPU 벤치마크의 모든 video PTS를 time_base 기반 유리수 초로 검증, 0부터 CFR grid (반 tick 허용), 엄격 증가, 정규화 해시. [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46184910492), [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46184910457). 기존 raw tick SHA-256과 새 SHA-256은 직접 비교하지 않는다. 실제 GPU 속도 변경 없음.
- [x] [#283](https://github.com/tharu8813/Music-Motion-Studio/pull/283) CI 10/10, main `bae2fd8`: Native sender SHA-256 비용을 최대 8개 stream-position bucket으로 기록. 전체 counter 일치 및 MMSB wire 동일성 회귀 통과, ABBA trial에 hash/LZ4/transport 진단 보존. [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46186709820), [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46186709755). bucket은 source ID가 아니며 task 시간은 중첩된다.
- [x] [#284](https://github.com/tharu8813/Music-Motion-Studio/pull/284) CI 10/10, main `f40ab18`: 1080p/4K × 5조건 × 8프레임 × 8회/방법, 모든 warmup MMSB wire hash 및 반복 counter 일치. [Windows 로그](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46188450016/job/141113549653). 중앙값 1080p/4K 동일 픽셀 32.234→5.353/125.360→25.424ms, 혼합 26.587→20.038/110.585→84.152ms, 끝 바이트 변경 31.795→33.220/125.863→136.261ms. 앞 바이트 변경 및 동일 객체는 약 1% 이내 차이. 전체 활성화 보류: tail 변화에서 4.48%/8.26% 느려짐. LZ4·Qt paint·IPC·Rust·GPU 제외; automatic 기본값 유지.
- [x] [#285](https://github.com/tharu8813/Music-Motion-Studio/pull/285) CI 11/11, main `ebf3e48`: Qt vector text path의 동일 shaped glyph run 내 unpositioned glyph outline 재사용 후보 (최대 128개, run 종료 시 폐기). 각 위치의 독립 path 복사/translate, raw font 간 공유 금지. 기존 경로 대비 실제 Qt path 및 raster pixel 일치, 반복/다국어/고유 glyph/짧은 문자열 cold assembly ABBA 8회/방법. 전체 Qt paint/내보내기 속도 아님. CI 및 결과 검토 후 채택 여부 판단; 실제 RTX export parity 별도.
  - #285 첫 HEAD `d37245a` CI 11/11 성공. [첫 Windows 측정](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46190240700/job/141119137066): 반복 Latin 0.819→0.142ms, 혼합 문자 0.353→0.111ms, varied 0.813→0.137ms, short 0.144→0.037ms. 일부 fixture는 첫 QTextLine만 측정(예: 반복 Latin 61 glyphs), unique control에서도 예상보다 큰 차이 관찰. 채택 보류. 전체 줄 생성 및 UTF-16 coverage 검증, 경계 기반 clipping 없는 raster 비교, run별 unique glyph 수/예상 호출 절감 기록, 긴 wrap 및 실제 SourceItem alignment/spacing 회귀를 추가하고 새 HEAD에서 다시 측정한다. 첫 측정은 전체 문자열/전체 렌더링 개선율로 사용하지 않는다.
  - #285 HEAD `dea793f` CI 10/11: [강화된 Windows benchmark 실패](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46191904955/job/141124390582), deployment 9/9 및 native packet smoke 성공. 반복 Latin 82 glyphs/3 distinct per-run 합계, mixed 26/4로 비정상적인 glyph 다양성; unique Latin control의 반복 glyph assertion 발생. Headless font fallback 의심(원인 미확정). dedicated benchmark만 Windows QPA로 실행, 시스템 font 명시 등록, QRawFont의 62개 nonzero distinct Latin glyph 및 nonempty path 선검증, 실제 shaped run별 family/unique/missing glyph 검사 및 missing glyph 시 실패. 실제 글꼴/전체 문자열의 새 측정이 성공할 때까지 이전 수치 사용 및 병합 금지.
  - #285 HEAD `09ea113` CI 11/11, [실제 글꼴 benchmark](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46193571764/job/141129621164): Windows Arial/Gulim, Latin 62 distinct, missing 0. 반복 Latin 84 glyphs/11 distinct, 0.305→0.225ms (-26.29% 시간); mixed 39 glyphs/11 runs, 0.182→0.199ms (+9.16%); varied 62 unique, 0.250→0.329ms (+31.47%); short 11 unique, 0.046→0.059ms (+27.87%). 기존 always-cache 후보 거부. 새 후보는 run당 16 glyphs 이상 및 distinct 수가 절반 이하일 때만 최대 128 outline cache, 나머지 original direct path. 임계값은 합성 결과 기반 heuristic이며 미검증. short repeat/threshold/low repetition 조건 및 실제 호출 회귀 추가. 새 HEAD의 CI, 실제 글꼴 parity 및 ABBA 결과 검토 전 병합 금지. 전체 export/RTX 측정 별도.
  - 최종 HEAD `d017cba` [Windows ABBA](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46195257748/job/141134893321), [deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46195257753), [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46195257746). 선택적 cache 채택: 반복 Latin 0.178899→0.128823ms (-27.99%), boundary 16 glyph 0.042707→0.031399ms (-26.48%); 나머지 5조건 중앙값 차이 1% 이내. 실제 폰트 nonmissing, path/pixel parity 및 전체 테스트 통과. 전체 GPU 속도 증거가 아님.
- [x] [#286](https://github.com/tharu8813/Music-Motion-Studio/pull/286) CI 10/10, main `a716950`: Lyrics paint layout: compact branch에서 덮어쓸 centers/origins/offsets 사전 할당 제거, plain branch index 범위는 range, held intro extent는 intro가 있을 때만 첫 일치 row를 찾는다. fractional/zero/missing extent 및 ordinary frame scan 생략 회귀, 기존 wrap/intro/preview-export 검증. 실제 wall speed 미측정.
  - #286 HEAD `0e63572` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46197027291) 9/9 성공. Native packet smoke의 pull_request/push paths에 `app/canvas/renderers/**` 누락 확인. 공유 가사/텍스트/기타 Canvas renderer 변경은 native export에도 영향을 주므로 양쪽 trigger에 추가. 최신 HEAD deployment 및 native packet smoke 결과 확인 후 병합. 별도 실제 RTX 출력 검증은 남아 있다.
  - 최종 HEAD `3fcb71b` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46198566147) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46198566148) 1/1 통과 후 squash 병합. 공유 Canvas renderer trigger 보강 완료.
- [x] [#287](https://github.com/tharu8813/Music-Motion-Studio/pull/287) CI 10/10, main `390c66d`: Karaoke character glow target: 전체 grapheme scan을 bisect 기반 reached word window 순회로 제한. 기존 whitespace, clipped/wrapped word, partial grapheme 및 timing arithmetic 유지. 다국어/emoji/combining 문자 full scan exact parity, 10,000 grapheme fixture에서 index 접근 50회 미만 검증, 실제 Canvas wrap/overlap/seek/blur mode pixel parity. 전체 렌더링 시간 미측정; CI 이후 채택 판정.
  - 최종 HEAD `e584b1f` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46200286449) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46200286393) 1/1 통과. full-scan reference/10k grapheme access/pixel parity 회귀 성공. 전체 렌더링 속도 미측정.
- [x] [#288](https://github.com/tharu8813/Music-Motion-Studio/pull/288) CI 11/11, main `16a12d1`: Lyrics shared ghost raster cache: 삽입할 때 최대 96개 기존 QPixmap의 width/height/depth를 다시 조회하는 대신 retained byte estimate를 증분 관리. recency hit에서는 크기 조회 없음; 신규/교체/eviction/clear만 합계 갱신. 기존 96-entry/32 MiB 및 oversized reject 정책 유지. 직접 clear는 reset helper로 통일. 회귀에서 실제 합계, LRU, 교체, 메모리/개수 제한, 초기화 및 조회 횟수 검증. 실제 export 시간 미측정.
  - 최종 HEAD `eb2a28b` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46201893746) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46201893748) 1/1, [Qt glyph benchmark](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46201893749) 1/1 통과 후 병합.
- [x] [#289](https://github.com/tharu8813/Music-Motion-Studio/pull/289) CI 10/10, main `c8683db`: P1 ABBA trial 진단 보존: `transport_diagnostics`에 syswrite 호출, shared packet bytes/frames/fallback, LZ4 선택/샘플, payload/절감량, pipeline 상태; `raster_diagnostics`에 source inventory, band 및 선택적 상세 Qt paint/state 계측, raster cache/parallel BGRA counters. stage_timings에 syswrite/shared/LZ4/restore/inline BGRA 시간 추가. 측정하지 않은 필드는 생략, 실제 0/false는 보존, 중첩 시간 합산 금지. 기존 parity/채택 기준 및 runtime 변경 없음. 회귀 및 CI 확인 후 병합.
  - 최종 HEAD `aabf180` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46203501482) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46203501515) 1/1 통과 후 병합.
- [x] [#290](https://github.com/tharu8813/Music-Motion-Studio/pull/290) CI 12/12, main `bb57d57`: Rust MMSB v2/v3 changed raw plane: 이전 프레임의 동일 stream-position 및 byte length인 owned Vec를 move 후 read_exact로 완전히 덮어쓴다. 신규 SHA-256/opaque-base/geometry validation 유지, digest 재사용 금지. 길이가 다르거나 이전 buffer 없음은 기존 새 할당, LZ4 및 v1 경로 유지. 추가 pool/unsafe/프로토콜 변경 없음. pointer identity 및 새로운 digest, 다음 previous-reference, 잘린 payload/위조 SHA/nonopaque base 거부 회귀. Rust CI/Windows CI 검증 필요. 실제 RTX 성능 미측정; 전체 내보내기 ABBA parity 별도.
  - 최종 HEAD `b5631ae` [Rust compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46205099980) 2/2, [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46205099872) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46205099879) 1/1. Rust library 49/49, 신규 raw reuse regression 실제 로그에서 확인. D3D11 hardware unavailable; RTX 실측 아님.
- [x] [#291](https://github.com/tharu8813/Music-Motion-Studio/pull/291) CI 12/12, main `c58e2af`: Rust MMSB v3 changed LZ4 plane: raw path와 같은 동일 byte length Vec ownership recycle, safe-decode `decompress_into`에서 전체 decoded length 일치 필수. 새 SHA-256/opaque-base 검증 유지; encoded block은 기존 방식대로 할당. raw→LZ4→LZ4→raw→previous allocation identity 및 digest, short decode/forged SHA/nonopaque/truncated rejection 회귀. Rust/Windows CI 및 실제 성능 검증 별도. 다음에는 synthetic CPU receiver ABBA(1080p/4K, raw/LZ4/previous/mixed)로 할당 재사용 효과를 분리 측정하고 RTX 대표 프로젝트 검증으로 연결한다.
  - 최종 HEAD `dd13358` [Rust compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46206701028) 2/2, [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46206700966) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46206700991) 1/1. Rust library 51/51, LZ4 transition/short decode regression 실제 로그 확인.
- [x] [#292](https://github.com/tharu8813/Music-Motion-Studio/pull/292) CI 12/12, main `8f8f5bc`: Rust CPU receiver ABBA: 동일 실제 MMSB v3 parser의 private const-generic fresh allocation baseline vs recycle, production entry는 항상 true. 1080p/4K × raw/LZ4/previous/mixed × 8프레임 × 8 samples/method, ABBA/BAAB 순서 교차, exact pixels/new digest/allocation ownership warm 검증. 입력은 메모리에 사전 생성한 단일 opaque base의 두 반복 색상, serial parser. fixture 생성·별도 검증은 측정 제외; parser/read/decompress/SHA/alpha 검증 포함, Qt/IPC/Rust GPU/NVENC 제외. Windows release CI에서 8개 case 결과 JSON 강제, 이전 참조 control 및 변경 버퍼 절약 bytes를 wall speed와 분리. 수치 확인 후 후속 판단; 실사용 RTX 전체 출력 속도는 별도.
  - 최종 HEAD `a30b613` [Windows Rust ABBA](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46209785903/job/141180678640), [deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46209785930) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46209785901) 1/1. Rust library 52 passed, ignored benchmark 별도 release 성공. 8프레임 중앙값 ms: 1080p raw 79.235→64.429 (-18.69%), LZ4 105.233→85.856 (-18.41%), previous 9.703→9.745 (+0.43%), mixed 70.227→58.427 (-16.80%); 4K raw 317.723→258.771 (-18.55%), LZ4 425.421→360.845 (-15.18%), previous 39.622→39.457 (-0.42%), mixed 283.049→240.426 (-15.06%). 8조건 exact pixel/digest/ownership 검증. raw/LZ4 조건 7개 신규 output allocation 생략(1080p 58,060,800 bytes, 4K 232,243,200 bytes 누적, peak RSS 아님). CPU receiver 재사용 유지, 실 RTX export parity 및 성능 별도.
- [x] [#293](https://github.com/tharu8813/Music-Motion-Studio/pull/293) CI 13/13, main `3a8573a`: NVENC host stage 진단: prepare/map, encode submit, lock wait(드라이버 대기 및 polling sleep 포함), compressed bitstream copy, unlock/unmap 누적 wall seconds와 lock busy retry 및 copied bytes. H264 buffered write+SHA256, flush/sync/publish 별도. `native_stage_seconds`, `nvenc_stage_diagnostics`, `nvenc_encoding`을 P1 ABBA trial에 보존. 기존 sync/preset/CQ/PTS/resource lifetime 변경 없음. 세부 시간은 nvenc_encode에 포함되어 중복 합산 금지. Rust/Windows CI 및 실제 RTX 측정 후 비동기/버퍼 등 개선 판단.
  - 최종 HEAD `0bfa19f` [Rust compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46211532670) 2/2, [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46211532631) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46211532713) 1/1, [native packet](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46211532677) 1/1 통과.
- [x] [#294](https://github.com/tharu8813/Music-Motion-Studio/pull/294) CI 12/12, main `8c53c31`: NVENC compressed H264 output: 기존 Vec-returning API 유지, 새 caller-owned `encode_gpu_complete_frame_into`로 synchronous export의 packet Vec 1개 재사용. 32 MiB packet length 제한 및 try_reserve_exact, 동일/작은 packet allocation reuse, 커진 packet만 growth, 실패 시 stale bytes clear. PTS 검사 후 driver lock 내부에서 copy, allocation error도 unlock 실행, unmap 성공 이전 packet 반환 금지. 기존 GPU slot/order/encoder settings/bitstream SHA/파일 쓰기 유지. 재사용 capacity report 추가, helper byte/identity/growth/empty/oversize 테스트. 실제 GPU 및 wall speed 미측정, CI와 RTX 검증 필요.
  - 최종 HEAD `d19de74` [Rust compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46212999839) 2/2, [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46212999853) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46212999877) 1/1. Rust library 53 passed, 1 ignored benchmark separately run; compressed packet helper regression 통과. D3D11 hardware unavailable, 실제 NVENC 측정 아님.
- [x] [#295](https://github.com/tharu8813/Music-Motion-Studio/pull/295) CI 12/12, main `9b63379`: D3D11 ring handoff: 내부 free/oldest selector는 slot state iterator 직접 사용, public states() snapshot 유지. production wait_acquire_gpu_complete_ready는 oldest/expected slot 및 PTS 검사 후 bounded EVENT wait 성공 시 동일 exclusive borrow 내 reserve, 중복 ready scan/GetData 제거. complete_encode의 GPU copy completion 및 NVENC 완료 후 reclaim 규칙 유지, GPU timing은 wait+reserve 포함. 256개 4-slot state 조합 CPU parity 및 hardware 지원 시 wrong-slot/PTS/empty reject와 backpressure test. Rust/Windows CI와 실 RTX 검증 필요, 속도 수치 미측정.
  - 최종 HEAD `6612e13` [Rust compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46214549772) 2/2, [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46214549738) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46214549722) 1/1. Rust library 54 passed; 256 state combination test 통과. 실제 D3D11 hardware unavailable.
- [x] [#296](https://github.com/tharu8813/Music-Motion-Studio/pull/296) CI 12/12, main `08b0ac4`: Native H264 staging: canonical same-parent Windows wide paths, MoveFileExW flags 0으로 대상 파일 존재 시 filesystem에서 replacement 거부(기존 exists/rename race 제거). publish 성공 시 partial ownership 해제, abort 시 BufWriter::into_parts로 불필요한 flush/retry 없이 소유 staging 정리, packet bytes counter는 successful write 후 갱신. 기존 flush/sync/SHA256 및 create_new 보존. Unicode filename, exact bytes/digest, late target collision, duplicate staging open, after-publish new staging ownership, abort 회귀. Windows CI 필요. 강제 종료 및 report publication/rollback은 별도 검증; 파일 저장 속도 미측정.
  - 최종 HEAD `41f021a` [Rust compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46216163453) 2/2, [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46216163440) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46216163426) 1/1. Windows stream binary 9/9, 신규 staging 3개 실제 통과.
- [x] [#297](https://github.com/tharu8813/Music-Motion-Studio/pull/297) CI 12/12, main `f1a9886`: Native completion JSON: canonical same-directory `.json.part` create_new, write+sync_all+close 후 no-replace rename. JSON final은 마지막 completion marker, late target/staging collision 시 기존 파일 보호. 이미 publish한 H264는 report 실패 시 삭제하지 않음(다른 프로세스가 교체한 pathname 삭제 위험 방지); 앱 전체 export는 private TemporaryDirectory가 실패 시 정리. CLI 직접 실행 실패는 H264 보존 및 명시적 오류, 재시도 전 수동 정리 필요. 두 파일의 공동 atomic commit/강제 종료 복구 아님. Unicode/JSON exact/late collision/staging owner/완료 H264 보존 회귀. Python enriched report 직접 쓰기 및 low-level abort cleanup은 다음 검토.
  - 최종 HEAD `833afeff` [Rust compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46217666220) 2/2, [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46217666246) 9/9, [installer](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46217666248) 1/1. Copilot quota 부족으로 자동 리뷰 미실행, 패치 직접 검토 및 CI 확인 후 squash 병합.
- [x] [#298](https://github.com/tharu8813/Music-Motion-Studio/pull/298) CI 10/10, main `4bd8dba`: Python enriched report: worker 완료 JSON을 직접 truncate하지 않고 같은 parent의 unique private staging directory에서 JSON 전체 write/flush/fsync/close 후 os.replace. serialization/sync/replace 실패 시 기존 worker report 보존 및 staging 정리, 별도 .json.part 보호, Unicode/zero counter 회귀. 앱 private report 경로 전제이며 외부 writer와 CAS 또는 강제 종료 recovery는 아님. low-level abort staging 소유권 및 developer CLI report publication은 별도 검토. Windows CI 필요.
  - 최종 HEAD `364bd07` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46218885460) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46218885448) 1/1. Copilot quota 부족으로 자동 리뷰 미실행.
- [x] [#299](https://github.com/tharu8813/Music-Motion-Studio/pull/299) CI 10/10, main `e85eddb`: Native low-level abort ownership: preflight에 report staging 충돌도 추가하고, Python finally의 소유권 미확인 .h264.part unlink 제거. Native 정상 오류는 Rust 소유 staging 정리, worker 강제 종료 후 앱은 기존 private TemporaryDirectory 전체 정리; 직접 호출은 불확실한 staging 보존 및 호출자 정리 책임. late collision/초기 report collision/production failure·cancel private directory 제거 회귀. 프로세스/스레드 정리 순서는 유지, 전체 앱 강제 종료 복구 아님. Windows CI 필요.
  - 최종 HEAD `cc5be9a` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46219856596) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46219856640) 1/1. Copilot quota 부족으로 자동 리뷰 미실행.
- [x] [#300](https://github.com/tharu8813/Music-Motion-Studio/pull/300) CI 10/10, main `7bfe9d3`: Developer CLI report: 성공/실패 JSON 모두 같은 parent의 private staging write/flush/fsync/close 후 Windows exclusive rename 또는 POSIX hardlink로 publish. late collision 기존 파일 보존, report/MP4 경로 동일하면 실행 및 failure report 생성 금지. 완료 MP4 후 report 실패는 명시적 오류 및 MP4 보존, 기존 stderr fallback 유지. Unicode, serialization/fsync failure, alias 및 late collision 회귀. 전체 앱 강제 종료 recovery 및 디렉터리 metadata durability 보장 아님. Windows CI 필요.
  - 최종 HEAD `91fff47` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46221861354) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46221861392) 1/1. Copilot quota 부족으로 자동 리뷰 미실행.
- [x] [#301](https://github.com/tharu8813/Music-Motion-Studio/pull/301) CI 10/10, main `791816d`: Native stream cancel boundary: 마지막 progress callback 및 encoder flush callback 직후, producer exhaustion 후 EOF 전달 전, worker exit 직후와 enriched report publication 전후 cancellation 재확인. serial/pipeline final progress cancel 시 flush 시작 금지, callback/exhaustion cancel 시 report publish 금지, publication 중 cancel 시 성공 반환 금지. 이미 생성된 low-level 결과는 임의 삭제하지 않으며 product private directory에서 정리. 실제 RTX/강제 종료 및 mux publication commit-point 정책은 별도. Windows CI 필요.
  - 최종 HEAD `374e990` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46222542519) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46222542550) 1/1. Copilot quota 부족으로 자동 리뷰 미실행.
- [x] [#302](https://github.com/tharu8813/Music-Motion-Studio/pull/302) CI 10/10, main `2e98a00`: Native MP4 finalization: mux/check progress callback 후, mux 반환 직후, final probe 직후 cancellation 확인. 마지막 publish 전까지 cancel 허용, exclusive rename/link 성공을 commit point로 정의(이벤트와 filesystem 호출의 원자적 동기화 아님). publication race에서 commit 성공하면 MP4 유지 및 성공 반환; Complete callback 실패는 로그 기록, 이미 완성한 MP4를 실패/취소로 뒤집지 않음. callback/probe cancel 및 late commit race/notification failure 회귀. 앱 상위 GUI 상태와 강제 종료 복구는 별도 검토. Windows CI 필요.
  - 최종 HEAD `ffa6589` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46223173642) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46223173653) 1/1. Copilot quota 부족으로 자동 리뷰 미실행.
- [x] [#303](https://github.com/tharu8813/Music-Motion-Studio/pull/303) CI 10/10, main `d27d275`: Native GUI terminal outcome: worker terminal signal을 단일 latch로 저장, GUI frame source closed + worker finished + terminal outcome 모두 확인 후 성공/취소/실패 표시 및 정리. reentrant/duplicate signal로 중복 teardown 방지. 성공 outcome 이후 late cancel/fail signal 무시, 기존 preflight/FFmpeg fallback 정책 유지. GUI mock 회귀: close/finished/outcome 순서 변경, late cancellation/duplicate 및 기존 결과 보존. 실제 RTX/앱 강제 종료 recovery 및 상위 cleanup exception은 별도. Windows CI 필요.
  - 최종 HEAD `53c8a3c` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46223836642) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46223836623) 1/1. Copilot quota 부족으로 자동 리뷰 미실행.
- [x] [#304](https://github.com/tharu8813/Music-Motion-Studio/pull/304) CI 10/10, main `1686a21`: GUI terminal cleanup isolation: committed result를 optional GUI notification 이전 저장. 성공 progress dialog/status/notification 실패 각각 로그 및 계속 진행. 공통 finished의 timing/activity/unlock/frame staging/audio staging/worker release/deferred close/profile 작업을 독립 수행하여 앞 단계 예외가 나머지 정리 및 완료 dialog를 막지 않도록 함. 성공/미완료 cleanup failure 및 notification failure mock 회귀. 실패한 개별 정리 자체를 복구하거나 강제 종료 후 잔여 파일을 제거하는 보장은 아님. Windows CI 필요.
  - 최종 HEAD `5482a41` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46224537593) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46224537597) 1/1. Copilot quota 부족으로 자동 리뷰 미실행.
- [x] [#305](https://github.com/tharu8813/Music-Motion-Studio/pull/305) CI 9/9, main `92d3833`: Native crash staging inventory: 기존 startup temp sweep에서 system temp의 mms-native-audio/complete/stream prefix 및 2일 이상 오래된 directory + immediate children을 read-only 후보로 로그 기록. fresh child/links/reparse/inaccessible 경로 제외, native 자동 삭제 금지(부모 GUI 종료 후 worker 생존 가능). 기존 legacy sweep도 top-level link/reparse 제외 및 missing root 처리. output parent의 .mms-native-mux 등은 스캔하지 않음. 실제 orphan 소유권 확인/명시적 정리 및 프로세스 lease 정책은 별도. Windows CI 필요.
  - 최종 HEAD `619e9e8` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46225247475) 9/9. Native packet smoke workflow 미실행; Copilot quota 부족.
- [x] [#306](https://github.com/tharu8813/Music-Motion-Studio/pull/306) CI 10/10, main `ce8706d`: Native staging owner diagnostics: private audio/complete/stream root에 exclusive JSON owner marker(PID/Windows creation FILETIME/기록 시각), stream root에 worker PID 별도 기록. Windows limited query + zero-time wait로 running/exited/pid_reused/not_observed/unknown 관측, 손상·누락·oversize marker unknown, startup inventory 로그에 상태 추가. marker 실패는 export 중단하지 않음. stream worker와 다른 root의 관계 및 FFmpeg child의 생존은 아직 검증하지 않음; 삭제 권한/lease 아님, native 자동 삭제 금지. Mock identity 및 실제 Windows current process 회귀. Windows CI 필요.
  - 최종 HEAD `9f7a88d` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46225947068) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46225947086) 1/1. Copilot quota 부족.
- [x] [#307](https://github.com/tharu8813/Music-Motion-Studio/pull/307) CI 10/10, main `ad6ace6`: Native staging job correlation: 프로젝트 호출마다 UUID4 hex 생성, audio/complete/stream owner와 stream worker 및 output parent private mux marker에 전달. standalone stream/mux/playlist도 자체 UUID 생성. schema 2의 job 형식 검증 및 worker/owner job 불일치 unknown; schema 1 읽기 호환. startup system temp inventory log에 job ID 표시, output parent scanning/FFmpeg child tracking/자동 삭제 없음. job ID는 진단용 상관관계이며 소유권 증명 아님. marker 호환·mismatch 및 production 전달/실제 mux marker 회귀. Windows CI 필요.
  - 최종 HEAD `1000baf` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46226588973) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46226589008) 1/1. Copilot quota 부족.
- [x] [#308](https://github.com/tharu8813/Music-Motion-Studio/pull/308) CI 10/10, main `3bae9d0`: Native export scoped child diagnostics: ContextVar scope를 audio/complete/mux private root에 적용, shared run_ffmpeg/run_probe의 성공한 spawn마다 exclusive UUID child marker(PID/FILETIME/job/role) 기록. startup system-temp 후보 로그에 최대 256개 child 상태 집계, job mismatch unknown. 비동기 executor thread/직접 subprocess/GUI frame producer 및 standalone finalizer pre-mux probe 등 미계측 경로 존재. marker 실패는 best-effort, command/source path 미기록, 자동 삭제 금지. 실제 child launch/timeout 및 scope 복원 회귀. Windows CI 필요.
  - 최종 HEAD `b113ff4` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46227266350) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46227266294) 1/1. Copilot quota 부족.
- [x] [#309](https://github.com/tharu8813/Music-Motion-Studio/pull/309) CI 11/11, main `7fd3eb8`: Parallel audio child scope: _normalize_audio의 각 executor task마다 독립 copy_context()를 전달하여 shared run_ffmpeg/run_probe child 기록 누락 보완. 정상 FFmpeg export는 scope 없음 유지; 동시 두 export 및 scope 없는 후속 task를 실제 Python subprocess로 검증. worker 수·오디오 처리 및 결과 순서 유지. 직접 subprocess/기타 executor/GUI frame 경로는 아직 미계측, 자동 삭제 금지. Windows CI 필요.
  - 최종 HEAD `0952fd0` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46227976401) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46227976172) 1/1, [FFmpeg worker experiment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46227976142) 1/1. Copilot quota 부족.
- [x] [#310](https://github.com/tharu8813/Music-Motion-Studio/pull/310) CI 11/11, main `05017b6`: Visualizer direct child diagnostics: native audio analysis의 PythonVisualizerRenderer._decode_pcm 및 직접 MOV encoder _encode_layer spawn 후 scope marker 기록; render_layers executor task별 copy_context. 기존 PCM/화질 및 순서 유지, scope 없는 preview/FFmpeg는 marker 없음. 실제 Python subprocess PCM 및 병렬 layer scope mock 회귀. 기타 직접 subprocess.run/GUI producer 등 미계측 경로 존재; 자동 삭제 금지. Windows CI 필요.
  - #310 초기 HEAD `50f6003` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46228694770) 실패: test_speed_optimizations.test_pcm_scaling_preserves_signed_extremes의 SimpleNamespace mock에 pid 없음. 공통 record_scoped_process adapter로 scope 확인 후 PID 접근, scoped PID 누락/오류는 로그만 기록. 기존 PCM 테스트 유지 및 scoped/unscoped PID 접근 회귀 추가. 재검증 필요.
  - 최종 HEAD `23bb9e0` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46229325407) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46229325349) 1/1, [Rust export analysis](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46229325409) 1/1. Copilot quota 부족.
- [x] [#311](https://github.com/tharu8813/Music-Motion-Studio/pull/311) CI 10/10, main `47082dd`: Native GUI frame child scope: prepare에서 worker의 diagnostic tuple만 snapshot, queued GUI iterator 생성/next/close 동안만 install 후 원래 GUI scope 복원. 종료 signal은 복원된 context에서 emit; scope 없는 작업도 명시적으로 격리. 실제 GUI thread pull/close 및 독립 scope marker 회귀. 여전히 직접 subprocess.run 등 미계측 경로 존재; 자동 삭제 금지. Windows CI 필요.
  - 최종 HEAD `4f92997` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46230017179) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46230017178) 1/1. Copilot quota 부족.
- [x] [#312](https://github.com/tharu8813/Music-Motion-Studio/pull/312) CI 9/9, main `26a0729`: Native stale job inventory: stale 후보와 동일 job UUID의 fresh/old system-temp sibling을 묶어 owner/stream worker/child 상태 집계. running_observed 우선, recent_or_uninspected/incomplete/no_running_recorded_process_observed 구분; UUID 없는 후보 독립 유지. startup 로그에 그룹 상태/관측 member 수 추가. non-atomic read-only, output parent 미스캔·누락 프로세스 존재 가능, 삭제 허가 아님. fresh sibling/live worker/unknown 독립 및 보존 회귀. Windows CI 필요.
  - 최종 HEAD `9a2dc6b` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46230676734) 9/9. Native packet workflow 미실행; Copilot quota 부족.
- [x] [#313](https://github.com/tharu8813/Music-Motion-Studio/pull/313) CI 10/10, main `aefe24a`: Native staging usage report: read-only logical file length/count, recursive metadata traversal max depth 32/global 10000 entry size budget, link/reparse/special/inaccessible/truncated incomplete. 기존 job 관측과 결합, JSON developer CLI `python -m tools.native_staging_inventory` (기본 2일, --max-age-days). logical bytes는 실제 회수 가능 공간이 아님; observed_size_complete는 관측된 폴더 크기 검사에만 해당. 비원자적 목록/출력 parent 미스캔, 삭제 금지. Settings maintenance UI/명시적 안전 정리 별도. 회귀 4개, Windows CI 필요.
  - 최종 HEAD `c047e7f` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46231362276) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46231362255) 1/1. Copilot quota 부족.
- [x] [#314](https://github.com/tharu8813/Music-Motion-Studio/pull/314) CI 10/10, main `d9a6374`: Native staging maintenance dialog: Settings → 프로그램 관리 → 내보내기 임시 파일 읽기 전용 목록, 한국어/영어 상태·크기·부분 검사·경로·새로고침. Python daemon thread는 Qt 객체 없이 queue에 결과만 전달, GUI timer poll, 닫으면 결과 폐기(진행 중 read-only scan 자체는 취소하지 않음). 최대 200 folder 화면 표시, 출력 parent 미스캔, 삭제/공간 회수 보장 없음. 백그라운드 검사/닫기/재시도 Qt 회귀 3개. Windows CI 필요.
  - 최종 HEAD `ba4f7ab` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46232122330) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46232122288) 1/1. Copilot quota 부족.
- [x] [#315](https://github.com/tharu8813/Music-Motion-Studio/pull/315) CI 10/10, main `732c6c5`: Native staging manual review: 관측된 기록상 실행 프로세스 없음·모든 member stale/size complete인 UUID job만 선택, 사용자 경고 확인 후 background 재검사 및 direct system-temp child/reparse/job ID 재확인 후 탐색기 열기. 파일 삭제/이동 없음. 기록 누락·비원자적 검사로 실제 안전 삭제 증명 불가, destructive cleanup은 보류. 조건 변경 및 경로 검증 회귀 3개. Windows CI 필요.
  - 최종 HEAD `4ed14fc` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46232857362) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46232857401) 1/1. Copilot quota 부족. 자동 삭제는 미추적 프로세스 및 TOCTOU 안전성이 증명되지 않아 보류, 수동 검토 유지.
- [x] [#316](https://github.com/tharu8813/Music-Motion-Studio/pull/316) CI 10/10, main `028adaae`: Native text raster cache budget: export-local tile 16 MiB 및 atlas 전체 64 MiB LRU retention 제한, oversized tile 미보관, clear에서 tile/atlas 해제. hit/eviction/peak bytes 별도 보고; packet 보유·임시 raster·GPU allocation은 제한 대상 아님. eviction 후 pixel/quads 동일성 및 초과 tile 회귀 2개. 실제 속도 개선 미측정, Windows CI 및 RTX A/B 필요.
  - 최종 HEAD `91b7065` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46233609765) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46233609719) 1/1. Copilot quota 부족.
- [x] [#317](https://github.com/tharu8813/Music-Motion-Studio/pull/317) CI 10/10, main `fe942f7`: Native empty text tile reuse: successful zero-alpha raster만 명시적 sentinel로 기존 512-entry LRU에 보관, 실패/unsupported None은 미보관하여 Qt fallback 유지. transparent raster에서 column scan 생략, 빈 BGRA plane immutable bytes 재사용, empty hit/render 카운터 추가. 기존 tile/atlas byte budget 보존. 실제 Qt transparent raster/unsupported retry/entry eviction 및 동일 blank packet 회귀 2개. 실제 처리 시간·RTX 성능 미측정, CI 필요.
  - 최종 HEAD `de9a9b9` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46234274230) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46234274270) 1/1. Copilot quota 부족.
- [x] [#318](https://github.com/tharu8813/Music-Motion-Studio/pull/318) CI 11/11, main `d6b545a`: Native same-frame pixel identity hashing: 동일 frame 내 정확히 같은 built-in immutable bytes 객체의 SHA-256 재사용, stream geometry/metadata/reuse flags/wire payload 및 receiver 검증 유지. v1/v2/v3·parallel hashing 회귀, per-layer identity metric에 same-frame subset 별도 기록. 추가 cross-frame retention 없음, distinct bytes/bytes subclass는 새 동일-frame 최적화 제외. 실제 전송량 감소 아님, 실제 속도 및 RTX 검증 필요.
  - 최종 HEAD `34afc75` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46235042830) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46235042747) 1/1, [exact hash benchmark](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46235042732) 1/1. Copilot quota 부족.
- [x] [#319](https://github.com/tharu8813/Music-Motion-Studio/pull/319) CI 11/11, main `a4e50a7`: Native same-frame LZ4 result reuse: wire payload 필요 후보만 정확히 동일한 immutable bytes 객체별 unique encode, LZ4/raw 결과 재사용. previous-frame reference 제외, stream별 payload/metadata/검증 그대로, 추가 cross-frame retention 없음. attempted_planes 기존 wire-plane 의미 유지, encode_tasks 및 same-frame reuse 별도 계측, alias task time 0. parallel/solid/noise/previous interleave 및 독립 decode·SHA·wire equality 회귀. 전송량 변화 없음, 실제 RTX 처리량 미측정, CI 필요.
  - 최종 HEAD `18b2c4f` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46235787228) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46235787203) 1/1, [exact hash benchmark](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46235787239) 1/1. Copilot quota 부족.
- [x] [#320](https://github.com/tharu8813/Music-Motion-Studio/pull/320) CI 12/12, main `d463de9`: Native receiver LZ4 frame-local scratch: compressed plane별 임시 Vec 할당 대신 frame 내 단일 Vec resize/reuse (pipe/shared mapping 공통). encoded_size 기존 검증 후 exact read 및 full decode/독립 SHA 유지, frame 간 보관 없음. multi-layer grow/shrink/forged SHA/truncation serial·parallel 회귀. 복사 자체 제거 아님, 할당 횟수 감소 후보; CPU benchmark 및 실제 RTX 검증 필요.
  - 최종 HEAD `441f6ef` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46236529861) 9/9, [Rust GPU compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46236529859) 2/2, [installer acceptance](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46236529865) 1/1. Copilot quota 부족.
- [x] [#321](https://github.com/tharu8813/Music-Motion-Studio/pull/321) CI 12/12, main `2eed6cc`: Native shared-mapping LZ4 direct decode: v3 shared input에서 검증된 encoded length만큼 read-only slice 분리, scratch 복사 없이 decompress_into owned BGRA. 공통 header/metadata/length/SHA/previous-frame 검증, trailing byte 검사 및 ACK 수명 유지; inline/pipe v3는 기존 scratch, v1/v2 변경 없음. serial/parallel raw/LZ4/previous parity, truncation/forged/short decode/remainder 회귀. 전체 zero-copy 아님, 실제 RTX 및 속도 계측 필요.
  - 최종 HEAD `b2b25c6` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46237627822) 9/9, [Rust GPU compositor](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46237627715) 2/2, [installer acceptance](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46237627714) 1/1. Copilot quota 부족.
- [x] [#322](https://github.com/tharu8813/Music-Motion-Studio/pull/322) CI 12/12, main `5c37910`: Native receiver direct slice ABBA: 실제 parser 기존 scratch vs direct slice, 두 방식 모두 output recycle, 1080p/4K × raw/LZ4/previous/mixed 8 cases, 8-frame × 8 samples/method, alternating ABBA/BAAB. exact pixel/digest/ownership parity 측정 외 검증, 압축 입력 복사 제거 bytes와 median/raw samples JSON CI artifact. solid-color 단일 base CPU in-memory 실험, 실제 shared mapping/IPC/Qt/GPU/NVENC throughput 아님. 속도 threshold 강제하지 않고 결과 검토. Windows CI 필요.
  - 최종 HEAD `b7c92ea` [Windows deployment](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46238508260) 9/9, [Rust GPU compositor/ABBA](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46238508293) 2/2, [installer acceptance attempt 2](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46238508258) 1/1 (초기 취소 후 재실행). Copilot quota 부족.
  - CPU median ms (scratch → slice): 1080p raw 45.6462→45.8038, LZ4 69.9885→70.01725, previous 6.7211→6.67485, mixed 44.96235→45.05905; 4K raw 182.36125→182.45365, LZ4 280.3461→280.4002, previous 26.55345→26.63365, mixed 180.0414→179.63725. 8/8 pixel/digest/ownership parity. 4K LZ4 910861 compressed input bytes/sample 복사 생략. 변화 절댓값 0.69% 미만: 유의미한 속도 개선 근거 없음. 실제 RTX 및 전체 프로젝트 검증은 미완료, 추가 미세 최적화보다 Phase 5 우선.
- [ ] Qt 가사·텍스트 raster/state 비용, 안전한 glyph/레이어 캐시, 해시·전송 비용, static layer 재사용을 우선 계측한다. 캐시 정확성·메모리 한도를 보존한다.
- [ ] 장기 GPU 텍스트 렌더링은 CPU 병목 및 지원 기능의 근거가 있을 때 별도 후보로 개발한다. 검증되지 않은 GPU 효과로 기존 구현을 대체하지 않는다.
- [ ] FFmpeg/Rust GPU의 실제 전체 프로젝트 출력, 준비/인코딩 중 취소, 실패·재시도, 출력 파일 충돌·임시 파일·프로세스 정리를 검증한다.
- [ ] 프레임 수·PTS·디코딩된 영상 및 PCM 오디오, 시각적 효과·Z 순서·글꼴·가사·파티클·동적 영상 누락 여부를 비교한다.

기존 alpha trim 실험은 전송량 22.61% 감소에도 wall time 15.68% 증가하여 자동 모드 승격을 거부했다. [판정 기록](architecture/2026-11-14-p1-abba-verdicts.md), [측정 원본 설명](architecture/2026-11-14-alpha-trim-abba.md), [프레임 전송 계약](NATIVE_FRAME_TRANSPORT.md)을 보존한다.

완료 조건: 화질/시간축 동등성과 성능 개선을 별도 판정하고, 실제 RTX 환경 및 두 엔진의 내보내기/취소 검수 성공. 속도 개선이 입증되지 않은 후보는 기본값으로 승격하지 않는다.

### Phase 5 / P1: AI 가사 번역 안정화

- [x] [#323](https://github.com/tharu8813/Music-Motion-Studio/pull/323) CI 9/9, main `8f8af14`: Local LLM discovery scope: provider별 1개 목록을 endpoint/credential fingerprint와 결합, endpoint/key 변경 즉시 이전 목록/connection 폐기, 선택 의도는 보존하되 새 서버에 없으면 자동 대체하지 않음. 재조회·관리자 결과 동일 경계. Ollama endpoint/LM Studio key 변경 Qt 회귀 2개, 실제 서버 검증 별도. Windows CI 필요.
  - 초기 HEAD `75c72e1` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46246243875): 기존 manager-close 테스트가 endpoint 변경 후 이전 connection tuple 보존을 기대해 실패 (빌드 성공, 7/9 jobs). 즉시 무효화 계약에 맞게 기존 테스트를 강화하고 새 서버 조회 후 이전 관리자 종료가 최신 목록/연결을 덮어쓰지 않는 회귀를 추가. 제품 코드 무효화 동작은 유지, 재검증 필요.

  - 최종 HEAD `a53cab2` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46247071529) 9/9. Copilot quota 부족.
- [x] [#324](https://github.com/tharu8813/Music-Motion-Studio/pull/324) CI 9/9, main `2cbb32d`: Local LLM failed/cancelled discovery: 현재 connection의 실패/취소 시 cache 및 combo 비우고 선택 의도 보존, 실패 proof false/취소 unknown, stale request 무시 유지. 관리자 실패/취소 종료도 부모 목록 무효화, 재조회 시 정확한 preferred ID만 복원. 실패 readiness 표시 보존. workspace 2개 및 manager 기존 회귀 강화. 실제 서버 검증 및 Windows CI 필요.
  - 최종 HEAD `c2e9361` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46247867076) 9/9. Copilot quota 부족.
- [x] [#325](https://github.com/tharu8813/Music-Motion-Studio/pull/325) CI 9/9, main `4465a80`: Local LLM manager delete/refresh selection: 삭제 요청 후 새 설치 목록에서 대상 부재를 확인해야 삭제 완료 표시, 남아 있으면 미확인 표시. manager 내 missing/deleted preference 유지하여 반복 refresh의 임의 첫 행 선택 방지, 동일 모델 재설치 시 해당 행만 복원(Use 명시적 적용 유지). Qt 회귀 2개 추가 및 기존 2개 강화. 실제 서버·Windows CI 필요.
  - 최종 HEAD `31d34d6` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46248670674) 9/9. Copilot quota 부족.
- [x] [#326](https://github.com/tharu8813/Music-Motion-Studio/pull/326) CI 9/9, main `04ed3c2`: NMT atomic runtime switch: 모델 전환 시 기존 runtime 해제, SentencePiece/CT2 둘 다 로드 및 취소 확인 후 함께 publish. native RuntimeError/ValueError/OSError/ImportError는 runtime invalidate, 다음 retry에서 새로 로드. 언어 방향 검사와 동일 정상 모델 재사용 유지. A→B 실패→A 복귀, native load 취소, inference 실패 재시도 mock 회귀 3개. 실제 모델 파일 무결성/실제 NMT 실행 검증 별도, Windows CI 필요.
  - 최종 HEAD `d8e1a3f` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46249473210) 9/9. Copilot quota 부족.
- [x] [#327](https://github.com/tharu8813/Music-Motion-Studio/pull/327) CI 9/9, main `5ea4f49`: NMT structural model validation and non-destructive reimport: 필수 파일 regular/nonempty, model directory 및 필수 파일 symlink/reparse 거부, metadata/vocabulary 검사. 정상 기존 설치 idempotent 유지, 구조적 손상 기존 슬롯 보존 및 동일 archive lock 아래 최대 1개 `-recovered` 신규 ID에 atomic publish, 복구본도 손상 시 실패·보존. 접근 권한 오류는 임의 복구하지 않음. empty required files/archive/reimport 회귀 3개. 파일 전체 checksum·native 실행 검증 아님, 실제 모델 및 Windows CI 필요.
- [ ] #238/#239 처리 후 Ollama/LM Studio/NMT의 모델 설치·삭제·선택·언어 방향·서버 재연결을 검증한다. 다른 모델을 성공으로 오인하거나 임의 선택하지 않는다.
  - #327 최종 HEAD `0900e87` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46250252643) 9/9. Copilot quota 부족.
- [x] [#328](https://github.com/tharu8813/Music-Motion-Studio/pull/328) CI 9/9, main `1dee13e`: Selective retranslation exact-repeat references: 선택되지 않은 기존 승인/편집 번역을 exact source별 read-only reference로 제공, 동일 요청 완료 행 우선/없으면 가까운 기존 행(동률 앞쪽) 참고, 뒤쪽 후렴도 가능. 기존 reference char budget 유지, 선택 행/빈 원문 제외, malformed ID 무시. 기존 번역으로 canonical 강제하지 않음; quality retry에는 대상 subset reference만. mock 2개, 실제 번역 품질 평가 및 Windows CI 필요.
  - 최종 HEAD `add65d6` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46251140532) 9/9. Copilot quota 부족.
- [x] [#329](https://github.com/tharu8813/Music-Motion-Studio/pull/329) CI 9/9, main `4ec16cc`: Local LLM split retry context: 성공 leaf의 검증된 번역만 batch-local 임시 history/exact references에 추가, 기존 canonical refrain 결과와 동일한 참고 문구 사용. 다음 leaf에 기존 memory budget 내 전달; 완료 이벤트/진행률/확정 history는 flush 시점 유지, 취소/부분 실패 처리 유지. plan fallback 및 quality subset은 현재 target만 song context에서 제외. 중첩 split·후렴·중복 완료 방지 및 fallback mock 회귀 2개. 실제 모델 품질 평가·Windows CI 필요.
  - 최종 HEAD `c141e0a` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46251972473) 9/9. Copilot quota 부족.
- [x] [#330](https://github.com/tharu8813/Music-Motion-Studio/pull/330) CI 9/9, main `cfbbcd7`: Hip-hop contextual slang/wordplay: 두 단계 prompt에 문맥별 어의, 속어/욕설 강도, 인용 화자와 말투, 중의성·불확실성 및 의미 우선 지침 추가. 기존 <1100/<2000 문자 budget 및 JSON/ID/line break contract 유지 (실제 858/1713자). original QA 8→11 cases (polysemy, register, wordplay); human-review rubric 및 기존 report schema 유지, 자동 의미 정확도 점수 없음. 오프라인 prompt/report 회귀 2개, 실제 Ollama/LM Studio 비교 평가 및 Windows CI 필요.
- [ ] 2단계 번역의 문맥 유지·반복 가사·힙합/슬랭·중의적 표현을 고정 평가 fixture에서 비교한다. 기존 승인 번역을 임의 덮어쓰지 않는다.
  - #330 최종 HEAD `d75b08a` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46252810842) 9/9. Copilot quota 부족.
- [x] [#331](https://github.com/tharu8813/Music-Motion-Studio/pull/331) CI 9/9, main `527d16b`: Generation limit retry propagation: format/quality correction 중 명시적 output limit 오류 subtype 유지, local-only split/단일 행 3072→6144 1회 확대 기존 정책 재사용. terminal limit에 추가 retry 이벤트 없음. split 실패 시 이전 검증 후보 partial 보존 후 기존 quality gate 적용. 취소/클라우드 요청 재시도 정책 유지. mock 회귀 3개 (format→limit→split, quality→limit→6144, partial 보존 및 bounded exhaustion). 실제 모델·Windows CI 필요.
  - 최종 HEAD `4f8db01` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46253582581) 9/9. 기존 main 병합 확인.
- [x] [#332](https://github.com/tharu8813/Music-Motion-Studio/pull/332) CI 9/9, main `83874dc`: Translation terminal cancellation priority: provider TranslationCancelled도 worker cancellation flag로 통일. UI 취소 후 늦은 network/worker error가 도착해도 기존 draft snapshot 복원, 부분 결과/failed 상태 적용하지 않음. 취소 아닌 정상 오류의 기존 부분 복구 유지. Qt 회귀 2개 (cancel→late error, provider-origin cancel), 실제 서버 및 Windows CI 필요.
  - 최종 HEAD `897ad66` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46263694667) 9/9. Copilot quota 부족.
- [x] [#333](https://github.com/tharu8813/Music-Motion-Studio/pull/333) CI 9/9, main `87d2269`: Selected cue length preflight: prepare에서 selected IDs 검증 후 선택 대상만 4000자 hard cap 적용, 전체 번역은 기존 cap 유지. UI preflight와 service 동일 계약. 선택 제외 긴 원문은 bounded song analysis/context 정책 유지; local 1200자 soft batch 초과~4000자 단일 cue는 원문/ID/타이밍 변경 없이 단독 요청하는 기존 동작 회귀 검증. service mock 2개, Qt 1개. 실제 모델 context/token 한도 검증 및 Windows CI 필요.
- [ ] 출력 잘림/finish_reason, 잘못된 번역 불필요 응답, 긴 입력, 제한된 재시도·취소·부분 성공·네트워크 복구를 검증한다.
  - #333 최종 HEAD `856beef` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46267081681) 9/9. Copilot quota 부족.
- [x] [#334](https://github.com/tharu8813/Music-Motion-Studio/pull/334) CI 9/9, main `ae19820`: Credential diagnostic boundary: request_json의 기존 HTTP body 비노출/redirect 차단, DPAPI user-bound 저장, safe_config의 key/endpoint/instructions 제외 확인. local LLM raw diagnostics에서 현재 literal API key 표시 전 제거, provider 임의 finish reason 및 pull error body 출력 제거, Ollama/LM Studio download status의 현재 literal key 제거. mock 회귀 3개. 알려지지 않은 secret/인코딩 변형·정상 번역/plan 응답 및 crash dump 전체 비노출 보장은 아님; DPAPI 실패/clear 저장 및 실제 Windows 검증 추가 필요.
  - 최종 HEAD `c3b337a` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46267936892) 9/9. Copilot quota 부족.
- [x] [#335](https://github.com/tharu8813/Music-Motion-Studio/pull/335) CI 9/9, main `745334f`: Credential clear verification: QSettings sync/status/contains 확인, 실패 시 process-local pending tombstone으로 재로드 차단, 재시도 가능 UI 및 실제 삭제 미확인 안내. signout/refresh 동일 lock, remote revoke 불확실성 보수적 표시. 기존 DPAPI 형식 변경 없음. mock 회귀 2개. 프로세스 재시작/다른 프로세스에서 실패한 삭제 방지 보장 아님, QSettings 권한 복구 및 실제 Windows/서버 검증 필요.
  - 최종 HEAD `fdeb80b` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46268878861) 9/9. Copilot quota 부족.
- [x] [#336](https://github.com/tharu8813/Music-Motion-Studio/pull/336) CI 9/9, main `45f41c4`: NMT missing model preference: 반복 refresh/언어 변경/설정 저장·재오픈에서 미설치 ID 선택 의도 유지; 실제 config는 일치하는 설치 모델만 사용, 명시적 모델 선택/설치 시 변경. 최초 선택 의도 없는 setup 기본값 유지. Qt 기존 회귀 2개 강화 및 신규 1개. 실제 모델 및 Windows CI 필요.
  - 최종 HEAD `37cc4bc` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46269796513) 9/9. Copilot quota 부족.
- [x] [#337](https://github.com/tharu8813/Music-Motion-Studio/pull/337) CI 9/9, main `4d61037`: Local LLM parent preference persistence: 저장 시 실제 combo ID가 없더라도 현재 pending preference 유지, 관리자 삭제/닫기에서 saved model ID 제거하지 않음. 실행 config는 실제 선택만 사용. 미저장 선택→endpoint 무효화→provider 전환/재오픈 및 삭제→재오픈/명시적 교체 Qt 회귀 2개. 실제 서버/Windows CI 필요.
  - #337 초기 HEAD `9944a1c` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46270669510) 7/9: build 및 5개 Python 그룹 성공, main-window-2의 기존 preview restore test에서 fit_artboard 0회 (230ms 예약 / 250ms 고정 대기), gate 실패. 타이머 지연 가능성에 대응해 fit mode를 명시하고 최대 5초 동안 scheduled refit 호출·sidebar transition·pending flag 완료를 기다림. refit 1회 및 실제 fit 호출, 기존 splitter/편집 상태 assertion 유지. 제품/LLM 코드 변경 없음; 새 HEAD CI로 재검증 필요.
  - 최종 HEAD `1a08908` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46271716512) 9/9. Copilot quota 부족.
- [ ] 기존 Windows DPAPI 저장 경계, API 인증 정보 및 크래시/로그 비밀 정보 노출 여부를 검사한다.

#### Phase 5 통합 검수 체크포인트 (2026-11-29)
- #323~#337 구현 변경 및 최종 HEAD Windows CI 각각 9/9 확인. 모의 응답·Qt 회귀와 실제 모델 품질/실행 검증을 구분한다.
- [x] NMT missing preference 보완 PR CI 확인 (#336).
- [x] Local LLM 부모 설정의 missing preference 저장/재오픈 및 관리자 삭제 후 동작 보완 PR CI 확인 (#337).
- [ ] 실제 Windows Ollama/LM Studio 설치·서버 변경·삭제·재설치 및 NMT 모델 파일/실행/언어 방향 검증. 임의 모델 선택 없는지 확인.
- [ ] 동일 모델/동일 11개 original fixture로 baseline/candidate `scripts/benchmark_lyrics_translation.py` 실행, 모델 버전/실행 조건 및 보고서 보존, 사람 검토로 의미·슬랭·말투·중의성 비교. 구조 flag는 의미 정확도 점수가 아님.
- [ ] 긴 입력/출력 한도/취소/네트워크 장애/부분 결과 보존 실제 환경 점검. DPAPI 권한 실패와 앱 재시작, 원격 로그아웃 확인, 알려진 secret의 진단/저장 경계 및 crash dump 정책 검토.
- Phase 6 작업을 병행할 수 있으나 Phase 5의 실제 환경 완료 조건은 검증 전 닫지 않는다.

완료 조건: 모델 선택·설치 상태와 실제 결과 일치, 취소/실패 시 기존 번역 보존, 로컬/클라우드 모드 회귀 및 평가 결과 기록. 단일 모델 출력만으로 번역 품질 향상을 단정하지 않는다.

### Phase 6 / P1: 코드 책임 분리

기준 파일 크기(십진 KB): main_window 270.3, export_preview_dialog 216.0, source_inspector 140.4, ffmpeg_renderer 118.0, export_controller 111.0, source_item 104.2, canvas_snapshot 100.8. 크기는 우선 조사 지표이지 버그/성능 자체의 증거가 아니다.

- [x] [#338](https://github.com/tharu8813/Music-Motion-Studio/pull/338) CI 9/9, main `4fa691e`: Canvas fit controller extraction: main_window의 pending 상태·single-shot timer·window state 전환 판정·project dirty 보호 refit 책임을 QObject controller로 이동. 기존 MainWindow 진입점과 100/230/50ms 호출 지연, manual zoom, minimized/preview guard 유지. 기존 Qt 회귀의 controller 참조 업데이트, coalescing/defer/ownership 및 manual zoom/dirty 회귀 2개 추가. 실제 화면 동작·Windows CI 필요.
  - 최종 HEAD `df3bb1f` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46272624752) 9/9. Copilot quota 부족.
- [x] [#339](https://github.com/tharu8813/Music-Motion-Studio/pull/339) CI 9/9, main `cf0209e`: Background AutoMix UI coordinator: MainWindow의 500ms playlist debounce, 600ms delayed activity, analysis start policy, 진행률 표시 및 preview pause/resume/shutdown을 window-owned QObject controller로 이동. 기존 analysis worker/cache, manual track analysis, FFmpeg fallback/provider/structure 정책 유지. 기존 preview/status 회귀 참조 변경 및 timer ownership/preview/shutdown 회귀 1개 추가. 실제 playback 검증 필요.
  - 최종 HEAD `f14131e` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46273660076) 9/9. Copilot quota 부족.
- [x] [#340](https://github.com/tharu8813/Music-Motion-Studio/pull/340) CI 9/9, main `9873813`: 취소된 AutoMix worker의 중복 종료 신호 차단 및 교체 요청의 진행 상태 보호. 회귀 2개 추가. [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46274212479) 9/9. Copilot quota 부족. 실제 playback 검증 필요.
- [x] [#341](https://github.com/tharu8813/Music-Motion-Studio/pull/341) CI 9/9, main `49c57d3`: Manual track analysis coordinator: 곡 분석 요청·독립 worker 소유권·진행률/오류/완료 표시·TrackDetailsDialog 연결 및 shutdown을 window-owned QObject로 이동. 기존 캐시 공유·FFmpeg fallback·수동 분석 정책 유지. 기존 상세창 회귀 갱신 및 교체/진행/오류 회귀 1개 추가. 실제 playback 검증 필요.
  - 최종 HEAD `80431b1` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46275099596) 9/9. Copilot quota 부족.
- [x] [#342](https://github.com/tharu8813/Music-Motion-Studio/pull/342) CI 9/9, main `ba93bc9`: Preview mix coordinator: PreviewController의 non-blocking audio preparation·worker/temp directory handoff·status activity를 별도 coordinator로 이동. 기존 progressive/final mix, gapless, playhead hot-swap 및 fallback 정책 유지. 종료/재진입 시 이전 mix의 늦은 콜백을 무효화하고 회귀 1개 추가. 실제 playback 검증 필요.
  - 최종 HEAD `4da25cf` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46275927497) 9/9. Copilot quota 부족.
- [x] [#343](https://github.com/tharu8813/Music-Motion-Studio/pull/343) Windows 9/9 및 Rust 1/1, main `3407855`: 소스 디버깅 시작 시 누락 GPU worker 자동 release build 및 결과 확인. 실제 F5 확인 필요.
- [x] [#344](https://github.com/tharu8813/Music-Motion-Studio/pull/344) CI 9/9, main `5b529f0`: Update download coordinator: 업데이트 확인·릴리즈 선택·검증 다운로드·진행률 및 worker 소유권을 QObject로 이동. 설치 승인·복구 및 종료 정책 유지. finished 전달 전 중복 요청 방지와 기존 회귀 갱신 및 worker lifecycle 회귀 1개 추가. 실제 Windows 업데이트 검증 필요.
  - 초기 CI에서 프로젝트 없는 자동 업데이트 진입점 회귀 실패, 기존 MainWindow 진입점 복원 및 회귀 추가. 최종 HEAD `c759c97` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46278467165) 9/9. Copilot quota 부족.
- [x] [#345](https://github.com/tharu8813/Music-Motion-Studio/pull/345) CI 10/10, main `e81b232`: FFmpeg management coordinator: catalog·설치/업데이트/재설치/삭제 UI orchestration 및 worker 소유권 분리. checksum 검증·권장 버전/사용자 동의·설정 저장 계약 유지. 중복 worker 생성 및 중첩 이벤트 처리 방지, 기존 테스트 갱신 및 catalog lifecycle 회귀 추가. 실제 설치 검증 필요.
  - 최종 HEAD `85821c1` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46282142903) 9/9 및 [Native GPU smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46282142803) 1/1. Copilot quota 부족.
- [x] [#346](https://github.com/tharu8813/Music-Motion-Studio/pull/346) CI 10/10, main `dc39cca`: Export terminal coordinator: 완료/실패/취소 표시·독립 cleanup·작업자 해제·완료 후 재실행/종료를 분리. 기존 orchestrator 진입점과 렌더 엔진/준비 계약 유지. 지연 release의 worker identity guard 및 회귀 추가. 실제 export 검증 필요.
  - 최종 HEAD `f8adc26` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46283037333) 9/9, [Native GPU smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46283037294) 1/1. Copilot quota 부족.
- [x] [#347](https://github.com/tharu8813/Music-Motion-Studio/pull/347) CI 9/9, main `20b3a5c`: Inspector mixed-property presentation: 다중 선택 공통 속성 가시성·widget binding·mixed 표시/복원 책임을 별도 helper로 이동. 기존 SourceInspector 진입점·SelectionPropertyBinding 및 모델 변경/잠금 계약 유지. mixed→single 전환 시 모델 무변경 회귀 추가. 실제 UI 검증 필요.
  - 최종 HEAD `c76a25e` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46283883270) 9/9. Copilot quota 부족.
- [x] [#348](https://github.com/tharu8813/Music-Motion-Studio/pull/348) CI 11/11, main `6d792c1`: Shared track-edge timing: 일반 곡 intro/outro 제한 및 preview phase 계산을 Qt 없는 공통 animation 모듈로 분리. 기존 preview cache·export sampling·mix handover 및 가사 상태 계약 유지. 단곡/짧은 곡/경계/disabled style 회귀 추가. 실제 playback/export 검증 필요.
  - 최종 HEAD `df3f916` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46284726134) 9/9, [Native GPU smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46284726137) 1/1, [Preview soak](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46284726162) 1/1(CPU/mock GL). Copilot quota 부족.
- [x] [#349](https://github.com/tharu8813/Music-Motion-Studio/pull/349) CI 9/9, main `933efa9`: Phase 6 boundary audit: 기존 AST 아키텍처 회귀에 preview mix/export terminal/Inspector helper의 runtime owner 역방향 import 금지, track_edges의 Qt/app runtime import 금지, MainWindow의 분리된 update/FFmpeg/manual analysis 직접 state 재도입 방지 추가. 실환경 검증 미완료.
  - 최종 HEAD `f6aaf25` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46285615449) 9/9. Copilot quota 부족.
- [ ] 기존 controller/service 경계를 활용해 미리보기 오디오 준비·작업자 관리·프로젝트/UI adapter·내보내기 세션을 작은 단위로 분리한다.
- [ ] 시간축·가사 상태·animation 계산 등 순수 도메인 책임을 UI와 분리한다. 저장 스키마·공개 계약·동작을 유지한다.
- [ ] Qt 객체/스레드 소유권, signal 연결·해제, 작업 취소 및 오류 처리의 중복을 줄인다.
- [ ] 기존 테스트와 의존성 검사를 활용하고 각 작은 PR에서 동작 등가성을 확인한다. 대형 일괄 리라이트/불필요한 추상화를 피한다.

#### Phase 6 구조 점검 (main `6d792c1`, 2026-11-30 KST)

기준값은 위 Phase 6 시작 시 기록된 반올림 값이며 현재값은 해당 SHA에서 읽은 UTF-8 소스 바이트(십진 KB, 소수 첫째 자리 반올림)이다. 모듈 이동 전후의 개별 파일 크기 비교이며 전체 프로젝트 LOC 감소나 실행 성능 개선을 뜻하지 않는다.

| 파일 | 기준 KB | 현재 KB |
| --- | ---: | ---: |
| main_window | 270.3 | 236.8 |
| export_preview_dialog | 216.0 | 216.8 |
| source_inspector | 140.4 | 133.3 |
| ffmpeg_renderer | 118.0 | 118.3 |
| export_controller | 111.0 | 108.7 |
| source_item | 104.2 | 107.7 |
| canvas_snapshot | 100.8 | 100.8 |

- 확인 범위: 위 7개 파일과 신규 분리 모듈 9개의 소스/직접 import를 검토했다. 새 모듈의 MainWindow/ExportOrchestrator/SourceInspector 타입 참조는 TYPE_CHECKING 아래에 있다. 동적 import 또는 전체 전이 그래프의 부재를 증명한 것은 아니다.
- 유지할 책임: MainWindow의 설치 승인/복구 및 종료 정책, 렌더 준비/실행, 미리보기 UI, 모델 변경/저장 형식. 큰 파일이 남아 있다는 이유만으로 추가 추상화를 만들지 않는다.
- 자동 검증: #338~#348의 개별 CI 및 회귀 근거는 위에 기록했다. 새 아키텍처 회귀는 이번 PR의 CI에서 확인한다.
- 미완료: 실제 Windows F5/설치·재설치·업데이트/복구, RTX 실기기 playback 및 FFmpeg/Rust GPU 출력·취소, UI 다중 선택 직접 검수. 전체 동작 등가성이나 모든 UI/domain 결합 제거는 선언하지 않는다. Phase 5/8 실환경 게이트는 계속 열린 상태로 유지한다.

### Phase 7 / P2: UI/UX 완성도

- [x] [#350](https://github.com/tharu8813/Music-Motion-Studio/pull/350) CI 10/10, main `e37d9ce`: GPU export recovery guidance: 기존 사전 검사/FFmpeg 전환을 유지하고 누락 native EXE 안내를 소스 실행(F5 자동 빌드/Cargo 오류)과 설치본(유지 관리 무결성 검사/강제 재설치)으로 구분한다. hardware preflight 안내에 드라이버/인코더 사용/출력 설정 점검 추가. 한영 4개 환경 조합 회귀 및 기존 hardware fallback 회귀 갱신. 실제 화면 검증 필요.
  - 최종 HEAD `3b3e07c` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46286482393) 9/9, [Native GPU smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46286482400) 1/1. Copilot quota 부족.
- [x] [#351](https://github.com/tharu8813/Music-Motion-Studio/pull/351) CI 10/10, main `9535217`: Native export dimension preflight hint: 기존 native project dimension 검사(짝수, width 64~3840 / height 64~2160)를 순수 helper로 공유하고 내보내기 설정에서 즉시 경고. 해상도/엔진/출력 종류 변경 시 갱신, 한영, 사용자 선택 및 기존 authoritative preflight/fallback 유지. 하드웨어 probe 없음. 경계 및 UI 회귀 2개 추가. 실제 화면 검증 필요.
  - 최종 HEAD `17d6256` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46287402544) 9/9, [Native GPU smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46287402519) 1/1. Copilot quota 부족.
- [x] [#352](https://github.com/tharu8813/Music-Motion-Studio/pull/352) CI 10/10, main `f3d639a`: Preview telemetry clarity: 미측정/일시정지/탐색 FPS와 실제 0 FPS 구분, 신규 장면 FPS와 화면 목표 설명, 오디오 준비/탐색 상태 모니터 표시, 캔버스 원본 대비 배율과 adaptive factor 구분. 기존 500ms 측정·adaptive 정책·출력 품질 유지. 상태 회귀 추가. 실제 화면 검증 필요.
  - 최종 HEAD `3e65934` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46288301639) 9/9, [Preview soak](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46288301694) 1/1(CPU/mock GL). Copilot quota 부족.
- [x] [#353](https://github.com/tharu8813/Music-Motion-Studio/pull/353) CI 9/9, main `4ad943f`: Inspector property search: 현재 선택의 visible row만 label/field key/category로 검색, 결과 선택 및 Enter로 기존 tab/section 이동·스크롤. 검색으로 모델 값/가시성/잠금 변경 없음. 다중 선택·숨겨진 종속 속성·검색 초기화 회귀 추가. 실제 화면 검증 필요.
  - 최종 HEAD `fd409f3` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46289245502) 9/9. Copilot quota 부족.
- [x] [#354](https://github.com/tharu8813/Music-Motion-Studio/pull/354) CI 9/9, main `7826319`: LRC timing warnings: LRC 저장 정밀도(0.01초) 중복 및 직전 기록 줄보다 빠른 시간의 행에 경고 아이콘/tooltip 및 요약 표시. 편집/검토 단계에서 안내, 저장 정렬/중복 유지 및 TTML 보호 계약 유지. 재생 tick에서 전체 검사하지 않음. 수정 후 경고 해제 회귀 추가. 실제 화면 검증 필요.
  - 최종 HEAD `8ffc0b7` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46290110430) 9/9. Copilot quota 부족.
- [x] [#355](https://github.com/tharu8813/Music-Motion-Studio/pull/355) CI 9/9, main `b91f108`: Recent/recovery status: 단일 확인창과 다중 복구 목록에서 snapshot 제목/시각/편집 상태/원본 경로 및 원본 누락·접근 불가 안내 공유. 최근 프로젝트 metadata 읽기 실패를 표시하되 기존 열기/부분 복구 경로 유지. 무확인 startup/update 복구, snapshot 소유권·base revision·파일 삭제 정책 변경 없음. 회귀 추가. 실제 화면 검증 필요.
  - 최종 HEAD `f2edbd0` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46291094873) 9/9. Copilot quota 부족.
- [x] [#356](https://github.com/tharu8813/Music-Motion-Studio/pull/356) CI 9/9, main `948b9c4`: Lyrics keyboard focus safety: LRC 편집기 단축키와 keyPress fallback에 동일 editor ancestry 판정 적용, 숫자/콤보/텍스트 입력 보호, slider focus 방향키 유지, preview 및 timing 단계 외 Undo fallback 차단. 기존 timeline 기록/재생 단축키 유지. 회귀 추가. 실제 키보드 조작 검증 필요.
  - 최종 HEAD `3573ab5` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46292010776) 9/9. Copilot quota 부족.
- [x] [#357](https://github.com/tharu8813/Music-Motion-Studio/pull/357) CI 10/10, main `eb3337c`: Performance monitor localization: preview runtime 한영 전환에 overlay/설정창의 제목·항목·탭·프리셋·설명 및 상태값 갱신. 설정창 재생성 없이 샘플/속도 baseline/선택/외형 보존. 한영 왕복 회귀 추가. 외부 언어팩 전수 검증 및 실제 화면은 별도. 실제 화면 검증 필요.
  - 최종 HEAD `2ab2565` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46292866615) 9/9, [Preview soak](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46292866638) 1/1(CPU/mock GL). Copilot quota 부족.
- [x] [#358](https://github.com/tharu8813/Music-Motion-Studio/pull/358) CI 9/9, main `08c14f2`: Phase 7 targeted UI audit: 기존 캡처 도구에 `--phase7-only` 추가, 합성 데이터로 한영 12개 변경 상태 캡처 및 오류/누락 실패 처리. [검수 절차](STUDIO_DESIGN.md) 갱신, manifest 회귀 추가. 실제 캡처 실행 및 이미지 검수 미완료. 전체 Phase 7 수용 검수는 실제 Windows 환경에서 계속 진행.
  - 최종 HEAD `0c19fdf` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46293817538) 9/9. Copilot quota 부족.

- [ ] 기존 기능과 실제 화면을 먼저 확인하여 중복 구현을 피한다.
- [ ] 속성 검색·최근 설정·기본값 복원·다중 소스 편집, 가사 타이밍 경고·중첩 표시·원본/번역 비교·구간 반복 재생의 필요성을 검토한다.
- [ ] 미리보기 준비 단계·실제 품질/프레임 정보, 내보내기 사전 검사·단계별 진행·해결 가능한 오류 안내를 개선한다.
- [ ] 복구 선택, 최근 프로젝트 상태, 미사용 콘텐츠/저장 공간 안내, 한국어·영어 현지화 및 키보드 접근성을 검토한다.

완료 조건: 사용 흐름별 실제 화면 검증과 기존 프로젝트/프리셋 호환성 유지. UI 구조 및 애니메이션 변경은 렌더링 시간축과 독립한다.

### Phase 8 / 배포 게이트 (P0, 모든 단계에 적용)

- [x] [#359](https://github.com/tharu8813/Music-Motion-Studio/pull/359) CI 10/10, main `d2d39fc`: Installer payload/preservation acceptance: 기존 real Inno clean/reinstall 및 SHA-256 pinned 1.4.0.1 upgrade 검사 강화. user marker SHA-256으로 재설치/업그레이드/제거 후 내용 보존, `_internal` stale marker 제거, upgrade ProgID 및 제거 후 open command cleanup 검증. installer 본체/공개 버전 pin 변경 없음. 정적 계약 및 실제 installer CI 성공. 소비자 Windows 11 및 실제 사용자 프로젝트 검수 별도.
  - 최종 HEAD `991efc3` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46294730572) 9/9, [installer acceptance](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46294730658) 1/1. Copilot quota 부족.
- [x] [#360](https://github.com/tharu8813/Music-Motion-Studio/pull/360) CI 9/9, main `1b8cc37`: Update download cancellation/preservation: 취소를 시작 전·read 전후·검증 후 publish 직전 확인, 다운로드별 UUID 임시 파일 및 finally 정리, 크기/SHA-256 실패·EOF 취소·progress 취소 시 기존 Setup과 다른 임시 파일 보존 회귀. 기존 release 검증/설치 handoff/복구 정책 유지. publish 이후 취소 및 실제 UAC/네트워크 검수 별도. Windows CI 성공.
  - 최종 HEAD `acdf4e0` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46296044219) 9/9. Copilot quota 부족.
- [x] [#361](https://github.com/tharu8813/Music-Motion-Studio/pull/361) CI 9/9, main `01faa04`: Update prelaunch integrity: download worker의 원본 release 크기/SHA-256을 timer handoff 및 busy retry에 전달, 최종 autosave 이후 Setup 실행 직전 디스크 파일 재검증(최대 750MiB, 1MiB chunk). 실패 시 실행/종료 없이 재다운로드 안내, 복구본 유지. 서비스 및 busy 변경 회귀 추가. 동기 검사 지연, 검사 직후 OS 실행 사이 race/동시 최종 파일 교체 및 실제 UAC 별도 검수. Windows CI 성공.
  - 최종 HEAD `46eae56` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46297001687) 9/9. Copilot quota 부족.
- [x] [#362](https://github.com/tharu8813/Music-Motion-Studio/pull/362) CI 9/9, main `1a90fdb`: Project/preset compatibility: 기존 v1/v2 합성 fixture를 reference-mode ZIP package로 열고 다른 이름 저장/재열기 후 modified_at 제외 비교 및 원본 bytes 보존. user preset v1/누락 version 허용, 명시적 미지원 version 및 malformed source/비정상 canvas 거부, import/list 공통 검증, builder nested copy로 반복 적용 독립화. 저장 전 검증 및 회귀 추가. 실제 공개 버전 사용자 파일 및 시각적 동일성 검수 별도. Windows CI 성공.
  - 최종 HEAD `baec795` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46298015241) 9/9. Copilot quota 부족.
- [x] [#363](https://github.com/tharu8813/Music-Motion-Studio/pull/363) CI 9/9, main `b1ce4e2`: FFmpeg A/V validation: FFmpeg renderer의 ExportPolicy에서 audio stream 필수 검증, video/audio stream duration 제공 시 각각 예상 시간과 비교, 기존 container/FPS/해상도 검사 유지. stream duration 미제공 허용(추정하지 않음), 기존 tolerance 및 advisory 검증 유지. mock 회귀와 실제 합성 MP4/영상-only remux 검사 추가. 출력 publish/취소 정책 변경 없음. Windows CI 성공, 실제 RTX 1080p60 및 청감/화면 검수 별도.
  - 최종 HEAD `0f5e92c` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46299006493) 9/9. Copilot quota 부족.
- [x] [#364](https://github.com/tharu8813/Music-Motion-Studio/pull/364) CI 10/10, main `e9ff426`: Native MP4 final probe integrity: 최종 staging MP4의 ffprobe error-level stderr 및 nonzero exit를 metadata 파싱 전 거부. 양수 finite A/V duration 필수, 잘못된 숫자 overflow를 RenderError로 처리. 짧은 영상의 0/음수 duration, 정상 metadata와 오류 동시 출력, A/V stream 누락/중복 및 staging 정리 회귀 추가. 기존 CFR frame count/PTS/AAC priming/취소 commit point 유지. Windows CI 및 native smoke 성공. 물리 RTX 1080p60 전체 출력/중간 취소 검증 별도.
  - 최종 HEAD `9b757e5` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46300263248) 9/9, [native packet smoke](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46300263273) 1/1. Copilot quota 부족.
- [x] [#365](https://github.com/tharu8813/Music-Motion-Studio/pull/365) CI 11/11, main `0eef9ce`: Distribution full manifest verification: 필수 NumPy/ONNX Runtime .pyd의 manifest coverage 및 활성 spin icon 2종 추가, 파일 glob에 실제 파일만 허용. 기존 필수 모델/리소스 외 manifest에 기록된 모든 shipped 파일의 SHA-256/누락 검사, 위험 상대/절대 경로와 Windows 대소문자 중복 및 root 밖 resolve 차단. unlisted 사용자/설치 추가 파일 허용. release/installer gate만 변경, 앱 Maintenance 검사는 별도. 자체 생성 manifest는 공급망 서명 인증 아님. Windows 배포 및 실제 설치 CI, Rust 분석 CI 성공. 추가 해시 I/O 실측 별도.
  - 최종 HEAD `1d68a00` [Windows CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46301147753) 9/9, [installer acceptance](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46301147762) 1/1, [Rust analysis](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46301147788) 1/1. Copilot quota 부족.
- [x] [#366](https://github.com/tharu8813/Music-Motion-Studio/pull/366) main `1310654`: Release readiness checkpoint: [릴리즈 승인 체크포인트](RELEASE_READINESS.md)에 기준 SHA/PR별 CI 근거, Phase 0–8 미검증 영역, 실제 PC 수용 검사 절차 및 사용자용 변경 안내 추가 초안 정리. [문서 CI](https://github.com/tharu8813/Music-Motion-Studio/actions/runs/46340012853) 2/2 성공, Windows/Python 생략. Copilot quota 부족. 버전/태그/공개 릴리즈 변경 없음. 실측·최종 승인 전 배포 게이트는 열어 둔다.

- [ ] 필수 Windows 빌드/격리 Python/관련 native·Rust·실제 미디어 CI가 최신 HEAD에서 성공. 관련 리뷰와 충돌 검토 완료.
- [ ] 실제 Windows 11 일반 사용자 환경에서 개발 도구 없이 새 설치/이전 공개 버전 업그레이드/제거, .pvsproj 파일 연결, 설정·프리셋·복구 보존을 확인한다.
- [ ] 자동 업데이트 다운로드 SHA-256/크기 검증, 취소·오류·재실행·작업 복구 및 중복 설치를 검증한다. 코드 서명/공급망 인증의 필요성은 별도 평가한다.
- [ ] RTX 실제 PC에서 FFmpeg 및 Rust GPU 1080p60 전체 출력/중간 취소, ffprobe 결과와 음성·화면 검수.
- [ ] 모델 파일·라이선스·무결성·언어/도움말 리소스를 보존한다. [패키징 안내](../PACKAGING.md)와 [릴리즈 노트 원칙](RELEASE_NOTES_GUIDELINES.md)을 따른다.
- [ ] 릴리즈 승인 전 기준 SHA, OS/GPU/드라이버, 입력 조건, 명령, CI/실측 결과, 제한 사항을 남긴다. 자동 CI 성공과 소비자 PC 수용 검수를 구분한다.

## 3. 진행 관리 및 작업 원칙

P0는 사용자 데이터·동작 정확성·배포를 막는 위험 또는 선행 작업, P1은 주요 안정성/성능/유지보수, P2는 편의 및 후속 개선이다. 모든 항목이 확인된 버그라는 뜻은 아니다. 각 작업은 확인된 문제/개선 가설/미검증 요구를 구분한다.

1. 최신 main, 관련 열린 PR·이슈, 정확한 HEAD의 검사 및 리뷰를 확인한다.
2. 하나의 책임 단위로 수정하고 재현 가능한 테스트를 추가한다. 사용자 데이터·인증 정보·미디어를 커밋하지 않는다.
3. CI가 실패·진행·누락이면 원인을 기록하고 병합하지 않는다. 관련 테스트 및 실기기 검증이 필요하면 별도로 남긴다.
4. 완료된 항목은 해당 PR/병합 SHA/검증 링크와 함께 체크한다. 측정 도구 추가나 테스트 작성만으로 실제 성능 개선을 완료 처리하지 않는다.
5. 날짜별 실험 보고서는 중요한 계약·재현 근거만 유지하고, 최신 상태는 이 문서와 추적 이슈에서 관리한다.

관련 문서: [문서 안내](README.md), [설계·측정 이력](architecture/README.md), [전체 리뷰 #136](https://github.com/tharu8813/Music-Motion-Studio/issues/136), [미리보기 #159](https://github.com/tharu8813/Music-Motion-Studio/issues/159).
