import unittest

from app.preview.text_template import expand_placeholder_labels


class ExpandPlaceholderLabelsTests(unittest.TestCase):
    def test_known_tokens_become_parenthesised_labels(self) -> None:
        self.assertEqual(
            expand_placeholder_labels("%title% — %artist%"),
            "(Title) — (Artist)",
        )
        self.assertEqual(
            expand_placeholder_labels("%title% — %artist%", korean=True),
            "(제목) — (아티스트)",
        )

    def test_surrounding_literal_text_is_preserved(self) -> None:
        self.assertEqual(
            expand_placeholder_labels("%title%이것은 제목입니다", korean=True),
            "(제목)이것은 제목입니다",
        )
        self.assertEqual(
            expand_placeholder_labels("Now playing: %title% (%track%/%track_total%)"),
            "Now playing: (Title) ((Track #)/(Track count))",
        )

    def test_unknown_tokens_are_left_untouched(self) -> None:
        self.assertEqual(
            expand_placeholder_labels("%title% %not_a_token% 100%"),
            "(Title) %not_a_token% 100%",
        )

    def test_no_tokens_returns_input_unchanged(self) -> None:
        self.assertEqual(expand_placeholder_labels("Plain heading"), "Plain heading")


    def test_token_arguments_and_format_specifiers(self):
        from pathlib import Path
        from app.models.playlist import PlaylistTrack
        from app.preview.text_template import _apply_token_format, expand_track_template

        tracks = [
            PlaylistTrack(file_path=Path(f"track_{i}.mp3"), title=f"Very Long Song Title {i}", artist=f"Artist {i}", duration_seconds=120.0)
            for i in range(1, 5)
        ]

        # (0) -> next track, (1) -> track after next, no () -> works normally
        rendered = expand_track_template(
            "%title% | %next_title(0)% | %next_title(1)% | %track:02% | %track:003%",
            tracks[0], 1, len(tracks), 0.0, playlist_tracks=tracks,
        )
        self.assertEqual(
            rendered,
            "Very Long Song Title 1 | Very Long Song Title 2 | Very Long Song Title 3 | 01 | 001",
        )

        # String truncation with suffix and float rounding
        truncated = expand_track_template(
            "%next_title(1):9...%",
            tracks[0], 1, len(tracks), 0.0, playlist_tracks=tracks,
        )
        self.assertEqual(truncated, "Very Long...")
        self.assertEqual(_apply_token_format("3.6", "round"), "4")
        self.assertEqual(_apply_token_format("3.14159", ".2f"), "3.14")
        self.assertEqual(_apply_token_format("2", "02"), "02")
        self.assertEqual(_apply_token_format("2", "002"), "002")


if __name__ == "__main__":
    unittest.main()
