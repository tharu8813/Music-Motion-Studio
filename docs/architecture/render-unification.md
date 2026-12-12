# 렌더링 의존성과 제거 판정

기준 236d28dc · [전환 계획](../RENDER_HANDOFF.md) · #471. 아래는 코드 추적 결과다. 실장치 지원과 픽셀 일치 여부는 별도로 측정한다. 경로는 별도 표기가 없으면 app 아래다.

## 어디서 경로가 나뉘는가

1. models/project.py의 ProjectDocument가 source_registry를 통해 Source를 직렬화한다. models/source_components.py는 일부 속성의 편집용 스냅샷이다. 필드 별칭(source_field), 중첩 속성, Source.resolved_lyrics()를 거치는 값까지 비교한다.
2. dialogs/export_settings_dialog.py의 engine_combo → controllers/export_controller.py의 ExportOrchestrator가 출력 종류와 엔진을 결정한다. FFmpegRenderer 인스턴스는 분기 전에 생성한다. native_gpu 선택 시 validate_project_for_gpu_capture(dynamic-audio)와 build_dynamic_stack으로 먼저 검사한다. 거부 또는 native_preflight_failed 후 전체 FFmpeg 경로로 재시도하는 분기가 있다.
3. renderer/render_worker.py는 양쪽이 사용하는 QThread다. native_project 존재 시 native_project_export.export_project_document에 실행 파일 경로, 설정, 취소 이벤트와 진행 콜백을 넘긴다. 기존 영상 분기는 FFmpegRenderer.render를 호출한다. 오디오 전용과 자막 파일 출력은 별도 유지한다.

## 프레임의 출처와 소비자

| 구분 | 호출 근거와 보존 범위 |
|---|---|
| 설정 예시 | widgets/visual_preset_combo.py는 샘플 3개에 animation/lyrics.stagger_progress를 적용한다. dialogs/lyrics_animation_dialog.py의 예시와 실제 큐의 표시 영역·줄 수·시간을 구분한다. |
| 편집·재생 | canvas/live_canvas.CanvasScene → source_item.SourceItem 및 canvas/renderers. preview/frame_state.resolve_lyrics_cue_state → preview/canvas_snapshot → lyrics_renderer에서 raw 진행률과 실제 slot 수로 시차를 계산한다. 설정 변경 시 dialogs/export_preview_dialog._invalidate_preview_render_cache와 GPU 정적 band 키, 진행 중 분석 응답까지 확인한다. |
| 재생 합성 | ExportPreviewDialog의 _submit_gpu_composition과 _paint_cpu_fallback_layer, _composite_overlays_in_canvas_order가 레이어 순서와 스케일을 소비한다. CPU 레이어는 GPU 재생에도 필요하다. animation/keyframe_render와 custom_motion_render의 시간 창, timeline/compiler.compile_playlist와 timeline/render_plan의 구간 소유권을 비교한다. |
| 기존 영상 전용 후보 | ExportOrchestrator → preview/export_session.ExportSession.run 또는 실시간 파이프 → renderer/ffmpeg_renderer의 PipedVideoInput, PipedStaticOverlayLayer 및 render 영상 필터·인코딩. 오디오·자막·테스트 호출을 분리한 뒤 이 분기만 제거한다. |
| Rust 프로젝트 전용 | renderer/native_project_export → native_project_frames.produce_complete_project_frames 또는 GUI 프레임 공급자 및 native_parallel_frames. export_timeline과 cfr_sample_pruning으로 출력 샘플을 정하고 native_layer_cache와 native_text_layers로 재사용·분리한다. |
| Rust 합성 | native_dynamic_layers.build_dynamic_stack/interleave_dynamic_layers가 Canvas band 사이에 비주얼라이저·레벨·파형·파티클과 지원 비디오를 배치한다. native_dynamic_motion, native_bar_layers, native_radial_layers, native_particle_layers 및 Qt 래스터 경로를 보존한다. preview/native_canvas_layer_packets → native_gpu_stream.render_native_gpu_playlist → MusicMotionRenderEngine.exe의 D3D11 합성·프레임 ACK → 인코딩·최종 오디오 결합. |
| 공통 오디오 | FFmpegRenderer.prepare_playlist_audio가 효과를 적용한다. Gapless에서는 plan_callback으로 얻은 실제 길이와 계획을 프레임 공급자에 전달한다. native_dynamic_layers.prepare_project_frame_audio와 미리보기 AudioAnalysisWorker의 믹스 분석을 대조한다. analyze_reactive_canvas_tracks는 원곡별 24밴드와 프로필을 사용한다. Canvas 저음과 믹스 FFT를 같은 캐시 항목으로 합치지 않는다. PythonVisualizerRenderer도 양쪽에서 사용한다. |
| 개발 전용 | tools/native_canvas_project_probe.py, native_canvas_real_lyrics_probe.py, native_gpu_full_export.py, native_gpu_p1_benchmark.py와 tests/test_gpu_export_ui.py, test_native_gpu_full_export.py를 유지한다. canvas-only의 생략 목록은 진단용이며 정식 지원 판정에 쓰지 않는다. |

## 최종 저장에서 공유되는 코드

native_gpu_stream.render_native_gpu_playlist → native_gpu_export.finalize_native_gpu_mp4 → FFmpegRenderer.render(PreparedVideoInput, prepared_audio_path, compiled_plan) → direct_mux에서 영상과 오디오 모두 copy → FFprobe 검사 → 대상 파일 게시. 목적지는 MP4·MOV·MKV이며 Muxer는 확장자가 아니라 `-f`로 고른다. H.264 NVENC는 합성 프로세스 안에서 인코딩하고, HEVC와 소프트웨어·QSV·AMF는 같은 GPU 프레임을 NV12로 한 번 읽어 FFmpeg에 넘긴다. render 메서드 자체를 삭제하면 Rust 저장도 깨진다. 중복 영상 필터 그래프와 파이프 입력을 분리할 때 이 경로 및 기존 파일 보호·취소 계약을 별도 테스트한다.

## 제거를 막는 차이

- native_project_transitions.transition_preflight_reason은 none만 허용한다. native_project_export도 오디오에 none을 전달한다. Crossfade·AutoMix를 허용하려면 기존 믹스 계획과 junction 시각 구간을 GUI·병렬·직렬 공급자 모두에 전달하고 경계 전후의 가사, 비디오, 분석과 PTS를 검증해야 한다. 검사만 해제하면 다른 결과가 나온다.
- native_project_video.supports_native_video는 timeline과 track, 여러 파일, 속도 0.05~5, stretch/cover를 받는다. 같은 파일이라도 소스마다 디코더를 따로 연다. 키프레임·회전·마스크·블러·그림자 등은 아직 거부한다. gpu_video 활성화와 짝수 좌표·크기, 화면 내부 배치도 필요하다. 트랙 영상은 오디오 겹침의 시작이 아니라 화면 전환 시점부터 재생한다.
- native_project_support는 표시 소스 1~64개, 고유 ID, 이미지 디코딩, 활성 트랙, 배율 0.25~64 및 짝수 64×64~3840×2160을 검사한다. 프로젝트 API는 정수 1~120 FPS를 받는다. UI 노출 범위와 별개다.
- Windows 워커의 실제 진입점은 native/gpu_export_core/Cargo.toml이 지정한 src/bin/d3d11_qt_canvas_stream_export.rs다. native_gpu_stream.probe_native_gpu는 NVENC 실패 시 native_ffmpeg_encoder에서 QSV → AMF → Media Foundation 하드웨어 → libx264 순으로 시험한다. 이때도 D3D11이 필요하다. 320×180 시험 성공으로 실제 해상도·장시간 성공을 단정할 수 없다. UI의 고정 NVENC 표기와 실제 선택 결과를 구분해야 한다.

## 전환 순서

공통 평가 입력을 프로젝트 스냅샷, 해석된 속성, compiled plan, 트랙·전역 시각, 분석 원본과 프로필로 고정한다. 같은 시점에서 레이어 순서·변환·클립·알파·가사 슬롯·반응값을 먼저 대조하고 이후 CPU/GPU 및 인코딩 ROI를 대조한다. 기존 GPU 명령과 레이어 재사용은 유지한다.

STEP 1~5 통과 후 엔진 선택·설정 읽기/쓰기, 재시도, 기존 영상 세션과 전용 테스트 도구의 호출자를 다시 검색한다. 설정 읽기는 구버전 호환 검사를 먼저 추가한다. 현재 삭제를 승인할 파일은 없다. FFmpeg 실행 파일, Qt, RenderWorker, FFmpegRenderer 전체, Canvas 전송, 오디오 및 비교 fixture는 보존한다. 별도 레거시 전용 실행 파일은 위 경로에서 확인되지 않았다.

## STEP 2 후속 검증 · 고정 Crossfade

위 제거 차이 목록은 조사 기준 커밋의 상태다. 이제 dynamic-audio 정식 경로에서 실제 음원이 있고 표시 시간에 빈 구간이 없는 고정 Crossfade를 처리한다. native_crossfade_plan으로 요청한 구간과 prepare_playlist_audio의 반환 계획을 대조한다. 순차 오디오로 대체되거나 계획이 누락되면 출력 전에 실패한다. Gapless에만 적용하던 원곡 길이 보정은 겹친 트랙에 적용하지 않는다. GUI 브리지, 직렬·병렬 공급자와 최종 mux가 같은 계획을 소비한다. AutoMix, 빈 구간 및 믹스를 준비하지 않는 진단 경로는 계속 제한한다.

RTX 5060에서 3초짜리 440 Hz·880 Hz 두 곡을 0.5초 겹쳤다. 320×180, 24 FPS, 5.5초 출력의 132개 PTS, 66번 프레임에서 바뀌는 표지의 중앙 색상, 별도 FFmpeg 믹스와 디코딩 PCM 일치를 확인했다. 보고서에서 직렬과 병렬 워커 2개를 구분했다. 24·30·60·120 FPS는 전환 근처의 곡 번호와 로컬 시간도 비교했다. 전체 프로젝트 성능, 실제 AutoMix와 복합 효과는 미검증이다.

Windows의 QT_QPA_PLATFORM=windows와 PLAYLIST_NATIVE_VIDEO_WORKER, PLAYLIST_CANVAS_TEST_NATIVE_GPU_EXE에 release 워커 경로, PLAYLIST_CANVAS_TEST_FFMPEG에 FFmpeg 경로를 지정한다. 가상환경에서 다음 명령으로 실제 가사 출력까지 포함해 64개를 검증했다.

```powershell
python -m unittest tests.test_native_project_runtime tests.test_native_dynamic_motion tests.test_native_canvas_project_probe tests.test_gpu_export_ui tests.test_native_crossfade
```

## STEP 2 후속 검증 · AutoMix

위 고정 전환 작업 이후 AutoMix도 실제 오디오 분석과 렌더링에서 돌려준 계획을 사용한다. 수동 전환 설정은 automix_settings_for로 읽는다. 원곡 길이는 보존하고, 잘라낸 시작 구간과 변속은 presentation window의 source_at으로 계산한다. 실제 길이가 확정되면 비디오 예약을 다시 만든다. AutoMix 전체 준비가 실패하면 Rust 출력은 다른 전환으로 바꾸지 않고 중단한다. 개별 곡 쌍의 전환 선택은 기존 AutoMix 알고리즘을 따른다.

위 명령에 tests.test_automix_ffmpeg_integration을 추가해 83개가 통과했다. 10초짜리 440 Hz 및 880 Hz 원곡으로 만든 실제 MP4의 프레임 수와 표지 교체 경계, 디코딩한 PCM을 기준 믹스와 비교했다. 잘라낸 시작 구간과 변속은 별도의 합성 계획에서 시각을 검사했다. 테스트 중 임시 구조 분석 캐시 쓰기에 Windows 접근 거부 경고가 한 번 있었다. 장시간 캐시 안정성과 실제 음악의 변속 구간 전체 픽셀 일치는 미검증이다. 명시적으로 비워 둔 재생 구간은 여전히 지원하지 않는다.

## STEP 3 · 자막 전환의 실제 프레임 시각

0.71초, 시차 0.30, 점점 느리게, 자동 줄 수, 두 줄 가사에서 30 FPS 전환이 21등분되어 1/30초와 달랐다. 여기에 이벤트 직후를 읽는 0.5 ms 보정이 더해졌다. export_timeline은 가사 전환을 전역 출력 프레임에 맞추고 애니메이션 가사가 있는 구간의 프레임 경계에서는 정확한 시각을 읽는다. 원래 큐와 오프셋을 변경하지 않는다.

- Windows RTX 5060, 600×420 30 FPS, 12초. 프로젝트를 JSON으로 왕복한 뒤 automatic으로 출력했다. 가까운 순서와 먼 순서 각각 120·125·129·135·144·305·324번 프레임을 디코딩해 미리보기 레이어의 Qt 합성 결과와 비교했다. 중앙 가사 영역 x=[210,390)의 기존 기준 MAE 5, p95 20을 그대로 적용했다.
- 수정 전 125번 가까운 순서 MAE 5.010, 129번 먼 순서 5.738로 실패했다. 수정 후 14개 중 가장 큰 MAE 0.5453, p95 2, 최대 채널 오차 17이었다. 전체 영상과 모든 글꼴에 일반화하지 않는다.
- 24·30·60·120 FPS의 프레임 사이에 놓인 트랙 시작, 원곡·소스 오프셋과 겹치는 가사도 시간축 단위 검사에 포함했다. 실제 변속 구간의 전체 자막 픽셀과 설정 창 예시 데이터는 별도 검증 대상이다.
