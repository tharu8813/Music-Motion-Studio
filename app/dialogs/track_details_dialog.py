"""Track metadata, lyrics attachment, and per-track synchronization editor."""

from __future__ import annotations

from concurrent.futures import CancelledError
from pathlib import Path
from copy import deepcopy
from app.services.lyrics_translation_service import approved_translation, display_cue
from tempfile import TemporaryDirectory

import subprocess
import sys
import threading

from mutagen import File as MutagenFile
from PySide6.QtCore import QEvent, QProcess, QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPixmap, QTextCharFormat, QTextCursor
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QTabWidget,
    QToolButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.automix.analysis.key import key_to_camelot
from app.automix.models import TrackAnalysis
from app.automix.structure.models import TrackStructureAnalysis
from app.dialogs.help_dialog import install_help_shortcut
from app.dialogs.track_audio_options import TrackAudioOptions, render_changes
from app.models.playlist import (
    BASS_LIMIT_DB, EQ_BANDS_HZ, EQ_LIMIT_DB, VOLUME_RANGE_DB,
    PlaylistTrack, expanded_eq_gains, track_audio_filter,
)
from app.widgets.activity_progress import activity_for
from app.widgets.audio_sync_warning import AudioSyncWarning
from app.widgets.track_analysis_panel import TrackAnalysisPanel
from app.widgets.track_lyrics_preview import KaraokeLyricLabel, fit_context_lyrics
from app.ui.design_system import COLORS
from app.dialogs.lrc_generator_dialog import LrcGeneratorDialog
from app.dialogs.ttml_edit_dialog import TtmlRowsDialog, choose_ttml_edit_mode, line_cues
from app.services.audio_decode import AudioDecodeError
from app.services.eq_preview import EqPreviewAudio
from app.services.export_file_naming import project_export_stem
from app.services.lyrics_service import LyricsError, LyricsService
from app.services.preview_audio_settings import preview_volume, save_preview_volume
from app.services.subtitle_export_service import SubtitleExportService
from app.preview.album_art import extract_track_cover
from app.utils.cancellable_subprocess import run_probe
from app.utils.i18n import Translator
from app.utils.time_format import format_clock

EQ_PREVIEW_LIMITER = "alimiter=limit=0.95:level=0"
"""A boost past full scale would clip in the preview file; the export has float headroom instead."""
EQ_ACTIVITY = "track_eq_preview"
EQ_PREVIEW_SECONDS = 20.0
"""The Audio tab renders only this much around the playhead for responsive audition."""


def audio_file_facts(path: str) -> dict[str, object]:
    """Container/stream facts for the file tab; empty when the file cannot be read."""
    facts: dict[str, object] = {}
    source = Path(path)
    try:
        facts["size"] = source.stat().st_size
    except OSError:
        return facts
    facts["format"] = source.suffix.lstrip(".").upper()
    try:
        info = getattr(MutagenFile(source), "info", None)
    except Exception:  # noqa: BLE001 - mutagen raises format-specific errors; the tab just shows less
        info = None
    for name in ("bitrate", "sample_rate", "channels", "bits_per_sample"):
        value = getattr(info, name, None)
        if isinstance(value, (int, float)) and value > 0:
            facts[name] = value
    return facts


_TAB_HELP_TOPICS = ("track_details", "track_analysis", "track_lyrics", "video_source", "track_audio")
"""F1 opens the help topic of the tab being shown (tabs in this order)."""


class TrackDetailsDialog(QDialog):
    """Edit timed lyrics and synchronization without mutating the track on Cancel."""

    analysis_requested = Signal()
    """The user asked to analyze this track (MainWindow runs it and reports back)."""
    eq_rendered = Signal(int, str, str, str)
    """generation, filter, rendered file ("" on failure), error -- from the EQ preview thread."""

    def __init__(
        self, track: PlaylistTrack, translator: Translator,
        parent: QWidget | None = None, *,
        content_lyrics: list[tuple[str, str]] | None = None,
        analysis: TrackAnalysis | None = None,
        structure: TrackStructureAnalysis | None = None,
        ffmpeg_executable: Path | None = None,
    ) -> None:
        super().__init__(parent)
        install_help_shortcut(
            self, lambda dialog: ("track", _TAB_HELP_TOPICS[max(0, dialog.tabs.currentIndex())]), translator,
        )
        self.track = track
        self._audition_path = track.playback_path
        self._audition_settings = (track.mr_model, track.pitch_semitones)
        self.translation_style_callback = None
        self._translation_draft_staged = False
        # EQ preview: the player swaps to a copy of the track rendered with the
        # current volume/EQ (Qt Multimedia cannot filter audio itself).
        self.ffmpeg_executable = ffmpeg_executable
        self._eq_preview = EqPreviewAudio()
        self._eq_dir: TemporaryDirectory | None = None
        self._eq_cancel = threading.Event()
        self._eq_generation = 0
        self._eq_playing_filter = ""
        self._eq_rendering_filter = ""
        self._eq_playing_segment = False
        self._eq_rendering_segment = False
        self._eq_rendering_start_ms = 0
        self._eq_requested_position_ms: int | None = None
        self._eq_clip_offset_ms = 0
        self._full_audio_duration_ms = max(1, round(track.duration_seconds * 1000))
        self._eq_state = "original"
        self._eq_error = ""
        self._pending_resume: tuple[int, bool] | None = None
        self._resume_after_preview_seek = False
        self._eq_timer = QTimer(self)
        self._eq_timer.setSingleShot(True)
        self._eq_timer.setInterval(400)
        self._eq_timer.timeout.connect(self._update_audio_source)
        self.eq_rendered.connect(self._eq_render_finished)
        self.translator = translator
        self.analysis = analysis
        self._analysis_error = ""
        # (display name, resolved path) for every lyrics/subtitle file already
        # in the project content library.
        self._content_lyrics = list(content_lyrics or [])
        self.selected_lyrics_path = track.lyrics_path
        self.selected_lyrics = deepcopy(track.lyrics)
        self.selected_timing_offset = float(track.lyrics_timing_offset_seconds)
        self.selected_title = track.title
        self.selected_artist = track.artist
        self.selected_album = track.album
        self.selected_cover_path = track.cover_path
        self.selected_video_paths = list(track.video_paths)
        self.selected_volume_db = float(track.volume_db)
        self.selected_eq_db = expanded_eq_gains(track.eq_db)
        self.selected_bass_db = float(track.bass_db)
        saved_volume = preview_volume()
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(saved_volume / 100.0)
        self.media_player = QMediaPlayer(self)
        self.media_player.setAudioOutput(self.audio_output)
        # QMediaPlayer.positionChanged is relatively coarse on some Windows
        # audio backends. Refresh word progress at 30 FPS only while playing
        # word-timed TTML; LRC/line subtitles do not need this timer.
        self._karaoke_timer = QTimer(self)
        self._karaoke_timer.setInterval(33)
        self._karaoke_timer.timeout.connect(self._update_live_lyrics)
        self._timed_ttml = False
        self._audio_available = Path(track.playback_path).is_file()
        if self._audio_available:
            self.media_player.setSource(QUrl.fromLocalFile(str(Path(track.playback_path).resolve())))
        self._file_facts = audio_file_facts(track.file_path)
        self.setMinimumSize(780, 540)
        self.resize(880, 640)  # fits small laptop screens; the Analysis tab scrolls

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)
        root.addWidget(self._build_header())
        self.audio_sync_warning = AudioSyncWarning(self, audio_output=self.audio_output,
                                                  media_player=self.media_player, translator=translator)
        root.addWidget(self.audio_sync_warning)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("trackDetailsTabs")
        self.info_tab = QWidget()
        self.lyrics_tab = QWidget()
        self.video_tab = QWidget()
        info_tab_layout = QHBoxLayout(self.info_tab)
        info_tab_layout.setContentsMargins(12, 12, 12, 12)
        info_tab_layout.setSpacing(14)
        info_column = QVBoxLayout()
        info_column.setSpacing(10)

        self.info_group = QGroupBox()
        info_form = QFormLayout(self.info_group)
        info_form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        info_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.info_name_labels: list[QLabel] = []
        self.title_edit = QLineEdit(track.title)
        self.artist_edit = QLineEdit(track.artist)
        self.album_edit = QLineEdit(track.album)
        self.metadata_edits = (self.title_edit, self.artist_edit, self.album_edit)
        self.info_labels = list(self.metadata_edits)
        for field in self.metadata_edits:
            field.setObjectName("trackMetadataEdit")
            field.setClearButtonEnabled(True)
            field.setPlaceholderText("—")
            field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            field.textChanged.connect(self._refresh_header)
            name_label = QLabel()
            name_label.setObjectName("trackInfoName")
            name_label.setMinimumWidth(78)
            self.info_name_labels.append(name_label)
            info_form.addRow(name_label, field)
        info_column.addWidget(self.info_group)

        self.file_group = QGroupBox()
        file_form = QFormLayout(self.file_group)
        file_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        file_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.file_label = QLabel(track.file_path.strip() or "—")
        self.file_label.setToolTip(track.file_path)
        self.reveal_file_button = QPushButton()
        self.reveal_file_button.setEnabled(self._audio_available)
        self.reveal_file_button.clicked.connect(self._reveal_audio_file)
        path_widget = QWidget()
        path_row = QHBoxLayout(path_widget)
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.addWidget(self.file_label, 1)
        path_row.addWidget(self.reveal_file_button, 0, Qt.AlignmentFlag.AlignTop)
        self.duration_label = QLabel(track.duration_label)
        self.format_label = QLabel()
        self.quality_label = QLabel()
        self.size_label = QLabel()
        self.file_name_labels: list[QLabel] = []
        for field in (path_widget, self.duration_label, self.format_label, self.quality_label, self.size_label):
            name_label = QLabel()
            name_label.setObjectName("trackInfoName")
            name_label.setMinimumWidth(78)
            self.file_name_labels.append(name_label)
            file_form.addRow(name_label, field)
        for field in (self.file_label, self.duration_label, self.format_label, self.quality_label, self.size_label):
            field.setObjectName("trackInfoValue")
            field.setWordWrap(True)
            field.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        info_column.addWidget(self.file_group)
        info_column.addStretch(1)
        info_tab_layout.addLayout(info_column, 3)

        self.cover_group = QGroupBox()
        cover_layout = QVBoxLayout(self.cover_group)
        cover_layout.setContentsMargins(12, 14, 12, 12)
        cover_layout.setSpacing(8)
        self.cover_preview = QLabel()
        self.cover_preview.setObjectName("trackCoverPreview")
        self.cover_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_preview.setFixedSize(220, 220)
        self.cover_preview.setFrameShape(QFrame.Shape.StyledPanel)
        self.cover_preview.setScaledContents(False)
        self.cover_source_label = QLabel()
        self.cover_source_label.setObjectName("mutedLabel")
        self.cover_source_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_source_label.setWordWrap(True)
        cover_actions = QHBoxLayout()
        self.change_cover_button = QPushButton()
        self.reset_cover_button = QPushButton()
        cover_actions.addWidget(self.change_cover_button)
        cover_actions.addWidget(self.reset_cover_button)
        cover_layout.addWidget(self.cover_preview, 0, Qt.AlignmentFlag.AlignHCenter)
        cover_layout.addWidget(self.cover_source_label)
        cover_layout.addLayout(cover_actions)
        cover_layout.addStretch(1)
        info_tab_layout.addWidget(self.cover_group, 2)

        self.lyrics_group = QGroupBox()
        lyrics_layout = QVBoxLayout(self.lyrics_group)
        path_row = QHBoxLayout()
        self.lyrics_path = QLabel()
        self.lyrics_path.setObjectName("mutedLabel")
        self.lyrics_path.setWordWrap(True)
        self.load_button = QPushButton()
        self.search_lyrics_button = QPushButton()
        self.content_lyrics_button = QPushButton()
        self.content_lyrics_button.setVisible(bool(self._content_lyrics))
        self.edit_lrc_button = QPushButton()
        self.clear_button = QPushButton()
        path_row.addWidget(self.lyrics_path, 1)
        for button in (self.content_lyrics_button, self.load_button, self.clear_button,
                       self.search_lyrics_button):
            button.setParent(self)
            button.hide()
        lyrics_layout.addLayout(path_row)
        lyrics_action_row = QHBoxLayout()
        self.import_lyrics_button = QPushButton()
        self.import_lyrics_menu = QMenu(self)
        self.import_file_action = self.import_lyrics_menu.addAction("")
        self.import_file_action.triggered.connect(self._load_lyrics)
        self.import_search_action = self.import_lyrics_menu.addAction("")
        self.import_search_action.triggered.connect(self._find_lyrics)
        self.import_content_menu = self.import_lyrics_menu.addMenu("")
        self.import_content_menu.menuAction().setVisible(bool(self._content_lyrics))
        for name, path in self._content_lyrics:
            action = self.import_content_menu.addAction(name)
            action.setToolTip(path)
            action.triggered.connect(lambda _checked=False, target=path: self._apply_lyrics_from_path(target))
        self.import_lyrics_button.setMenu(self.import_lyrics_menu)
        self.more_lyrics_button = QPushButton()
        self.more_lyrics_menu = QMenu(self)
        self.export_lyrics_action = self.more_lyrics_menu.addAction("")
        self.export_lyrics_action.triggered.connect(self._export_current_lyrics)
        self.more_lyrics_menu.addSeparator()
        self.detach_lyrics_action = self.more_lyrics_menu.addAction("")
        self.detach_lyrics_action.triggered.connect(self._clear_lyrics)
        self.more_lyrics_button.setMenu(self.more_lyrics_menu)
        lyrics_action_row.addWidget(self.import_lyrics_button)
        lyrics_action_row.addWidget(self.edit_lrc_button)
        self.translate_lyrics_button = QPushButton()
        self.translate_lyrics_button.clicked.connect(self._translate_lyrics)
        lyrics_action_row.addWidget(self.translate_lyrics_button)
        lyrics_action_row.addWidget(self.more_lyrics_button)
        lyrics_action_row.addStretch(1)
        lyrics_layout.addLayout(lyrics_action_row)
        self.translation_attribution = QLabel('<a href="https://papago.naver.com/">Translated by Papago</a>')
        self.translation_attribution.setOpenExternalLinks(True)
        lyrics_layout.addWidget(self.translation_attribution)

        timing_form = QFormLayout()
        self.timing_label = QLabel()
        self.timing_offset_spin = QDoubleSpinBox()
        self.timing_offset_spin.setRange(-30.0, 30.0)
        self.timing_offset_spin.setDecimals(2)
        self.timing_offset_spin.setSingleStep(0.05)
        self.timing_offset_spin.setSuffix(" s")
        self.timing_offset_spin.setKeyboardTracking(False)
        self.timing_offset_spin.setValue(self.selected_timing_offset)
        timing_controls = QWidget()
        timing_controls_layout = QHBoxLayout(timing_controls)
        timing_controls_layout.setContentsMargins(0, 0, 0, 0)
        timing_controls_layout.setSpacing(5)
        self.earlier_button = QPushButton("−0.10")
        self.later_button = QPushButton("+0.10")
        self.reset_button = QPushButton()
        timing_controls_layout.addWidget(self.timing_offset_spin, 1)
        timing_controls_layout.addWidget(self.earlier_button)
        timing_controls_layout.addWidget(self.later_button)
        timing_controls_layout.addWidget(self.reset_button)
        timing_form.addRow(self.timing_label, timing_controls)
        self.timing_toggle = QToolButton()
        self.timing_toggle.setCheckable(True)
        self.timing_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.timing_options = QWidget()
        timing_options_layout = QVBoxLayout(self.timing_options)
        timing_options_layout.setContentsMargins(0, 0, 0, 0)
        timing_options_layout.addLayout(timing_form)
        lyrics_layout.addWidget(self.timing_toggle)
        lyrics_layout.addWidget(self.timing_options)
        self.timing_toggle.toggled.connect(self.timing_options.setVisible)
        self.timing_toggle.toggled.connect(lambda checked: self.timing_toggle.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow))
        self.timing_toggle.setChecked(bool(self.selected_timing_offset))
        self.timing_options.setVisible(bool(self.selected_timing_offset))
        self.timing_toggle.setArrowType(Qt.ArrowType.DownArrow if self.selected_timing_offset else Qt.ArrowType.RightArrow)

        self.timing_help = QLabel()
        self.timing_help.setObjectName("mutedLabel")
        self.timing_help.setWordWrap(True)
        timing_options_layout.addWidget(self.timing_help)

        self.playback_group = QGroupBox()
        self.playback_group.setObjectName("trackPlaybackGroup")
        playback_layout = QVBoxLayout(self.playback_group)
        playback_layout.setContentsMargins(12, 18, 12, 12)
        playback_layout.setSpacing(11)

        player_header = QHBoxLayout()
        player_header.setSpacing(11)
        self.playback_artwork = QLabel()
        self.playback_artwork.setFixedSize(50, 50)
        self.playback_artwork.setObjectName("trackPlayerArtwork")
        self.playback_artwork.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.playback_artwork.setStyleSheet(
            f"background: {COLORS['field']}; border: 1px solid {COLORS['border']};"
            " border-radius: 10px; font-size: 23px;"
        )
        player_header.addWidget(self.playback_artwork)
        player_titles = QVBoxLayout()
        player_titles.setContentsMargins(0, 1, 0, 1)
        player_titles.setSpacing(2)
        self.playback_track_title = QLabel()
        self.playback_track_title.setObjectName("trackPlayerTitle")
        self.playback_track_title.setStyleSheet(
            f"color: {COLORS['text']}; font-weight: 700; font-size: 15px;"
        )
        self.playback_track_title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.playback_track_artist = QLabel()
        self.playback_track_artist.setObjectName("trackPlayerArtist")
        self.playback_track_artist.setStyleSheet(
            f"color: {COLORS['muted']}; font-size: 12px;"
        )
        player_titles.addWidget(self.playback_track_title)
        player_titles.addWidget(self.playback_track_artist)
        player_header.addLayout(player_titles, 1)
        playback_layout.addLayout(player_header)
        self.playback_status = QLabel()
        self.playback_status.setObjectName("mutedLabel")
        self.playback_status.setWordWrap(True)
        self.playback_status.setVisible(False)
        playback_layout.addWidget(self.playback_status)

        self.lyrics_stage = QFrame()
        self.lyrics_stage.setObjectName("trackLyricStage")
        self.lyrics_stage.setMinimumHeight(215)
        self.lyrics_stage.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding,
        )
        self.lyrics_stage.setStyleSheet(f"""
            QFrame#trackLyricStage {{
                background-color: {COLORS["stage"]};
                border: 1px solid {COLORS["border"]};
                border-radius: 8px;
            }}
            QLabel#trackLyricStageCaption {{
                color: {COLORS["muted"]};
                font-size: 11px;
                font-weight: 700;
                letter-spacing: 1px;
                border: none;
                background: transparent;
            }}
            QLabel#trackLyricSyncBadge {{
                background-color: {COLORS["info_surface"]};
                border: 1px solid {COLORS["selection_border"]};
                border-radius: 9px;
                padding: 3px 8px;
                color: {COLORS["accent"]};
                font-size: 11px;
                font-weight: 600;
            }}
            QLabel#trackLyricContext, QLabel#trackLyricCurrent {{
                border: none;
                background: transparent;
            }}
            QLabel#trackLyricContext {{
                color: {COLORS["muted"]};
                font-size: 12px;
            }}
            QLabel#trackLyricCurrent {{
                color: {COLORS["text"]};
                font-size: 17px;
                font-weight: 700;
            }}
        """)
        stage_layout = QVBoxLayout(self.lyrics_stage)
        stage_layout.setContentsMargins(13, 13, 13, 12)
        stage_layout.setSpacing(6)
        stage_heading = QHBoxLayout()
        stage_heading.setSpacing(8)
        stage_caption = QLabel("LIVE LYRICS")
        stage_caption.setObjectName("trackLyricStageCaption")
        self.lyrics_mode_badge = QLabel()
        self.lyrics_mode_badge.setObjectName("trackLyricSyncBadge")
        stage_heading.addWidget(stage_caption)
        stage_heading.addStretch(1)
        stage_heading.addWidget(self.lyrics_mode_badge)
        stage_layout.addLayout(stage_heading)

        self.lyrics_preview_host = QWidget()
        self.lyrics_preview_host.setObjectName("trackLyricViewport")
        self.lyrics_preview_layout = QVBoxLayout(self.lyrics_preview_host)
        self.lyrics_preview_layout.setContentsMargins(5, 5, 5, 5)
        self.lyrics_preview_layout.setSpacing(3)
        self.previous_lyric = QLabel()
        self.previous_lyric.setObjectName("trackLyricContext")
        self.previous_lyric.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        self.previous_lyric.setWordWrap(True)
        self.previous_lyric.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding,
        )
        self.current_lyric = KaraokeLyricLabel()
        self.current_lyric.setObjectName("trackLyricCurrent")
        self.current_lyric.setMinimumHeight(50)
        self.current_lyric.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred,
        )
        self.next_lyric = QLabel()
        self.next_lyric.setObjectName("trackLyricContext")
        self.next_lyric.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.next_lyric.setWordWrap(True)
        self.next_lyric.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding,
        )
        self.lyrics_preview_layout.addWidget(self.previous_lyric, 1)
        self.lyrics_preview_layout.addWidget(self.current_lyric)
        self.lyrics_preview_layout.addWidget(self.next_lyric, 1)
        stage_layout.addWidget(self.lyrics_preview_host, 1)
        playback_layout.addWidget(self.lyrics_stage, 1)
        self._last_live_position_ms = 0
        self._last_lyrics_size: tuple[int, int] | None = None
        self._last_lyric_context_key: tuple | None = None
        self.lyrics_preview_host.installEventFilter(self)

        transport_row = QHBoxLayout()
        self.play_button = QPushButton()
        self.play_button.setObjectName("trackPlayerPrimary")
        self.play_button.setMinimumHeight(34)
        self.play_button.setStyleSheet(f"""
            QPushButton#trackPlayerPrimary {{
                background-color: {COLORS['accent']};
                color: {COLORS['window']};
                font-weight: 700;
                border-radius: 9px;
                padding: 5px 16px;
                border: 0;
            }}
            QPushButton#trackPlayerPrimary:hover {{
                background-color: {COLORS['accent_hover']};
            }}
        """)
        self.stop_button = QPushButton()
        self.stop_button.setObjectName("trackPlayerStop")
        self.stop_button.setMinimumHeight(34)
        self.playback_slider = QSlider(Qt.Orientation.Horizontal)
        self.playback_slider.setObjectName("trackPlaybackSlider")
        self.playback_slider.setToolTip(
            "클릭하거나 드래그해 원하는 가사 시점으로 이동합니다."
            if translator.is_korean else
            "Click or drag to preview lyrics at a different time."
        )
        self.playback_slider.setRange(0, max(1, round(track.duration_seconds * 1000)))
        self.playback_slider.setSingleStep(100)
        self.playback_slider.setPageStep(5_000)
        self.playback_slider.setTracking(True)
        self.playback_slider.setMinimumWidth(220)
        self.playback_slider.setMinimumHeight(30)
        self.playback_slider.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.playback_time = QLabel()
        self.playback_time.setObjectName("mutedLabel")
        self.playback_time.setMinimumWidth(78)
        self.playback_time.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        transport_row.addWidget(self.play_button)
        transport_row.addWidget(self.stop_button)
        transport_row.addStretch(1)
        transport_row.addWidget(self.playback_time)
        playback_layout.addLayout(transport_row)
        playback_layout.addWidget(self.playback_slider)

        volume_row = QHBoxLayout()
        self.volume_label = QLabel()
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(saved_volume)
        self.volume_value = QLabel(f"{saved_volume}%")
        self.volume_value.setObjectName("mutedLabel")
        self.volume_value.setMinimumWidth(42)
        self.volume_value.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        volume_row.addWidget(self.volume_label)
        volume_row.addWidget(self.volume_slider, 1)
        volume_row.addWidget(self.volume_value)
        playback_layout.addLayout(volume_row)

        self.cue_summary = QLabel()
        self.cue_summary.setObjectName("mutedLabel")
        self.cue_summary.setWordWrap(True)
        lyrics_layout.addWidget(self.cue_summary)
        self.preview = QTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        lyrics_layout.addWidget(self.preview, 1)
        content_row = QHBoxLayout()
        content_row.setSpacing(10)
        content_row.addWidget(self.lyrics_group, 5)
        content_row.addWidget(self.playback_group, 4)
        lyrics_tab_layout = QVBoxLayout(self.lyrics_tab)
        lyrics_tab_layout.setContentsMargins(10, 10, 10, 10)
        lyrics_tab_layout.addLayout(content_row, 1)
        self.tabs.addTab(self.info_tab, "")
        self.analysis_panel = TrackAnalysisPanel()
        self.analysis_panel.set_results(analysis, structure)
        self.analysis_panel.analyze_requested.connect(self.analysis_requested)
        self.analysis_tab = QScrollArea()
        self.analysis_tab.setWidgetResizable(True)
        self.analysis_tab.setFrameShape(QFrame.Shape.NoFrame)
        self.analysis_tab.setWidget(self.analysis_panel)
        self.tabs.addTab(self.analysis_tab, "")
        self.tabs.addTab(self.lyrics_tab, "")
        video_layout = QVBoxLayout(self.video_tab)
        video_layout.setContentsMargins(12, 12, 12, 12)
        video_layout.setSpacing(10)
        self.video_scope_badge = QLabel()
        self.video_scope_badge.setObjectName("trackVideoScopeBadge")
        self.video_scope_badge.setWordWrap(True)
        self.video_help = QLabel()
        self.video_help.setObjectName("mutedLabel")
        self.video_help.setWordWrap(True)
        self.video_list_group = QGroupBox()
        video_list_layout = QVBoxLayout(self.video_list_group)
        video_list_header = QHBoxLayout()
        self.video_count_label = QLabel()
        self.video_count_label.setObjectName("mutedLabel")
        video_list_header.addStretch(1)
        video_list_header.addWidget(self.video_count_label)
        video_list_layout.addLayout(video_list_header)
        self.video_list = QListWidget()
        self.video_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        for video_path in self.selected_video_paths:
            self.video_list.addItem(video_path)
        self.video_empty_label = QLabel()
        self.video_empty_label.setObjectName("mutedLabel")
        self.video_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video_empty_label.setWordWrap(True)
        video_actions = QHBoxLayout()
        self.add_video_button = QPushButton()
        self.remove_video_button = QPushButton()
        self.video_up_button = QPushButton()
        self.video_down_button = QPushButton()
        video_actions.addWidget(self.add_video_button)
        video_actions.addWidget(self.remove_video_button)
        video_actions.addWidget(self.video_up_button)
        video_actions.addWidget(self.video_down_button)
        video_actions.addStretch(1)
        video_list_layout.addWidget(self.video_empty_label)
        video_list_layout.addWidget(self.video_list, 1)
        video_list_layout.addLayout(video_actions)
        video_layout.addWidget(self.video_scope_badge)
        video_layout.addWidget(self.video_help)
        video_layout.addWidget(self.video_list_group, 1)
        self.tabs.addTab(self.video_tab, "")
        self.audio_tab = self._build_audio_tab()
        self.tabs.addTab(self.audio_tab, "")
        root.addWidget(self.tabs, 1)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

        self.load_button.clicked.connect(self._load_lyrics)
        self.content_lyrics_button.clicked.connect(self._show_content_lyrics_menu)
        self.search_lyrics_button.clicked.connect(self._find_lyrics)
        self.edit_lrc_button.clicked.connect(self._edit_in_lrc_generator)
        self.clear_button.clicked.connect(self._clear_lyrics)
        self.change_cover_button.clicked.connect(self._choose_cover)
        self.reset_cover_button.clicked.connect(self._reset_cover)
        self.add_video_button.clicked.connect(self._add_track_videos)
        self.remove_video_button.clicked.connect(self._remove_track_videos)
        self.video_up_button.clicked.connect(lambda: self._move_track_video(-1))
        self.video_down_button.clicked.connect(lambda: self._move_track_video(1))
        self.video_list.itemSelectionChanged.connect(self._update_track_video_ui)
        self.video_list.currentRowChanged.connect(self._update_track_video_ui)
        self.earlier_button.clicked.connect(lambda: self._nudge_timing(-0.1))
        self.later_button.clicked.connect(lambda: self._nudge_timing(0.1))
        self.reset_button.clicked.connect(lambda: self.timing_offset_spin.setValue(0.0))
        self.timing_offset_spin.valueChanged.connect(self._refresh_preview)
        self.play_button.clicked.connect(self._toggle_playback)
        self.stop_button.clicked.connect(self._stop_playback)
        self.volume_slider.valueChanged.connect(self._set_volume)
        self.playback_slider.sliderMoved.connect(self._playback_position_changed)
        self.playback_slider.sliderReleased.connect(self._seek_playback)
        self.media_player.positionChanged.connect(self._player_position_changed)
        self.media_player.durationChanged.connect(self._playback_duration_changed)
        self.media_player.playbackStateChanged.connect(self._playback_state_changed)
        self.media_player.errorOccurred.connect(self._playback_error)
        self.media_player.mediaStatusChanged.connect(self._media_status_changed)
        self.tabs.currentChanged.connect(self._track_tab_changed)
        translator.language_changed.connect(self.retranslate)
        self.retranslate()
        self._refresh_cover()
        self._refresh_preview()
        self._playback_duration_changed(round(track.duration_seconds * 1000))
        self._update_track_video_ui()
        self._eq_timer.stop()
        self._update_audio_source()  # a saved EQ plays from the first Play

    # -- header ---------------------------------------------------------------

    def _build_header(self) -> QFrame:
        """Cover, title, artist · album and one line of at-a-glance facts, above every tab."""
        header = QFrame()
        header.setObjectName("trackDetailsHeader")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(10, 10, 14, 10)
        layout.setSpacing(12)
        self.header_cover = QLabel()
        self.header_cover.setFixedSize(68, 68)
        self.header_cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        text = QVBoxLayout()
        text.setSpacing(2)
        self.header_title = QLabel()
        self.header_title.setObjectName("panelTitle")
        self.header_title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.header_subtitle = QLabel()
        self.header_facts = QLabel()
        self.header_facts.setObjectName("mutedLabel")
        self.header_facts.setWordWrap(True)
        for label in (self.header_title, self.header_subtitle, self.header_facts):
            text.addWidget(label)
        text.addStretch(1)
        layout.addWidget(self.header_cover, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(text, 1)
        return header

    # -- audio: volume and EQ -----------------------------------------------------

    def _db_slider(self, orientation: Qt.Orientation, limits: tuple[float, float], value: float) -> QSlider:
        """A slider in 0.5 dB steps."""
        slider = QSlider(orientation)
        slider.setRange(round(limits[0] * 2), round(limits[1] * 2))
        slider.setPageStep(2)
        slider.setValue(round(value * 2))
        slider.valueChanged.connect(self._refresh_audio_labels)
        return slider

    def _build_audio_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self.audio_changes = {}
        self.track_audio_options = TrackAudioOptions(self.track, self.translator.is_korean)
        layout.addWidget(self.track_audio_options)
        self.track_volume_group = QGroupBox()
        volume_row = QHBoxLayout(self.track_volume_group)
        self.track_volume_slider = self._db_slider(
            Qt.Orientation.Horizontal, VOLUME_RANGE_DB, self.selected_volume_db,
        )
        self.track_volume_value = QLabel()
        self.track_volume_value.setMinimumWidth(64)
        self.track_volume_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        volume_row.addWidget(self.track_volume_slider, 1)
        volume_row.addWidget(self.track_volume_value)

        self.bass_group = QGroupBox()
        bass_row = QHBoxLayout(self.bass_group)
        self.bass_slider = self._db_slider(
            Qt.Orientation.Horizontal, (-BASS_LIMIT_DB, BASS_LIMIT_DB), self.selected_bass_db,
        )
        self.bass_value = QLabel()
        self.bass_value.setMinimumWidth(64)
        self.bass_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bass_row.addWidget(self.bass_slider, 1)
        bass_row.addWidget(self.bass_value)

        self.eq_group = QGroupBox()
        eq_row = QHBoxLayout(self.eq_group)
        eq_row.setSpacing(8)
        gains = self.selected_eq_db
        self.eq_sliders: list[QSlider] = []
        self.eq_values: list[QLabel] = []
        for frequency, gain in zip(EQ_BANDS_HZ, gains):
            column = QVBoxLayout()
            column.setSpacing(4)
            value = QLabel()
            value.setObjectName("mutedLabel")
            value.setAlignment(Qt.AlignmentFlag.AlignCenter)
            slider = self._db_slider(Qt.Orientation.Vertical, (-EQ_LIMIT_DB, EQ_LIMIT_DB), gain)
            slider.setMinimumHeight(136)
            name = QLabel(f"{frequency // 1000}k" if frequency >= 1000 else str(frequency))
            name.setAlignment(Qt.AlignmentFlag.AlignCenter)
            column.addWidget(value)
            column.addWidget(slider, 1, Qt.AlignmentFlag.AlignHCenter)
            column.addWidget(name)
            eq_row.addLayout(column)
            self.eq_sliders.append(slider)
            self.eq_values.append(value)

        actions = QHBoxLayout()
        self.eq_bypass_check = QCheckBox()
        self.eq_bypass_check.toggled.connect(self._update_audio_source)
        actions.addWidget(self.eq_bypass_check)
        actions.addStretch(1)
        self.reset_audio_button = QPushButton()
        self.reset_audio_button.clicked.connect(self._reset_audio)
        actions.addWidget(self.reset_audio_button)

        # The same player as the Lyrics tab, with its own transport here.
        self.audition_group = QGroupBox()
        audition = QVBoxLayout(self.audition_group)
        transport = QHBoxLayout()
        self.audio_play_button = QPushButton()
        self.audio_stop_button = QPushButton()
        self.quick_preview_button = QPushButton()
        self.quick_preview_button.clicked.connect(self._preview_from_current_position)
        self.audio_play_button.clicked.connect(self._toggle_playback)
        self.audio_stop_button.clicked.connect(self._stop_playback)
        self.audio_time = QLabel()
        self.audio_time.setObjectName("mutedLabel")
        self.eq_status = QLabel()
        self.eq_status.setObjectName("mutedLabel")
        transport.addWidget(self.audio_play_button)
        transport.addWidget(self.audio_stop_button)
        transport.addWidget(self.quick_preview_button)
        transport.addWidget(self.eq_status, 1)
        transport.addWidget(self.audio_time)
        self.audio_position_slider = QSlider(Qt.Orientation.Horizontal)
        self.audio_position_slider.setRange(0, self.playback_slider.maximum())
        self.audio_position_slider.setPageStep(5_000)
        self.audio_position_slider.sliderMoved.connect(self._playback_position_changed)
        self.audio_position_slider.sliderReleased.connect(self._seek_playback)
        audition.addLayout(transport)
        audition.addWidget(self.audio_position_slider)

        self.audio_help = QLabel()
        self.audio_help.setObjectName("mutedLabel")
        self.audio_help.setWordWrap(True)
        layout.addWidget(self.track_volume_group)
        layout.addWidget(self.bass_group)
        layout.addWidget(self.eq_group, 1)
        layout.addLayout(actions)
        layout.addWidget(self.audition_group)
        layout.addWidget(self.audio_help)
        self._refresh_audio_labels()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(tab)
        return scroll

    def _refresh_audio_labels(self, *_args: object) -> None:
        if not hasattr(self, "reset_audio_button"):
            return  # still building the tab
        self.track_volume_value.setText(f"{self.track_volume_slider.value() / 2:+.1f} dB")
        self.bass_value.setText(f"{self.bass_slider.value() / 2:+.1f} dB")
        for slider, label in zip(self.eq_sliders, self.eq_values):
            label.setText(f"{slider.value() / 2:+.1f}")
        self.reset_audio_button.setEnabled(
            any(slider.value() for slider in (self.track_volume_slider, self.bass_slider, *self.eq_sliders))
        )
        self._eq_timer.start()

    def _reset_audio(self) -> None:
        self.track_audio_options.model.setCurrentIndex(0)
        self.track_audio_options.key.setCurrentIndex(0)
        for slider in (self.track_volume_slider, self.bass_slider, *self.eq_sliders):
            slider.setValue(0)

    def _wanted_filter(self) -> str:
        if self.eq_bypass_check.isChecked():
            return ""
        return track_audio_filter(
            self.track_volume_slider.value() / 2,
            [slider.value() / 2 for slider in self.eq_sliders],
            self.bass_slider.value() / 2,
        )

    def _current_audio_position_ms(self) -> int:
        """Map the player position to the original song, even for short EQ samples."""
        if self._eq_requested_position_ms is not None:
            return self._eq_requested_position_ms
        if self._pending_resume is not None:
            return self._eq_clip_offset_ms + self._pending_resume[0]
        return self._eq_clip_offset_ms + self.media_player.position()

    def _start_changed_audition(self) -> bool:
        control = self.track_audio_options
        settings = (control.model.currentData(), control.pitch.value())
        if settings == self._audition_settings:
            return False
        self.media_player.pause()
        changes = render_changes(self, [control], self.ffmpeg_executable, self.translator.is_korean)
        if changes is not None:
            self._audition_settings = settings
            self._audition_path = ((changes[self.track.id]["processed_audio_path"] or self.track.file_path)
                                   if changes else self.track.playback_path)
            self._resume_after_preview_seek = True
            self._update_audio_source(force_start_ms=self._current_audio_position_ms())
        return True

    def _preview_from_current_position(self) -> None:
        """Audition the edited sound from the playhead, avoiding a full-track export."""
        if not self._audio_available:
            return
        if self._start_changed_audition():
            return
        if not self._wanted_filter():
            self.media_player.play()
            return
        self._resume_after_preview_seek = True
        self._update_audio_source(force_start_ms=self._current_audio_position_ms())

    def _update_audio_source(
        self, *_args: object, force_start_ms: int | None = None,
    ) -> None:
        """Fast 20-second EQ audition in Audio; full filtered source in Lyrics."""
        if not self._audio_available:
            return
        wanted = self._wanted_filter()
        segment = bool(wanted) and self.tabs.currentWidget() is self.audio_tab
        start_ms = max(
            0, int(force_start_ms if force_start_ms is not None else self._current_audio_position_ms()),
        ) if segment else 0
        if (
            force_start_ms is None and self._eq_state == "rendering"
            and wanted == self._eq_rendering_filter
            and segment == self._eq_rendering_segment
        ):
            return
        if (
            force_start_ms is None and wanted == self._eq_playing_filter
            and segment == self._eq_playing_segment
        ):
            self._set_eq_state("eq" if wanted else "original")
            return
        self._eq_generation += 1  # older asynchronous results must not replace new settings
        self._eq_cancel.set()
        self._eq_cancel = threading.Event()
        self._eq_rendering_filter = wanted
        self._eq_rendering_segment = segment
        self._eq_rendering_start_ms = start_ms
        if force_start_ms is not None:
            self._eq_requested_position_ms = force_start_ms
        if not wanted:
            self._swap_source(Path(self._audition_path), "")
            self._set_eq_state("original")
        else:
            if self._eq_dir is None:
                self._eq_dir = TemporaryDirectory(prefix="track-eq-", ignore_cleanup_errors=True)
            output = Path(self._eq_dir.name) / f"eq_{self._eq_generation}.flac"
            self._set_eq_state("rendering")
            threading.Thread(
                target=self._render_eq,
                args=(self._eq_generation, wanted, output, start_ms, segment, self._eq_cancel),
                daemon=True,
            ).start()

    def _render_eq(
        self, generation: int, audio_filter: str, output: Path,
        start_ms: int, segment: bool, cancel: threading.Event,
    ) -> None:
        """Worker thread: only the playhead window in Audio, full source in Lyrics."""
        try:
            try:
                self._eq_preview.render(
                    Path(self._audition_path), output, audio_filter, start_ms / 1000 if segment else 0,
                    EQ_PREVIEW_SECONDS if segment else None, cancel,
                )
                error = ""
            except AudioDecodeError:
                if self.ffmpeg_executable is None:
                    raise
                error = self._render_eq_ffmpeg(audio_filter, output, start_ms, segment, cancel)
            if cancel.is_set():
                raise CancelledError()
        except CancelledError:
            try:
                output.unlink(missing_ok=True)
            except OSError:
                pass
            return
        except (AudioDecodeError, OSError, subprocess.TimeoutExpired) as exc:
            error = str(exc)
        try:
            self.eq_rendered.emit(generation, audio_filter, "" if error else str(output), error)
        except RuntimeError:
            pass  # the dialog closed meanwhile

    def _render_eq_ffmpeg(
        self, audio_filter: str, output: Path, start_ms: int, segment: bool, cancel: threading.Event,
    ) -> str:
        command = [
            str(self.ffmpeg_executable), "-hide_banner", "-loglevel", "error", "-nostdin",
        ]
        if segment:
            command.extend(("-ss", f"{start_ms / 1000:.3f}"))
        command.extend((
            "-i", self._audition_path, "-vn", "-map", "0:a:0",
            "-af", f"{audio_filter},{EQ_PREVIEW_LIMITER}",
        ))
        if segment:
            command.extend(("-t", str(EQ_PREVIEW_SECONDS)))
        command.extend(("-c:a", "flac", "-compression_level", "0", "-y", str(output)))
        result = run_probe(command, cancel_event=cancel)
        return "" if result.returncode == 0 else (
            result.stderr.decode("utf-8", "replace").strip().splitlines()
            or [f"FFmpeg exited with {result.returncode}"])[-1]

    def _eq_render_finished(self, generation: int, audio_filter: str, path: str, error: str) -> None:
        if generation != self._eq_generation:
            if path:
                Path(path).unlink(missing_ok=True)
            return
        if error:
            if self.ffmpeg_executable is None:
                self._swap_source(Path(self._audition_path), "")
            else:
                self._eq_requested_position_ms = None
                self._resume_after_preview_seek = False
            self._eq_error = error
            self._set_eq_state("failed")
            return
        self._swap_source(
            Path(path), audio_filter,
            clip_offset_ms=self._eq_rendering_start_ms if self._eq_rendering_segment else 0,
            segment=self._eq_rendering_segment,
        )
        self._set_eq_state("eq")

    def _swap_source(
        self, path: Path, audio_filter: str, *, clip_offset_ms: int = 0,
        segment: bool = False,
    ) -> None:
        """Swap decoded audio without losing its absolute playhead or play/pause state."""
        playing = (
            self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            or self._resume_after_preview_seek
        )
        self._resume_after_preview_seek = False
        absolute_position = self._current_audio_position_ms()
        self._eq_requested_position_ms = None
        self._pending_resume = (max(0, absolute_position - clip_offset_ms), playing)
        previous = self.media_player.source().toLocalFile()
        self._eq_playing_filter = audio_filter
        self._eq_playing_segment = segment
        self._eq_clip_offset_ms = clip_offset_ms
        self.media_player.setSource(QUrl.fromLocalFile(str(path.resolve())))
        if self._eq_dir is not None and previous:
            try:
                if Path(previous).parent == Path(self._eq_dir.name):
                    Path(previous).unlink(missing_ok=True)
            except OSError:
                pass  # released when the dialog closes if Windows still holds this file

    def _media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._pending_resume is None or status not in (
            QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            return
        position, playing = self._pending_resume
        self._pending_resume = None
        self.media_player.setPosition(position)
        if playing:
            self.media_player.play()

    def _set_eq_state(self, state: str) -> None:
        self._eq_state = state
        korean = self.translator.is_korean
        bar = activity_for(self)
        if bar is not None and state == "rendering":
            bar.update(EQ_ACTIVITY, None, label="음량·EQ 미리듣기 준비" if korean else "Preparing volume/EQ preview",
                       detail=self.track.title or Path(self.track.file_path).name)
        elif bar is not None:
            bar.finish(EQ_ACTIVITY)
        self.eq_status.setText({
            "original": "원본 소리" if korean else "Original sound",
            "rendering": "오디오 미리듣기 준비…" if korean else "Preparing audio preview…",
            "eq": ("20초 구간 미리듣기" if korean else "20-second audition")
            if self._eq_playing_segment else
            ("볼륨/베이스/EQ 적용" if korean else "With volume/bass/EQ"),
            "failed": (f"EQ 미리듣기 실패: {self._eq_error}" if korean
                       else f"EQ preview failed: {self._eq_error}"),
        }[state])

    def _refresh_header(self, *_args: object) -> None:
        if not hasattr(self, "video_list"):
            return  # still building the tabs the header summarizes
        korean = self.translator.is_korean
        self.header_title.setText(self.title_edit.text().strip() or Path(self.track.file_path).stem)
        self.playback_track_title.setText(self.header_title.text())
        self.playback_track_artist.setText(
            self.artist_edit.text().strip()
            or ("아티스트 정보 없음" if korean else "Unknown artist")
        )
        self.header_subtitle.setText(" · ".join(
            value for value in (self.artist_edit.text().strip(), self.album_edit.text().strip()) if value
        ) or ("아티스트·앨범 정보 없음" if korean else "No artist or album"))
        facts = [self.track.duration_label]
        if self._file_facts.get("format"):
            facts.append(str(self._file_facts["format"]))
        if self._file_facts.get("sample_rate"):
            facts.append(f"{float(self._file_facts['sample_rate']) / 1000:g} kHz")
        count = len(self.selected_lyrics)
        facts.append(
            (f"가사 {count}줄" if count else "가사 없음") if korean
            else (f"{count} lyric lines" if count else "No lyrics")
        )
        videos = self.video_list.count()
        if videos:
            facts.append(f"영상 {videos}개" if korean else f"{videos} video(s)")
        analysis = self.analysis
        if analysis is not None and analysis.bpm is not None:
            camelot = key_to_camelot(analysis.key) if analysis.key else None
            facts.append(f"{analysis.bpm:.0f} BPM" + (f" · {camelot}" if camelot else ""))
        elif analysis is None:
            facts.append("분석 전" if korean else "Not analyzed")
        if not self._audio_available:
            facts.append("⚠ 음원 파일 없음" if korean else "⚠ Audio file missing")
        self.header_facts.setText("  ·  ".join(facts))
        pixmap = extract_track_cover(self.track.file_path, self.selected_cover_path)
        if pixmap.isNull():
            self.header_cover.setPixmap(QPixmap())
            self.header_cover.setText("♪")
            self.playback_artwork.setPixmap(QPixmap())
            self.playback_artwork.setText("♪")
        else:
            self.header_cover.setPixmap(pixmap.scaled(
                self.header_cover.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            ))
            self.playback_artwork.clear()
            self.playback_artwork.setPixmap(pixmap.scaled(
                self.playback_artwork.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            ))

    def _refresh_file_facts(self, korean: bool) -> None:
        facts = self._file_facts
        unknown = "알 수 없음" if korean else "Unknown"
        if not facts:
            for label in (self.format_label, self.quality_label, self.size_label):
                label.setText("파일을 찾을 수 없음" if korean else "File not found")
            return
        channels = facts.get("channels")
        channel_text = (
            {1: "모노" if korean else "Mono", 2: "스테레오" if korean else "Stereo"}.get(
                int(channels), f"{int(channels)}ch") if channels else ""
        )
        self.format_label.setText(" · ".join(
            part for part in (str(facts.get("format") or ""), channel_text) if part
        ) or unknown)
        quality = []
        if facts.get("bitrate"):
            quality.append(f"{round(float(facts['bitrate']) / 1000)} kbps")
        if facts.get("sample_rate"):
            quality.append(f"{float(facts['sample_rate']) / 1000:g} kHz")
        if facts.get("bits_per_sample"):
            quality.append(f"{facts['bits_per_sample']}-bit")
        self.quality_label.setText(" · ".join(quality) or unknown)
        size = float(facts["size"])
        self.size_label.setText(
            f"{size / 1024 ** 2:.1f} MB" if size >= 1024 ** 2 else f"{size / 1024:.0f} KB"
        )

    def _reveal_audio_file(self) -> None:
        """Show the audio file in Explorer (its folder elsewhere)."""
        path = Path(self.track.file_path)
        if sys.platform == "win32":
            QProcess.startDetached("explorer", ["/select,", str(path)])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))

    # -- analysis, run by MainWindow ---------------------------------------------

    def begin_analysis(self) -> None:
        self._analysis_error = ""
        self.analysis_panel.begin_analysis()

    def analysis_step(self, track_id: str, step: str, fraction: float) -> None:
        if track_id == self.track.id:
            self.analysis_panel.set_step(step, fraction)

    def analyses_received(self, analyses: dict) -> None:
        analysis = analyses.get(self.track.id)
        if analysis is not None:
            self.analysis = analysis
            self.analysis_panel.set_results(analysis)
            self._refresh_header()

    def structures_received(self, structures: dict) -> None:
        structure = structures.get(self.track.id)
        if structure is not None:
            self.analysis_panel.set_structure(structure)

    def analyses_failed(self, failures: dict) -> None:
        self._analysis_error = str(failures.get(self.track.id, "") or self._analysis_error)

    def analysis_running_changed(self, running: bool) -> None:
        if not running:
            self.analysis_panel.finish_analysis(self._analysis_error)

    def _nudge_timing(self, delta: float) -> None:
        self.timing_offset_spin.setValue(self.timing_offset_spin.value() + delta)

    def _add_track_videos(self) -> None:
        korean = self.translator.is_korean
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "곡 영상 추가" if korean else "Add track videos",
            "",
            "Video files (*.mp4 *.mov *.mkv *.webm *.avi *.m4v)",
        )
        existing = {str(Path(path).resolve()).casefold() for path in self.selected_video_paths}
        for raw_path in paths:
            resolved = str(Path(raw_path).resolve())
            if resolved.casefold() not in existing:
                self.selected_video_paths.append(resolved)
                self.video_list.addItem(resolved)
                existing.add(resolved.casefold())
        self._update_track_video_ui()

    def _remove_track_videos(self) -> None:
        for item in self.video_list.selectedItems():
            self.video_list.takeItem(self.video_list.row(item))
        self.selected_video_paths = [
            self.video_list.item(index).text()
            for index in range(self.video_list.count())
        ]
        self._update_track_video_ui()

    def _move_track_video(self, delta: int) -> None:
        """Reorder this track's sequence without changing any video settings."""
        row = self.video_list.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= self.video_list.count():
            return
        item = self.video_list.takeItem(row)
        self.video_list.insertItem(target, item)
        self.video_list.setCurrentRow(target)
        self.selected_video_paths = [
            self.video_list.item(index).text()
            for index in range(self.video_list.count())
        ]

    def _update_track_video_ui(self, *_args: object) -> None:
        count = self.video_list.count()
        korean = self.translator.is_korean
        self.video_count_label.setText(
            f"{count}개 영상" if korean else f"{count} video{'s' if count != 1 else ''}"
        )
        self.video_empty_label.setText(
            "아직 이 곡에 등록된 영상이 없습니다.\n‘영상 추가…’를 눌러 선택하세요."
            if korean else
            "No videos are assigned to this track yet.\nChoose ‘Add videos…’ to begin."
        )
        self.video_empty_label.setVisible(count == 0)
        self.video_list.setVisible(count > 0)
        selected = bool(self.video_list.selectedItems())
        row = self.video_list.currentRow()
        self.remove_video_button.setEnabled(selected)
        self.video_up_button.setEnabled(row > 0)
        self.video_down_button.setEnabled(0 <= row < count - 1)
        self._refresh_header()

    def _load_lyrics(self) -> None:
        korean = self.translator.is_korean
        path, _ = QFileDialog.getOpenFileName(
            self,
            "가사/자막 불러오기" if korean else "Load lyrics/subtitles",
            self.selected_lyrics_path,
            "Lyrics / subtitles (*.lrc *.srt *.vtt *.ttml)",
        )
        if path:
            self._apply_lyrics_from_path(path)

    def _show_content_lyrics_menu(self) -> None:
        """Pick a lyrics/subtitle file already imported into project content."""
        if not self._content_lyrics:
            return
        menu = QMenu(self)
        for name, path in self._content_lyrics:
            action = menu.addAction(name)
            action.setToolTip(path)
            action.triggered.connect(
                lambda _checked=False, target=path: self._apply_lyrics_from_path(target)
            )
        menu.exec(
            self.content_lyrics_button.mapToGlobal(
                self.content_lyrics_button.rect().bottomLeft()
            )
        )

    def _apply_lyrics_from_path(self, path: str) -> bool:
        """Load cues from ``path`` into the pending selection, or report an error."""
        try:
            cues = LyricsService.load(path)
        except LyricsError as error:
            self.preview.setPlainText(str(error))
            return False
        if not cues:
            self.preview.setPlainText(
                "인식할 수 있는 시간 정보가 없습니다. LRC/SRT/VTT/TTML 타임코드를 확인하세요. 기존 가사는 유지됩니다."
                if self.translator.is_korean else
                "No timed lyrics found. Check the LRC/SRT/VTT/TTML timestamps. Existing lyrics are retained."
            )
            return False
        self.selected_lyrics_path = str(Path(path).resolve())
        self.selected_lyrics = [cue.copy() for cue in cues]
        self._refresh_preview()
        return True

    def _find_lyrics(self) -> None:
        from copy import deepcopy
        from app.dialogs.lyrics_compare_dialog import LyricsCompareDialog
        from app.dialogs.lyrics_search_dialog import LyricsSearchDialog

        self.media_player.pause()
        snapshot = deepcopy(self.track)
        snapshot.title = self.title_edit.text().strip()
        snapshot.artist = self.artist_edit.text().strip()
        snapshot.album = self.album_edit.text().strip()

        def attach(document, _track_id):
            if self.selected_lyrics or self.selected_lyrics_path:
                comparison = LyricsCompareDialog(self.selected_lyrics, document.cues, self.selected_lyrics_path,
                                                 document.filename, self.translator, self)
                accepted = comparison.exec() == QDialog.DialogCode.Accepted and comparison.replace_requested
                comparison.deleteLater()
                if not accepted:
                    return False
            self.selected_lyrics = deepcopy(document.cues)
            self.selected_lyrics_path = ""
            self._refresh_preview()
            return True

        dialog = LyricsSearchDialog([snapshot], self.translator, self, initial_track_id=snapshot.id,
                                    on_attach=attach, staged=True)
        dialog.exec()
        dialog.deleteLater()

    def _translate_lyrics(self) -> None:
        from app.dialogs.lyrics_translation_dialog import LyricsTranslationDialog
        if not self.selected_lyrics:
            return
        dialog = LyricsTranslationDialog(self.selected_lyrics, self.translator, self,
            draft_key=self.track.id, style_callback=self.translation_style_callback)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.selected_lyrics = deepcopy(dialog.selected_cues)
            self._translation_draft_staged = True
            self._refresh_preview()
        dialog.deleteLater()

    def _clear_lyrics(self) -> None:
        self.selected_lyrics_path = ""
        self.selected_lyrics = []
        self._refresh_preview()

    def _choose_cover(self) -> None:
        korean = self.translator.is_korean
        path, _ = QFileDialog.getOpenFileName(
            self,
            "앨범 커버 선택" if korean else "Choose album cover",
            self.selected_cover_path,
            "Images (*.jpg *.jpeg *.png *.webp *.svg)",
        )
        if not path:
            return
        pixmap = extract_track_cover("", path)
        has_cover = not pixmap.isNull()
        if not has_cover:
            QMessageBox.warning(
                self,
                "이미지 불러오기 실패" if korean else "Could not load image",
                "선택한 파일을 앨범 커버로 사용할 수 없습니다."
                if korean else "The selected file cannot be used as album artwork.",
            )
            return
        self.selected_cover_path = str(Path(path).resolve())
        self._refresh_cover()

    def _reset_cover(self) -> None:
        self.selected_cover_path = ""
        self._refresh_cover()

    def _refresh_cover(self) -> None:
        korean = self.translator.is_korean
        pixmap = extract_track_cover(self.track.file_path, self.selected_cover_path)
        has_cover = not pixmap.isNull()
        if not has_cover:
            self.cover_preview.setPixmap(QPixmap())
            self.cover_preview.setText("앨범 커버 없음" if korean else "No album artwork")
        else:
            self.cover_preview.clear()
            self.cover_preview.setPixmap(pixmap.scaled(
                self.cover_preview.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))
        if self.selected_cover_path:
            path = Path(self.selected_cover_path)
            valid_override = path.is_file() and not extract_track_cover("", path).isNull()
            self.cover_source_label.setText(
                path.name if valid_override else
                (
                    "선택한 커버 없음 · 내장 커버 사용 중"
                    if korean else "Selected artwork missing · using embedded artwork"
                )
            )
            self.cover_source_label.setToolTip(str(path))
        else:
            self.cover_source_label.setText(
                (
                    "음원에 내장된 커버" if has_cover else "음원에 내장된 커버 없음"
                ) if korean else (
                    "Artwork embedded in the audio" if has_cover
                    else "No artwork embedded in the audio"
                )
            )
            self.cover_source_label.setToolTip(self.track.file_path)
        self.reset_cover_button.setEnabled(bool(self.selected_cover_path))
        self._refresh_header()

    def _edit_in_lrc_generator(self) -> None:
        """Choose a safe editing workflow before constructing the editor."""
        self.media_player.pause()
        cues = deepcopy(self.selected_lyrics)
        if not cues and self.selected_lyrics_path:
            try:
                cues = LyricsService.load(self.selected_lyrics_path)
            except LyricsError as error:
                QMessageBox.warning(self, "가사/자막 편집기" if self.translator.is_korean else "Lyrics/Subtitle Editor", str(error))
                return
        mode = choose_ttml_edit_mode(cues, self.selected_lyrics_path, self.translator, self)
        if mode == "cancel":
            return
        if mode == "delete":
            dialog = TtmlRowsDialog(cues, self.translator, self, title=self.title_edit.text().strip(), staged=True)
        else:
            dialog = LrcGeneratorDialog(
                [],
                self.translator,
                self,
                track_edit_mode=True,
                initial_audio_path=self.track.file_path,
                initial_cues=line_cues(cues) if mode == "convert" else cues,
                initial_title=self.title_edit.text().strip(),
                initial_artist=self.artist_edit.text().strip(),
            )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        edited_cues = dialog.timed_cues()
        self.selected_lyrics = deepcopy(edited_cues)
        self.selected_lyrics_path = str(dialog.saved_paths[-1].resolve()) if dialog.saved_paths else ""
        dialog.deleteLater()
        self._refresh_preview()
        # Editor completion stages lyrics here. Only this form's Apply button
        # commits the track and closes the form.
        self.edit_lrc_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _export_current_lyrics(self) -> None:
        korean = self.translator.is_korean
        title = "가사 내보내기" if korean else "Export lyrics"
        if not self.selected_lyrics:
            QMessageBox.warning(
                self, title,
                "먼저 시간 정보가 있는 가사를 등록하세요."
                if korean else "Attach timed lyrics before exporting.",
            )
            return
        labels = {
            "lrc": "LRC lyrics (*.lrc)",
            "srt": "SRT subtitles (*.srt)",
            "ttml": "TTML lyrics (*.ttml)",
        }
        formats = SubtitleExportService.track_formats(self.selected_lyrics)
        stem = project_export_stem(self.title_edit.text())
        selected, chosen_filter = QFileDialog.getSaveFileName(
            self, title, str(Path.home() / f"{stem} (export)"),
            ";;".join(labels[extension] for extension in formats), labels[formats[0]],
        )
        if not selected:
            return
        target = Path(selected)
        if target.suffix.lower().lstrip(".") not in labels:
            extension = next((extension for extension in formats if labels[extension] == chosen_filter), formats[0])
            target = target.with_name(f"{target.name}.{extension}")
            if target.is_file() and QMessageBox.question(
                self, title,
                "같은 이름의 파일을 바꿀까요?" if korean else "Replace the existing file?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        try:
            saved = SubtitleExportService.export_track_lyrics(
                self.selected_lyrics, target, timing_offset=self.timing_offset_spin.value(),
                title=self.title_edit.text().strip(), artist=self.artist_edit.text().strip(),
            )
        except LyricsError as error:
            QMessageBox.critical(
                self, title,
                f"가사 파일을 저장할 수 없습니다.\n{error}"
                if korean else f"Could not save the lyrics file.\n{error}",
            )
            return
        QMessageBox.information(
            self, title,
            f"현재 가사를 저장했습니다.\n{saved}" if korean else f"Saved the current lyrics.\n{saved}",
        )

    def _toggle_playback(self) -> None:
        """Play or pause the selected track without leaving the settings form."""
        if not self._audio_available:
            return
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._resume_after_preview_seek = False
            self.media_player.pause()
        elif not self._start_changed_audition():
            self.media_player.play()

    def _set_volume(self, value: int) -> None:
        """Apply and persist the volume shared with the full-video preview."""
        value = save_preview_volume(value)
        self.audio_output.setVolume(value / 100.0)
        self.volume_value.setText(f"{value}%")

    def _stop_playback(self) -> None:
        """Stop audio and reset the active source (the song or short EQ sample)."""
        self._resume_after_preview_seek = False
        self._eq_requested_position_ms = None
        self._pending_resume = None
        self.media_player.stop()
        self.media_player.setPosition(0)
        self._playback_position_changed(self._eq_clip_offset_ms)

    def _position_sliders(self) -> tuple[QSlider, ...]:
        """The Lyrics tab's and the Audio tab's position sliders (one player)."""
        audio = getattr(self, "audio_position_slider", None)
        return (self.playback_slider,) if audio is None else (self.playback_slider, audio)

    def _seek_playback(self) -> None:
        """Seek audio to the position chosen on whichever preview slider moved."""
        sender = self.sender()
        slider = sender if isinstance(sender, QSlider) else self.playback_slider
        target = slider.value()
        if self._audio_available:
            wanted = self._wanted_filter()
            audition = self.tabs.currentWidget() is self.audio_tab and wanted
            needs_segment = (
                not self._eq_playing_segment
                or wanted != self._eq_playing_filter
                or self._eq_requested_position_ms is not None
                or target < self._eq_clip_offset_ms
                or target >= self._eq_clip_offset_ms + round((EQ_PREVIEW_SECONDS - 2) * 1000)
            )
            if audition and needs_segment:
                self._resume_after_preview_seek = (
                    self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                    or self._resume_after_preview_seek
                )
                self.media_player.pause()
                self._update_audio_source(force_start_ms=target)
            else:
                if self._pending_resume is not None:
                    self._pending_resume = (max(0, target - self._eq_clip_offset_ms), self._pending_resume[1])
                self.media_player.setPosition(max(0, target - self._eq_clip_offset_ms))
        self._playback_position_changed(target)

    def _player_position_changed(self, position_ms: int) -> None:
        if self._eq_requested_position_ms is not None:
            return
        self._playback_position_changed(position_ms + self._eq_clip_offset_ms)

    def _playback_position_changed(self, position_ms: int) -> None:
        for slider in self._position_sliders():
            if not slider.isSliderDown():
                slider.setValue(max(0, position_ms))
        total_ms = max(self.playback_slider.maximum(), round(self.track.duration_seconds * 1000))
        text = f"{self._clock(position_ms)} / {self._clock(total_ms)}"
        self.playback_time.setText(text)
        if hasattr(self, "audio_time"):
            self.audio_time.setText(text)
        self._update_live_lyrics(position_ms)

    def _playback_duration_changed(self, duration_ms: int) -> None:
        # A fast EQ sample is only 20 s; never let that reduce the song ruler.
        if not self._eq_playing_segment:
            self._full_audio_duration_ms = max(self._full_audio_duration_ms, duration_ms)
        for slider in self._position_sliders():
            slider.setRange(0, self._full_audio_duration_ms)
        self._player_position_changed(self.media_player.position())

    def _playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        korean = self.translator.is_korean
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        text = ("일시정지" if korean else "Pause") if playing else ("재생" if korean else "Play")
        self.play_button.setText(text)
        self.audio_play_button.setText(text)
        self._update_karaoke_timer()

    def _track_tab_changed(self, _index: int) -> None:
        # The audio tab uses short, fast EQ samples. Lyrics keeps a complete
        # filtered track so its full-duration seeking and cue timing still work.
        self._eq_timer.stop()
        self._update_audio_source()
        self._update_karaoke_timer()
        if self.tabs.currentWidget() is self.lyrics_tab:
            self._reflow_live_lyrics()

    def _update_karaoke_timer(self) -> None:
        active = (
            self._audio_available
            and self._timed_ttml
            and self.tabs.currentWidget() is self.lyrics_tab
            and self.media_player.playbackState()
            == QMediaPlayer.PlaybackState.PlayingState
        )
        if active and not self._karaoke_timer.isActive():
            self._karaoke_timer.start()
        elif not active and self._karaoke_timer.isActive():
            self._karaoke_timer.stop()

    def _playback_error(
        self, _error: QMediaPlayer.Error, message: str = "",
    ) -> None:
        if not message:
            return
        korean = self.translator.is_korean
        self.playback_status.setText(
            f"오디오 재생 오류: {message}" if korean else f"Audio playback error: {message}"
        )
        self.playback_status.setVisible(True)

    def eventFilter(self, watched, event) -> bool:
        # Reflow the surrounding cues whenever the available lyric viewport
        # changes size. Do not continuously change the widget's geometry from
        # within a resize event, which would create a feedback loop.
        if watched is getattr(self, "lyrics_preview_host", None) and event.type() in (
            QEvent.Type.Resize, QEvent.Type.Show,
        ):
            size = (self.lyrics_preview_host.width(), self.lyrics_preview_host.height())
            if size != getattr(self, "_last_lyrics_size", None):
                self._last_lyrics_size = size
                QTimer.singleShot(0, self._reflow_live_lyrics)
        return super().eventFilter(watched, event)

    def _reflow_live_lyrics(self) -> None:
        if hasattr(self, "current_lyric") and hasattr(self, "timing_offset_spin"):
            self._update_live_lyrics(self._last_live_position_ms)

    def _update_live_lyrics(self, position_ms: int | None = None) -> None:
        """Sync TTML karaoke words and fit nearby cues to viewport height."""
        korean = self.translator.is_korean
        position = self.media_player.position() if position_ms is None else position_ms
        self._last_live_position_ms = max(0, position)
        if not self.selected_lyrics:
            self.current_lyric.clear_word_timing()
            self.previous_lyric.clear()
            self.next_lyric.clear()
            self.current_lyric.setText(
                "시간 정보가 있는 가사를 불러오세요."
                if korean else "Load timed lyrics to preview them here."
            )
            return
        lyric_seconds = position / 1000.0 + self.timing_offset_spin.value()
        cue_index = LyricsService.display_cue_index(self.selected_lyrics, lyric_seconds)
        if cue_index is None:
            return

        def cue_text(index: int) -> str:
            return LyricsService.decode_line_breaks(
                display_cue(self.selected_lyrics[index]).get("text", "")
            ).strip()

        if lyric_seconds + 0.0005 < float(self.selected_lyrics[0].get("start", 0)):
            starts_at = float(self.selected_lyrics[0]["start"]) - self.timing_offset_spin.value()
            self.previous_lyric.clear()
            self.current_lyric.clear_word_timing()
            self.current_lyric.setText(
                f"첫 가사 대기 · {self._timestamp(starts_at)}"
                if korean else f"Waiting for first lyric · {self._timestamp(starts_at)}"
            )
            current_indices: tuple[int, ...] = ()
            previous_indices: list[int] = []
            following_indices = list(range(min(20, len(self.selected_lyrics))))
        else:
            latest_started = cue_index
            has_ttml = getattr(self, "_has_ttml_lyrics", False)
            active: tuple[int, ...] = ()
            if has_ttml:
                active = LyricsService.active_cue_indices(self.selected_lyrics, lyric_seconds)
                if not active and lyric_seconds >= float(self.selected_lyrics[cue_index]["end"]):
                    active = LyricsService.last_ending_cue_indices(
                        self.selected_lyrics, lyric_seconds,
                    )
            current_indices = active or (cue_index,)
            # Keep the original overlapping-group order. An older, longer
            # sentence remains visible while the newer TTML line is sung.
            current_text = "\n".join(cue_text(index) for index in current_indices)
            if self.current_lyric.text() != current_text:
                self.current_lyric.setText(current_text)
            if any(self.selected_lyrics[index].get("words")
                   and self.selected_lyrics[index].get("format") == "ttml"
                   for index in current_indices):
                self.current_lyric.set_word_ranges(
                    KaraokeLyricLabel.ranges_for_cues(
                        [self.selected_lyrics[index] for index in current_indices],
                        lyric_seconds,
                    )
                )
            else:
                self.current_lyric.clear_word_timing()
            active_set = set(current_indices)
            previous_indices = [
                index for index in range(max(0, latest_started - 20), latest_started + 1)
                if index not in active_set
            ]
            following_indices = list(range(
                latest_started + 1,
                min(len(self.selected_lyrics), latest_started + 21),
            ))

        # Reserve the complete wrapped current group and distribute remaining
        # vertical space between preceding and following cue rows. In a gap
        # or at the start, spare space flows to whichever side has lyrics.
        viewport = self.lyrics_preview_host
        context_key = (
            tuple(current_indices),
            (viewport.width(), viewport.height()),
            id(self.selected_lyrics),
            lyric_seconds + 0.0005 < float(self.selected_lyrics[0].get("start", 0)),
        )
        if context_key == self._last_lyric_context_key:
            return
        self._last_lyric_context_key = context_key
        text_width = max(72, viewport.width() - 45)
        viewport_height = max(175, viewport.height())
        current_height = max(50, min(
            max(50, viewport_height - 16),
            self.current_lyric.fontMetrics().boundingRect(
                0, 0, text_width, 10_000,
                Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignHCenter,
                self.current_lyric.text(),
            ).height() + 18,
        ))
        self.current_lyric.setMinimumHeight(current_height)
        available = max(
            0, viewport_height - current_height
            - 2 * self.lyrics_preview_layout.spacing() - 14,
        )
        before, after = fit_context_lyrics(
            [cue_text(index) for index in reversed(previous_indices)],
            [cue_text(index) for index in following_indices],
            available_height=available,
            available_width=text_width,
            metrics=self.previous_lyric.fontMetrics(),
        )
        self.previous_lyric.setText("\n".join(before))
        self.next_lyric.setText("\n".join(after))

    @staticmethod
    def _clock(milliseconds: int) -> str:
        return format_clock(milliseconds // 1000)

    @staticmethod
    def _timestamp(seconds: float) -> str:
        milliseconds = max(0, round(seconds * 1000))
        minutes, remainder = divmod(milliseconds, 60_000)
        whole_seconds, fraction = divmod(remainder, 1000)
        return f"{minutes:02d}:{whole_seconds:02d}.{fraction:03d}"

    def _refresh_preview(self, _value: float = 0.0) -> None:
        korean = self.translator.is_korean
        offset = self.timing_offset_spin.value()
        self.lyrics_path.setText(
            self.selected_lyrics_path
            or (("프로젝트 내장 가사" if korean else "Lyrics embedded in project") if self.selected_lyrics else
                ("연결된 가사 파일이 없습니다." if korean else "No lyric file attached."))
        )
        self.clear_button.setEnabled(bool(self.selected_lyrics_path or self.selected_lyrics))
        self.edit_lrc_button.setEnabled(self._audio_available or bool(self.selected_lyrics))
        self.translate_lyrics_button.setEnabled(any(str(cue.get("text", "")).strip() for cue in self.selected_lyrics))
        translated_count = sum(bool(approved_translation(cue)) for cue in self.selected_lyrics)
        stale_count = sum(bool(cue.get("translation")) and not approved_translation(cue) for cue in self.selected_lyrics)
        self.translate_lyrics_button.setToolTip(
            "번역문을 검토·수정하거나 새로 번역합니다. 원문과 시간 정보는 유지됩니다."
            if korean else "Review, edit or translate lyrics. Original text and timing are preserved.")
        self.translation_attribution.setVisible(any(approved_translation(cue)
            and cue["translation"]["provider"] == "papago" for cue in self.selected_lyrics))
        self.export_lyrics_action.setEnabled(bool(self.selected_lyrics))
        self.detach_lyrics_action.setEnabled(bool(self.selected_lyrics_path or self.selected_lyrics))
        count = len(self.selected_lyrics)
        self._has_ttml_lyrics = any(
            cue.get("format") == "ttml" for cue in self.selected_lyrics
        )
        timed_ttml = any(
            cue.get("format") == "ttml" and cue.get("words")
            for cue in self.selected_lyrics
        )
        self._timed_ttml = timed_ttml
        self._last_lyric_context_key = None
        self._update_karaoke_timer()
        self.lyrics_mode_badge.setText(
            ("● TTML · 단어 동기화" if korean else "● TTML · Word sync")
            if timed_ttml else
            ("● 줄 동기화" if korean else "● Line sync")
        )
        self.cue_summary.setText(
            f"{count}개 타임코드 · 보정 적용 미리보기"
            if korean else f"{count} timed cues · adjusted preview"
        )
        if self.selected_lyrics != self.track.lyrics:
            self.cue_summary.setText(self.cue_summary.text() + (
                " · 아직 임시 변경입니다. 이 창에서 적용한 뒤 프로젝트를 저장하세요."
                if korean else " · Staged changes: Apply here, then save the project."))
            if self._translation_draft_staged:
                self.cue_summary.setText(self.cue_summary.text() + (
                    " 번역 복구 초안은 보관됩니다." if korean else " Translation recovery drafts are retained."))
        if translated_count:
            self.cue_summary.setText(self.cue_summary.text() + (
                f" · 번역 {translated_count}줄" if korean else f" · {translated_count} translated rows"))
        if stale_count:
            self.cue_summary.setText(self.cue_summary.text() + (
                f" · 번역 재검토 {stale_count}줄" if korean else f" · {stale_count} translations need review"))
        self._update_live_lyrics()
        self._refresh_header()
        if not self.selected_lyrics:
            self.preview.setPlainText(
                "시간 정보가 있는 가사를 불러오세요."
                if korean else "Load lyrics containing timing information."
            )
            return
        self.preview.clear()
        cursor = self.preview.textCursor()
        bracket_color, time_color, original_color, translation_color = (
            QTextCharFormat() for _ in range(4)
        )
        for style, color in (
            (bracket_color, "#F4E49A"), (time_color, "#FFAB92"),
            (original_color, "#FFFFFF"), (translation_color, "#A6ACAF"),
        ):
            style.setForeground(QColor(color))
        cursor.beginEditBlock()
        for index, cue in enumerate(self.selected_lyrics[:120]):
            if index:
                cursor.insertBlock()
            # A positive offset advances lyrics, so their display timestamp is
            # cue time minus the offset.
            start = float(cue.get("start", 0.0)) - offset
            text = LyricsService.decode_line_breaks(
                cue.get("text", "")
            ).replace("\n", " / ").strip()
            cursor.insertText("[", bracket_color)
            cursor.insertText(self._timestamp(start), time_color)
            cursor.insertText("]", bracket_color)
            cursor.insertText("  " + text, original_color)
            translated = approved_translation(cue)
            if translated:
                cursor.insertBlock()
                cursor.insertText("    → " + translated.replace("\n", " / "), translation_color)
        if count > 120:
            cursor.insertBlock()
            cursor.insertText(f"… +{count - 120}", translation_color)
        cursor.endEditBlock()
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        self.preview.setTextCursor(cursor)

    def _accept(self) -> None:
        korean = self.translator.is_korean
        if (self.selected_cover_path
                and extract_track_cover("", self.selected_cover_path).isNull()):
            QMessageBox.warning(
                self,
                "앨범 커버 확인 필요" if korean else "Check album artwork",
                "선택한 앨범 커버 파일을 찾거나 읽을 수 없습니다."
                if korean else "The selected album artwork is missing or unreadable.",
            )
            self.tabs.setCurrentIndex(0)
            return
        title = self.title_edit.text().strip()
        if not title:
            QMessageBox.warning(
                self,
                "곡 제목 필요" if korean else "Track title required",
                "곡 제목을 입력하세요." if korean else "Enter a title for this track.",
            )
            self.title_edit.setFocus()
            return
        changes = render_changes(self, [self.track_audio_options], self.ffmpeg_executable, korean)
        if changes is None:
            return
        self.audio_changes = changes.get(self.track.id, {})
        self.selected_title = title
        self.selected_artist = self.artist_edit.text().strip()
        self.selected_album = self.album_edit.text().strip()
        self.selected_timing_offset = self.timing_offset_spin.value()
        self.selected_video_paths = [
            self.video_list.item(index).text()
            for index in range(self.video_list.count())
        ]
        self.selected_volume_db = self.track_volume_slider.value() / 2
        eq = [slider.value() / 2 for slider in self.eq_sliders]
        self.selected_eq_db = eq if any(eq) else []
        self.selected_bass_db = self.bass_slider.value() / 2
        self.accept()

    def done(self, result: int) -> None:
        """Never leave preview audio playing after the form closes."""
        self.media_player.stop()
        self._karaoke_timer.stop()
        self._eq_timer.stop()
        self._eq_generation += 1  # drop any render still on its way
        self._eq_cancel.set()
        bar = activity_for(self)
        if bar is not None:
            bar.finish(EQ_ACTIVITY)
        if self._eq_dir is not None:
            self.media_player.setSource(QUrl())  # release the rendered file first
            self._eq_dir.cleanup()
            self._eq_dir = None
        super().done(result)

    def retranslate(self) -> None:
        self.translate_lyrics_button.setText("가사 번역…" if self.translator.is_korean else "Translate lyrics…")
        korean = self.translator.is_korean
        self.setWindowTitle("곡 정보/설정" if korean else "Track information/settings")
        self.tabs.setTabText(0, "곡 정보" if korean else "Track information")
        self.tabs.setTabText(1, "분석" if korean else "Analysis")
        self.tabs.setTabText(2, "가사 설정" if korean else "Lyrics settings")
        self.tabs.setTabText(3, "이 곡의 영상" if korean else "Videos for this track")
        self.tabs.setTabText(4, "오디오" if korean else "Audio")
        self.track_volume_group.setTitle("곡 볼륨" if korean else "Track volume")
        self.bass_group.setTitle("베이스 · 저음 강조" if korean else "Bass · low-frequency gain")
        self.eq_group.setTitle("8밴드 이퀄라이저 (dB)" if korean else "8-band equalizer (dB)")
        self.reset_audio_button.setText("초기화" if korean else "Reset")
        self.eq_bypass_check.setText("원본과 비교 (볼륨/베이스/EQ 끄기)" if korean
                                     else "Compare with original (bypass volume/bass/EQ)")
        self.quick_preview_button.setText("현재 위치부터 미리듣기" if korean else "Preview from playhead")
        self.audition_group.setTitle("미리듣기" if korean else "Listen")
        self.audio_stop_button.setText("정지" if korean else "Stop")
        for button in (self.audio_play_button, self.audio_stop_button,
                       self.quick_preview_button, self.eq_bypass_check):
            button.setEnabled(self._audio_available)
        self.audio_position_slider.setEnabled(self._audio_available)
        self._set_eq_state(self._eq_state)
        self.audio_help.setText(
            "이 곡에만 적용되며 미리보기와 내보내기에 반영됩니다. 전체 믹스는 여전히 -14 LUFS로 "
            "맞춰지므로, 볼륨은 다른 곡과 비교한 상대적인 크기를 조절합니다. "
            "8밴드 EQ와 베이스를 조절하면 현재 재생 위치부터 최대 20초만 빠르게 "
            "렌더링해 미리듣습니다. 다른 구간은 타임라인에서 이동하거나 버튼을 누르세요."
            if korean else
            "Adjusting the 8-band EQ or bass renders just 20 seconds from the current "
            "playhead for quicker audition. Seek or use the preview button for another section. "
            "All adjustments apply to this track in the mix and export."
        )
        self.analysis_panel.retranslate(korean)
        self.video_scope_badge.setText(
            "적용 범위 · 이 곡이 재생되는 동안만"
            if korean else "Scope · Only while this track is playing"
        )
        self.video_help.setText(
            "캔버스의 영상 요소에서 ‘곡마다 다른 영상 사용’을 선택하면 이 목록을 사용합니다. "
            "영상 요소의 크기·반복·속도·효과 설정은 그대로 적용됩니다."
            if korean else
            "Canvas video sources set to ‘Use different videos for each track’ use this list. "
            "The source's size, repeat, speed, and effects still apply."
        )
        self.video_list_group.setTitle(
            "재생 순서" if korean else "Playback order"
        )
        self.add_video_button.setText("영상 추가…" if korean else "Add videos…")
        self.remove_video_button.setText("선택 제거" if korean else "Remove selected")
        self.video_up_button.setText("위로" if korean else "Up")
        self.video_down_button.setText("아래로" if korean else "Down")
        self._update_track_video_ui()
        self.info_group.setTitle("기본 정보" if korean else "Basic information")
        self.cover_group.setTitle("앨범 커버" if korean else "Album artwork")
        self.change_cover_button.setText("이미지 변경…" if korean else "Change image…")
        self.reset_cover_button.setText("내장 커버 사용" if korean else "Use embedded artwork")
        self.cover_group.setToolTip(
            "프로젝트에서 사용할 곡별 커버입니다. 원본 음원의 태그는 변경하지 않습니다."
            if korean else
            "Per-track artwork stored by the project. Source audio tags are not changed."
        )
        info_names = ("제목", "아티스트", "앨범") if korean else ("Title", "Artist", "Album")
        for label, name in zip(self.info_name_labels, info_names):
            label.setText(name)
        self.file_group.setTitle("파일" if korean else "File")
        file_names = (
            ("위치", "재생 시간", "형식", "음질", "크기")
            if korean else ("Location", "Duration", "Format", "Quality", "Size")
        )
        for label, name in zip(self.file_name_labels, file_names):
            label.setText(name)
        self.reveal_file_button.setText("폴더에서 보기" if korean else "Show in folder")
        self.reveal_file_button.setToolTip(
            "탐색기에서 이 음원 파일을 선택해 보여 줍니다." if korean
            else "Show this audio file in the file manager."
        )
        self._refresh_file_facts(korean)
        metadata_tip = (
            "프로젝트에 저장할 곡 정보를 직접 수정할 수 있습니다. 원본 오디오 파일의 태그는 변경되지 않습니다."
            if korean else
            "Edit the track information stored in this project. The source audio file tags are not changed."
        )
        for field in self.metadata_edits:
            field.setToolTip(metadata_tip)
        self.lyrics_group.setTitle("가사 / 자막" if korean else "Lyrics / subtitles")
        self.playback_group.setTitle("노래와 가사 미리보기" if korean else "Audio and lyrics preview")
        self.load_button.setText("파일 불러오기…" if korean else "Load file…")
        self.content_lyrics_button.setText(
            "프로젝트 콘텐츠…" if korean else "From project content…"
        )
        self.content_lyrics_button.setToolTip(
            "프로젝트 콘텐츠에 추가한 가사·자막 파일을 이 곡에 연결합니다."
            if korean else
            "Attach a lyrics/subtitle file already in Project Content to this track."
        )
        self.edit_lrc_button.setText(
            "편집기 열기…" if korean else "Open editor…"
        )
        self.edit_lrc_button.setToolTip(
            "가사/자막 편집기를 엽니다. TTML은 LRC 변환 또는 줄 삭제 전용 모드를 먼저 선택합니다."
            if korean else
            "Open the Lyrics/Subtitle Editor. For TTML, choose LRC conversion or line deletion first."
        )
        self.search_lyrics_button.setText("가사 검색 및 가져오기…" if korean else "Search && Import Lyrics…")
        self.import_lyrics_button.setText("가져오기…" if korean else "Import…")
        self.import_file_action.setText("파일에서 불러오기…" if korean else "Load from file…")
        self.import_search_action.setText("온라인 가사 검색…" if korean else "Search lyrics online…")
        self.import_content_menu.setTitle("프로젝트 콘텐츠에서" if korean else "From project content")
        self.more_lyrics_button.setText("더보기" if korean else "More")
        self.export_lyrics_action.setText("가사 내보내기…" if korean else "Export lyrics…")
        self.detach_lyrics_action.setText("가사 연결 해제" if korean else "Detach lyrics")
        self.timing_toggle.setText("타이밍 보정" if korean else "Timing adjustment")
        self.export_lyrics_action.setToolTip(
            "곡별 타이밍 보정을 적용합니다. 단어 시간이 있는 가사는 TTML로도 저장할 수 있습니다."
            if korean else
            "Applies the track timing offset. Word-timed lyrics can also be saved as TTML."
        )
        self.clear_button.setText("연결 해제" if korean else "Detach")
        self.timing_label.setText("곡별 타이밍 보정" if korean else "Per-track timing offset")
        self.reset_button.setText("초기화" if korean else "Reset")
        self.play_button.setText("재생" if korean else "Play")
        self.stop_button.setText("정지" if korean else "Stop")
        self.volume_label.setText("볼륨" if korean else "Volume")
        self.play_button.setEnabled(self._audio_available)
        self.stop_button.setEnabled(self._audio_available)
        self.playback_slider.setEnabled(self._audio_available)
        if self._audio_available:
            self.playback_status.setText(
                "재생 위치에 맞춰 가사를 표시합니다."
                if korean else "Lyrics follow the current playback position."
            )
        else:
            self.playback_status.setText(
                "음원 파일을 찾을 수 없어 재생할 수 없습니다."
                if korean else "The audio file is missing and cannot be played."
            )
        self._playback_state_changed(self.media_player.playbackState())
        self.earlier_button.setToolTip(
            "가사를 0.1초 늦게 표시" if korean else "Show lyrics 0.1 seconds later"
        )
        self.later_button.setToolTip(
            "가사를 0.1초 빠르게 표시" if korean else "Show lyrics 0.1 seconds earlier"
        )
        self.timing_help.setText(
            "양수 값은 가사를 더 빠르게, 음수 값은 더 늦게 표시합니다. 이 값은 현재 곡에만 적용되며 가사 요소의 공통 보정값과 합산됩니다."
            if korean else
            "Positive values show lyrics earlier; negative values show them later. This applies only to the current track and is added to the Lyrics source's global offset."
        )
        save_button = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        if save_button is not None:
            save_button.setText("적용" if korean else "Apply")
        cancel_button = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_button is not None:
            cancel_button.setText("취소" if korean else "Cancel")
        self._refresh_cover()
        self._refresh_preview()
