# STEP 2 지원 비교 중간 기록

기준 af59e225에서 시작한 #472. 가상환경에서 `python -m tools.render_inventory`로 재생성한다. Source의 최상위 필드 239개, 등록된 컴포넌트의 원래 필드명, 소스별 JSON 왕복 차이, automatic 프로필의 실제 사전 검사와 레이어 계획, 전환 거부 사유를 출력한다. 중첩 속성의 모든 값 또는 UI 연결을 검사한 결과로 해석하지 않는다.

| 대상 | 기존 경로 | Rust 경로와 확인 범위 |
|---|---|---|
| image, logo, watermark, background, album_cover | Qt Canvas | Canvas 계획 통과. PNG 샘플과 기본 설정 기준. 표지 교체·반응은 추가 확인 |
| text, time, shape, lyrics, track_list, now_playing, progress_bar | Qt Canvas | Canvas 계획 통과. 글꼴·고급 가사·그룹·마스크·변환·키프레임 조합은 추가 확인 |
| audio_visualizer, audio_waveform, audio_level_meter, particle_overlay | 별도 동적 오버레이 | Canvas와 dynamic 계획 통과. FFT·효과·개별 GPU 명령의 출력은 추가 확인 |
| video | build_video_occurrences, 여러 클립 가능 | 부분 지원. 자동 프로필에서 단일 H.264 MP4의 once, loop_one, sequence, random 시간 계산. 여러 파일·트랙별 비디오·일부 효과 제한 유지 |
| Crossfade, AutoMix | prepare_playlist_audio 및 믹스 계획 | 미지원. 전환 사전 검사 거부. 기존 영상 경로 유지 |
| Gapless, 오디오 효과 | FFmpeg 오디오 준비 | 계획 전달 코드 확인. 실제 전환 경계 재검증 필요 |
| 인코딩·출력 | FFmpeg 영상 필터와 인코더 | D3D11 합성 후 H.264. 다른 컨테이너·프리셋·자막 및 오디오 단독 출력은 별도 검증 필요 |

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
- 성능 A/B, 장시간, 모든 속성 조합, 실제 다중 파일·AutoMix·Crossfade, 장치 실패는 미검증이다. 다음 작업은 믹스 계획을 전달할 때 각 공급자가 다시 compile_playlist를 호출하는 지점을 조사하고 전환 전후의 원곡 시각과 합성 영역을 대조하는 것이다. #472는 계속 열어 둔다.
