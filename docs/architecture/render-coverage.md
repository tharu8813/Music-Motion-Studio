# STEP 2 지원 비교 중간 기록

기준 af59e225에서 시작한 #472. 가상환경에서 `python -m tools.render_inventory`로 재생성한다. Source의 최상위 필드 239개, 등록된 컴포넌트의 원래 필드명, 소스별 JSON 왕복 차이, automatic 프로필의 실제 사전 검사와 레이어 계획, 전환 거부 사유를 출력한다. 중첩 속성의 모든 값 또는 UI 연결을 검사한 결과로 해석하지 않는다.

| 대상 | 기존 경로 | Rust 경로와 확인 범위 |
|---|---|---|
| image, logo, watermark, background, album_cover | Qt Canvas | Canvas 계획 통과. PNG 샘플과 기본 설정 기준. 표지 교체·반응은 추가 확인 |
| text, time, shape, lyrics, track_list, now_playing, progress_bar | Qt Canvas | 일반 텍스트는 벡터 외곽선으로 Qt 캔버스와 GPU 타일을 맞춘다. 시간·목록·재생 중은 GPU 타일로 분리하지 않는다. 글꼴·고급 가사·그룹·마스크·변환·키프레임 조합은 추가 확인 |
| audio_visualizer, audio_waveform, audio_level_meter, particle_overlay | 별도 동적 오버레이 | Canvas와 dynamic 계획 통과. FFT·효과·개별 GPU 명령의 출력은 추가 확인 |
| video | build_video_occurrences, 여러 클립 가능 | 부분 지원. 여러 H.264 MP4와 트랙별 영상을 소스마다 다른 시계로 디코딩한다. 밝기·대비·정적 회전과 투명도 키프레임은 GPU에서 픽셀이 바뀐다. 위치·크기·회전 키프레임 및 캔버스 클리핑은 후속 브랜치 구현, 실제 정합성·성능 검증 대기. 마스크 8종(원형·캡슐형·마름모·삼각형·아치형·육각형·별·하트)은 후속 구현, 실출력 검증 대기. 내부 테두리 폭·여백·RGBA 및 단색 채우기와 소스 투명도/투명도 키프레임의 개별 합성은 후속 구현, 실출력 검증 대기. 테두리와 그라데이션/외곽선 조합은 거부. Box Blur는 파일별 종횡비 유지 필터 크기 최대 1920×1080, 540px 작업 축소·복원, 최대 3840×2160 stretch 및 필터 후 중앙 cover 표시, 기본 필터 크기 유지·표시 크기 키프레임 및 밝기·대비·채도·흑백 선행 보정에서 후속 구현, Qt 도형형 그림자(오프셋·확장·색상·마스크) 및 소스 투명도/키프레임의 개별 합성은 후속 구현, 실출력 검증 대기. 그림자와 개인 색상/그라데이션/외곽선 조합, 나머지 블러 조합은 거부. built-in 등장·퇴장 15종(Flip 가로 squeeze 포함)은 명시적 timeline window 및 비혼합 트랙 경계에서 후속 구현, 실출력 검증 대기. Custom 등장·퇴장 및 hold/preset 합성은 동일 공통 binding으로 후속 구현(저장된 일반 키프레임은 Custom 활성 중 비활성), 실출력 검증 대기. 일반 반복 모션 11종은 공통 절대 시간 pose 합성과 고정 디코더로 후속 구현, CI 및 실출력 검증 대기. 비디오 BPM 동기화는 기존 모델에서 비지원, 믹스 트랙 경계 등장·퇴장은 공통 visual junction과 fit-mix 및 Custom binding으로 후속 구현, CI 및 실출력 검증 대기. 음악 반응은 기존 비디오 모델 비지원 |
| Crossfade, AutoMix | prepare_playlist_audio 및 믹스 계획 | 부분 지원. #485·#486 이후 실제 음원과 연속된 표시 구간 필요. [경계 검증](render-unification.md) |
| Gapless, 오디오 효과 | FFmpeg 오디오 준비 | 계획 전달 코드 확인. 실제 전환 경계 재검증 필요 |
| 인코딩·출력 | FFmpeg 영상 필터와 인코더 | 부분 지원. D3D11 합성 후 H.264·HEVC를 MP4·MOV·MKV로 Mux. 인코더를 직접 고르면 다른 인코더로 바꾸지 않음. AMD·Intel 실장치는 미보유 |

17종 각각 프로젝트 JSON 왕복 후 필드 차이 0개. 영상 경로와 음원명은 사전 검사에서만 쓰는 가상 경로다. 실제 인코딩은 아래 별도의 생성 미디어를 사용했다.

## 재현 및 결과

Windows RTX 5060에서 Cargo release 빌드 후 PowerShell로 실행한다.

```powershell
$env:PLAYLIST_NATIVE_VIDEO_WORKER = (Resolve-Path native/gpu_export_core/target/release/MusicMotionRenderEngine.exe).Path
python -m unittest tests.test_render_inventory tests.test_video_timeline tests.test_native_video_layers
```

- 11개 통과. 합성 영상 320×180, 20 FPS, 2.5초, 50프레임. 0.25초부터 1초짜리 두 색상 클립을 1.25배속으로 재생했다. loop_one은 40프레임, sequence 2회는 32프레임 합성. 후자는 36번까지 표시되고 37번부터 배경으로 돌아왔다. 영역별 색상, 겹침 순서, 둥근 모서리, 준비된 오디오와 디코딩 PCM 일치를 확인했다.
- 별도 실행에서 PLAYLIST_CANVAS_NATIVE_ENCODER=ffmpeg 경로와 테스트 프로세스에서 native_ffmpeg_encoder._candidates를 libx264 한 개로 제한한 경로 모두 비디오 테스트 5개 통과. 실제 FFmpeg와 D3D11을 사용했다. 기본 FFmpeg 후보 검사 결과는 h264_mf였다. GPU 없는 환경이나 AMD·Intel 검증으로 계산하지 않는다.
- 기존 미리보기의 부동소수점 나머지 연산이 0.1초 영상을 0.3초에서 이전 주기 끝으로 보낼 수 있었다. Rust 공급자와 같은 경계 계산을 사용한다. sequence/random 단일 파일은 반복 횟수와 표시 시간을 제한한 하나의 명령으로 처리한다. 무작위 순서는 파일이 하나일 때만 순차와 같다.
- 같은 조건에서 비디오 소스 3개, 같은 파일의 1배·2배 시계, 10 FPS와 20 FPS, 이미지 위 합성을 320×180 20 FPS로 출력했다. 0.30초 프레임에서 느린 쪽은 빨강, 빠른 쪽은 파랑, 세 번째 영상은 초록, 겹친 이미지는 노랑이었다. 트랙 영상은 0.95초까지 빨강이고 1.00초부터 파랑이었다. 열린 디코더 수는 3 이상이었다. 전체 프레임을 메모리에 미리 두지 않는다.
- 전체 범위 4:2:0인 `yuvj420p`는 타임라인 불일치로 거절하지 않는다. 프레임 수·PTS·음성 길이 검사는 그대로다.
- [성능 초기 측정](benchmarks/2026-12-12-render-abba.md)과 [음악 반응 비교](render-audio-parity.md)는 별도 기록했다. 장시간, VFR 파일, 키프레임·마스크·블러·그림자, 장치 실패 검증이 남아 있다.

## 배포 전 보존해야 하는 기능

| 범위 | 판정 | 다음 확인 |
|---|---|---|
| 기존 FFmpeg 영상 경로 | 제거 예정, 현재 필수 | app/services/export_formats.py의 MP4·MOV·MKV와 ffmpeg_renderer.py의 H.264·HEVC 계열, 코덱별 품질 제어, 프리셋을 유지한다. |
| Rust 영상 최종 저장 | MP4·MOV·MKV | 같은 기본 스트림을 `-f mp4`·`-f mov`·`-f matroska`로 Mux한다. MP4와 MOV는 major_brand(isom / qt)로 구분한다. MKV에 nb_frames가 없으면 디코딩 프레임 수, 패킷 수, PTS·DTS로 길이를 확인한다. |
| 비디오 소스 | 부분 지원 | 로컬 H.264 MP4, 프로그레시브 SDR. 여러 소스·트랙별 영상·밝기·대비·정적 회전을 확인. 키프레임·마스크·블러·그림자·테두리·애니메이션, VFR 파일은 아직 거부 또는 미확인 |
| 혼합 오디오 | 부분 지원 | 빈 구간, 수동 전환 및 변속 구간의 실제 가사·표지·동적 레이어 비교. 원곡 길이를 잘라낸 길이로 덮어쓰지 않는다. |
| 오디오·자막 단독 출력 | 보존 | MP3, M4A, WAV, FLAC, OGG와 LRC, SRT는 엔진 전환 후에도 별도 검증한다. |
| 그룹·키프레임·반복·마스크·그림자·블러·테두리·그라데이션·투명도 | 추가 검증 필요 | 모델 왕복과 개별 렌더러 검사만으로 조합을 승인하지 않는다. 움직이는 영역에서 변환 행렬·클립·알파·픽셀을 비교한다. |

## 하드웨어와 오류

- RTX 5060에서 실제 NVENC 경로와 FFmpeg 인코딩 경로를 확인했다. 후보를 libx264만 남겨도 단일 비디오 내보내기가 동작했다. 합성에는 D3D11이 필요했다. GPU 없는 소프트웨어 합성은 미지원이다.
- 2026-12-12 인코더 프로브: libx264, libx265, hevc_nvenc는 이 PC에서 8프레임 이상 인코딩이 되었다. H.264 NVENC는 프로세스 안 경로라 파이프 프로브 대상이 아니다. h264_qsv, hevc_qsv, h264_amf, hevc_amf는 세션을 열지 못했고 다른 인코더로 바꾸지 않았다. 실제 하드웨어 검증은 NVIDIA와 소프트웨어뿐이다. AMD·Intel은 구현 완료, 장치 검증 필요.
- AMD·Intel·내장·저사양 장치는 미보유로 실측하지 못했다. 해당 장치에서 같은 프로젝트를 출력해 어댑터와 선택된 인코더, 프레임 수·시각·음성·영역별 차이를 기록해야 한다.
- 장치 손실, VRAM 부족과 디스크 부족은 실환경 미검증이다. 격리된 시험 환경에서 오류 통지, 대상 파일 보존, 임시 파일과 자식 프로세스 정리, 재시도를 검사한다. 테스트의 모의 취소·실패 결과와 구분한다.

## 저장 및 복구

개발용으로 생성한 가사·막대 프로젝트 사본에 ffmpeg 엔진, MKV, libx265, 60 FPS와 전역 X 키프레임 두 개를 넣고 가사는 고급 동작 설정도 활성화했다. ProjectService로 각 3회 저장·로드했다. 매번 소스 직렬화 값과 내보내기 설정이 유지됐고 원본 파일 SHA-256도 변하지 않았다. 구버전 실사용 파일과 자동 저장 전체의 마이그레이션 검증은 남아 있다.

project_export_preferences.load_export_preferences는 프로젝트 생성 시각 해시를 키로 사용하며 로컬 QSettings가 프로젝트 내부 값보다 우선한다. 엔진 키를 전환할 때 두 저장 위치와 잘못된 JSON, 반복 실행을 함께 검사한다. 현재 엔진 설정을 변경하지 않았다.
