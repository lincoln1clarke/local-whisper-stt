"""The worker's recording job, driven in-process with a fake model.

What matters here is bookkeeping, not recognition: every chunk of a recording
is transcribed exactly once and in order, a resume starts where the last
result left off, the live dictation always goes first, and both jobs share one
loaded model. Real recognition through the real subprocess is covered by the
slow tests at the bottom.
"""

from __future__ import annotations

import io
import struct
import threading
import time
import wave
from pathlib import Path

import pytest

from lwstt.core import wavfile
from lwstt.core.chunker import Speech
from lwstt.core.protocol import HEADER_SIZE, FrameReader, Msg, decode_json, encode_json

RATE = 16000
# Each "word" is a run of one constant sample value; the fake model reads the
# values back out, so the transcript says exactly which audio it was given.
WORDS = {1000: "alpha", 2000: "bravo", 3000: "charlie", 4000: "delta", 5000: "echo"}


def tone(value: int, seconds: float) -> bytes:
    return struct.pack("<h", value) * int(RATE * seconds)


def silence(seconds: float) -> bytes:
    return b"\x00\x00" * int(RATE * seconds)


class FakeSlot:
    instances = 0

    def __init__(self, path, device, compute):
        FakeSlot.instances += 1
        self.path = path
        self.loaded = False

    def get(self):
        self.loaded = True
        return self


@pytest.fixture
def worker(monkeypatch, tmp_path):
    import numpy as np

    from lwstt.worker import __main__ as module
    from lwstt.worker import asr

    calls: list[str] = []
    FakeSlot.instances = 0

    def speech_segments(audio, sample_rate=RATE, **_):
        voiced = np.abs(audio) > 0.01
        regions, start = [], None
        for i in range(0, len(voiced), 160):  # 10 ms frames
            on = bool(voiced[i : i + 160].any())
            if on and start is None:
                start = i
            if not on and start is not None:
                regions.append(Speech(start / sample_rate, i / sample_rate))
                start = None
        if start is not None:
            regions.append(Speech(start / sample_rate, len(voiced) / sample_rate))
        return regions

    def transcribe(slot, audio, **_):
        values = np.unique(np.round(audio * 32768).astype(int))
        words = [WORDS[v] for v in sorted(values) if v in WORDS]
        text = " ".join(words)
        calls.append(text)
        if "echo" in words and module_state["fail_echo"]:
            raise RuntimeError("CUDA out of memory")
        return [asr.Segment(0.0, len(audio) / RATE, " " + text)] if text else []

    module_state = {"fail_echo": False}
    monkeypatch.setattr(asr, "speech_segments", speech_segments)
    monkeypatch.setattr(asr, "transcribe", transcribe)
    monkeypatch.setattr(asr, "ModelSlot", FakeSlot)

    w = module.Worker()
    w.out = io.BytesIO()
    w.calls = calls
    w.state = module_state
    w.tmp = tmp_path
    return w


def replies(w) -> list[tuple[Msg, dict]]:
    return [(m, decode_json(p) if p else {}) for m, p in FrameReader().feed(w.out.getvalue())]


def settings(tmp_path: Path, **extra) -> dict:
    base = {
        "sample_rate": RATE,
        "language": "en",
        "models": {"preview": "turbo", "final": "turbo", "device": "cuda", "compute_type": "float16"},
        "chunking": {"silence_gap_ms": 1000, "max_chunk_s": 12.0},
        "preview": {"enabled": False},
        "final": {"beam_size": 5, "vad_filter": True, "language": "en"},
        "vocabulary": {"file": ""},
        "filler": {"file": "", "enabled": False},
        "output": {"capitalize_standalone_i": False},
    }
    base.update(extra)
    return base


def start_recording(w, pcm: bytes, **extra) -> Path:
    wav = w.tmp / "rec.wav"
    writer = wavfile.GrowingWav(wav)
    writer.append(pcm)
    w.writer = writer
    payload = settings(w.tmp, job="j", epoch=1, wav=str(wav), **extra)
    w.handle(Msg.REC_START, _json(payload))
    return wav


def _json(obj) -> bytes:
    """A JSON payload, exactly as it arrives after the frame header."""
    return encode_json(Msg.REC_START, obj)[HEADER_SIZE:]


def run_until_done(w, limit: int = 500) -> None:
    for _ in range(limit):
        w.recording_step()
        if w.recording is None:
            return
        if w.recording:
            w.recording.next_poll = 0.0
    raise AssertionError("recording never finished")


def rec_commits(w) -> list[dict]:
    return [o for m, o in replies(w) if m is Msg.REC_COMMIT]


THREE_PHRASES = (
    silence(0.5) + tone(1000, 1.0) + silence(1.5) + tone(2000, 1.0) + silence(2.0)
    + tone(3000, 1.0) + silence(0.5)
)


class TestEveryChunkOnce:
    def test_each_phrase_is_transcribed_exactly_once_in_order(self, worker):
        start_recording(worker, THREE_PHRASES)
        worker.handle(Msg.REC_END, _json({"job": "j", "total": len(THREE_PHRASES)}))
        run_until_done(worker)
        assert worker.calls == ["alpha", "bravo", "charlie"]
        assert [c["text"] for c in rec_commits(worker)] == ["alpha", "bravo", "charlie"]

    def test_done_comes_last_and_accounts_for_every_byte(self, worker):
        start_recording(worker, THREE_PHRASES)
        worker.handle(Msg.REC_END, _json({"job": "j", "total": len(THREE_PHRASES)}))
        run_until_done(worker)
        msgs = replies(worker)
        assert msgs[-1][0] is Msg.REC_DONE
        assert msgs[-1][1]["consumed"] == len(THREE_PHRASES)

    def test_commit_offsets_are_contiguous_and_timed_against_the_whole_recording(self, worker):
        start_recording(worker, THREE_PHRASES)
        worker.handle(Msg.REC_END, _json({"job": "j", "total": len(THREE_PHRASES)}))
        run_until_done(worker)
        commits = rec_commits(worker)
        assert [c["chunk"] for c in commits] == [0, 1, 2]
        consumed = [c["consumed"] for c in commits]
        assert consumed == sorted(consumed)
        # bravo starts 3.0 s into the recording, charlie 6.0 s
        assert commits[1]["start"] == pytest.approx(3.0, abs=0.05)
        assert commits[2]["start"] == pytest.approx(6.0, abs=0.05)

    def test_nothing_is_finished_before_the_end_is_known(self, worker):
        """A phrase still being spoken is not cut just because the file stops."""
        start_recording(worker, silence(0.5) + tone(1000, 1.0))
        for _ in range(20):
            worker.recording.next_poll = 0.0
            worker.recording_step()
        assert worker.calls == []
        assert worker.recording is not None

    def test_audio_written_later_is_picked_up(self, worker):
        start_recording(worker, silence(0.5) + tone(1000, 1.0))
        worker.recording_step()
        worker.writer.append(silence(1.5) + tone(2000, 1.0))
        total = worker.writer.data_bytes
        worker.handle(Msg.REC_END, _json({"job": "j", "total": total}))
        run_until_done(worker)
        assert worker.calls == ["alpha", "bravo"]

    def test_silence_only_never_reaches_the_model(self, worker):
        pcm = silence(20)
        start_recording(worker, pcm)
        worker.handle(Msg.REC_END, _json({"job": "j", "total": len(pcm)}))
        run_until_done(worker)
        assert worker.calls == []
        assert replies(worker)[-1][0] is Msg.REC_DONE

    def test_long_unbroken_speech_is_cut_at_max_chunk(self, worker):
        pcm = tone(1000, 30.0) + silence(1.5)
        start_recording(worker, pcm)
        worker.handle(Msg.REC_END, _json({"job": "j", "total": len(pcm)}))
        run_until_done(worker)
        assert len(worker.calls) >= 3, "30 s of speech must be split into <=12 s chunks"
        for commit in rec_commits(worker):
            # A backlog must not produce longer chunks than live speech would.
            assert commit["end"] - commit["start"] <= 12.0 + 1e-3, commit

    def test_a_recording_can_use_nearly_a_whole_whisper_window(self, worker):
        """The tray recorder cuts at 28 s, not the hotkey's 12."""
        pcm = tone(1000, 60.0) + silence(1.5)
        chunking = {"silence_gap_ms": 1000, "max_chunk_s": 28.0}
        start_recording(worker, pcm, chunking=chunking, total=len(pcm))
        run_until_done(worker)
        lengths = [c["end"] - c["start"] for c in rec_commits(worker)]
        assert len(lengths) == 3, lengths
        assert max(lengths) <= 28.0 + 1e-3
        assert max(lengths) > 20, "the longer cap must actually be used"

    def test_a_cap_beyond_the_read_ahead_still_decides(self, worker):
        """A chunker window bigger than the read-ahead could never fill."""
        pcm = tone(1000, 90.0) + silence(1.5)
        start_recording(worker, pcm, chunking={"silence_gap_ms": 1000, "max_chunk_s": 40.0},
                        total=len(pcm))
        run_until_done(worker)
        assert len(rec_commits(worker)) >= 3

    def test_the_read_ahead_keeps_memory_flat(self, worker, monkeypatch):
        """A two-hour backlog must not be read into memory at once."""
        pcm = (tone(1000, 1.0) + silence(1.5)) * 40  # 100 s
        start_recording(worker, pcm)
        worker.handle(Msg.REC_END, _json({"job": "j", "total": len(pcm)}))
        peak = 0
        for _ in range(500):
            worker.recording_step()
            if worker.recording is None:
                break
            worker.recording.next_poll = 0.0
            peak = max(peak, len(worker.recording.open_pcm))
        from lwstt.worker.__main__ import RECORDING_READ_AHEAD_S

        assert peak <= RECORDING_READ_AHEAD_S * RATE * 2
        assert len(worker.calls) == 40


class TestResume:
    def test_a_resume_starts_at_the_consumed_offset(self, worker):
        first = silence(0.5) + tone(1000, 1.0) + silence(1.5)
        pcm = first + tone(2000, 1.0) + silence(1.5)
        start_recording(worker, pcm, resume={"consumed": len(first), "chunk": 4}, total=len(pcm))
        run_until_done(worker)
        assert worker.calls == ["bravo"]
        assert rec_commits(worker)[0]["chunk"] == 4

    def test_replies_carry_the_epoch_they_were_started_with(self, worker):
        start_recording(worker, THREE_PHRASES, total=len(THREE_PHRASES))
        run_until_done(worker)
        assert {o["epoch"] for m, o in replies(worker) if m in (Msg.REC_COMMIT, Msg.REC_DONE)} == {1}


class TestFailures:
    def test_a_chunk_that_keeps_failing_becomes_a_visible_gap(self, worker):
        worker.state["fail_echo"] = True
        pcm = tone(5000, 1.0) + silence(1.5) + tone(1000, 1.0) + silence(1.5)
        start_recording(worker, pcm, total=len(pcm))
        run_until_done(worker)
        commits = rec_commits(worker)
        assert commits[0]["failed"] and commits[0]["text"] == ""
        assert commits[1]["text"] == "alpha", "the recording carries on after a bad chunk"
        assert worker.calls.count("echo") == 2, "retried once before giving up"


class TestLiveComesFirst:
    def test_no_recording_chunk_starts_while_live_speech_is_buffered(self, worker):
        start_recording(worker, THREE_PHRASES, total=len(THREE_PHRASES))
        worker.dictating = True
        worker.pending = True
        for _ in range(50):
            worker.recording.next_poll = 0.0
            assert worker.recording_step() is False
        assert worker.calls == []

    def test_the_recording_catches_up_when_live_pauses(self, worker):
        start_recording(worker, THREE_PHRASES, total=len(THREE_PHRASES))
        worker.dictating = True
        worker.pending = False
        run_until_done(worker)
        assert worker.calls == ["alpha", "bravo", "charlie"]

    def test_a_live_dictation_does_not_disturb_the_recording(self, worker):
        start_recording(worker, THREE_PHRASES, total=len(THREE_PHRASES))
        worker.recording_step()  # alpha
        worker.handle(Msg.START, _json(settings(worker.tmp, session=3)))
        worker.handle(Msg.ABORT, b"")
        run_until_done(worker)
        assert [c["text"] for c in rec_commits(worker)] == ["alpha", "bravo", "charlie"]


class TestOneModel:
    def test_live_and_recording_share_one_loaded_model(self, worker):
        worker.handle(Msg.START, _json(settings(worker.tmp, session=1)))
        start_recording(worker, THREE_PHRASES, total=len(THREE_PHRASES))
        assert FakeSlot.instances == 1
        assert worker.recording.slot is worker.final_slot is worker.preview_slot

    def test_a_different_final_model_is_kept_while_the_recording_needs_it(self, worker):
        start_recording(worker, THREE_PHRASES, total=len(THREE_PHRASES))
        rec_slot = worker.recording.slot
        live = settings(worker.tmp, session=1)
        live["models"] = {**live["models"], "preview": "other", "final": "other"}
        worker.handle(Msg.START, _json(live))
        assert worker.recording.slot is rec_slot
        assert rec_slot in worker.slots.values()


class TestLiveTimestamps:
    def test_dropped_silence_still_advances_the_log_offset(self, worker):
        """Segments after a dropped stretch of silence must not be stamped early."""
        worker.handle(Msg.START, _json(settings(worker.tmp, session=1)))
        worker.open_pcm.extend(silence(13.0))
        worker.process_audio()
        assert worker.chunk_offset == pytest.approx(13.0)


# -- the real thing ---------------------------------------------------------

from lwstt.core.config import expand_path, load_config  # noqa: E402

MODEL_DIR = expand_path(load_config(Path(__file__).resolve().parent.parent / "config.json")[0].models.dir)
TURBO = MODEL_DIR / "faster-whisper-large-v3-turbo"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def read_pcm(name: str) -> bytes:
    with wave.open(str(FIXTURES / name), "rb") as handle:
        return handle.readframes(handle.getnframes())


@pytest.mark.slow
@pytest.mark.skipif(not TURBO.is_dir(), reason="models not installed")
class TestRealWorker:
    def test_recording_and_live_dictation_share_one_worker(self, tmp_path):
        """A recording grows on disk while a live dictation runs in the middle.

        Both must come back right, the live one must not wait for the
        recording's backlog, and only one model may be loaded.
        """
        from lwstt.worker_client import WorkerClient

        events: list[tuple[float, Msg, dict]] = []
        done = threading.Event()
        live_done = threading.Event()
        t0 = time.monotonic()

        def on_message(msg, obj):
            events.append((time.monotonic() - t0, msg, obj))
            if msg is Msg.REC_DONE:
                done.set()
            if msg is Msg.DONE:
                live_done.set()

        client = WorkerClient(on_message=on_message)
        base = settings(tmp_path)
        base["models"] = {"preview": str(TURBO), "final": str(TURBO),
                          "device": "cuda", "compute_type": "float16"}
        base["logging"] = {"enabled": False}
        recording = (silence(1) + read_pcm("simple.wav") + silence(2) + read_pcm("numbers.wav")
                     + silence(2) + read_pcm("two_part.wav") + silence(1))
        wav = tmp_path / "rec.wav"
        writer = wavfile.GrowingWav(wav)
        try:
            client.start_recording({**base, "job": "j", "epoch": 1, "wav": str(wav)})
            half = len(recording) // 2
            writer.append(recording[:half])
            client.start_dictation({**base, "session": 1})
            live = read_pcm("simple.wav")
            for i in range(0, len(live), 1600):
                client.send_audio(live[i : i + 1600])
                time.sleep(0.01)
            client.end_dictation()
            assert live_done.wait(120), "the live dictation never finished"
            writer.append(recording[half:])
            writer.close()
            client.end_recording("j", writer.data_bytes)
            assert done.wait(180), "the recording never finished"
            client.ping()
            time.sleep(0.5)
        finally:
            client.stop()

        live_text = next(o["text"] for _, m, o in events if m is Msg.DONE)
        assert "fox" in live_text.lower()
        text = " ".join(o["text"] for _, m, o in events if m is Msg.REC_COMMIT).lower()
        for phrase in ("quick brown fox", "widgets", "first sentence", "second sentence"):
            assert phrase in text, text
        assert text.count("fox") == 1, "a chunk was transcribed twice"
        pong = next(o for _, m, o in events if m is Msg.PONG)
        assert pong["recording"] is False
