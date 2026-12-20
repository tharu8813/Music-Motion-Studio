"""Inspector panel for editing the active Source."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from PySide6.QtCore import Qt, QSettings, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSlider,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.dialogs.online_font_dialog import OnlineFontDialog
from app.services.online_fonts import iter_downloaded_fonts
from app.inspector.font_family_combo import FontFamilyCombo
from app.inspector.editors import (
    album_cover_editor,
    audio_level_meter_editor,
    audio_visualizer_editor,
    audio_waveform_editor,
    background_editor,
    image_editor,
    logo_editor,
    lyrics_editor,
    now_playing_editor,
    particle_overlay_editor,
    progress_editor,
    shape_editor,
    text_editor,
    time_editor,
    track_list_editor,
    video_editor,
    watermark_editor,
)
from app.inspector.editors.audio_level_meter_editor import LevelMeterSection
from app.inspector.editors.audio_visualizer_editor import VisualizerSection
from app.animation.now_playing import KARAOKE_STYLES
from app.animation.curves import ANIMATION_CHOICES
from app.inspector.editors.base import MotionSection, TypographySection, shows_mask
from app.inspector.editors.lyrics_editor import LyricsSection
from app.inspector.editors.now_playing_editor import NowPlayingSection
from app.inspector.editors.album_cover_editor import AlbumDiscSection
from app.inspector.editors.particle_overlay_editor import ParticleSection
from app.inspector.editors.track_list_editor import TrackListSection
from app.models.source import (
    FLASH_FIELDS, MUSIC_REACTIVE_SOURCE_TYPES, SCREEN_EFFECT_DEFAULTS,
    SCREEN_EFFECT_PARAM_FIELDS, SCREEN_EFFECT_TYPES, SHAPE_KINDS,
    TEXT_SOURCE_TYPES, Source, SourceType,
)
from app.models.source_registry import source_registry
from app.dialogs.color_editor_dialog import ColorEditorDialog
from app.dialogs.lyrics_line_style_dialog import LyricsLineStyleDialog
from app.dialogs.lyrics_animation_dialog import LyricsAnimationDialog
from app.dialogs.text_editor_dialog import TextEditorDialog
from app.dialogs.video_source_dialog import VideoSourceDialog
from app.services.source_store import SourceStore
from app.inspector.selection_binding import SelectionPropertyBinding, read_property
from app.inspector.mixed_property_presentation import MixedPropertyPresentation
from app.inspector.navigation import CATEGORY_LABELS, CATEGORY_OWNER, consolidate_pages
from app.utils.font_loader import load_application_font
from app.utils.i18n import Translator
from app.widgets.token_text_editor import TokenLineEdit
from app.widgets.visual_preset_combo import VisualPresetComboBox


class _CollapsibleGroup(QWidget):
    """A titled, collapsible sub-section that holds a small form of fields.

    Used to break a crowded property tab (a visualizer or track list can expose
    a dozen-plus fields) into a few labelled, foldable groups.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("inspectorSection")
        self.field_keys: list[str] = []
        self._title = ""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 0)
        outer.setSpacing(0)
        self.header = QPushButton()
        self.header.setObjectName("inspectorSectionHeader")
        self.header.setCheckable(True)
        self.header.setChecked(True)
        self.header.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header.toggled.connect(self._on_toggled)
        outer.addWidget(self.header)
        self._body = QWidget()
        self._body.setObjectName("inspectorSectionBody")
        self.form = QFormLayout(self._body)
        self.form.setContentsMargins(9, 8, 2, 2)
        self.form.setSpacing(7)
        outer.addWidget(self._body)

    def set_title(self, title: str) -> None:
        self._title = title
        self._sync_header()

    def add_field(self, label: QLabel, widget: QWidget) -> None:
        self.form.addRow(label, widget)

    def _on_toggled(self, expanded: bool) -> None:
        self._body.setVisible(expanded)
        self._sync_header()

    def _sync_header(self) -> None:
        self.header.setText(
            f"{'▾' if self.header.isChecked() else '▸'}  {self._title}"
        )


class SourceInspector(QScrollArea):
    """Editable property panel with guarded, two-way SourceStore binding."""

    animation_preview_requested = Signal(str)
    font_preview_requested = Signal(object, str)
    custom_motion_requested = Signal(str, str)

    _SCREEN_EFFECT_LABELS: dict[str, tuple[str, str]] = {
        "side_flash": ("측면 플래시", "Side Flash"),
        "vignette": ("비네트", "Vignette"),
        "chromatic_aberration": ("색수차", "Chromatic Aberration"),
        "film_grain": ("필름 그레인", "Film Grain"),
        "crt_scanlines": ("CRT 스캔라인", "CRT Scanlines"),
        "dreamy_bloom": ("드림 글로우", "Dreamy Glow"),
        "vhs_retro": ("VHS 레트로", "VHS Retro"),
    }

    _SCREEN_EFFECT_PARAM_LABELS: dict[str, dict[str, tuple[str, str]]] = {
        "vignette": {
            "screen_effect_intensity": ("강도", "Intensity"),
            "screen_effect_size": ("범위", "Radius"),
            "screen_effect_softness": ("부드러움", "Softness"),
            "screen_effect_speed": ("호흡 속도", "Pulse speed"),
        },
        "chromatic_aberration": {
            "screen_effect_intensity": ("강도", "Intensity"),
            "screen_effect_size": ("가장자리 집중", "Edge bias"),
            "screen_effect_softness": ("부드러움", "Softness"),
            "screen_effect_speed": ("움직임", "Drift speed"),
        },
        "film_grain": {
            "screen_effect_intensity": ("입자 강도", "Grain strength"),
            "screen_effect_size": ("입자 크기", "Grain size"),
            "screen_effect_softness": ("색 바램", "Matte fade"),
            "screen_effect_speed": ("깜빡임 속도", "Flicker speed"),
        },
        "crt_scanlines": {
            "screen_effect_intensity": ("라인 강도", "Line strength"),
            "screen_effect_size": ("라인 간격", "Line spacing"),
            "screen_effect_softness": ("곡률 음영", "Curvature vignette"),
            "screen_effect_speed": ("흐름·깜빡임", "Roll & flicker"),
        },
        "dreamy_bloom": {
            "screen_effect_intensity": ("글로우 강도", "Glow strength"),
            "screen_effect_size": ("퍼짐 범위", "Spread"),
            "screen_effect_softness": ("반응 민감도", "Sensitivity"),
            "screen_effect_speed": ("호흡 속도", "Pulse speed"),
        },
        "vhs_retro": {
            "screen_effect_intensity": ("왜곡 강도", "Distortion"),
            "screen_effect_size": ("트래킹 노이즈", "Tracking noise"),
            "screen_effect_softness": ("색 번짐", "Chroma bleed"),
            "screen_effect_speed": ("테이프 속도", "Tape speed"),
        },
    }

    _ANIMATION_LABELS = {
        "none": ("없음", "None"), "fade": ("페이드", "Fade"),
        "slide_left": ("왼쪽 슬라이드", "Slide left"),
        "slide_right": ("오른쪽 슬라이드", "Slide right"),
        "slide_up": ("위쪽 슬라이드", "Slide up"),
        "slide_down": ("아래쪽 슬라이드", "Slide down"),
        "zoom": ("줌", "Zoom"), "zoom_out": ("줌 아웃", "Zoom out"),
        "pop": ("팝", "Pop"), "bounce": ("통통 튀기", "Bounce"),
        "rise": ("떠오르기", "Rise"), "drop": ("떨어지기", "Drop"),
        "rotate": ("회전", "Rotate"), "spin": ("스핀", "Spin"),
        "swing": ("흔들며 등장", "Swing"), "flip": ("뒤집기", "Flip"),
        "custom": ("키프레임으로 만들기...", "Create with keyframes..."),
    }

    IMAGE_BACKED_TYPES = {
        SourceType.IMAGE,
        SourceType.VIDEO,
        SourceType.BACKGROUND,
        SourceType.ALBUM_COVER,
        SourceType.LOGO,
        SourceType.WATERMARK,
    }

    def __init__(self, store: SourceStore, translator: Translator,
                 parent: QWidget | None = None,
                 tracks_provider: Callable[[], list] | None = None,
                 artboard_size: Callable[[], tuple[float, float]] | None = None) -> None:
        super().__init__(parent)
        self.store = store
        self.property_binding = SelectionPropertyBinding(store)
        self.mixed_presentation = MixedPropertyPresentation(self)
        self.translator = translator
        self._tracks_provider = tracks_provider
        self._artboard_size = artboard_size
        self._updating = False
        self._applying_batch = False
        self._source_id: str | None = None
        self._source_ids: tuple[str, ...] = ()
        self._mixed_fields: set[str] = set()
        self._dirty_line_fields: set[str] = set()
        self._form_labels: dict[str, QLabel] = {}
        self._field_widgets: dict[str, QWidget] = {}
        self._field_hosts: dict[str, QWidget] = {}
        self._slider_hosts: dict[QWidget, QWidget] = {}
        self._linked_sliders: dict[QWidget, QSlider] = {}
        self._field_visibility: dict[str, bool] = {}
        # Field keys whose widget visibility waits for the outermost
        # _batched_field_visibility block to end; None outside a batch.
        self._deferred_field_visibility: set[str] | None = None
        self._field_visibility_batch_depth = 0
        self.setMinimumWidth(290)
        # Only category bodies scroll. Height-for-width on the outer form
        # otherwise expands the entire panel and moves its navigation away.
        self.setWidgetResizable(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setObjectName("sourceInspector")
        self._content = QWidget()
        self._content.setObjectName("inspectorContent")
        self._content.setMinimumWidth(0)
        self._content.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored,
        )
        self.setWidget(self._content)
        self.empty_state = QLabel(self.viewport())
        self.empty_state.setObjectName("inspectorEmptyState")
        self.empty_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state.setWordWrap(True)
        self.empty_state.setContentsMargins(28, 28, 28, 28)
        self.empty_state.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout = QVBoxLayout(self._content)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)
        self.title = QLabel("Inspector")
        self.title.setObjectName("panelTitle")
        self.subtitle = QLabel("Select an object to edit its properties.")
        self.subtitle.setObjectName("mutedLabel")
        self.subtitle.setWordWrap(True)
        layout.addWidget(self.title)
        layout.addWidget(self.subtitle)
        self.lyrics_mode_note = QLabel()
        self.lyrics_mode_note.setObjectName("mutedLabel")
        self.lyrics_mode_note.setWordWrap(True)
        self.lyrics_mode_note.hide()
        self._lyrics_locked_fields = set()
        layout.addWidget(self.lyrics_mode_note)

        self.property_search = QLineEdit()
        self.property_search.setObjectName("inspectorPropertySearch")
        self.property_search.setClearButtonEnabled(True)
        self.property_search_results = QComboBox()
        self.property_search_results.setObjectName("inspectorPropertySearchResults")
        self.property_search_results.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.property_search_results.hide()
        layout.addWidget(self.property_search)
        layout.addWidget(self.property_search_results)

        self.category_selector = QComboBox()
        self.category_selector.setObjectName("inspectorCategorySelector")
        self.category_selector.hide()
        layout.addWidget(self.category_selector)

        self.property_tabs = QTabWidget()
        self.property_tabs.setObjectName("inspectorPropertyTabs")
        self.property_tabs.setDocumentMode(True)
        self.property_tabs.tabBar().setExpanding(False)
        self.property_tabs.tabBar().setUsesScrollButtons(True)
        layout.addWidget(self.property_tabs, 1)

        def property_page(name: str) -> tuple[QWidget, QFormLayout]:
            page = QWidget()
            page.setObjectName(f"inspector{name.title()}Page")
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(8, 12, 8, 14)
            page_layout.setSpacing(0)
            form = QFormLayout()
            page_layout.addLayout(form)
            page_layout.addStretch()
            return page, form

        self.content_group, content_form = property_page("special")
        self.transform_group, transform = property_page("layout")
        self.text_group, text_form = property_page("text")
        self.appearance_group, shape_form = property_page("shape")
        self.fill_group, fill_form = property_page("fill")
        self.filter_group, filter_form = property_page("filter")
        self.animation_group, animation_form = property_page("animation")
        self.other_group, other_form = property_page("other")
        consolidate_pages(self)
        self._category_pages = {
            "special": self.content_group,
            "layout": self.transform_group,
            "shape": self.appearance_group,
            "animation": self.animation_group,
            "other": self.other_group,
        }
        self._category_forms = {
            "special": content_form,
            "layout": transform,
            "text": text_form,
            "shape": shape_form,
            "fill": fill_form,
            "filter": filter_form,
            "animation": animation_form,
            "other": other_form,
        }
        self._field_categories: dict[str, str] = {}
        self._field_sections: dict[str, tuple[str, str]] = {}
        self._sections: dict[tuple[str, str], _CollapsibleGroup] = {}
        self._tab_indices = {}
        self._category_scrolls = {}
        for category, page in self._category_pages.items():
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            scroll.setWidget(page)
            self._category_scrolls[category] = scroll
            self._tab_indices[category] = self.property_tabs.addTab(scroll, "")
        saved_tab = QSettings().value("inspector/property_tab", 0, type=int)
        self.property_tabs.setCurrentIndex(
            max(0, min(self.property_tabs.count() - 1, int(saved_tab)))
        )
        self.property_tabs.currentChanged.connect(self._remember_property_tab)
        self.property_tabs.currentChanged.connect(self._update_property_navigation)
        self.category_selector.currentIndexChanged.connect(self._choose_property_category)

        self.name_edit = QLineEdit()
        self.text_edit = TokenLineEdit(translator)
        self.expand_text_button = QPushButton()
        self.expand_text_button.setObjectName("compactButton")
        text_row = QWidget()
        text_layout = QHBoxLayout(text_row)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(5)
        text_layout.addWidget(self.text_edit, 1)
        text_layout.addWidget(self.expand_text_button)
        self.file_path_edit = QLineEdit()
        self.file_path_edit.setReadOnly(True)
        self.file_button = QPushButton()
        self.clear_file_button = QPushButton()
        file_row = QWidget()
        file_layout = QHBoxLayout(file_row)
        file_layout.setContentsMargins(0, 0, 0, 0)
        file_layout.setSpacing(5)
        file_layout.addWidget(self.file_path_edit, 1)
        file_layout.addWidget(self.file_button)
        file_layout.addWidget(self.clear_file_button)
        self._add_labeled_row(transform, "name", self.name_edit)
        self._add_labeled_row(text_form, "text", text_row)
        self._add_labeled_row(content_form, "file", file_row)
        self.video_settings_button = QPushButton()
        self._add_labeled_row(content_form, "video_settings", self.video_settings_button)

        self.shape_kind_combo = VisualPresetComboBox("shape")
        for value in SHAPE_KINDS:
            self.shape_kind_combo.addItem(value, value)
        self.progress_style_combo = VisualPresetComboBox("progress")
        for label, value in (
            ("Rounded", "rounded"), ("Spotify", "spotify"), ("Apple Music", "apple"),
            ("YouTube", "youtube"), ("Gradient", "gradient"),
            ("Segments", "segments"), ("Rail", "rail"), ("Neon", "neon"),
        ):
            self.progress_style_combo.addItem(label, value)
        self.visualizer = VisualizerSection(self._spin)
        self.text_alignment_combo = QComboBox()
        for label, value in (("Left", "left"), ("Center", "center"), ("Right", "right")):
            self.text_alignment_combo.addItem(label, value)
        self.text_overflow_combo = QComboBox()
        for label, value in (
            ("Automatic wrap", "wrap"),
            ("Ellipsis (…)", "ellipsis"),
            ("Clip", "clip"),
        ):
            self.text_overflow_combo.addItem(label, value)
        self.text_cycle_enabled_check = QCheckBox()
        self.text_cycle_interval_spin = self._spin(0.5, 120.0, 0.5)
        self.text_cycle_interval_spin.setSuffix(" s")
        self.text_cycle_transition_combo = QComboBox()
        for label, value in (
            ("None", "none"),
            ("Fade", "fade"),
            ("Slide up", "slide_up"),
            ("Slide down", "slide_down"),
        ):
            self.text_cycle_transition_combo.addItem(label, value)
        self.text_cycle_transition_duration_spin = self._spin(0.05, 2.0, 0.05)
        self.text_cycle_transition_duration_spin.setSuffix(" s")
        self.time_format_combo = QComboBox()
        for label, value in (
            ("Automatic", "HH:mm"), ("Minutes:seconds", "mm:ss"),
            ("Hours:minutes:seconds", "HH:mm:ss"),
        ):
            self.time_format_combo.addItem(label, value)
        self.title_feat_mode_combo = QComboBox()
        for label, value in (
            ("Original", "none"),
            ("First N + ... (feat. A, B...)", "ellipsis"),
            ("First + count (feat. A 외 N명)", "count"),
            ("Hide featuring (Title only)", "remove"),
            ("First...last (feat. A...Z)", "first_last"),
        ):
            self.title_feat_mode_combo.addItem(label, value)
        self.title_feat_max_artists_spin = QSpinBox()
        self.title_feat_max_artists_spin.setRange(1, 10)
        self.title_feat_max_artists_spin.setValue(2)
        self.image_fit_combo = QComboBox()
        for label, value in (("Cover", "cover"), ("Contain", "contain"), ("Stretch", "stretch")):
            self.image_fit_combo.addItem(label, value)
        self.background_mode_combo = QComboBox()
        for label, value in (("Color / gradient", "color"), ("Image", "image"),
                             ("Current album cover", "album_art")):
            self.background_mode_combo.addItem(label, value)
        self.background_ambient_check = QCheckBox()
        self.background_ambient_style_combo = VisualPresetComboBox("ambient")
        from app.preview.album_art import AMBIENT_STYLE_LABELS
        for value, labels in AMBIENT_STYLE_LABELS.items():
            self.background_ambient_style_combo.addItem(labels[1], value)
        self.background_ambient_blur_spin = self._spin(0, 80, 1)
        self.background_ambient_motion_spin = self._spin(0, 3, 0.1)
        self.background_bass_reactive_check = QCheckBox()
        self.background_bass_strength_spin = self._spin(0, 0.2, 0.01)
        self.background_track_transition_check = QCheckBox()
        self.background_track_transition_seconds_spin = self._spin(0.2, 3.0, 0.1)
        self.progress_value_spin = self._spin(0, 1, 0.01)
        self.progress_track_color_button = self._color_button()
        self.progress_mode_combo = QComboBox()
        for label, value in (("Current track", "track"), ("Whole video", "video")):
            self.progress_mode_combo.addItem(label, value)
        self.progress_knob_combo = VisualPresetComboBox("knob")
        for label, value in (("Style default", "auto"), ("None", "none"),
                             ("Circle", "circle"), ("Bar", "bar")):
            self.progress_knob_combo.addItem(label, value)
        self.album_frame_combo = VisualPresetComboBox("album_frame")
        for label, value in (
            ("Rounded", "rounded"), ("Circle", "circle"),
            ("Polaroid", "polaroid"), ("Glass", "glass"),
            ("Vinyl", "vinyl"), ("Filmstrip", "filmstrip"), ("CD player", "cd"),
        ):
            self.album_frame_combo.addItem(label, value)
        self.album_disc = AlbumDiscSection(self._spin, self._color_button)
        self.track_list = TrackListSection(self._spin, self._color_button)
        self.now_playing = NowPlayingSection(self._spin, self._color_button)
        self.lyrics = LyricsSection(self._spin, self._color_button)
        self.lyrics_line_styles_button = QPushButton()
        self.lyrics_translation_style_button = QPushButton()
        self.lyrics_translation_style_button.clicked.connect(self._open_lyrics_translation_style)
        self.lyrics_transition_button = QPushButton()
        self.lyrics_animation_button = QPushButton()
        self.typography = TypographySection(self._spin)
        self.motion = MotionSection(self._spin)
        self.visualizer_center_cover_button = QPushButton()
        self.waveform_style_combo = VisualPresetComboBox("waveform")
        for label, value in (("Line", "line"), ("Filled", "filled"), ("Mirror", "mirror")):
            self.waveform_style_combo.addItem(label, value)
        self.level_meter = LevelMeterSection(self._spin, self._color_button)
        self.screen_effect_type_combo = QComboBox()
        for effect_type in SCREEN_EFFECT_TYPES:
            ko_name, en_name = self._SCREEN_EFFECT_LABELS[effect_type]
            self.screen_effect_type_combo.addItem(ko_name if self.translator.is_korean else en_name, effect_type)
        self.screen_effect_type_combo.currentIndexChanged.connect(self._on_screen_effect_type_changed)
        self._add_labeled_row(content_form, "screen_effect_type", self.screen_effect_type_combo)
        self.flash_controls = {}
        for key in FLASH_FIELDS:
            spin = self._spin(0, 100, 1)
            spin.setDecimals(0)
            self._slider_spin_editor(spin)
            self._add_labeled_row(content_form, key, spin)
            spin.valueChanged.connect(lambda value, field=key: self._update(field, int(value)))
            self.flash_controls[key] = spin
        self.screen_effect_controls = {}
        for key in SCREEN_EFFECT_PARAM_FIELDS:
            spin = self._spin(0, 100, 1)
            spin.setDecimals(0)
            self._slider_spin_editor(spin)
            self._add_labeled_row(content_form, key, spin)
            spin.valueChanged.connect(lambda value, field=key: self._update(field, int(value)))
            self.screen_effect_controls[key] = spin
        self.particle = ParticleSection(self._spin, self._color_button)
        self._add_labeled_row(content_form, "shape", self.shape_kind_combo)
        self._add_labeled_row(content_form, "progress_style", self.progress_style_combo)
        self.visualizer.add_rows(self._add_labeled_row, content_form, VisualizerSection.EARLY_KEYS)
        self._add_labeled_row(text_form, "text_alignment", self.text_alignment_combo)
        self._add_labeled_row(text_form, "text_overflow", self.text_overflow_combo)
        self._add_labeled_row(text_form, "text_cycle_enabled", self.text_cycle_enabled_check)
        self._add_labeled_row(text_form, "text_cycle_interval", self.text_cycle_interval_spin)
        self._add_labeled_row(text_form, "text_cycle_transition", self.text_cycle_transition_combo)
        self._add_labeled_row(
            text_form, "text_cycle_transition_duration", self.text_cycle_transition_duration_spin,
        )
        self._add_labeled_row(text_form, "time_format", self.time_format_combo)
        self._add_labeled_row(text_form, "title_feat_mode", self.title_feat_mode_combo)
        self._add_labeled_row(
            text_form, "title_feat_max_artists", self.title_feat_max_artists_spin,
        )
        self._add_labeled_row(content_form, "image_fit", self.image_fit_combo)
        self._add_labeled_row(content_form, "background_mode", self.background_mode_combo)
        self._add_labeled_row(content_form, "background_ambient", self.background_ambient_check)
        self._add_labeled_row(content_form, "background_ambient_style", self.background_ambient_style_combo)
        self._add_labeled_row(
            content_form, "background_ambient_blur", self.background_ambient_blur_spin,
        )
        self._add_labeled_row(
            content_form, "background_ambient_motion", self.background_ambient_motion_spin,
        )
        self._add_labeled_row(
            content_form, "background_bass_reactive", self.background_bass_reactive_check,
        )
        self._add_labeled_row(
            content_form, "background_bass_strength", self.background_bass_strength_spin,
        )
        self._add_labeled_row(
            content_form, "background_track_transition",
            self.background_track_transition_check,
        )
        self._add_labeled_row(
            content_form, "background_track_transition_seconds",
            self.background_track_transition_seconds_spin,
        )
        self._add_labeled_row(content_form, "progress_value", self.progress_value_spin)
        self._add_labeled_row(content_form, "progress_track_color", self.progress_track_color_button)
        self._add_labeled_row(content_form, "progress_mode", self.progress_mode_combo)
        self._add_labeled_row(content_form, "progress_knob", self.progress_knob_combo)
        self.visualizer.add_rows(self._add_labeled_row, content_form, VisualizerSection.LATE_KEYS)
        self._add_labeled_row(
            content_form, "visualizer_center_cover", self.visualizer_center_cover_button,
        )
        self._add_labeled_row(content_form, "album_frame", self.album_frame_combo)
        self.album_disc.add_rows(self._add_labeled_row, content_form)
        self.track_list.add_rows(self._add_labeled_row, content_form)
        self.now_playing.add_rows(self._add_labeled_row, content_form)
        self.lyrics_output_note = QLabel()
        self.lyrics_output_note.setObjectName("mutedLabel")
        self.lyrics_output_note.setWordWrap(True)
        content_form.addRow(self.lyrics_output_note)
        content_form.addRow(self.lyrics_transition_button)
        self.lyrics.add_rows(
            self._add_labeled_row, content_form,
            keys=tuple(key for key in self.lyrics.widgets if key not in LyricsSection.TRANSITION_KEYS),
        )
        self._add_labeled_row(
            content_form, "subtitle_line_styles", self.lyrics_line_styles_button,
            section="sub_style",
        )
        self._add_labeled_row(content_form, "subtitle_translation_style",
                              self.lyrics_translation_style_button, section="sub_style")
        self._add_labeled_row(content_form, "waveform_style", self.waveform_style_combo)
        self.level_meter.add_rows(self._add_labeled_row, content_form)
        self.particle.add_rows(self._add_labeled_row, content_form)
        self.x_spin = self._spin(-5000, 5000, 1)
        self.y_spin = self._spin(-5000, 5000, 1)
        self.width_spin = self._spin(32, 5000, 1)
        self.height_spin = self._spin(24, 5000, 1)
        self.rotation_spin = self._spin(-360, 360, 1)
        self.scale_spin = self._spin(0.1, 10, 0.05)
        self._slider_spin_editor(self.width_spin, slider_maximum=1920)
        self._slider_spin_editor(self.height_spin, slider_maximum=1080)
        self._slider_spin_editor(self.rotation_spin)
        self._slider_spin_editor(self.scale_spin, slider_maximum=3.0)
        for key, widget in (
            ("x", self.x_spin), ("y", self.y_spin), ("width", self.width_spin),
            ("height", self.height_spin),
        ):
            self._add_labeled_row(transform, key, widget, section="tf_geometry")
        for key, widget in (
            ("rotation", self.rotation_spin), ("scale", self.scale_spin),
        ):
            self._add_labeled_row(transform, key, widget, section="tf_transform")
        self.opacity_spin = self._spin(0, 1, 0.05)
        self.radius_spin = self._spin(0, 300, 1)
        self.outline_spin = self._spin(0, 40, 1)
        self.font_size_spin = self._spin(8, 120, 1)
        self._slider_spin_editor(self.opacity_spin)
        self._add_labeled_row(transform, "opacity", self.opacity_spin, section="tf_transform")
        self._slider_spin_editor(self.radius_spin, slider_maximum=100)
        self._slider_spin_editor(self.font_size_spin)
        self.font_weight_combo = QComboBox()
        for label, value in (
            ("Light · 300", 300), ("Regular · 400", 400),
            ("Medium · 500", 500), ("Semi bold · 600", 600),
            ("Bold · 700", 700), ("Extra bold · 800", 800),
            ("Black · 900", 900),
        ):
            self.font_weight_combo.addItem(label, value)
        self.font_family_combo = FontFamilyCombo()
        self._font_paths: dict[str, str] = {}
        for font_path in iter_downloaded_fonts():
            self._register_font(str(font_path))
        self.font_family_combo.preview_changed.connect(
            lambda family: self.font_preview_requested.emit(self._source_ids, family)
        )
        self.font_add_button = QPushButton()
        font_menu = QMenu(self.font_add_button)
        self.font_local_action = font_menu.addAction("")
        self.font_online_action = font_menu.addAction("")
        self.font_add_button.setMenu(font_menu)
        font_row = QWidget()
        font_layout = QHBoxLayout(font_row)
        font_layout.setContentsMargins(0, 0, 0, 0)
        font_layout.setSpacing(5)
        font_layout.addWidget(self.font_family_combo, 1)
        font_layout.addWidget(self.font_add_button)
        self.fill_color_button = self._color_button()
        self.outline_color_button = self._color_button()
        self.text_color_button = self._color_button()
        self.text_stroke_color_button = self._color_button()
        self.text_stroke_width_spin = self._spin(0, 12, 0.5)
        self.gradient_check = QCheckBox()
        self.gradient_start_button = self._color_button()
        self.gradient_end_button = self._color_button()
        self.gradient_angle_spin = self._spin(-180, 180, 5)
        self._slider_spin_editor(self.gradient_angle_spin)
        self.blur_spin = self._spin(0, 40, 1)
        self.brightness_spin = self._spin(-100, 100, 1)
        self.contrast_spin = self._spin(-100, 100, 1)
        self.saturation_spin = self._spin(-100, 100, 1)
        self.hue_shift_spin = self._spin(-180, 180, 1)
        self._slider_spin_editor(self.blur_spin)
        self._slider_spin_editor(self.brightness_spin)
        self._slider_spin_editor(self.contrast_spin)
        self._slider_spin_editor(self.saturation_spin)
        self._slider_spin_editor(self.hue_shift_spin)
        self.shadow_check = QCheckBox()
        self.shadow_color_button = self._color_button()
        self.shadow_opacity_spin = self._spin(0, 1, 0.05)
        self.shadow_blur_spin = self._spin(0, 50, 1)
        self.shadow_x_spin = self._spin(-100, 100, 1)
        self.shadow_y_spin = self._spin(-100, 100, 1)
        self._slider_spin_editor(self.shadow_opacity_spin)
        self._slider_spin_editor(self.shadow_blur_spin)
        self.animation_in_combo = VisualPresetComboBox("entrance")
        self.animation_out_combo = VisualPresetComboBox("exit")
        self.animation_in_edit_button = QPushButton()
        self.animation_out_edit_button = QPushButton()
        for combo in (self.animation_in_combo, self.animation_out_combo):
            for value in ANIMATION_CHOICES:
                combo.addItem(self._ANIMATION_LABELS[value][1], value)
        self.animation_in_duration_spin = self._spin(0.1, 10, 0.05)
        self.animation_out_duration_spin = self._spin(0.1, 10, 0.05)
        # Crossfade/AutoMix only: stretch the entrance/exit over the audio mix
        # where the Canvas changes track (see preview.frame_state.mix_animation).
        self._mix_transitions_active = False
        self.animation_fit_mix_check = QCheckBox()
        self.animation_preview_button = QPushButton()
        self.animation_preview_button.setObjectName("primaryButton")
        self.z_spin = QSpinBox()
        self.z_spin.setRange(-100, 100)
        self.visible_check = QCheckBox()
        self.locked_check = QCheckBox()
        self.timeline_start_spin = self._spin(0.0, 86400.0, 0.5)
        self.timeline_duration_spin = self._spin(0.0, 86400.0, 0.5)
        for key, widget in (
            ("font_family", font_row),
            ("font_size", self.font_size_spin), ("font_weight", self.font_weight_combo),
            ("text_color", self.text_color_button),
        ):
            self._add_labeled_row(text_form, key, widget, section="text_font")
        for key, widget in (
            ("text_stroke_width", self.text_stroke_width_spin),
            ("text_stroke_color", self.text_stroke_color_button),
        ):
            self._add_labeled_row(text_form, key, widget, section="text_detail")
        self.typography.add_rows(self._add_labeled_row, text_form, TypographySection.TEXT_KEYS)
        for key, widget in (
            ("shadow", self.shadow_check), ("shadow_color", self.shadow_color_button),
            ("shadow_opacity", self.shadow_opacity_spin), ("shadow_blur", self.shadow_blur_spin),
            ("shadow_x", self.shadow_x_spin), ("shadow_y", self.shadow_y_spin),
        ):
            self._add_labeled_row(shape_form, key, widget, section="design_shadow")
        self.typography.add_rows(self._add_labeled_row, shape_form, ("text_shadow_glyph",))
        self.motion.add_rows(self._add_labeled_row, shape_form, ("mask_shape",))
        self.motion.add_rows(self._add_labeled_row, shape_form, MotionSection.APPEARANCE_KEYS)
        self.decoration_presets_button = QPushButton()
        self._decoration_menu = QMenu(self.decoration_presets_button)
        self.decoration_presets_button.setMenu(self._decoration_menu)
        self._sections[("shape", "design_shape")].form.addRow(self.decoration_presets_button)
        for key, widget in (
            ("fill_color", self.fill_color_button),
            ("border_radius", self.radius_spin), ("outline", self.outline_spin),
            ("outline_color", self.outline_color_button),
            ("gradient", self.gradient_check),
            ("gradient_start", self.gradient_start_button),
            ("gradient_end", self.gradient_end_button),
            ("gradient_angle", self.gradient_angle_spin),
        ):
            self._add_labeled_row(fill_form, key, widget, section="design_fill")
        self.typography.add_rows(self._add_labeled_row, fill_form, ("text_gradient",))
        for key, widget in (
            ("blur", self.blur_spin), ("brightness", self.brightness_spin),
            ("contrast", self.contrast_spin),
            ("saturation", self.saturation_spin),
            ("hue_shift", self.hue_shift_spin),
        ):
            self._add_labeled_row(filter_form, key, widget, section="design_filter")
        self.lyrics.add_rows(self._add_labeled_row, animation_form, LyricsSection.TRANSITION_KEYS)
        self._sections[("animation", "sub_transition")].form.addRow(self.lyrics_animation_button)
        for key, widget in (
            ("animation_in", self.animation_in_combo),
            ("animation_in_duration", self.animation_in_duration_spin),
            ("animation_out", self.animation_out_combo),
            ("animation_out_duration", self.animation_out_duration_spin),
            ("animation_fit_mix", self.animation_fit_mix_check),
        ):
            self._add_labeled_row(animation_form, key, widget, section="anim_edges")
            if key == "animation_in_duration":
                self._sections[("animation", "anim_edges")].form.addRow("", self.animation_in_edit_button)
            elif key == "animation_out_duration":
                self._sections[("animation", "anim_edges")].form.addRow("", self.animation_out_edit_button)
        self.motion.add_rows(self._add_labeled_row, animation_form, MotionSection.LOOP_KEYS)
        self.motion.add_rows(self._add_labeled_row, animation_form, MotionSection.REACTIVE_KEYS)
        animation_form.addRow("", self.animation_preview_button)
        self._add_labeled_row(other_form, "layer", self.z_spin, section="adv_layer")
        self._sections[("other", "adv_layer")].form.addRow(self.visible_check)
        self._sections[("other", "adv_layer")].form.addRow(self.locked_check)
        self._add_labeled_row(other_form, "timeline_start", self.timeline_start_spin, section="adv_timeline")
        self._add_labeled_row(other_form, "timeline_duration", self.timeline_duration_spin, section="adv_timeline")

        self._editors = [
            self.name_edit, self.text_edit, self.expand_text_button,
            self.file_path_edit, self.file_button,
            self.clear_file_button, self.shape_kind_combo, self.progress_style_combo,
            *(self.visualizer.widgets[key] for key in VisualizerSection.EARLY_KEYS),
            self.x_spin, self.y_spin,
            self.text_alignment_combo, self.text_overflow_combo,
            self.text_cycle_enabled_check, self.text_cycle_interval_spin,
            self.text_cycle_transition_combo, self.text_cycle_transition_duration_spin,
            self.time_format_combo,
            self.title_feat_mode_combo, self.title_feat_max_artists_spin,
            self.image_fit_combo, self.progress_value_spin,
            self.progress_mode_combo, self.progress_knob_combo,
            *self.typography.widgets.values(), self.gradient_angle_spin,
            *self.motion.widgets.values(), self.decoration_presets_button, self.visualizer_center_cover_button,
            self.background_mode_combo, self.background_ambient_check,
            self.background_ambient_style_combo,
            self.background_ambient_blur_spin, self.background_ambient_motion_spin,
            self.background_bass_reactive_check, self.background_bass_strength_spin,
            self.background_track_transition_check,
            self.background_track_transition_seconds_spin,
            self.progress_track_color_button,
            *(widget for key, widget in self.visualizer.widgets.items()
              if key not in VisualizerSection.EARLY_KEYS),
            self.album_frame_combo, *self.album_disc.widgets.values(),
            *self.track_list.widgets.values(),
            *self.now_playing.widgets.values(),
            *self.lyrics.widgets.values(),
            self.lyrics_transition_button,
            self.lyrics_animation_button,
            self.waveform_style_combo,
            *self.level_meter.widgets.values(),
            *self.particle.widgets.values(),
            self.screen_effect_type_combo,
            *self.flash_controls.values(),
            *self.screen_effect_controls.values(),
            self.width_spin, self.height_spin, self.rotation_spin, self.scale_spin,
            self.opacity_spin, self.radius_spin, self.outline_spin, self.font_size_spin,
            self.font_weight_combo,
            self.font_family_combo, self.font_add_button,
            self.fill_color_button, self.outline_color_button, self.text_color_button,
            self.text_stroke_color_button, self.text_stroke_width_spin,
            self.gradient_check,
            self.gradient_start_button, self.gradient_end_button, self.z_spin,
            self.blur_spin, self.brightness_spin, self.contrast_spin,
            self.saturation_spin, self.hue_shift_spin, self.shadow_check,
            self.shadow_color_button, self.shadow_opacity_spin, self.shadow_blur_spin,
            self.shadow_x_spin, self.shadow_y_spin,
            self.animation_in_combo, self.animation_in_duration_spin,
            self.animation_out_combo, self.animation_out_duration_spin,
            self.animation_fit_mix_check, self.animation_preview_button,
            self.visible_check, self.locked_check,
            self.timeline_start_spin, self.timeline_duration_spin,
        ]
        self._editors.extend(self._linked_sliders.values())
        for form in self._content.findChildren(QFormLayout):
            form.setFieldGrowthPolicy(
                QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
            )
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            form.setLabelAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            )
            form.setFormAlignment(Qt.AlignmentFlag.AlignTop)
            form.setHorizontalSpacing(10)
            form.setVerticalSpacing(7)
        for widget in self._field_widgets.values():
            widget.setMinimumWidth(0)
            if widget in self._slider_hosts:
                continue
            if widget.sizePolicy().horizontalPolicy() in {
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum,
            }:
                widget.setSizePolicy(
                    QSizePolicy.Policy.Expanding,
                    widget.sizePolicy().verticalPolicy(),
                )
        self.property_search.textChanged.connect(self._refresh_property_search)
        self.property_search.returnPressed.connect(self._open_first_property_result)
        self.property_search_results.activated.connect(self._open_property_search_result)
        self._connect_fields()
        self._set_enabled(False)
        self._update_source_specific_fields(None)
        self._show_empty_state(True)
        store.selection_set_changed.connect(self.set_sources)
        store.source_changed.connect(self.refresh_source)
        translator.language_changed.connect(self.retranslate)
        self.retranslate()

    def _add_labeled_row(
        self, layout: QFormLayout, key: str, widget: QWidget,
        section: str | None = None,
    ) -> None:
        label = QLabel()
        self._form_labels[key] = label
        self._field_widgets[key] = widget
        host = self._slider_hosts.get(widget, widget)
        self._field_hosts[key] = host
        self._field_visibility[key] = True
        category = None
        for cat, category_layout in getattr(self, "_category_forms", {}).items():
            if layout is category_layout:
                category = CATEGORY_OWNER.get(cat, cat)
                self._field_categories[key] = category
                break
        if section and category:
            group = self._sections.get((category, section))
            if group is None:
                group = _CollapsibleGroup()
                self._sections[(category, section)] = group
                layout.addRow(group)
            group.field_keys.append(key)
            self._field_sections[key] = (category, section)
            group.add_field(label, host)
        else:
            layout.addRow(label, host)

    def _refresh_sections(self) -> None:
        """Fold away sub-sections whose fields are all hidden for this source."""
        for group in self._sections.values():
            group.setVisible(any(
                self._field_visibility.get(key, False)
                for key in group.field_keys
            ))

    @staticmethod
    def _remember_property_tab(index: int) -> None:
        settings = QSettings()
        settings.setValue("inspector/property_tab", index)
        settings.sync()

    def _property_help_text(self, key: str) -> str:
        """Return localized, user-facing guidance for one Inspector property."""
        korean = self.translator.is_korean
        common = {
            "screen_effect_type": ("전체 화면에 적용할 효과 종류를 선택합니다. 여러 화면 효과 레이어를 추가해 중첩할 수 있습니다.", "Choose the full-screen effect. Add multiple Screen Effect layers to stack effects."),
            "screen_effect_intensity": ("선택한 화면 효과의 전체 세기를 조절합니다.", "Adjust the overall strength of this screen effect."),
            "screen_effect_size": ("효과의 범위, 입자 크기 또는 간격을 조절합니다.", "Adjust the range, grain size, or spacing of this effect."),
            "screen_effect_softness": ("효과의 부드러움, 색 바램 또는 민감도를 조절합니다.", "Adjust softness, fade, or sensitivity for this effect."),
            "screen_effect_speed": ("효과의 애니메이션 또는 흔들림 속도를 조절합니다.", "Adjust animation or flicker speed for this effect."),
            "flash_filter": ("어두운 색조와 대비를 조절합니다.", "Adjust the darker tone and contrast."),
            "flash_strength": ("화면이 흔들리는 폭을 조절합니다.", "Adjust camera movement."),
            "flash_glow": ("밝은 부분에서 퍼지는 빛의 세기를 조절합니다.", "Adjust the light from highlights."),
            "flash_range": ("빛이 퍼지는 범위를 조절합니다. 0이면 글로우가 꺼집니다.", "Adjust the spread of light. Zero disables glow."),
            "flash_thickness": ("빛 번짐의 폭을 조절합니다.", "Adjust the width of the halo."),
            "flash_speed": ("플래시와 화면 흔들림의 속도를 조절합니다.", "Adjust flash and camera speed."),
            "flash_texture": ("필름 입자와 세로 흠집의 선명도를 조절합니다.", "Adjust film grain and vertical scratches."),
            **MotionSection.HELP,
            "name": ("레이어와 캔버스에서 이 요소를 구분하는 이름입니다. 영상에는 직접 표시되지 않습니다.", "Identifies this source in Layers and on the Canvas. It is not rendered into the video."),
            "text": ("표시할 문구입니다. %title%, %artist%, %album% 같은 토큰은 재생 중인 곡 정보로 자동 교체됩니다.", "Text to display. Tokens such as %title%, %artist%, and %album% are replaced with current-track data."),
            "file": ("이 요소에 사용할 이미지 파일입니다. 프로젝트를 다른 PC로 옮길 때는 포함 저장을 권장합니다.", "Image used by this source. Embedded project storage is recommended when moving the project to another PC."),
            "shape": ("사각형·원·삼각형·별·하트·다각형 등 도형을 선택합니다.", "Choose a rectangle, circle, triangle, star, heart or polygon."),
            "progress_style": ("진행 바의 모서리와 채움 형태를 미리 정의된 디자인으로 변경합니다.", "Changes the progress bar's corners and fill treatment using a preset design."),
            "text_alignment": ("요소 영역 안에서 텍스트를 왼쪽, 가운데 또는 오른쪽으로 정렬합니다.", "Aligns text left, center, or right inside the source box."),
            "text_overflow": ("영역보다 긴 문장을 줄바꿈할지, 말줄임표로 줄일지, 영역 밖을 자를지 정합니다.", "Chooses whether long text wraps, ends with an ellipsis, or is clipped to the source box."),
            "text_cycle_enabled": ("여러 줄로 입력한 문구를 일정 시간마다 한 줄씩 번갈아 표시합니다. 빈 토큰 줄은 자동으로 건너뜁니다.", "Cycles through each non-empty line at a fixed interval. Lines whose tokens all resolve empty are skipped."),
            "text_cycle_interval": ("한 줄이 화면에 유지되는 시간(초)입니다.", "Seconds each line stays on screen before advancing."),
            "text_cycle_transition": ("다음 줄로 바뀔 때 적용할 전환 효과입니다.", "Transition effect used when switching to the next line."),
            "text_cycle_transition_duration": ("줄이 바뀌는 전환 애니메이션의 길이(초)입니다.", "Duration of the line-switch transition animation in seconds."),
            "time_format": ("시간 토큰의 표시 형식입니다. 자동은 한 시간 미만에서 분:초, 한 시간부터 시:분:초로 바꿉니다.", "Controls the time tokens. Auto shows minutes:seconds below an hour and hours:minutes:seconds above it."),
            "title_feat_mode": ("곡 제목에 포함된 피처링 목록(feat. …)을 줄여서 표시하는 방식입니다.", "Shortens or removes featuring credits (feat. …) when displaying track titles."),
            "title_feat_max_artists": ("말줄임표(...) 앞에 표시할 피처링 아티스트 수입니다.", "Number of featured artists to show before the ellipsis (...)."),
            "image_fit": ("원본 비율을 유지하며 채우기, 전체 이미지 맞추기 또는 영역에 늘이기 중 하나를 선택합니다.", "Chooses cover, contain, or stretch behavior for the image inside its source box."),
            "background_mode": ("단색·그라데이션, 지정 이미지 또는 현재 앨범 커버를 배경으로 사용합니다.", "Uses a color/gradient, selected image, or current album artwork as the background."),
            "background_ambient": ("앨범 커버를 확대하고 흐리게 처리해 캔버스를 채우는 앰비언트 배경을 만듭니다.", "Expands and blurs album artwork to create an ambient full-Canvas background."),
            "background_ambient_style": ("앰비언트 배경의 표현 방식을 선택합니다. 수채 물감 번짐·오로라·프리즘·라바 등 다양한 분위기를 연출할 수 있습니다.", "Choose the ambient background style such as soft flow, ink diffusion, aurora, prism glow, or dreamy lava."),
            "background_ambient_blur": ("앨범 색상이 퍼지는 정도입니다. 값이 클수록 더 부드럽고 추상적으로 보입니다.", "Controls how broadly the album colors spread. Larger values look softer and more abstract."),
            "background_ambient_motion": ("앰비언트 색상 흐름의 속도입니다. 0이면 멈춥니다.", "Speed of the ambient color flow. Set to 0 to freeze it."),
            "background_bass_reactive": ("현재 곡의 저음에 맞춰 배경이 반응합니다. 부드러운 흐름은 배경을 은은하게 확대하고, 수채 물감 번짐 등에서는 특정 색이 파동처럼 커졌다 작아집니다.", "Reacts to the track's bass in Full Preview and export: softly zooms in Soft flow, or pulses color waves in Ink diffusion and other ambient styles."),
            "background_bass_strength": ("베이스가 가장 강할 때 반응하는 강도입니다.", "Intensity of the background reaction at the strongest bass hit."),
            "background_track_transition": ("곡이 바뀔 때 이전 곡 배경에서 새 곡 배경으로 부드럽게 크로스페이드합니다. 편집 화면에는 나타나지 않고 미리보기와 내보내기에서만 적용됩니다.", "Cross-fades from the previous track's background to the new one at each track change. It appears only in preview and export, not on the editing canvas."),
            "background_track_transition_seconds": ("배경 크로스페이드가 진행되는 시간(초)입니다.", "How long the background cross-fade lasts, in seconds."),
            "progress_value": ("편집 화면에서 확인할 진행 비율입니다. 실제 미리보기와 내보내기에서는 재생 시간으로 자동 계산됩니다.", "Preview progress used while editing. Playback and export calculate it automatically from time."),
            "progress_track_color": ("아직 재생되지 않은 진행 바 뒷부분의 색상입니다.", "Color of the unplayed track behind the filled progress portion."),
            "progress_mode": ("현재 곡의 진행 시간 또는 전체 영상의 진행 시간을 기준으로 채웁니다.", "Fills according to either current-track time or complete-video time."),
            "album_frame": ("앨범 커버의 잘림 형태와 테두리 느낌을 선택합니다.", "Chooses the crop shape and frame treatment for album artwork."),
            "waveform_style": ("파형을 선, 채운 면 또는 위아래 대칭 형태로 표시합니다.", "Displays the waveform as a line, filled area, or mirrored shape."),
            "x": ("캔버스 왼쪽에서 요소 왼쪽 가장자리까지의 가로 위치입니다. 값이 커지면 오른쪽으로 이동합니다.", "Horizontal position from the Canvas left edge. Larger values move the source right."),
            "y": ("캔버스 위쪽에서 요소 위쪽 가장자리까지의 세로 위치입니다. 값이 커지면 아래로 이동합니다.", "Vertical position from the Canvas top edge. Larger values move the source down."),
            "width": ("배율 적용 전 요소 영역의 너비입니다. 이미지와 텍스트의 배치 영역에도 영향을 줍니다.", "Source-box width before scale is applied. It also affects image and text layout."),
            "height": ("배율 적용 전 요소 영역의 높이입니다. 이미지와 텍스트의 배치 영역에도 영향을 줍니다.", "Source-box height before scale is applied. It also affects image and text layout."),
            "rotation": ("요소를 시계 방향으로 회전하는 각도입니다. 음수 값은 반시계 방향입니다.", "Clockwise rotation in degrees. Negative values rotate counter-clockwise."),
            "scale": ("너비와 높이를 함께 확대하거나 축소하는 배율입니다. 1은 원래 크기입니다.", "Uniformly enlarges or shrinks width and height. A value of 1 is the original size."),
            "opacity": ("요소 전체의 불투명도입니다. 0은 완전히 투명하고 1은 완전히 보입니다.", "Overall source opacity. 0 is fully transparent and 1 is fully visible."),
            "border_radius": ("사각형 모서리를 둥글게 만드는 반경입니다. 값이 클수록 더 둥글어집니다.", "Rounds rectangular corners. Larger values produce rounder corners."),
            "outline": ("요소 가장자리에 그리는 윤곽선의 두께입니다. 0이면 표시하지 않습니다.", "Width of the outline drawn around the source. Set to 0 to hide it."),
            "font_size": ("텍스트의 기준 글꼴 크기입니다. 요소 크기와 배율은 별도로 적용됩니다.", "Base text size. Source dimensions and scale are applied separately."),
            "font_weight": ("글자의 굵기를 가늘게부터 매우 굵게까지 선택합니다. 글꼴이 지원하지 않는 굵기는 가장 가까운 굵기로 표시될 수 있습니다.", "Selects the glyph weight from light to black. Fonts without an exact weight may use the nearest available weight."),
            "font_family": ("글꼴 추가에서 온라인 글꼴을 내려받거나 TTF·OTF 파일을 등록할 수 있습니다.", "Use Add font to download online fonts or register a TTF or OTF file."),
            "fill_color": ("도형, 텍스트 또는 효과의 주 색상입니다. 색상 창에서 알파를 0으로 설정하면 요소 전체 투명도는 유지하면서 배경만 완전히 투명하게 만들 수 있습니다.", "Primary fill or background color. Set alpha to 0 in the color dialog to make the background fully transparent without changing overall source opacity."),
            "text_color": ("글자에 직접 적용되는 기본 색상입니다. 색상 창에서 현재 곡의 퍼스널 컬러와 밝기·채도·색조 보정도 함께 설정할 수 있습니다.", "The primary color applied directly to the text. The color dialog also supports the current track's personal color with brightness, saturation, and hue adjustments."),
            "outline_color": ("윤곽선에 사용할 색상입니다. 윤곽선 두께가 0보다 클 때 보입니다.", "Outline color, visible when outline width is greater than zero."),
            "text_stroke_color": ("글자 자체에 두르는 테두리 색상입니다. 테두리 두께가 0보다 클 때 보입니다.", "Colour of the outline drawn around the glyphs, visible when the text outline width is greater than zero."),
            "text_stroke_width": ("글자 둘레에 그리는 테두리 두께(px)입니다. 0이면 테두리가 없습니다.", "Thickness in pixels of the outline drawn around each glyph. 0 disables it."),
            "gradient": ("단색 대신 시작 색과 끝 색이 이어지는 그라데이션 채우기를 사용합니다.", "Uses a blend between start and end colors instead of a solid fill."),
            "gradient_start": ("그라데이션이 시작되는 쪽의 색상입니다.", "Color at the start of the gradient."),
            "gradient_end": ("그라데이션이 끝나는 쪽의 색상입니다.", "Color at the end of the gradient."),
            "gradient_angle": ("그라데이션 방향을 기본 대각선(왼쪽 위→오른쪽 아래)에서 시계 방향으로 회전합니다.", "Rotates the gradient clockwise from its default top-left to bottom-right diagonal."),
            "visualizer_center_cover": ("원형 비주얼라이저 안쪽 원에 맞춘 원형 앨범 커버를 추가하고, 비주얼라이저와 한 그룹으로 묶습니다.", "Adds a circular album cover sized to the radial visualizer's inner ring and groups the two together."),
            **MotionSection.HELP,
            "progress_knob": ("진행 위치에 표시할 핸들입니다. 원이나 막대를 고르면 트랙이 얇아지고 핸들이 강조됩니다.", "Handle drawn at the playback position. Circle or bar slims the track so the handle stands out."),
            "blur": ("이미지를 부드럽게 흐립니다. 높은 값은 미리보기와 렌더링 부하를 늘릴 수 있습니다.", "Softens the image. High values can increase preview and rendering cost."),
            "brightness": ("이미지를 어둡게 또는 밝게 보정합니다. 0은 원본 밝기입니다.", "Darkens or brightens the image. 0 preserves original brightness."),
            "contrast": ("밝고 어두운 영역의 차이를 줄이거나 강조합니다. 0은 원본 대비입니다.", "Reduces or emphasizes differences between light and dark areas. 0 preserves the original."),
            "saturation": ("색의 선명도(채도)를 조절합니다. -100이면 흑백, 0이면 원본, 양수는 더 진한 색감이 됩니다.", "Adjusts color intensity (saturation). -100 is grayscale, 0 is original, and positive values are more vivid."),
            "hue_shift": ("전체 색조(색감)를 색상환 기준으로 회전합니다. 0°는 원본 색감입니다.", "Rotates the overall color hue around the color wheel. 0° keeps the original tone."),
            "shadow": ("요소 뒤에 그림자를 표시해 배경과 분리된 깊이감을 만듭니다.", "Draws a shadow behind the source to separate it from the background."),
            "shadow_color": ("그림자에 사용할 색상입니다.", "Color used for the shadow."),
            "shadow_opacity": ("그림자의 불투명도입니다. 값이 작을수록 은은해집니다.", "Shadow opacity. Smaller values make it subtler."),
            "shadow_blur": ("그림자 가장자리의 퍼짐 정도입니다. 값이 클수록 부드럽고 넓게 퍼집니다.", "Softness and spread of shadow edges. Larger values make a wider, softer shadow."),
            "shadow_x": ("그림자를 가로로 이동합니다. 양수는 오른쪽, 음수는 왼쪽입니다.", "Horizontal shadow offset. Positive moves right; negative moves left."),
            "shadow_y": ("그림자를 세로로 이동합니다. 양수는 아래, 음수는 위입니다.", "Vertical shadow offset. Positive moves down; negative moves up."),
            "animation_in": ("곡에서 이 요소가 나타날 때 재생할 등장 효과입니다.", "Entrance effect played when this source appears during a track."),
            "animation_out": ("곡에서 이 요소가 사라질 때 재생할 종료 효과입니다.", "Exit effect played when this source disappears during a track."),
            "animation_in_duration": ("곡 시작 애니메이션이 재생되는 시간입니다.", "Duration of the track-start animation."),
            "animation_out_duration": ("곡 종료 애니메이션이 재생되는 시간입니다.", "Duration of the track-end animation."),
            "animation_fit_mix": (
                "크로스페이드·AutoMix에서는 두 곡이 겹치는 구간의 중간에 화면이 다음 곡으로 넘어갑니다. 켜면 종료 효과가 겹침 앞 절반, 등장 효과가 뒤 절반 동안 재생되어 전환 길이가 믹스 길이에 자동으로 맞춰집니다. 끄면 위의 애니메이션 시간을 씁니다.",
                "With crossfade/AutoMix the Canvas moves to the next track in the middle of the overlap. When on, the exit plays over the overlap's first half and the entrance over its second half, so the transition follows the mix length. When off, the durations above are used.",
            ),
            "layer": ("요소의 쌓임 순서입니다. 값이 큰 요소가 값이 작은 요소 위에 표시됩니다.", "Stacking order. Sources with larger values are drawn above sources with smaller values."),
            "timeline_start": ("전체 영상 타임라인에서 이 요소가 나타나기 시작하는 시각(초)입니다. 0이면 처음부터 표시합니다.", "Timeline start time (s) when this element begins appearing. Zero starts from the beginning."),
            "timeline_duration": ("요소가 화면에 유지되는 시간(초)입니다. 0이면 영상 끝까지 계속 표시합니다.", "Duration (s) this element stays visible. Zero keeps it visible until the end."),
        }
        if key in common:
            return common[key][0 if korean else 1]

        families = {
            "visualizer_": VisualizerSection.FAMILY,
            "track_list_": TrackListSection.FAMILY,
            "now_playing_": NowPlayingSection.FAMILY,
            "album_disc_": AlbumDiscSection.FAMILY,
            "subtitle_": LyricsSection.FAMILY,
            "level_meter_": LevelMeterSection.FAMILY,
            "particle_": ParticleSection.FAMILY,
            "text_": TypographySection.FAMILY,
        }
        prefix = next((entry for entry in families if key.startswith(entry)), "")
        suffix = key[len(prefix):] if prefix else key
        details = {
            "style": ("표현 디자인을 선택합니다. 데이터와 타이밍은 유지되고 모양만 바뀝니다.", "Chooses the visual design while preserving data and timing."),
            # Shared by the visualizer and the level meter.
            "sensitivity": ("오디오 입력을 증폭하는 정도입니다. 값이 크면 작은 소리에도 크게 반응합니다.", "Audio-input gain. Larger values react more strongly to quiet sound."),
            "min_level": ("입력이 작거나 무음일 때 유지할 최소 표시 높이입니다.", "Minimum displayed level for quiet input or silence."),
            "max_level": ("가장 큰 입력에서 사용할 최대 표시 높이입니다.", "Maximum displayed level at the loudest input."),
            "attack": ("소리가 커질 때 표시가 상승하는 속도입니다. 높을수록 피크를 빠르게 따라갑니다.", "How quickly the display rises with louder sound. Higher values follow peaks faster."),
            "release": ("소리가 작아질 때 표시가 내려오는 속도입니다. 낮추면 움직임이 더 오래 남습니다.", "How quickly the display falls as sound gets quieter. Lower values linger longer."),
            **VisualizerSection.HELP,
            **TrackListSection.HELP,
            **NowPlayingSection.HELP,
            **AlbumDiscSection.HELP,
            **LyricsSection.HELP,
            **LevelMeterSection.HELP,
            **ParticleSection.HELP,
            **TypographySection.HELP,
        }
        detail = details.get(suffix)
        if detail is None:
            return (
                "이 요소 전용 속성입니다. 값을 변경하면 캔버스와 미리보기에 즉시 반영됩니다."
                if korean else
                "This is a source-specific property. Changes appear immediately on the Canvas and in Preview."
            )
        family = families[prefix][0 if korean else 1] if prefix else ""
        explanation = detail[0 if korean else 1]
        return f"{family} 설정입니다. {explanation}" if korean else f"{family.capitalize()} setting. {explanation}"

    def _install_property_tooltips(self) -> None:
        """Apply rich, localized hover help to labels and their editor controls."""
        korean = self.translator.is_korean
        for key, label in self._form_labels.items():
            widget = self._field_widgets[key]
            description = self._property_help_text(key)
            note = self._field_notes.get(key, "")
            if note:
                description = f"{description} {note}"
            if key in self._lyrics_locked_fields:
                description += (" 자막 전환 설정에서 직접 설정을 사용 중입니다. 해당 창에서 이 값을 변경하세요."
                                if korean else " Custom settings are active. Edit this value in Subtitle transition settings.")
            range_text = ""
            if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                minimum = f"{widget.minimum():g}"
                maximum = f"{widget.maximum():g}"
                step = f"{widget.singleStep():g}"
                range_text = (
                    f"<br><br><b>범위</b> {minimum}–{maximum} &nbsp;·&nbsp; <b>조절 단위</b> {step}"
                    if korean else
                    f"<br><br><b>Range</b> {minimum}–{maximum} &nbsp;·&nbsp; <b>Step</b> {step}"
                )
            tooltip = (
                f"<div style='width: 340px'><b>{label.text()}</b><br>"
                f"{description}{range_text}</div>"
            )
            label.setToolTip(tooltip)
            label.setToolTipDuration(15_000)
            widget.setToolTip(tooltip)
            widget.setToolTipDuration(15_000)
            label.setBuddy(widget)
            widget.setAccessibleName(label.text())
            widget.setAccessibleDescription(description)
            host = self._field_hosts[key]
            host.setToolTip(tooltip)
            host.setToolTipDuration(15_000)
            slider = self._linked_sliders.get(widget)
            if slider is not None:
                slider.setAccessibleName(label.text())
                slider.setAccessibleDescription(description)
                slider.setToolTip(tooltip)
                slider.setToolTipDuration(15_000)
            for child in widget.findChildren(QWidget):
                child.setToolTip(tooltip)
                child.setToolTipDuration(15_000)

        standalone = {
            self.visible_check: (
                "요소를 삭제하지 않고 캔버스와 최종 영상에서 숨깁니다."
                if korean else "Hides the source from the Canvas and final video without deleting it."
            ),
            self.locked_check: (
                "실수로 이동하거나 크기를 바꾸지 않도록 캔버스 편집을 잠급니다. 속성에서는 잠금을 해제할 수 있습니다."
                if korean else "Prevents accidental Canvas movement or resizing. It can still be unlocked here."
            ),
        }
        for widget, description in standalone.items():
            widget.setToolTip(f"<div style='width: 340px'><b>{widget.text()}</b><br>{description}</div>")
            widget.setToolTipDuration(15_000)
            widget.setAccessibleDescription(description)

    def _set_field_visible(self, key: str, visible: bool) -> None:
        self._field_visibility[key] = bool(visible)
        if self._deferred_field_visibility is not None:
            self._deferred_field_visibility.add(key)
            return
        self._form_labels[key].setVisible(visible)
        self._field_hosts[key].setVisible(visible)

    @contextmanager
    def _batched_field_visibility(self) -> Iterator[None]:
        """Apply only each field's final visibility when the outermost block ends.

        Per-type editors hide every type-specific row and then show their own,
        and multi-selection repeats that pass per source. Hiding the row that
        holds keyboard focus, even momentarily, makes Qt move focus to the next
        widget and the category QScrollArea scroll to it, so the panel jumped
        while a property was being edited.
        """
        self._field_visibility_batch_depth += 1
        if self._deferred_field_visibility is None:
            self._deferred_field_visibility = set()
        try:
            yield
        finally:
            self._field_visibility_batch_depth -= 1
            if self._field_visibility_batch_depth == 0:
                keys, self._deferred_field_visibility = self._deferred_field_visibility, None
                for key in keys:
                    visible = self._field_visibility[key]
                    self._form_labels[key].setVisible(visible)
                    self._field_hosts[key].setVisible(visible)

    @staticmethod
    def _uses_primary_text_color(source: Source) -> bool:
        return source.source_type in {
            SourceType.TEXT, SourceType.TIME, SourceType.LYRICS,
            SourceType.NOW_PLAYING,
        }

    def _source_type_display_name(self, source_type: SourceType | None) -> str:
        korean = self.translator.is_korean
        names = {
            SourceType.IMAGE: ("이미지", "Image"),
            SourceType.VIDEO: ("비디오", "Video"),
            SourceType.TEXT: ("텍스트", "Text"),
            SourceType.SHAPE: ("도형", "Shape"),
            SourceType.PROGRESS_BAR: ("진행 바", "Progress bar"),
            SourceType.TIME: ("시간", "Time"),
            SourceType.ALBUM_COVER: ("앨범 커버", "Album cover"),
            SourceType.LOGO: ("로고", "Logo"),
            SourceType.WATERMARK: ("워터마크", "Watermark"),
            SourceType.BACKGROUND: ("배경", "Background"),
            SourceType.AUDIO_VISUALIZER: ("오디오 비주얼라이저", "Audio visualizer"),
            SourceType.LYRICS: ("자막/가사", "Lyrics / subtitles"),
            SourceType.TRACK_LIST: ("트랙 목록", "Track list"),
            SourceType.NOW_PLAYING: ("현재 재생", "Now playing"),
            SourceType.AUDIO_WAVEFORM: ("오디오 파형", "Audio waveform"),
            SourceType.AUDIO_LEVEL_METER: ("오디오 레벨 미터", "Audio level meter"),
            SourceType.SCREEN_EFFECT: ("화면 효과", "Screen effect"),
            SourceType.PARTICLE_OVERLAY: ("파티클/노이즈", "Particles / noise"),
        }
        if source_type is None:
            return "요소 전용" if korean else "Source"
        return names[source_type][0 if korean else 1]

    def _refresh_property_tabs(self, sources: list[Source]) -> None:
        """Show useful categories and name the special tab after its source."""
        self._refresh_sections()
        source_types = {source.source_type for source in sources}
        music_title = MotionSection.SECTION_TITLES["music_reaction"][0 if self.translator.is_korean else 1]
        if source_types == {SourceType.LYRICS}:
            music_title += " · 현재 자막만" if self.translator.is_korean else " · Current cue only"
        self._sections[("animation", "music_reaction")].set_title(music_title)
        self.lyrics_transition_button.setVisible(source_types == {SourceType.LYRICS})
        if source_types == {SourceType.LYRICS}:
            karaoke = sources[0].subtitle_karaoke_enabled
            korean = self.translator.is_korean
            self._form_labels["subtitle_accent_color"].setText(
                ("부른 가사 색" if karaoke else "현재 줄 강조 색") if korean else
                ("Sung lyric color" if karaoke else "Current line accent color")
            )
        special_type = next(iter(source_types)) if len(source_types) == 1 else None
        if special_type is SourceType.SCREEN_EFFECT:
            effect_types = {source.screen_effect_type for source in sources}
            if len(effect_types) == 1:
                effect_label = self._SCREEN_EFFECT_LABELS.get(
                    next(iter(effect_types)), ("화면 효과", "Screen effect")
                )
                special_tab_text = effect_label[0 if self.translator.is_korean else 1]
            else:
                special_tab_text = "화면 효과" if self.translator.is_korean else "Screen effects"
        else:
            special_tab_text = CATEGORY_LABELS["special"][0 if self.translator.is_korean else 1]
        self.property_tabs.setTabText(
            self._tab_indices["special"],
            special_tab_text,
        )
        label = self._form_labels["text"]
        label.setText(
            ("가사 없을 때 문구" if self.translator.is_korean else "Text without lyrics")
            if special_type is SourceType.LYRICS else
            ("텍스트" if self.translator.is_korean else "Text")
        )
        self.text_edit.setAccessibleName(label.text())
        for category, page in self._category_pages.items():
            fields = [
                key for key, owner in self._field_categories.items()
                if owner == category
            ]
            has_visible_field = any(
                self._field_visibility.get(key, False) for key in fields
            )
            if category in {"animation", "other"}:
                has_visible_field = has_visible_field or bool(sources)
            if special_type is SourceType.SCREEN_EFFECT:
                has_visible_field = category == "special"
            self.property_tabs.setTabVisible(
                self._tab_indices[category], bool(sources) and has_visible_field,
            )
        if self.property_tabs.currentIndex() < 0 or not self.property_tabs.isTabVisible(
            self.property_tabs.currentIndex()
        ):
            for index in range(self.property_tabs.count()):
                if self.property_tabs.isTabVisible(index):
                    self.property_tabs.setCurrentIndex(index)
                    break
        self._update_property_navigation()
        self._refresh_property_search()

    def _refresh_property_search(self, _text: str = "") -> None:
        """Find available property rows without changing field visibility or values."""
        query = self.property_search.text().casefold().replace("_", " ").split()
        results = self.property_search_results
        results.clear()
        results.setVisible(bool(query))
        if not query:
            return
        korean = self.translator.is_korean
        for key, label in self._form_labels.items():
            category = self._field_categories.get(key)
            if category and not self.property_tabs.isTabVisible(self._tab_indices[category]):
                continue
            if category is None or not self._source_ids or not self._field_visibility.get(key, False):
                continue
            category_name = CATEGORY_LABELS[category][0 if korean else 1]
            haystack = f"{label.text()} {key.replace('_', ' ')} {category_name}".casefold()
            if all(word in haystack for word in query):
                results.addItem(f"{category_name} · {label.text()}", key)
        count = results.count()
        results.insertItem(0, (
            f"검색 결과 {count}개 · 속성 선택" if korean else f"{count} matches · Choose property"
        ) if count else ("검색 결과 없음" if korean else "No matching properties"))
        results.setCurrentIndex(0)
        results.setEnabled(bool(count))

    def _open_first_property_result(self) -> None:
        if self.property_search_results.count() > 1:
            self._open_property_search_result(1)

    def _open_property_search_result(self, index: int) -> None:
        """Navigate to an existing editor, preserving its enabled/locked state."""
        key = self.property_search_results.itemData(index)
        if not isinstance(key, str) or not self._field_visibility.get(key, False):
            return
        category = self._field_categories.get(key)
        if category is None or not self._source_ids:
            return
        tab = self._tab_indices[category]
        if not self.property_tabs.isTabVisible(tab):
            return
        self.property_tabs.setCurrentIndex(tab)
        section = self._field_sections.get(key)
        if section is not None:
            self._sections[section].header.setChecked(True)
        scroll = self._category_scrolls[category]
        scroll.widget().layout().activate()
        scroll.ensureWidgetVisible(self._field_hosts[key], 0, 12)

    def _choose_property_category(self, index: int) -> None:
        tab = self.category_selector.itemData(index)
        if tab is not None:
            self.property_tabs.setCurrentIndex(tab)

    def _update_property_navigation(self, _index: int = -1) -> None:
        """Keep every category discoverable when a narrow panel cannot fit tabs."""
        if not hasattr(self, "category_selector"):
            return
        bar = self.property_tabs.tabBar()
        visible = [i for i in range(self.property_tabs.count()) if self.property_tabs.isTabVisible(i)]
        required = sum(max(bar.tabRect(i).width(), bar.fontMetrics().horizontalAdvance(
            self.property_tabs.tabText(i)) + 28) for i in visible)
        compact = required > max(0, self.property_tabs.width() - 8)
        blocked = self.category_selector.blockSignals(True)
        self.category_selector.clear()
        for i in visible:
            self.category_selector.addItem(self.property_tabs.tabText(i), i)
        self.category_selector.setCurrentIndex(
            self.category_selector.findData(self.property_tabs.currentIndex())
        )
        self.category_selector.blockSignals(blocked)
        self.category_selector.setVisible(compact and bool(visible))
        bar.setVisible(not compact and bool(visible))
        self._content.resize(self.viewport().size())

    def _on_screen_effect_type_changed(self, index: int) -> None:
        if self._updating or index < 0:
            return
        effect_type = self.screen_effect_type_combo.itemData(index)
        if not isinstance(effect_type, str) or effect_type not in SCREEN_EFFECT_TYPES:
            return
        changes: dict[str, object] = {"screen_effect_type": effect_type}
        if effect_type != "side_flash":
            defaults = SCREEN_EFFECT_DEFAULTS.get(effect_type)
            if defaults is not None:
                for field, value in zip(SCREEN_EFFECT_PARAM_FIELDS, defaults, strict=True):
                    changes[field] = value
        self._apply_updates(changes)

    def _sync_screen_effect_visibility(self, source: Source | None) -> None:
        is_effect = bool(source and source.is_screen_effect)
        effect_type = source.screen_effect_type if is_effect and source is not None else "side_flash"
        is_flash = is_effect and effect_type == "side_flash"
        is_generic = is_effect and effect_type != "side_flash"
        self._set_field_visible("screen_effect_type", is_effect)
        for key in FLASH_FIELDS:
            self._set_field_visible(key, is_flash)
        for key in SCREEN_EFFECT_PARAM_FIELDS:
            show_param = is_generic and not (effect_type == "chromatic_aberration" and key == "screen_effect_softness")
            self._set_field_visible(key, show_param)
        if is_generic:
            param_labels = self._SCREEN_EFFECT_PARAM_LABELS.get(effect_type, {})
            korean = self.translator.is_korean
            for key in SCREEN_EFFECT_PARAM_FIELDS:
                if key in self._form_labels and key in param_labels:
                    self._form_labels[key].setText(param_labels[key][0 if korean else 1])

    def _update_source_specific_fields(self, source: Source | None) -> None:
        """Dispatch type-specific editing through the registered legacy adapter."""
        with self._batched_field_visibility():
            self._sync_screen_effect_visibility(source)
            if source is None:
                self._update_legacy_source_specific_fields(None)
                return
            inspector = source_registry.get(source.source_type).inspector
            if inspector is None:
                raise RuntimeError(f"No inspector registered for {source.source_type.value}")
            inspector(self, source)

    def _update_legacy_source_specific_fields(self, source: Source | None) -> None:
        source_type = source.source_type if source else None
        self._sync_screen_effect_visibility(source)
        is_background = source_type is SourceType.BACKGROUND
        text_types = {
            SourceType.TEXT, SourceType.TIME, SourceType.LYRICS,
            SourceType.TRACK_LIST, SourceType.NOW_PLAYING,
        }
        self._set_field_visible("text", source_type in text_types)
        self._set_field_visible("font_size", source_type in text_types)
        self._set_field_visible("font_weight", source_type in text_types)
        self._set_field_visible(
            "font_family",
            source_type in text_types,
        )
        self._set_field_visible("text_stroke_color", source_type in text_types)
        self._set_field_visible("text_stroke_width", source_type in text_types)
        for key in self.typography.widgets:
            self._set_field_visible(key, source_type in text_types)
        self._set_field_visible(
            "text_color",
            source is not None and self._uses_primary_text_color(source),
        )
        self._set_field_visible(
            "file", source_type in self.IMAGE_BACKED_TYPES
            and source_type is not SourceType.VIDEO
            and (not is_background or (source is not None and source.background_mode == "image"))
        )
        self._set_field_visible("shape", source_type is SourceType.SHAPE)
        self._set_field_visible("video_settings", source_type is SourceType.VIDEO)
        self._set_field_visible("progress_style", source_type is SourceType.PROGRESS_BAR)
        self._set_field_visible("visualizer_style", source_type is SourceType.AUDIO_VISUALIZER)
        waveform_or_visualizer = source_type in {
            SourceType.AUDIO_VISUALIZER, SourceType.AUDIO_WAVEFORM,
        }
        self._set_field_visible("visualizer_bars", waveform_or_visualizer)
        self._set_field_visible("visualizer_line_width", waveform_or_visualizer)
        self._set_field_visible("visualizer_sensitivity", source_type is SourceType.AUDIO_VISUALIZER)
        self._set_field_visible("visualizer_reactivity", source_type is SourceType.AUDIO_VISUALIZER)
        for key in (
            "visualizer_roundness",
            "visualizer_noise_gate", "visualizer_min_level", "visualizer_max_level",
            "visualizer_attack", "visualizer_release", "visualizer_smoothing",
            "visualizer_curve", "visualizer_inner_radius", "visualizer_center_cover",
        ):
            self._set_field_visible(key, source_type is SourceType.AUDIO_VISUALIZER)
        self._set_field_visible("text_alignment", source_type in {SourceType.TEXT, SourceType.TIME, SourceType.LYRICS, SourceType.TRACK_LIST, SourceType.NOW_PLAYING})
        self._set_field_visible(
            "text_overflow", source_type in {SourceType.TEXT, SourceType.TRACK_LIST}
        )
        is_text_source = source_type is SourceType.TEXT
        cycling_enabled = is_text_source and source is not None and source.text_cycle_enabled
        self._set_field_visible("text_cycle_enabled", is_text_source)
        self._set_field_visible("text_cycle_interval", cycling_enabled)
        self._set_field_visible("text_cycle_transition", cycling_enabled)
        self._set_field_visible(
            "text_cycle_transition_duration",
            cycling_enabled and source is not None and source.text_cycle_transition != "none",
        )
        self._set_field_visible("time_format", source_type is SourceType.TIME)
        has_title_feat = source_type in {
            SourceType.TEXT, SourceType.TRACK_LIST, SourceType.NOW_PLAYING,
        }
        self._set_field_visible("title_feat_mode", has_title_feat)
        self._set_field_visible(
            "title_feat_max_artists",
            has_title_feat and source is not None and source.title_feat_mode == "ellipsis",
        )
        self._set_field_visible("image_fit", source_type in self.IMAGE_BACKED_TYPES)
        self._set_field_visible("background_mode", is_background)
        album_art_background = (
            is_background and source is not None
            and source.background_mode == "album_art"
        )
        self._set_field_visible("background_ambient", album_art_background)
        ambient_background = (
            album_art_background and source is not None and source.background_ambient
        )
        self._set_field_visible("background_ambient_style", ambient_background)
        self._set_field_visible("background_ambient_blur", ambient_background)
        self._set_field_visible("background_ambient_motion", ambient_background)
        self._set_field_visible("background_bass_reactive", ambient_background)
        self._set_field_visible(
            "background_bass_strength",
            ambient_background and source is not None and source.background_bass_reactive,
        )
        self._set_field_visible(
            "background_track_transition", album_art_background,
        )
        self._set_field_visible(
            "background_track_transition_seconds",
            album_art_background and source is not None
            and source.background_track_transition,
        )
        self._set_field_visible("progress_value", source_type is SourceType.PROGRESS_BAR)
        self._set_field_visible("progress_track_color", source_type is SourceType.PROGRESS_BAR)
        self._set_field_visible("progress_mode", source_type is SourceType.PROGRESS_BAR)
        self._set_field_visible("progress_knob", source_type is SourceType.PROGRESS_BAR)
        self._set_field_visible("album_frame", source_type is SourceType.ALBUM_COVER)
        for key in self.album_disc.widgets:
            self._set_field_visible(
                key, source_type is SourceType.ALBUM_COVER and source is not None
                and source.album_frame_style == "cd",
            )
        for key in (
            "track_list_count", "track_list_style", "track_list_window",
            "track_list_show_number", "track_list_show_artist",
            "track_list_show_album", "track_list_marker", "track_list_row_spacing",
            "track_list_item_padding", "track_list_current_color",
            "track_list_inactive_color", "track_list_current_background",
            "track_list_inactive_opacity", "track_list_current_scale",
            "track_list_show_dividers",
        ):
            self._set_field_visible(key, source_type is SourceType.TRACK_LIST)
        for key in self.now_playing.widgets:
            self._set_field_visible(key, source_type is SourceType.NOW_PLAYING)
        for key in self.lyrics.widgets:
            self._set_field_visible(key, source_type is SourceType.LYRICS)
        self._set_field_visible(
            "subtitle_line_styles", source_type is SourceType.LYRICS,
        )
        self._set_field_visible("subtitle_translation_style", source_type is SourceType.LYRICS)
        self._set_field_visible("waveform_style", source_type is SourceType.AUDIO_WAVEFORM)
        for key in (
            "level_meter_mode", "level_meter_style", "level_meter_orientation",
            "level_meter_sensitivity", "level_meter_attack", "level_meter_release",
            "level_meter_min_level", "level_meter_max_level", "level_meter_segments",
            "level_meter_gap", "level_meter_show_peak", "level_meter_peak_hold",
            "level_meter_peak_decay", "level_meter_track_color", "level_meter_low_color",
            "level_meter_mid_color", "level_meter_high_color",
        ):
            self._set_field_visible(key, source_type is SourceType.AUDIO_LEVEL_METER)
        for key in (
            "particle_style", "particle_density", "particle_speed",
            "particle_min_size", "particle_max_size", "particle_opacity",
            "particle_direction", "particle_drift", "particle_twinkle",
            "particle_glow", "particle_secondary_color", "particle_seed",
        ):
            self._set_field_visible(key, source_type is SourceType.PARTICLE_OVERLAY)
        self._set_field_visible(
            "blur", source_type in self.IMAGE_BACKED_TYPES and not ambient_background,
        )
        for key in ("brightness", "contrast"):
            self._set_field_visible(key, source_type in self.IMAGE_BACKED_TYPES)
        for key in MotionSection.REACTIVE_KEYS:
            self._set_field_visible(key, source_type in MUSIC_REACTIVE_SOURCE_TYPES)
        for key in (
            "shadow", "shadow_color", "shadow_opacity", "shadow_blur",
            "shadow_x", "shadow_y", *MotionSection.LOOP_KEYS, *MotionSection.APPEARANCE_KEYS,
        ):
            self._set_field_visible(key, source is not None)
        self._set_field_visible("mask_shape", source is not None and shows_mask(source))
        self._hide_inactive_dependent_fields(source)
        self._refresh_property_tabs([source] if source else [])

    def _hide_inactive_dependent_fields(self, source: Source | None) -> None:
        """Show sub-properties only while their enabling toggle or value is set.

        Runs after the type-based pass. Rows that have no independent type rule
        (gradient/outline/animation-duration) are toggled both ways here; rows
        that are already type-gated (shadow, level meter, lyric context) are
        only hidden when their toggle is off and left to the type pass to show.
        """
        if source is None:
            return
        toggled_both_ways = {
            "gradient_start": source.gradient.enabled,
            "gradient_end": source.gradient.enabled,
            "gradient_angle": source.gradient.enabled,
            # Text-like sources use outline_color as their primary glyph
            # colour.  Keep it editable even when the separate source outline
            # is disabled; non-text sources retain the old dependent behavior.
            "outline_color": (
                not self._uses_primary_text_color(source)
                and source.outline_width > 0.0
            ),
            "animation_in_duration": source.animation_in != "none",
            "animation_out_duration": source.animation_out != "none",
            # Only while the project mixes tracks (crossfade/AutoMix).
            "animation_fit_mix": self._mix_transitions_active and (
                source.animation_in != "none" or source.animation_out != "none"
            ),
        }
        for key, active in toggled_both_ways.items():
            if key in self._field_widgets:
                self._set_field_visible(key, active)
        hidden_when_off = {
            "text_stroke_color": source.text_stroke_width > 0.0,
            "shadow_color": source.shadow.enabled,
            "shadow_opacity": source.shadow.enabled,
            "shadow_blur": source.shadow.enabled,
            "shadow_x": source.shadow.enabled,
            "shadow_y": source.shadow.enabled,
            **self.level_meter.hidden_when_off(source),
            **self.lyrics.hidden_when_off(source),
            **self.typography.hidden_when_off(source),
            **self.motion.hidden_when_off(source),
            **self.visualizer.hidden_when_off(source),
        }
        for key, active in hidden_when_off.items():
            if not active and key in self._field_widgets:
                self._set_field_visible(key, False)

    @staticmethod
    def _spin(minimum: float, maximum: float, step: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setDecimals(2)
        spin.setKeyboardTracking(False)
        return spin

    def _slider_spin_editor(
        self, spin: QDoubleSpinBox, *, slider_minimum: float | None = None,
        slider_maximum: float | None = None,
    ) -> QWidget:
        """Pair a drag-friendly slider with the existing precise number editor."""
        minimum = spin.minimum() if slider_minimum is None else slider_minimum
        maximum = spin.maximum() if slider_maximum is None else slider_maximum
        step = spin.singleStep()
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName("inspectorValueSlider")
        slider.setRange(0, max(1, round((maximum - minimum) / step)))
        slider.setMinimumWidth(64)
        slider.setAccessibleName("Property slider")
        # Room for a signed two-decimal value ("-360.00") plus the stepper
        # buttons; 82px clipped four-digit widths to "760.".
        spin.setMinimumWidth(96)
        spin.setMaximumWidth(104)

        def update_spin(position: int) -> None:
            spin.setValue(minimum + position * step)

        def update_slider(value: float) -> None:
            position = round((min(maximum, max(minimum, value)) - minimum) / step)
            previous = slider.blockSignals(True)
            slider.setValue(position)
            slider.blockSignals(previous)

        slider.valueChanged.connect(update_spin)
        spin.valueChanged.connect(update_slider)
        update_slider(spin.value())
        host = QWidget()
        host.setObjectName("inspectorSliderSpinEditor")
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(slider, 1)
        row.addWidget(spin)
        self._slider_hosts[spin] = host
        self._linked_sliders[spin] = slider
        return host

    @staticmethod
    def _color_button() -> QPushButton:
        button = QPushButton()
        button.setMinimumWidth(112)
        return button

    def _connect_fields(self) -> None:
        self.name_edit.textEdited.connect(lambda _value: self._dirty_line_fields.add("name"))
        self.text_edit.textEdited.connect(lambda _value: self._dirty_line_fields.add("text"))
        self.text_edit.pairedTextEdited.connect(
            lambda _value: self._dirty_line_fields.add("text")
        )
        self.name_edit.editingFinished.connect(
            lambda: self._update_line("name", self.name_edit)
        )
        self.text_edit.editingFinished.connect(
            lambda: self._update_line("text", self.text_edit)
        )
        self.expand_text_button.clicked.connect(self._open_expanded_text_editor)
        self.file_button.clicked.connect(self._choose_content_file)
        self.video_settings_button.clicked.connect(self._open_video_settings)
        self.clear_file_button.clicked.connect(lambda: self._update("content_path", ""))
        self.shape_kind_combo.currentIndexChanged.connect(
            lambda _index: self._update("shape_kind", self.shape_kind_combo.currentData())
        )
        self.progress_style_combo.currentIndexChanged.connect(
            lambda _index: self._update("progress_style", self.progress_style_combo.currentData())
        )
        self.visualizer.connect(self._update)
        self.text_alignment_combo.currentIndexChanged.connect(lambda _index: self._update("text_alignment", self.text_alignment_combo.currentData()))
        self.text_overflow_combo.currentIndexChanged.connect(
            lambda _index: self._update(
                "text_overflow", self.text_overflow_combo.currentData()
            )
        )
        self.text_cycle_enabled_check.toggled.connect(self._update_text_cycle_enabled)
        self.text_cycle_interval_spin.valueChanged.connect(
            lambda value: self._update("text_cycle_interval", float(value))
        )
        self.text_cycle_transition_combo.currentIndexChanged.connect(
            self._update_text_cycle_transition
        )
        self.text_cycle_transition_duration_spin.valueChanged.connect(
            lambda value: self._update("text_cycle_transition_duration", float(value))
        )
        self.time_format_combo.currentIndexChanged.connect(
            lambda _index: self._update("time_format", self.time_format_combo.currentData())
        )
        self.title_feat_mode_combo.currentIndexChanged.connect(self._update_title_feat_mode)
        self.title_feat_max_artists_spin.valueChanged.connect(
            lambda value: self._update("title_feat_max_artists", int(value))
        )
        self.image_fit_combo.currentIndexChanged.connect(lambda _index: self._update("image_fit_mode", self.image_fit_combo.currentData()))
        self.background_mode_combo.currentIndexChanged.connect(self._update_background_mode)
        self.background_ambient_check.toggled.connect(lambda value: self._update("background_ambient", value))
        self.background_ambient_style_combo.currentIndexChanged.connect(
            lambda _index: self._update(
                "background_ambient_style", self.background_ambient_style_combo.currentData(),
            )
        )
        self.background_ambient_blur_spin.valueChanged.connect(
            lambda value: self._update("background_ambient_blur", value)
        )
        self.background_ambient_motion_spin.valueChanged.connect(
            lambda value: self._update("background_ambient_motion", value)
        )
        self.background_bass_reactive_check.toggled.connect(
            lambda value: self._update("background_bass_reactive", value)
        )
        self.background_bass_strength_spin.valueChanged.connect(
            lambda value: self._update("background_bass_strength", value)
        )
        self.background_track_transition_check.toggled.connect(
            self._update_background_track_transition
        )
        self.background_track_transition_seconds_spin.valueChanged.connect(
            lambda _value: self._update(
                "background_track_transition_seconds",
                self.background_track_transition_seconds_spin.value(),
            )
        )
        self.progress_value_spin.valueChanged.connect(lambda _value: self._update("progress_value", self.progress_value_spin.value()))
        self.progress_mode_combo.currentIndexChanged.connect(
            lambda _index: self._update("progress_mode", self.progress_mode_combo.currentData())
        )
        self.album_frame_combo.currentIndexChanged.connect(lambda _index: self._update("album_frame_style", self.album_frame_combo.currentData()))
        self.album_disc.connect(self._update, choose_color=self._choose_color,
                                apply_mixed_checkbox=self._apply_mixed_checkbox)
        self.track_list.connect(
            self._update, choose_color=self._choose_color,
            apply_mixed_checkbox=self._apply_mixed_checkbox,
        )
        self.now_playing.connect(
            self._update,
            choose_color=self._choose_color,
            apply_mixed_checkbox=self._apply_mixed_checkbox,
        )
        self.motion.connect(self._update, choose_color=self._choose_color,
                            apply_mixed_checkbox=self._apply_mixed_checkbox)
        self.motion.widgets["loop_motion"].currentIndexChanged.connect(
            self._update_animation_preview_button
        )
        self.motion.widgets["music_reactive_enabled"].toggled.connect(self._update_animation_preview_button)
        self.visualizer_center_cover_button.clicked.connect(self._add_center_cover)
        for section in (self.lyrics, self.typography):
            section.connect(
                self._update, choose_color=self._choose_color,
                apply_mixed_checkbox=self._apply_mixed_checkbox,
            )
        self.lyrics_line_styles_button.clicked.connect(self._open_lyrics_line_styles)
        self.lyrics_transition_button.clicked.connect(self._show_lyrics_transitions)
        self.lyrics_animation_button.clicked.connect(self._show_lyrics_transitions)
        self.progress_knob_combo.currentIndexChanged.connect(
            lambda _index: self._update("progress_knob", self.progress_knob_combo.currentData())
        )
        self.gradient_angle_spin.valueChanged.connect(
            lambda value: self._update_nested("gradient", "angle", value)
        )
        self.waveform_style_combo.currentIndexChanged.connect(lambda _index: self._update("waveform_style", self.waveform_style_combo.currentData()))
        self.level_meter.connect(
            self._update, choose_color=self._choose_color,
            apply_mixed_checkbox=self._apply_mixed_checkbox,
        )
        self.particle.connect(self._update, choose_color=self._choose_color)
        self.progress_track_color_button.clicked.connect(lambda: self._choose_color("progress_track_color", self.progress_track_color_button))
        self.animation_in_combo.currentIndexChanged.connect(lambda _index: self._update("animation_in", self.animation_in_combo.currentData()))
        self.animation_out_combo.currentIndexChanged.connect(lambda _index: self._update("animation_out", self.animation_out_combo.currentData()))
        self.animation_in_combo.currentIndexChanged.connect(self._update_animation_preview_button)
        self.animation_out_combo.currentIndexChanged.connect(self._update_animation_preview_button)
        self.animation_in_combo.currentIndexChanged.connect(self._autoplay_animation_preview)
        self.animation_out_combo.currentIndexChanged.connect(self._autoplay_animation_preview)
        self.animation_in_duration_spin.valueChanged.connect(
            lambda value: self._update("animation_in_duration", value)
        )
        self.animation_out_duration_spin.valueChanged.connect(
            lambda value: self._update("animation_out_duration", value)
        )
        self.animation_preview_button.clicked.connect(self._request_animation_preview)
        self.animation_in_edit_button.clicked.connect(lambda: self._request_custom_motion("in"))
        self.animation_out_edit_button.clicked.connect(lambda: self._request_custom_motion("out"))
        for field, widget in (
            ("x", self.x_spin), ("y", self.y_spin), ("width", self.width_spin),
            ("height", self.height_spin), ("rotation", self.rotation_spin),
            ("scale", self.scale_spin), ("opacity", self.opacity_spin),
            ("border_radius", self.radius_spin), ("outline_width", self.outline_spin),
            ("font_size", self.font_size_spin),
        ):
            widget.valueChanged.connect(
                lambda _value, key=field, control=widget: self._update(key, control.value())
            )
        self.font_family_combo.currentTextChanged.connect(self._change_font)
        self.font_weight_combo.currentIndexChanged.connect(
            lambda _index: self._update(
                "font_weight", self.font_weight_combo.currentData(),
            )
        )
        self.font_local_action.triggered.connect(self._add_font_file)
        self.font_online_action.triggered.connect(lambda: self._online_font())
        self.font_family_combo.online_requested.connect(self._online_font)
        self.z_spin.valueChanged.connect(lambda _value: self._update("z_index", self.z_spin.value()))
        self.timeline_start_spin.valueChanged.connect(
            lambda _value: self._update("timeline_start", self.timeline_start_spin.value())
        )
        self.timeline_duration_spin.valueChanged.connect(
            lambda _value: self._update("timeline_duration", self.timeline_duration_spin.value())
        )
        self.animation_fit_mix_check.toggled.connect(
            lambda value: self._update("animation_fit_mix", value))
        self.visible_check.toggled.connect(lambda value: self._update("visible", value))
        self.locked_check.toggled.connect(lambda value: self._update("locked", value))
        self.fill_color_button.clicked.connect(
            lambda: self._choose_color("fill_color", self.fill_color_button)
        )
        self.outline_color_button.clicked.connect(
            lambda: self._choose_color("outline_color", self.outline_color_button)
        )
        self.text_color_button.clicked.connect(
            lambda: self._choose_color("outline_color", self.text_color_button)
        )
        self.text_stroke_color_button.clicked.connect(
            lambda: self._choose_color("text_stroke_color", self.text_stroke_color_button)
        )
        self.text_stroke_width_spin.valueChanged.connect(
            lambda _value: self._update("text_stroke_width", self.text_stroke_width_spin.value())
        )
        self.gradient_check.toggled.connect(self._update_gradient_enabled)
        self.gradient_start_button.clicked.connect(
            lambda: self._choose_gradient_color("start_color", self.gradient_start_button)
        )
        self.gradient_end_button.clicked.connect(
            lambda: self._choose_gradient_color("end_color", self.gradient_end_button)
        )
        for field, widget in (
            ("blur", self.blur_spin), ("brightness", self.brightness_spin),
            ("contrast", self.contrast_spin), ("saturation", self.saturation_spin),
            ("hue_shift", self.hue_shift_spin),
        ):
            widget.valueChanged.connect(lambda _value, key=field, control=widget: self._update(key, control.value()))
        self.shadow_check.toggled.connect(lambda value: self._update_shadow("enabled", value))
        self.shadow_color_button.clicked.connect(self._choose_shadow_color)
        for field, widget in (("opacity", self.shadow_opacity_spin), ("blur_radius", self.shadow_blur_spin), ("offset_x", self.shadow_x_spin), ("offset_y", self.shadow_y_spin)):
            widget.valueChanged.connect(lambda _value, key=field, control=widget: self._update_shadow(key, control.value()))

        direct_checks = (
            ("background_ambient", self.background_ambient_check),
            ("background_bass_reactive", self.background_bass_reactive_check),
            ("background_track_transition", self.background_track_transition_check),
            ("animation_fit_mix", self.animation_fit_mix_check),
            ("visible", self.visible_check), ("locked", self.locked_check),
        )
        for field, checkbox in direct_checks:
            checkbox.clicked.connect(
                lambda checked=False, key=field: self._apply_mixed_checkbox(key, checked)
            )
        self.gradient_check.clicked.connect(
            lambda checked=False: self._apply_mixed_nested_checkbox(
                "gradient.enabled", "gradient", "enabled", checked,
            )
        )
        self.shadow_check.clicked.connect(
            lambda checked=False: self._apply_mixed_nested_checkbox(
                "shadow.enabled", "shadow", "enabled", checked,
            )
        )

    def _update(self, field: str, value: object) -> None:
        if self._updating or not self._source_ids or field in self._lyrics_locked_fields:
            return
        self._apply_updates({field: value})

    def _update_line(self, field: str, editor: QLineEdit) -> None:
        if field in self._mixed_fields and field not in self._dirty_line_fields:
            return
        self._dirty_line_fields.discard(field)
        self._update(field, editor.text())

    def _open_expanded_text_editor(self) -> None:
        """Edit the selected source text without constraining it to one line."""
        if not self._source_ids:
            return
        dialog = TextEditorDialog(self.text_edit.text(), self.translator, self)
        if not dialog.exec():
            return
        value = dialog.text()
        self._dirty_line_fields.add("text")
        self.text_edit.setText(value)
        self._update_line("text", self.text_edit)

    def _show_lyrics_transitions(self) -> None:
        source = self.store.get(self._source_id)
        if source is None or source.source_type is not SourceType.LYRICS:
            return
        dialog = LyricsAnimationDialog(source, self.translator, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            changes = dialog.settings()
            if len(self._source_ids) > 1:
                for key in (*LyricsAnimationDialog.REALTIME_CONTROLS, *LyricsSection.FADE_KEYS):
                    if key in changes and changes[key] == getattr(source, key):
                        changes.pop(key)
            self._apply_updates(changes)

    def _open_lyrics_translation_style(self) -> None:
        from app.dialogs.lyrics_translation_style_dialog import LyricsTranslationStyleDialog
        source = self.store.get(self._source_id)
        if source is None or source.source_type is not SourceType.LYRICS:
            return
        dialog = LyricsTranslationStyleDialog(source, self.translator, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._apply_updates(dialog.settings())

    def _open_lyrics_line_styles(self) -> None:
        source = self.store.get(self._source_id)
        if source is None or source.source_type is not SourceType.LYRICS:
            return
        dialog = LyricsLineStyleDialog(source, self.translator, self)
        if dialog.exec():
            self._update("subtitle_line_styles", dialog.styles())

    def _apply_updates(self, changes: dict[str, object]) -> None:
        source_ids = tuple(self._source_ids)
        if not source_ids:
            return
        if changes.get("now_playing_style") in KARAOKE_STYLES and self._artboard_size:
            width, height = self._artboard_size()
            changes = dict(changes, x=0., y=0., width=width, height=height, scale=1., rotation=0.)
        self._applying_batch = True
        try:
            self.property_binding.apply(source_ids, changes)
        finally:
            self._applying_batch = False
        self._refresh_current_selection()

    def _apply_decoration_preset(self, preset: str) -> None:
        """Apply shared decoration only, preserving content and motion settings."""
        styles = {
            "clean": (2.0, "#FFFFFF", 0.0),
            "double_space": (2.0, "#FFFFFF", 12.0),
            "cyan": (4.0, "#22D3EE", 4.0),
            "pastel": (6.0, "#FDA4AF", 8.0),
            "bold": (12.0, "#FDE047", 0.0),
            "none": (0.0, "#FFFFFF", 0.0),
        }
        width, color, inset = styles[preset]
        self._apply_updates({"frame_width": width, "frame_color": color, "frame_inset": inset})

    def _apply_mixed_checkbox(self, field: str, checked: bool) -> None:
        if field in self._mixed_fields:
            self._update(field, checked)

    def _apply_mixed_nested_checkbox(
        self, mixed_key: str, container: str, field: str, checked: bool,
    ) -> None:
        if mixed_key in self._mixed_fields:
            self._update_nested(container, field, checked)

    def _update_title_feat_mode(self, _index: int) -> None:
        """Apply the featuring title display mode and toggle max-artists visibility."""
        if self._updating:
            return
        self._update("title_feat_mode", self.title_feat_mode_combo.currentData())
        self._update_common_visibility(self._selected_sources())

    def _update_text_cycle_enabled(self, checked: bool) -> None:
        """Toggle line cycling and refresh dependent cycling controls."""
        if self._updating:
            return
        self._update("text_cycle_enabled", bool(checked))
        self._update_common_visibility(self._selected_sources())

    def _update_text_cycle_transition(self, _index: int) -> None:
        """Apply the line-cycle transition style and toggle duration visibility."""
        if self._updating:
            return
        self._update("text_cycle_transition", self.text_cycle_transition_combo.currentData())
        self._update_common_visibility(self._selected_sources())

    def _update_background_mode(self, _index: int) -> None:
        """Apply the selected background mode and refresh dependent fields."""
        if self._updating:
            return
        self._update("background_mode", self.background_mode_combo.currentData())
        self._update_common_visibility(self._selected_sources())

    def _update_background_track_transition(self, enabled: bool) -> None:
        """Toggle the cross-fade and show or hide its length field."""
        if self._updating:
            return
        self._update("background_track_transition", enabled)
        self._update_common_visibility(self._selected_sources())

    def _change_font(self, value: str) -> None:
        if self._updating or not self._source_ids or "font_family" in self._lyrics_locked_fields:
            return
        family = value.strip() or "Segoe UI"
        self._apply_updates({"font_family": family, "font_path": self._font_paths.get(family, "")})

    def _online_font(self, language: int = 0) -> None:
        selection = self._source_ids
        if not selection:
            return
        dialog = OnlineFontDialog(self, self.translator.is_korean, language)
        dialog.preview_changed.connect(lambda family: self.font_preview_requested.emit(selection, family))
        if dialog.exec() and selection == self._source_ids:
            self._apply_font_file(dialog.path)
        dialog.deleteLater()

    def _register_font(self, path: str) -> tuple[str, ...]:
        families = load_application_font(path)
        for family in families:
            self._font_paths[family] = path
            if self.font_family_combo.findText(family) < 0:
                self.font_family_combo.add_family(family)
        return families

    def _add_font_file(self) -> None:
        """Register a user font and bind its primary family to the selected source."""
        if not self._source_id:
            return
        korean = self.translator.is_korean
        path, _ = QFileDialog.getOpenFileName(
            self,
            "글꼴 파일 추가" if korean else "Add font file",
            "",
            "Font files (*.ttf *.otf);;TrueType/OpenType (*.ttf *.otf)",
        )
        if path:
            self._apply_font_file(path)

    def _apply_font_file(self, path: str) -> None:
        families = self._register_font(path)
        if not families:
            self.subtitle.setText(
                "글꼴 파일을 등록할 수 없습니다." if self.translator.is_korean
                else "The font file could not be registered."
            )
            return
        family = families[0]
        self.font_family_combo.record_recent(family)
        self._updating = True
        try:
            self.font_family_combo.setCurrentText(family)
        finally:
            self._updating = False
        self._apply_updates({"font_family": family, "font_path": path})

    def _choose_content_file(self) -> None:
        if not self._source_id:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "이미지 선택" if self.translator.is_korean else "Choose image",
            self.file_path_edit.text(),
            "Images (*.jpg *.jpeg *.png *.webp *.svg)",
        )
        if path:
            self._update("content_path", path)

    def _open_video_settings(self) -> None:
        source = self.store.get(self._source_id)
        if source is None or source.source_type is not SourceType.VIDEO:
            return
        dialog = VideoSourceDialog(
            source, self.translator.is_korean, self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._apply_updates(dialog.values)

    def _update_video_settings_button(self, source: Source | None) -> None:
        """Summarize the video's scope before opening its detailed settings."""
        korean = self.translator.is_korean
        if source is None or source.source_type is not SourceType.VIDEO:
            self.video_settings_button.setText(
                "영상 재생 설정…" if korean else "Video playback settings…"
            )
            return
        if source.video_timing_mode == "track":
            text = (
                "곡마다 다른 영상 · 설정…"
                if korean else "Different videos per track · Settings…"
            )
            description = (
                "각 곡의 ‘이 곡의 영상’ 목록을 사용합니다."
                if korean else "Uses each track's ‘Videos for this track’ list."
            )
        else:
            count = len(source.video_paths)
            text = (
                f"전체에서 같은 영상 · {count}개 · 설정…"
                if korean else f"Same videos for whole playlist · {count} · Settings…"
            )
            description = (
                "곡이 바뀌어도 이 요소에 등록한 영상 목록을 이어서 사용합니다."
                if korean else
                "Continues using this source's video list when the track changes."
            )
        self.video_settings_button.setText(text)
        self.video_settings_button.setToolTip(description)
        self.video_settings_button.setAccessibleDescription(description)

    def _dialog_tracks(self) -> list:
        if self._tracks_provider is None:
            return []
        try:
            return list(self._tracks_provider())
        except Exception:  # pragma: no cover - provider is best-effort
            return []

    def _choose_color(self, field: str, _button: QPushButton) -> None:
        source = self.store.get(self._source_id)
        if source is None:
            return
        korean = self.translator.is_korean
        raw_color = str(getattr(source, field))
        initial_color = QColor(raw_color) if raw_color else QColor(source.outline_color)
        dialog = ColorEditorDialog(
            initial_color,
            source,
            self.translator,
            "색상 편집" if korean else "Edit color",
            self,
            tracks=self._dialog_tracks(),
            show_personal_color=all(field in entry.personal_color_fields for entry in self._selected_sources()),
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._commit_color_dialog(dialog, "source", field)

    def _update_gradient_enabled(self, enabled: bool) -> None:
        self._update_nested("gradient", "enabled", enabled)

    def _choose_gradient_color(self, field: str, _button: QPushButton) -> None:
        source = self.store.get(self._source_id)
        if source is None:
            return
        korean = self.translator.is_korean
        dialog = ColorEditorDialog(
            QColor(str(getattr(source.gradient, field))),
            source,
            self.translator,
            "그라데이션 색상 편집" if korean else "Edit gradient color",
            self,
            tracks=self._dialog_tracks(),
            show_personal_color=all("fill_color" in entry.personal_color_fields for entry in self._selected_sources()),
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._commit_color_dialog(dialog, "gradient", field)

    def _update_shadow(self, field: str, value: object) -> None:
        if self._updating:
            return
        self._update_nested("shadow", field, value)

    def _update_nested(self, container: str, field: str, value: object) -> None:
        if self._updating or not self._source_ids:
            return
        self._apply_updates({f"{container}.{field}": value})

    def _choose_shadow_color(self) -> None:
        source = self.store.get(self._source_id)
        if source is None:
            return
        korean = self.translator.is_korean
        dialog = ColorEditorDialog(
            QColor(source.shadow.color),
            source.shadow,
            self.translator,
            "그림자 색상 편집" if korean else "Edit shadow color",
            self,
            tracks=self._dialog_tracks(),
            # Shadow colors support artwork-based coloring for every source type.
            show_personal_color=True,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._commit_color_dialog(dialog, "shadow", "color")

    def _commit_color_dialog(
        self, dialog: ColorEditorDialog, target: str, field: str,
    ) -> None:
        """Apply color and personal-color policy as one Inspector edit."""
        color = self._serialized_color(dialog.selected_color)
        personal = dialog.personal_settings()
        path = field if target == "source" else f"{target}.{field}"
        changes = {path: color}
        changes.update({f"shadow.{setting}" if target == "shadow" else setting: value
                        for setting, value in personal.items()})
        self._apply_updates(changes)

    def _set_enabled(self, enabled: bool) -> None:
        for editor in self._editors:
            editor.setEnabled(enabled)

    def set_mix_transitions_active(self, active: bool) -> None:
        """Show the mix-handover animation rows while the project crossfades or AutoMixes."""
        if self._mix_transitions_active == bool(active):
            return
        self._mix_transitions_active = bool(active)
        sources = self._selected_sources()
        if len(sources) > 1:
            self._update_common_visibility(sources)
        elif sources:
            self._update_source_specific_fields(sources[0])

    def _update_animation_preview_button(self, _value: object = None) -> None:
        source = self.store.get(self._source_id)
        sources = self._selected_sources()
        self.motion.widgets["loop_tempo_sync"].setEnabled(
            bool(sources) and all(entry.supports_tempo_sync for entry in sources)
        )
        for edge, combo, button in (("in", self.animation_in_combo, self.animation_in_edit_button),
                                     ("out", self.animation_out_combo, self.animation_out_edit_button)):
            button.setText("키프레임 편집..." if self.translator.is_korean else "Edit keyframes...")
            button.setVisible(combo.currentData() == "custom" and len(self._source_ids) == 1)
            button.setEnabled(bool(source and not source.locked))
        has_animation = (
            self.animation_in_combo.currentData() != "none"
            or self.animation_out_combo.currentData() != "none"
            or self.motion.widgets["loop_motion"].currentData() not in {None, "none"}
            or (source is not None and source.uses_music_reaction)
        )
        self.animation_preview_button.setEnabled(
            self._source_id is not None and has_animation
        )

    def _request_custom_motion(self, edge):
        source = self.store.get(self._source_id)
        if source is not None and not source.locked and len(self._source_ids) == 1:
            self.custom_motion_requested.emit(source.id, edge)

    def _request_animation_preview(self) -> None:
        if self._source_id and self.animation_preview_button.isEnabled():
            self.animation_preview_requested.emit(self._source_id)

    def _autoplay_animation_preview(self, _index: object = None) -> None:
        """Play the animation on the Canvas as soon as the user picks a style."""
        if self._updating or not self._source_id:
            return
        if (self.animation_in_combo.currentData() != "none"
                or self.animation_out_combo.currentData() != "none"):
            self.animation_preview_requested.emit(self._source_id)

    def _add_center_cover(self) -> None:
        """Put a circular album cover inside the radial visualizer's ring.

        The cover is sized to the ring, stacked just above the visualizer and
        grouped with it, so the pair moves and resizes as one design.
        """
        visualizer = self.store.get(self._source_id)
        if visualizer is None or visualizer.source_type is not SourceType.AUDIO_VISUALIZER:
            return
        ring = min(visualizer.width, visualizer.height) * visualizer.scale
        size = max(24.0, ring * visualizer.visualizer_inner_radius * 0.92)
        center_x = visualizer.x + visualizer.width / 2.0
        center_y = visualizer.y + visualizer.height / 2.0
        korean = self.translator.is_korean
        cover = Source(
            SourceType.ALBUM_COVER, "앨범 커버" if korean else "Album Cover",
            x=center_x - size / 2.0, y=center_y - size / 2.0, width=size, height=size,
            album_frame_style="circle", fill_color="#1F2937",
            z_index=visualizer.z_index + 1,
            animation_in=visualizer.animation_in, animation_out=visualizer.animation_out,
            animation_in_duration=visualizer.animation_in_duration,
            animation_out_duration=visualizer.animation_out_duration,
        )
        visualizer_id = visualizer.id
        self.store.add(cover)
        if visualizer.group_id is not None:
            self.store.assign_group([cover.id], visualizer.group_id)
        else:
            self.store.add_group(
                "원형 비주얼라이저" if korean else "Radial visualizer",
                [visualizer_id, cover.id],
            )

    def _show_empty_state(self, visible: bool) -> None:
        """Swap the editor for a viewport-centered selection hint."""
        self._content.setVisible(not visible)
        self.empty_state.setVisible(visible)
        if visible:
            self.empty_state.setGeometry(self.viewport().rect())
            self.empty_state.raise_()

    def resizeEvent(self, event) -> None:  # type: ignore[no-untyped-def]
        super().resizeEvent(event)
        self.empty_state.setGeometry(self.viewport().rect())
        self._update_property_navigation()

    def retranslate(self) -> None:
        self.font_family_combo.retranslate(self.translator.is_korean)
        self.property_search.setPlaceholderText(
            "속성 검색…" if self.translator.is_korean else "Search properties…"
        )
        self.property_search.setAccessibleName(
            "속성 검색" if self.translator.is_korean else "Search properties"
        )
        self.property_search_results.setAccessibleName(
            "속성 검색 결과" if self.translator.is_korean else "Property search results"
        )
        self.lyrics_translation_style_button.setText(
            "번역문 표시·스타일 설정…" if self.translator.is_korean else "Translation visibility && style…")
        self.category_selector.setAccessibleName(
            "속성 범주" if self.translator.is_korean else "Property category"
        )
        self.shape_kind_combo.setPlaceholderText(
            "도형 종류 선택" if self.translator.is_korean else "Choose a shape"
        )
        labels = {
            "name": ("이름", "Name"), "text": ("텍스트", "Text"), "file": ("파일", "File"),
            "video_settings": ("영상 사용 범위", "Video scope"),
            "shape": ("도형", "Shape"), "progress_style": ("진행 바 스타일", "Progress style"),
            "text_alignment": ("텍스트 정렬", "Text alignment"),
            "text_overflow": ("긴 텍스트 처리", "Long text handling"),
            "text_cycle_enabled": ("줄 순환 표시", "Cycle lines"),
            "text_cycle_interval": ("순환 간격", "Cycle interval"),
            "text_cycle_transition": ("순환 전환 효과", "Cycle transition"),
            "text_cycle_transition_duration": ("전환 시간", "Transition duration"),
            "time_format": ("시간 표시 형식", "Time display format"),
            "title_feat_mode": ("피처링 표시", "Featuring display"),
            "title_feat_max_artists": ("피처링 표시 인원", "Max featured artists"),
            "image_fit": ("이미지 맞춤", "Image fit"),
            "progress_value": ("진행 값", "Progress value"), "progress_track_color": ("트랙 색", "Track color"),
            "x": ("X", "X"), "y": ("Y", "Y"), "width": ("너비", "Width"),
            "height": ("높이", "Height"), "rotation": ("회전", "Rotation"),
            "scale": ("크기", "Scale"), "opacity": ("투명도", "Opacity"),
            "border_radius": ("모서리 반경", "Border radius"), "outline": ("윤곽선", "Outline"),
            "font_size": ("글꼴 크기", "Font size"),
            "font_weight": ("글자 굵기", "Font weight"),
            "font_family": ("글꼴", "Font"),
            "fill_color": ("채우기 색", "Fill color"),
            "text_color": ("텍스트 색상", "Text color"),
            "outline_color": ("윤곽선 색", "Outline color"),
            "text_stroke_color": ("글자 테두리 색", "Text outline color"),
            "text_stroke_width": ("글자 테두리 두께", "Text outline width"),
            "gradient": ("그라데이션", "Gradient"),
            "gradient_start": ("시작 색", "Start color"), "gradient_end": ("끝 색", "End color"),
            "gradient_angle": ("그라데이션 회전", "Gradient rotation"),
            "progress_knob": ("진행 핸들", "Progress handle"),
            "visualizer_center_cover": ("앨범 커버 조합", "Album cover combo"),
            "blur": ("블러", "Blur"), "brightness": ("밝기", "Brightness"), "contrast": ("대비", "Contrast"),
            "saturation": ("채도", "Saturation"), "hue_shift": ("색조 (색감)", "Hue shift"),
            "shadow": ("그림자", "Shadow"), "shadow_color": ("그림자 색", "Shadow color"),
            "shadow_opacity": ("그림자 투명도", "Shadow opacity"), "shadow_blur": ("그림자 흐림", "Shadow blur"),
            "shadow_x": ("그림자 X", "Shadow X"), "shadow_y": ("그림자 Y", "Shadow Y"),
            "animation_in": ("곡 시작 애니메이션", "Track-start animation"),
            "animation_out": ("곡 종료 애니메이션", "Track-end animation"),
            "animation_in_duration": ("시작 애니메이션 시간", "Entrance duration"),
            "animation_out_duration": ("종료 애니메이션 시간", "Exit duration"),
            "animation_fit_mix": ("믹스 전환 시간 자동", "Fit transition to mix"),
            "layer": ("레이어", "Layer"),
            "timeline_start": ("표시 시작 시간 (초)", "Show from (s)"),
            "timeline_duration": ("표시 지속 시간 (초)", "Show duration (s)"),
        }
        labels.update({
            "background_mode": ("배경 모드", "Background mode"),
            "background_ambient": ("앨범 커버 앰비언트 블러", "Album art ambient blur"),
            "background_ambient_style": ("앰비언트 종류", "Ambient style"),
            "background_ambient_blur": ("앰비언트 블러", "Ambient blur"),
            "background_ambient_motion": ("앰비언트 흐름", "Ambient flow"),
            "background_bass_reactive": ("베이스 반응", "Bass reaction"),
            "background_bass_strength": ("베이스 반응 강도", "Bass response strength"),
            "background_track_transition": ("곡 전환 시 배경 크로스페이드", "Cross-fade background on track change"),
            "background_track_transition_seconds": ("전환 길이(초)", "Transition length (s)"),
            "progress_mode": ("진행 기준", "Progress timing"),
            "album_frame": ("앨범 커버 프레임", "Album cover frame"),
            "waveform_style": ("파형 스타일", "Waveform style"),
        })
        labels.update(VisualizerSection.LABELS)
        labels.update(LyricsSection.LABELS)
        labels.update(LevelMeterSection.LABELS)
        labels.update(TrackListSection.LABELS)
        labels.update(NowPlayingSection.LABELS)
        labels.update(AlbumDiscSection.LABELS)
        labels["screen_effect_type"] = ("효과 종류", "Effect type")
        labels.update(zip(SCREEN_EFFECT_PARAM_FIELDS, (
            ("강도", "Intensity"), ("범위", "Size"),
            ("부드러움", "Softness"), ("속도", "Speed"),
        ), strict=True))
        labels.update(zip(FLASH_FIELDS, (
            ("필터", "Filter"), ("강도", "Strength"), ("글로우", "Glow"),
            ("범위", "Range"), ("굵기", "Thickness"), ("속도", "Speed"), ("질감", "Texture"),
        ), strict=True))
        labels.update(ParticleSection.LABELS)
        labels.update(TypographySection.LABELS)
        labels.update(MotionSection.LABELS)
        korean = self.translator.is_korean
        for key, label in self._form_labels.items():
            label.setText(labels[key][0 if korean else 1])
        for index in range(self.screen_effect_type_combo.count()):
            effect_type = self.screen_effect_type_combo.itemData(index)
            if effect_type in self._SCREEN_EFFECT_LABELS:
                pair = self._SCREEN_EFFECT_LABELS[effect_type]
                self.screen_effect_type_combo.setItemText(index, pair[0 if korean else 1])
        tab_labels = CATEGORY_LABELS
        for category, pair in tab_labels.items():
            self.property_tabs.setTabText(
                self._tab_indices[category], pair[0 if korean else 1],
            )
        section_titles = {
            "tf_geometry": ("위치 · 크기", "Position · Size"),
            "tf_transform": ("회전 · 비율 · 투명도", "Rotation · Scale · Opacity"),
            "text_font": ("글꼴 · 색상", "Font · Color"),
            "text_detail": ("세부 서식 · 외곽선", "Details · Outline"),
            "design_fill": ("배경 · 채우기 · 테두리", "Background · Fill · Border"),
            "design_shadow": ("그림자", "Shadow"),
            "design_shape": ("모양 · 반전", "Mask · Flip"),
            "design_filter": ("색상 보정 · 흐림", "Color · Blur"),
            "anim_edges": ("등장 · 퇴장 애니메이션", "Entrance · Exit"),
            "anim_loop": ("반복 모션", "Loop motion"),
            "adv_layer": ("레이어 · 잠금", "Layer · Lock"),
            "adv_timeline": ("표시 구간 (타임라인)", "Display window (timeline)"),
            **VisualizerSection.SECTION_TITLES,
            **TrackListSection.SECTION_TITLES,
            **LevelMeterSection.SECTION_TITLES,
            **ParticleSection.SECTION_TITLES,
            **LyricsSection.SECTION_TITLES,
            **NowPlayingSection.SECTION_TITLES,
            **AlbumDiscSection.SECTION_TITLES,
            **MotionSection.SECTION_TITLES,
        }
        for (_category, section), group in self._sections.items():
            pair = section_titles.get(section, (section, section))
            group.set_title(pair[0 if korean else 1])
        self.visible_check.setText("표시" if korean else "Visible")
        self.locked_check.setText("잠금" if korean else "Locked")
        self.hue_shift_spin.setSuffix("°")
        self.timeline_start_spin.setSuffix(" 초" if korean else " s")
        self.timeline_start_spin.setSpecialValueText("처음부터" if korean else "From start")
        self.timeline_duration_spin.setSuffix(" 초" if korean else " s")
        self.timeline_duration_spin.setSpecialValueText("끝까지" if korean else "Until end")
        from app.preview.album_art import AMBIENT_STYLE_LABELS
        for index in range(self.background_ambient_style_combo.count()):
            key = self.background_ambient_style_combo.itemData(index)
            if key in AMBIENT_STYLE_LABELS:
                self.background_ambient_style_combo.setItemText(index, AMBIENT_STYLE_LABELS[key][0 if korean else 1])
        self.file_button.setText("찾아보기" if korean else "Browse")
        self.clear_file_button.setText("제거" if korean else "Clear")
        self._update_video_settings_button(
            self.store.get(self._source_id) if self._source_id else None
        )
        self.expand_text_button.setText("확장…" if korean else "Expand…")
        self.expand_text_button.setToolTip(
            "긴 텍스트를 별도의 창에서 편집합니다."
            if korean else "Edit long text in a separate window."
        )
        self.font_add_button.setText("글꼴 추가" if korean else "Add font")
        self.font_local_action.setText("글꼴 파일 추가…" if korean else "Add font file…")
        self.font_online_action.setText("온라인 글꼴…" if korean else "Online fonts…")
        weight_labels = (
            ("얇게 · 300", "보통 · 400", "중간 · 500", "세미 볼드 · 600",
             "굵게 · 700", "매우 굵게 · 800", "블랙 · 900")
            if korean else
            ("Light · 300", "Regular · 400", "Medium · 500", "Semi bold · 600",
             "Bold · 700", "Extra bold · 800", "Black · 900")
        )
        for index, label in enumerate(weight_labels):
            self.font_weight_combo.setItemText(index, label)
        overflow_labels = (
            ("자동 줄바꿈", "말줄임표 (…)", "영역에서 자르기")
            if korean else
            ("Automatic wrap", "Ellipsis (…)", "Clip to box")
        )
        for index, label in enumerate(overflow_labels):
            self.text_overflow_combo.setItemText(index, label)
        self.text_cycle_enabled_check.setText(
            "줄바꿈 항목을 일정 시간마다 번갈아 표시" if korean else "Alternate lines on an interval"
        )
        for index, label in enumerate(
            ("즉시 전환", "페이드", "위로 밀기", "아래로 밀기") if korean
            else ("None", "Fade", "Slide up", "Slide down")
        ):
            self.text_cycle_transition_combo.setItemText(index, label)
        for index, label in enumerate(
            ("자동", "분:초", "시:분:초") if korean
            else ("Automatic", "Minutes:seconds", "Hours:minutes:seconds")
        ):
            self.time_format_combo.setItemText(index, label)
        for index, label in enumerate(
            (
                "원본 유지",
                "앞 N명 + ... (feat. A, B...)",
                "외 N명 (feat. A 외 N명)",
                "피처링 숨김 (노래 이름)",
                "처음...마지막 (feat. A...Z)",
            )
            if korean else (
                "Original",
                "First N + ... (feat. A, B...)",
                "First + count (feat. A 외 N명)",
                "Hide featuring (Title only)",
                "First...last (feat. A...Z)",
            )
        ):
            self.title_feat_mode_combo.setItemText(index, label)
        for combo in (self.animation_in_combo, self.animation_out_combo):
            for index in range(combo.count()):
                combo.setItemText(
                    index, self._ANIMATION_LABELS[combo.itemData(index)][0 if korean else 1],
                )
        self.motion.retranslate(korean)
        self.decoration_presets_button.setText("프레임 디자인 적용…" if korean else "Apply frame design…")
        self.decoration_presets_button.setToolTip(
            "선택한 모든 요소의 프레임 디자인을 함께 바꿉니다. 각 속성에서 세부 조절할 수 있습니다."
            if korean else "Apply a frame design to every selected source, then adjust each property."
        )
        self._decoration_menu.clear()
        for key, ko, en in (
            ("clean", "클린 라인", "Clean line"), ("double_space", "여백 프레임", "Inset frame"),
            ("cyan", "시안 포인트", "Cyan accent"), ("pastel", "파스텔", "Pastel"),
            ("bold", "볼드 포스터", "Bold poster"), ("none", "프레임 지우기", "Clear frame"),
        ):
            action = self._decoration_menu.addAction(ko if korean else en)
            action.triggered.connect(lambda _checked=False, key=key: self._apply_decoration_preset(key))
        shape_labels = {
            "rectangle": ("사각형", "Rectangle"), "circle": ("원", "Circle"),
            "line": ("선", "Line"), "triangle": ("삼각형", "Triangle"),
            "diamond": ("다이아몬드", "Diamond"), "hexagon": ("육각형", "Hexagon"),
            "star": ("별", "Star"), "heart": ("하트", "Heart"),
            "arch": ("아치", "Arch"), "pill": ("알약", "Pill"),
        }
        for index in range(self.shape_kind_combo.count()):
            self.shape_kind_combo.setItemText(index, shape_labels[self.shape_kind_combo.itemData(index)][0 if korean else 1])
        self.visualizer_center_cover_button.setText(
            "가운데에 앨범 커버 배치" if korean else "Place album cover in the centre"
        )
        self.track_list.retranslate(korean)
        self.now_playing.retranslate(korean)
        self.album_disc.retranslate(korean)
        self.lyrics.retranslate(korean)
        self.lyrics_transition_button.setText(
            "자막 전환 설정…" if korean else "Subtitle transition settings…"
        )
        self.lyrics_transition_button.setToolTip(
            "가사 배치, 줄 전환, 실시간 가사의 글자 효과를 미리 보며 설정합니다."
            if korean else "Preview and adjust the lyric layout, cue transitions and real-time lyric effects."
        )
        self.lyrics_animation_button.setText(self.lyrics_transition_button.text())
        self.lyrics_animation_button.setToolTip(self.lyrics_transition_button.toolTip())
        source = self.store.get(self._source_id) if self._source_id else None
        line_style_count = (
            sum(bool(style) for style in source.subtitle_line_styles)
            if source is not None and source.source_type is SourceType.LYRICS else 0
        )
        self.lyrics_line_styles_button.setText(
            (f"설정된 줄 {line_style_count}개…" if line_style_count else "설정…")
            if korean else
            (f"{line_style_count} configured…" if line_style_count else "Configure…")
        )
        self.typography.retranslate(korean)
        for index, label in enumerate(
            ("스타일 기본값", "없음", "원", "막대") if korean
            else ("Style default", "None", "Circle", "Bar")
        ):
            self.progress_knob_combo.setItemText(index, label)
        for index, label in enumerate(
            ("현재 곡", "전체 영상") if korean else ("Current track", "Whole video")
        ):
            self.progress_mode_combo.setItemText(index, label)
        for combo, labels_ko, labels_en in (
            (
                self.progress_style_combo,
                ("둥근형", "스포티파이", "애플뮤직", "유튜브", "그라데이션",
                 "분할 블록", "레일", "네온"),
                ("Rounded", "Spotify", "Apple Music", "YouTube", "Gradient",
                 "Segments", "Rail", "Neon"),
            ),
            (
                self.album_frame_combo,
                ("둥근형", "원형", "폴라로이드", "글래스", "바이닐", "필름스트립", "CD 플레이어"),
                ("Rounded", "Circle", "Polaroid", "Glass", "Vinyl", "Filmstrip", "CD player"),
            ),
        ):
            for index, text in enumerate(labels_ko if korean else labels_en):
                combo.setItemText(index, text)
        # Field-specific guidance beyond _property_help_text. It is merged into
        # the hover help by _install_property_tooltips; a plain setToolTip here
        # would be overwritten by it.
        self._field_notes = {
            "text": (
                "지원 토큰: " if korean else "Supported tokens: "
            ) + (
                "%title%, %artist%, %album%, %track%, %track_total%, %filename%, "
                "%current_time%, %total_time%, %track_current_time%, %track_total_time%, "
                "%video_current_time%, %video_total_time%"
            ),
            **self.visualizer.notes(korean),
            **self.track_list.notes(korean),
            **self.lyrics.notes(korean),
        }
        self.particle.retranslate(korean)
        self.level_meter.retranslate(korean)
        self.gradient_check.setText("사용" if korean else "Enabled")
        self.animation_preview_button.setText(
            "애니메이션 미리보기" if korean else "Preview animation"
        )
        self.animation_preview_button.setToolTip(
            "등장·종료·반복 모션을 캔버스에서 재생합니다. 음악 반응과 템포 동기화는 예시로 재생합니다. 실제 곡에 맞춘 움직임은 전체 미리보기에서 확인할 수 있습니다."
            if korean else
            "Play entrance, exit and loop motion. Music reaction and tempo sync use sample beats here. Use Full Preview to see the motion with the actual track."
        )
        self.text_edit.setPlaceholderText(
            "%title% · %artist% · %album%"
        )
        self._install_property_tooltips()
        self._refresh_property_tabs(self._selected_sources())
        self._apply_lyrics_mode()
        self.expand_text_button.setToolTip(
            "긴 텍스트를 별도의 창에서 편집합니다."
            if korean else "Edit long text in a separate window."
        )
        self.expand_text_button.setAccessibleName(
            "텍스트 확장 입력" if korean else "Expanded text editor"
        )
        self.empty_state.setText(self.translator.text("select_object"))
        if self._source_id is None:
            self.title.setText(self.translator.text("inspector"))
            self.subtitle.setText(self.translator.text("select_object"))
        elif len(self._source_ids) > 1:
            count = len(self._source_ids)
            self.title.setText(
                f"요소 {count}개 선택" if korean else f"{count} sources selected"
            )
            self.subtitle.setText(
                "공통 속성을 한 번에 편집합니다. 다른 값은 공백으로 표시됩니다."
                if korean else
                "Edit shared properties together. Mixed values are shown blank."
            )
            self.text_edit.setPlaceholderText("")

    def refresh_lyrics_status(self) -> None:
        """Explain missing input separately from the text rendered in the video."""
        lyrics_selected = any(source.source_type is SourceType.LYRICS for source in self._selected_sources())
        self.lyrics_output_note.setVisible(lyrics_selected)
        tracks = self._tracks_provider() if self._tracks_provider else []
        korean = self.translator.is_korean
        missing = sum(not track.lyrics for track in tracks)
        status = (
            (f"가사 미등록 {missing}곡 / 전체 {len(tracks)}곡. " if tracks else "먼저 플레이리스트에 음악을 추가하세요. ")
            if korean else
            (f"{missing} of {len(tracks)} tracks have no lyrics. " if tracks else "Add music to the Playlist first. ")
        )
        self.lyrics_output_note.setText(status + (
            "텍스트 탭의 ‘가사 없을 때 문구’는 최종 영상에도 표시됩니다. 비우면 표시하지 않습니다."
            if korean else
            "Text without lyrics, in the Text category, appears in the exported video too. Leave it empty to hide it."
        ))

    def set_source(self, source: Source | None) -> None:
        """Compatibility entry point for a single Inspector selection."""
        self.set_sources((source.id,) if source is not None else (), source)

    def set_sources(self, source_ids: object, active: Source | None) -> None:
        """Bind the Inspector to one source or a shared multi-selection."""
        identifiers = tuple(
            source_id for source_id in (
                source_ids if isinstance(source_ids, (tuple, list)) else ()
            )
            if isinstance(source_id, str) and self.store.get(source_id) is not None
        )
        sources = [
            source for source_id in identifiers
            if (source := self.store.get(source_id)) is not None
        ]
        selection_changed = identifiers != self._source_ids
        if selection_changed and self.font_family_combo.view().isVisible():
            self.font_family_combo.hidePopup()
        self._source_ids = identifiers
        self._source_id = (
            active.id if active is not None and active.id in identifiers
            else identifiers[-1] if identifiers else None
        )
        self._mixed_fields.clear()
        self._dirty_line_fields.clear()
        # Thumbnails reflect the selected element's colors/options instead of
        # assuming the application's default look for every project.
        preview_source = active if active is not None else (sources[-1] if sources else None)
        for combo in self.findChildren(VisualPresetComboBox):
            if selection_changed:
                combo.hidePopup()
            combo.set_preview_source(preview_source)
        self._set_enabled(bool(sources))
        self._show_empty_state(not sources)
        if not sources:
            self._update_source_specific_fields(None)
            self.title.setText(self.translator.text("inspector"))
            self.subtitle.setText(self.translator.text("select_object"))
            self._apply_lyrics_mode()
            return
        if len(sources) == 1:
            source = sources[0]
            self._clear_mixed_visuals()
            self.title.setText(source.name)
            try:  # the same localized type name the element palette shows
                kind = self.translator.text(source.source_type.value)
            except KeyError:
                kind = source.source_type.value.replace("_", " ").title()
            self.subtitle.setText(kind)
            self.animation_preview_button.setVisible(True)
            self._fill(source)
            return
        korean = self.translator.is_korean
        self.title.setText(
            f"요소 {len(sources)}개 선택" if korean else f"{len(sources)} sources selected"
        )
        self.subtitle.setText(
            "공통 속성을 한 번에 편집합니다. 다른 값은 공백으로 표시됩니다."
            if korean else
            "Edit shared properties together. Mixed values are shown blank."
        )
        self.animation_preview_button.setVisible(False)
        self._fill_multi(sources)

    def refresh_source(self, source: Source) -> None:
        if self._applying_batch or source.id not in self._source_ids:
            return
        self._refresh_current_selection()

    def _selected_sources(self) -> list[Source]:
        return [
            source for source_id in self._source_ids
            if (source := self.store.get(source_id)) is not None
        ]

    def _refresh_current_selection(self) -> None:
        # Sources are mutable: their identity stays constant while colors,
        # motion strength and other properties change. Invalidate open tiles.
        for combo in self.findChildren(VisualPresetComboBox):
            combo.invalidate_previews()
        sources = self._selected_sources()
        if len(sources) > 1:
            self._fill_multi(sources)
        elif sources:
            self.title.setText(sources[0].name)
            self._fill(sources[0])

    def _update_common_visibility(self, sources: list[Source]) -> None:
        self.mixed_presentation._update_common_visibility(sources)

    def _fill_multi(self, sources: list[Source]) -> None:
        self.mixed_presentation._fill_multi(sources)

    def _apply_lyrics_mode(self) -> None:
        self.refresh_lyrics_status()
        sources = self._selected_sources()
        lyrics = [source for source in sources if source.source_type is SourceType.LYRICS]
        active = {key for source in lyrics
                  for key in source.subtitle_advanced_categories
                  if key != 'intro' or source.subtitle_design != 'karaoke'}
        self._lyrics_locked_fields = {field for key in active for field in LyricsSection.ADVANCED_BASIC_FIELDS[key]}
        karaoke_design = bool(lyrics) and any(source.subtitle_design == "karaoke" for source in lyrics)
        karaoke_font = bool(lyrics) and any(source.uses_karaoke_palette for source in lyrics)
        karaoke_locked: set[str] = set()
        if karaoke_design:
            karaoke_locked.update(LyricsSection.KARAOKE_DESIGN_DISABLED_FIELDS)
            if all(round(source.subtitle_break_count) == 0 for source in lyrics):
                karaoke_locked.add("subtitle_break_countdown_style")
        if karaoke_font:
            karaoke_locked.update(LyricsSection.KARAOKE_FONT_DISABLED_FIELDS)
        all_locked = self._lyrics_locked_fields | karaoke_locked
        managed_fields = (
            {field for fields in LyricsSection.ADVANCED_BASIC_FIELDS.values() for field in fields}
            | set(LyricsSection.KARAOKE_DESIGN_DISABLED_FIELDS)
            | set(LyricsSection.KARAOKE_FONT_DISABLED_FIELDS)
            | {"subtitle_break_countdown_style"}
        )
        for field in managed_fields:
            widget = self._field_widgets.get(field)
            host = self._field_hosts.get(field)
            if widget is None or host is None:
                continue
            enabled = bool(sources) and field not in all_locked
            if field == "subtitle_animation_duration":
                enabled = enabled and all(source.subtitle_animation != "none" for source in lyrics)
            host.setEnabled(enabled)
            widget.setEnabled(enabled)
            slider = self._linked_sliders.get(widget)
            if slider is not None:
                slider.setEnabled(enabled and field not in self._mixed_fields)
        self.lyrics_mode_note.setVisible(bool(lyrics))
        korean = self.translator.is_korean
        names = {"motion": ("줄 전환", "Cue transitions"), "layout": ("가사 배치", "Lyric layout"),
                 "styles": ("가사 모양", "Cue appearance"), "intro": ("대기 표시", "Waiting indicator")}
        labels = ", ".join(names[key][0 if korean else 1] for key in names if key in active)
        if karaoke_design:
            mode_note = (
                "노래방 디자인 적용 중 · 일부 배치·전환 및 노래방 글꼴 옵션은 비활성화됩니다."
                if karaoke_font else
                "노래방 디자인(클래식 글꼴) 적용 중 · 일부 배치·전환 옵션은 비활성화됩니다."
            ) if korean else (
                "Karaoke design active · inapplicable layout, transition, and karaoke font options are disabled."
                if karaoke_font else
                "Karaoke design (Classic font) active · inapplicable layout and transition options are disabled."
            )
            self.lyrics_mode_note.setText(mode_note)
        else:
            self.lyrics_mode_note.setText(
                (f"직접 설정 적용 중 · {labels}\n관련 항목은 자막 전환 설정에서 조절할 수 있습니다."
                 if active else "기본 설정 · 속성 패널의 자막 설정을 적용합니다.") if korean else
                (f"Custom settings active · {labels}\nEdit these sections in Subtitle transition settings."
                 if active else "Basic settings · subtitle settings follow Properties.")
            )
        self._install_property_tooltips()

    def _clear_mixed_visuals(self) -> None:
        self.mixed_presentation._clear_mixed_visuals()

    @staticmethod
    def _read_path(source: Source, path: str) -> object:
        return read_property(source, path)

    def _set_mixed_widget(self, widget: QWidget, kind: str) -> None:
        self.mixed_presentation._set_mixed_widget(widget, kind)

    def _multi_value_bindings(self) -> dict[str, tuple[str, QWidget, str]]:
        return self.mixed_presentation._multi_value_bindings()

    def _fill(self, source: Source) -> None:
        self._update_source_specific_fields(source)
        self._updating = True
        try:
            effect_index = self.screen_effect_type_combo.findData(source.screen_effect_type)
            if effect_index >= 0:
                self.screen_effect_type_combo.setCurrentIndex(effect_index)
            for key, spin in self.flash_controls.items():
                spin.setValue(getattr(source, key))
            for key, spin in self.screen_effect_controls.items():
                spin.setValue(getattr(source, key))
            self.name_edit.setText(source.name)
            self.text_edit.setText(source.text)
            self.file_path_edit.setText(source.content_path)
            self._update_video_settings_button(source)
            self.x_spin.setValue(source.x)
            self.y_spin.setValue(source.y)
            self.width_spin.setValue(source.width)
            self.height_spin.setValue(source.height)
            self.rotation_spin.setValue(source.rotation)
            self.scale_spin.setValue(source.scale)
            self.opacity_spin.setValue(source.opacity)
            self.radius_spin.setValue(source.border_radius)
            self.outline_spin.setValue(source.outline_width)
            self.font_size_spin.setValue(source.font_size)
            weight_index = self.font_weight_combo.findData(source.font_weight)
            if weight_index < 0:
                weight_index = min(
                    range(self.font_weight_combo.count()),
                    key=lambda index: abs(
                        int(self.font_weight_combo.itemData(index))
                        - int(source.font_weight)
                    ),
                )
            self.font_weight_combo.setCurrentIndex(weight_index)
            if source.font_path:
                self._register_font(source.font_path)
            if self.font_family_combo.findText(source.font_family) < 0:
                self.font_family_combo.add_family(source.font_family)
            self.font_family_combo.setCurrentText(source.font_family)
            self.shape_kind_combo.setCurrentIndex(self.shape_kind_combo.findData(source.shape_kind))
            self.progress_style_combo.setCurrentIndex(max(0, self.progress_style_combo.findData(source.progress_style)))
            self.visualizer.fill(source)
            self.text_alignment_combo.setCurrentIndex(max(0, self.text_alignment_combo.findData(source.text_alignment)))
            self.text_overflow_combo.setCurrentIndex(
                max(0, self.text_overflow_combo.findData(source.text_overflow))
            )
            self.text_cycle_enabled_check.setChecked(bool(source.text_cycle_enabled))
            self.text_cycle_interval_spin.setValue(float(source.text_cycle_interval))
            self.text_cycle_transition_combo.setCurrentIndex(
                max(0, self.text_cycle_transition_combo.findData(source.text_cycle_transition))
            )
            self.text_cycle_transition_duration_spin.setValue(
                float(source.text_cycle_transition_duration)
            )
            self.time_format_combo.setCurrentIndex(
                max(0, self.time_format_combo.findData(source.time_format))
            )
            self.title_feat_mode_combo.setCurrentIndex(
                max(0, self.title_feat_mode_combo.findData(source.title_feat_mode))
            )
            self.title_feat_max_artists_spin.setValue(int(source.title_feat_max_artists))
            self.image_fit_combo.setCurrentIndex(max(0, self.image_fit_combo.findData(source.image_fit_mode)))
            self.background_mode_combo.setCurrentIndex(max(0, self.background_mode_combo.findData(source.background_mode)))
            self.background_ambient_check.setChecked(source.background_ambient)
            self.background_ambient_style_combo.setCurrentIndex(
                max(0, self.background_ambient_style_combo.findData(source.background_ambient_style))
            )
            self.background_ambient_blur_spin.setValue(source.background_ambient_blur)
            self.background_ambient_motion_spin.setValue(source.background_ambient_motion)
            self.background_bass_reactive_check.setChecked(source.background_bass_reactive)
            self.background_bass_strength_spin.setValue(source.background_bass_strength)
            self.background_track_transition_check.setChecked(
                source.background_track_transition
            )
            self.background_track_transition_seconds_spin.setValue(
                source.background_track_transition_seconds
            )
            self.progress_value_spin.setValue(source.progress_value)
            self.progress_mode_combo.setCurrentIndex(max(0, self.progress_mode_combo.findData(source.progress_mode)))
            self.album_frame_combo.setCurrentIndex(max(0, self.album_frame_combo.findData(source.album_frame_style)))
            self.album_disc.fill(source, set_color=self._set_color_button)
            self.track_list.fill(source, set_color=self._set_color_button)
            self.now_playing.fill(source, set_color=self._set_color_button)
            self.lyrics.fill(source, set_color=self._set_color_button)
            line_style_count = sum(bool(style) for style in source.subtitle_line_styles)
            self.lyrics_line_styles_button.setText(
                (f"설정된 줄 {line_style_count}개…" if line_style_count else "설정…")
                if self.translator.is_korean else
                (f"{line_style_count} configured…" if line_style_count else "Configure…")
            )
            self.typography.fill(source)
            self.motion.fill(source, set_color=self._set_color_button)
            self.progress_knob_combo.setCurrentIndex(
                max(0, self.progress_knob_combo.findData(source.progress_knob))
            )
            self.gradient_angle_spin.setValue(source.gradient.angle)
            self.waveform_style_combo.setCurrentIndex(max(0, self.waveform_style_combo.findData(source.waveform_style)))
            self.level_meter.fill(source, set_color=self._set_color_button)
            self.particle.fill(source, set_color=self._set_color_button)
            self._set_color_button(self.progress_track_color_button, source.progress_track_color)
            self._set_color_button(self.fill_color_button, source.fill_color)
            self._set_color_button(self.outline_color_button, source.outline_color)
            self._set_color_button(self.text_color_button, source.outline_color)
            self._set_color_button(self.text_stroke_color_button, source.text_stroke_color)
            self.text_stroke_width_spin.setValue(source.text_stroke_width)
            self.gradient_check.setChecked(source.gradient.enabled)
            self._set_color_button(self.gradient_start_button, source.gradient.start_color)
            self._set_color_button(self.gradient_end_button, source.gradient.end_color)
            self.blur_spin.setValue(source.blur)
            self.brightness_spin.setValue(source.brightness)
            self.contrast_spin.setValue(source.contrast)
            self.saturation_spin.setValue(source.saturation)
            self.hue_shift_spin.setValue(source.hue_shift)
            self.shadow_check.setChecked(source.shadow.enabled)
            self._set_color_button(self.shadow_color_button, source.shadow.color)
            self.shadow_opacity_spin.setValue(source.shadow.opacity)
            self.shadow_blur_spin.setValue(source.shadow.blur_radius)
            self.shadow_x_spin.setValue(source.shadow.offset_x)
            self.shadow_y_spin.setValue(source.shadow.offset_y)
            self.animation_in_combo.setCurrentIndex(max(0, self.animation_in_combo.findData(source.animation_in)))
            self.animation_out_combo.setCurrentIndex(max(0, self.animation_out_combo.findData(source.animation_out)))
            video = source.source_type is SourceType.VIDEO
            for combo in (self.animation_in_combo, self.animation_out_combo, self.motion.widgets["loop_motion"]):
                for index in range(combo.count()):
                    supported = not video or combo.itemData(index) in (
                        {"none"} if combo is self.motion.widgets["loop_motion"] else {"none", "fade"}
                    )
                    combo.model().item(index).setEnabled(supported)
                    combo.setItemData(index, "영상 내보내기에서 지원하지 않는 효과입니다." if video and not supported and self.translator.is_korean else
                                      "This effect is not supported by video export." if video and not supported else None,
                                      Qt.ItemDataRole.ToolTipRole)
            self.animation_in_duration_spin.setValue(source.animation_in_duration)
            self.animation_out_duration_spin.setValue(source.animation_out_duration)
            self.animation_fit_mix_check.setChecked(source.animation_fit_mix)
            self.z_spin.setValue(source.z_index)
            self.timeline_start_spin.setValue(source.timeline_start)
            self.timeline_duration_spin.setValue(source.timeline_duration)
            self.visible_check.setChecked(source.visible)
            self.locked_check.setChecked(source.locked)
        finally:
            self._updating = False
        self._update_animation_preview_button()
        self._apply_lyrics_mode()

    @staticmethod
    def _serialized_color(color: QColor) -> str:
        """Preserve alpha only when needed while keeping legacy RGB readable."""
        name_format = (
            QColor.NameFormat.HexRgb
            if color.alpha() == 255 else QColor.NameFormat.HexArgb
        )
        return color.name(name_format).upper()

    def _set_color_button(self, button: QPushButton, value: str) -> None:
        color = QColor(value)
        if not color.isValid():
            color = QColor("#FFFFFF")
        text_color = "#111111" if color.lightness() > 150 else "#FFFFFF"
        serialized = self._serialized_color(color)
        if color.alpha() == 0:
            button.setText(
                "투명" if self.translator.is_korean else "Transparent"
            )
        elif color.alpha() < 255:
            button.setText(f"{serialized} · {round(color.alphaF() * 100)}%")
        else:
            button.setText(serialized)
        button.setStyleSheet(
            f"QPushButton:enabled {{ background: rgba({color.red()}, {color.green()}, {color.blue()}, "
            f"{color.alpha()}); color: {text_color}; border: 1px solid #7B8794; }}"
        )


def _inspect_legacy_source(inspector: SourceInspector, source: Source) -> None:
    inspector._update_legacy_source_specific_fields(source)


# Phase 7 split every SourceType onto its own dedicated editor below;
# _update_legacy_source_specific_fields keeps every type's logic so
# tests/test_source_registry.py can keep comparing registered field
# visibility against the legacy reference, but _inspect_legacy_source is no
# longer bound to any type here.
source_registry.get(SourceType.SHAPE).inspector = shape_editor.edit
source_registry.get(SourceType.PROGRESS_BAR).inspector = progress_editor.edit
source_registry.get(SourceType.BACKGROUND).inspector = background_editor.edit
source_registry.get(SourceType.ALBUM_COVER).inspector = album_cover_editor.edit
source_registry.get(SourceType.IMAGE).inspector = image_editor.edit
source_registry.get(SourceType.LOGO).inspector = logo_editor.edit
source_registry.get(SourceType.WATERMARK).inspector = watermark_editor.edit
source_registry.get(SourceType.VIDEO).inspector = video_editor.edit
source_registry.get(SourceType.TEXT).inspector = text_editor.edit
source_registry.get(SourceType.TIME).inspector = time_editor.edit
source_registry.get(SourceType.AUDIO_VISUALIZER).inspector = audio_visualizer_editor.edit
source_registry.get(SourceType.AUDIO_WAVEFORM).inspector = audio_waveform_editor.edit
source_registry.get(SourceType.AUDIO_LEVEL_METER).inspector = audio_level_meter_editor.edit
source_registry.get(SourceType.SCREEN_EFFECT).inspector = _inspect_legacy_source
source_registry.get(SourceType.PARTICLE_OVERLAY).inspector = particle_overlay_editor.edit
source_registry.get(SourceType.LYRICS).inspector = lyrics_editor.edit
source_registry.get(SourceType.TRACK_LIST).inspector = track_list_editor.edit
source_registry.get(SourceType.NOW_PLAYING).inspector = now_playing_editor.edit
