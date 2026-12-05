"""Transcript files, the growing WAV, and the popup's wording."""

from __future__ import annotations

import wave
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from lwstt.core import transcript as tx
from lwstt.core import wavfile
from lwstt.core.tray_view import icon_state, tooltip_for, view_for


class TestFormatting:
    def test_chunks_join_with_single_spaces(self):
        chunks = [tx.Chunk(0, 2, "Hello there."), tx.Chunk(2.5, 4, "How are you?")]
        assert tx.format_transcript(chunks) == "Hello there. How are you?\n"

    def test_a_long_pause_starts_a_paragraph(self):
        chunks = [tx.Chunk(0, 2, "One."), tx.Chunk(2 + tx.PARAGRAPH_PAUSE_S, 7, "Two.")]
        assert tx.format_transcript(chunks) == "One.\n\nTwo.\n"

    def test_empty_chunks_vanish(self):
        chunks = [tx.Chunk(0, 1, ""), tx.Chunk(1, 2, "  Words.  "), tx.Chunk(2, 3, "")]
        assert tx.format_transcript(chunks) == "Words.\n"

    def test_nothing_at_all(self):
        assert tx.format_transcript([]) == ""

    def test_no_line_grows_long_enough_for_a_reader_to_truncate(self):
        """Agents' file readers cut lines at about 2,000 characters."""
        sentence = "This is a sentence that keeps going without a long pause. " * 4
        chunks = [tx.Chunk(i * 12.0, i * 12.0 + 11.5, sentence) for i in range(200)]
        lines = tx.format_transcript(chunks).splitlines()
        assert max(len(line) for line in lines) < 2000
        assert sum(line.count("sentence") for line in lines) == 800, "no words lost"

    def test_no_timestamps_reach_the_text(self):
        out = tx.format_transcript([tx.Chunk(61.5, 70, "Words.")])
        assert out == "Words.\n"


class TestClock:
    @pytest.mark.parametrize(
        "seconds, expected",
        [(0, "0:00"), (7.4, "0:07"), (59.6, "1:00"), (754, "12:34"), (3723, "1:02:03"), (None, "0:00")],
    )
    def test_format(self, seconds, expected):
        assert tx.format_clock(seconds) == expected


class TestNames:
    def test_paths_are_dated_and_prefixed(self, tmp_path):
        when = datetime(2026, 12, 5, 14, 30, 22)
        day, stem = tx.recording_paths(tmp_path, when)
        assert day == tmp_path / "2026-12-05"
        assert stem.startswith("rec-143022-")

    def test_start_time_is_recovered_from_the_path(self, tmp_path):
        when = datetime(2026, 12, 5, 14, 30, 22)
        day, stem = tx.recording_paths(tmp_path, when)
        assert tx.started_at_from(day / f"{stem}.txt") == when

    def test_dictation_logs_are_not_recordings(self, tmp_path):
        assert tx.started_at_from(tmp_path / "2026-12-05" / "143022-a1b2c3.json") is None


class TestPlaceholder:
    def test_it_is_recognisable(self):
        text = tx.placeholder_text(datetime.now(), still_recording=True)
        assert tx.is_placeholder(text)

    def test_a_transcript_is_not_a_placeholder(self):
        assert not tx.is_placeholder("Transcription in progress is what I said.\n")

    def test_stopped_reports_the_length(self):
        text = tx.placeholder_text(datetime.now(), still_recording=False, audio_s=125)
        assert "2:05 of audio" in text

    def test_atomic_write_replaces_in_one_step(self, tmp_path):
        target = tmp_path / "t.txt"
        tx.write_atomically(target, "first")
        tx.write_atomically(target, "second")
        assert target.read_text(encoding="utf-8") == "second"
        assert list(tmp_path.iterdir()) == [target]


class TestHistory:
    def make(self, root: Path, day: str, clock: str, text: str) -> Path:
        path = root / day / f"rec-{clock}-abcdef.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_newest_first_across_days(self, tmp_path):
        self.make(tmp_path, "2026-12-04", "230000", "Older.")
        self.make(tmp_path, "2026-12-05", "090000", "Morning.")
        self.make(tmp_path, "2026-12-05", "150000", "Afternoon.")
        names = [e.preview for e in tx.scan_history(tmp_path)]
        assert names == ["Afternoon.", "Morning.", "Older."]

    def test_states(self, tmp_path):
        self.make(tmp_path, "2026-12-05", "090000", tx.placeholder_text(datetime.now(), True))
        self.make(tmp_path, "2026-12-05", "100000", f"Some.\n\n{tx.INCOMPLETE_MARK}: x]")
        states = {e.started_at.hour: e.state for e in tx.scan_history(tmp_path)}
        assert states == {9: "in progress", 10: "incomplete"}

    def test_dictation_logs_are_ignored(self, tmp_path):
        (tmp_path / "2026-12-05").mkdir()
        (tmp_path / "2026-12-05" / "090000-abcdef.json").write_text("{}", encoding="utf-8")
        assert tx.scan_history(tmp_path) == []

    def test_limit(self, tmp_path):
        for hour in range(10, 20):
            self.make(tmp_path, "2026-12-05", f"{hour}0000", "x")
        assert len(tx.scan_history(tmp_path, limit=3)) == 3

    def test_preview_is_trimmed(self, tmp_path):
        self.make(tmp_path, "2026-12-05", "090000", "word " * 100)
        assert len(tx.scan_history(tmp_path)[0].preview) <= 80


class TestGrowingWav:
    def test_readable_while_it_is_being_written(self, tmp_path):
        writer = wavfile.GrowingWav(tmp_path / "a.wav")
        writer.append(b"\x01\x02" * 10)
        assert wavfile.pcm_bytes_on_disk(writer.path) == 20
        assert wavfile.read_pcm(writer.path, 4, 6) == b"\x01\x02" * 3
        writer.append(b"\x03\x04")
        assert wavfile.read_pcm(writer.path, 20, 100) == b"\x03\x04"
        writer.close()

    def test_closed_file_is_a_valid_wav(self, tmp_path):
        writer = wavfile.GrowingWav(tmp_path / "a.wav", sample_rate=16000)
        writer.append(b"\x00\x00" * 16000)
        writer.close()
        with wave.open(str(tmp_path / "a.wav")) as handle:
            assert handle.getframerate() == 16000
            assert handle.getnframes() == 16000

    def test_a_torn_sample_is_never_read(self, tmp_path):
        path = tmp_path / "a.wav"
        path.write_bytes(wavfile.header(16000, 0) + b"\x01\x02\x03")
        assert wavfile.pcm_bytes_on_disk(path) == 2
        assert wavfile.read_pcm(path, 0, 10) == b"\x01\x02"

    def test_an_unclosed_file_can_be_repaired(self, tmp_path):
        path = tmp_path / "a.wav"
        writer = wavfile.GrowingWav(path)
        writer.append(b"\x00\x00" * 800)
        writer._handle.close()  # the app died: header still claims no data
        assert wavfile.finalize_header(path) == 1600
        with wave.open(str(path)) as handle:
            assert handle.getnframes() == 800

    def test_missing_file_has_no_audio(self, tmp_path):
        assert wavfile.pcm_bytes_on_disk(tmp_path / "nope.wav") == 0


def status(**kw):
    base = dict(state="idle", path="", elapsed_s=0.0, audio_s=0.0, remaining_s=0.0,
                worker_ready=True, recovering=False, last_state="", message="")
    base.update(kw)
    return SimpleNamespace(**base)


class TestPopupWording:
    def test_idle_offers_record(self):
        view = view_for(status())
        assert view.button == "Record" and view.button_enabled

    def test_recording_offers_stop_and_shows_the_clock(self):
        view = view_for(status(state="recording", elapsed_s=754, path="C:\\x.txt"))
        assert view.button == "Stop" and view.button_enabled
        assert "12:34" in view.title
        assert view.path == "C:\\x.txt"

    def test_recording_says_when_it_has_fallen_behind(self):
        view = view_for(status(state="recording", remaining_s=40))
        assert "0:40 behind" in view.detail

    def test_no_new_recording_while_transcribing(self):
        view = view_for(status(state="transcribing", remaining_s=32, path="C:\\x.txt"))
        assert not view.button_enabled
        assert view.spinner
        assert "0:32 of audio left" in view.detail
        assert view.path, "the path must be copyable before the text is ready"

    def test_loading_is_not_mistaken_for_progress(self):
        view = view_for(status(state="transcribing", worker_ready=False))
        assert "Starting the transcriber" in view.detail

    def test_recovery_is_explained(self):
        view = view_for(status(state="transcribing", recovering=True, remaining_s=5))
        assert "interrupted" in view.detail

    def test_finished_keeps_the_last_path(self):
        view = view_for(status(path="C:\\x.txt", last_state="done"))
        assert view.path == "C:\\x.txt" and "ready" in view.detail

    def test_incomplete_is_flagged(self):
        assert view_for(status(path="C:\\x.txt", last_state="incomplete")).tone == "warn"

    def test_tooltip_fits(self):
        for s in (status(), status(state="recording", elapsed_s=99999),
                  status(state="transcribing", remaining_s=99999)):
            assert len(tooltip_for(s)) < 128

    def test_icon_states(self):
        assert icon_state(status()) == "idle"
        assert icon_state(status(state="recording")) == "recording"
        assert icon_state(status(state="transcribing")) == "transcribing"
