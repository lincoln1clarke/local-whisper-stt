"""The tray recorder's supervisor side: files, job lifecycle, recovery.

No microphone, no worker process, no GPU: the recorder and the worker are
fakes, and worker replies are delivered by hand. The worker's half of the job
is in test_worker_recording.py.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from lwstt.core import transcript as tx
from lwstt.core import wavfile
from lwstt.core.config import Config
from lwstt.core.protocol import Msg
from lwstt.recording import MAX_ATTEMPTS, RecordingManager

SECOND = 32000  # bytes of 16 kHz int16 mono


class FakeMic:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.pending = b""

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def read_available(self):
        data, self.pending = self.pending, b""
        return data


class FakeWorker:
    def __init__(self):
        self.alive = True
        self.generation = 1
        self.started: list[dict] = []
        self.ended: list[tuple[str, int]] = []
        self.aborted: list[str] = []

    def start_recording(self, settings):
        self.started.append(settings)
        return True

    def end_recording(self, job, total):
        self.ended.append((job, total))
        return True

    def abort_recording(self, job):
        self.aborted.append(job)
        return True

    def crash_and_respawn(self):
        self.generation += 1

    def stop(self, timeout=12.0):
        self.stopped_with = timeout
        self.alive = False


class FakeIndicator:
    def __init__(self):
        self.visible = False

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False


@pytest.fixture
def make(tmp_path):
    def build(**config_changes):
        config = Config()
        for key, value in config_changes.items():
            section, name = key.split("__")
            setattr(getattr(config, section), name, value)
        worker = FakeWorker()
        mics: list[FakeMic] = []
        encoded: list[Path] = []

        def mic_factory(**kwargs):
            mic = FakeMic(**kwargs)
            mics.append(mic)
            return mic

        manager = RecordingManager(
            config,
            tmp_path,
            get_worker=lambda: worker,
            worker_settings=lambda: {"session": 0, "sample_rate": 16000},
            recorder_factory=mic_factory,
            encode=lambda wav, kbps: encoded.append(wav) or True,
        )
        manager.indicator = FakeIndicator()
        manager.worker, manager.mics, manager.encoded = worker, mics, encoded
        return manager

    return build


def reply(manager, msg, **fields):
    job = manager.job
    manager.on_worker_message(msg, {"job": job.stem, "epoch": job.epoch, **fields})


def commit(manager, text, start, end, consumed, chunk=None):
    reply(
        manager,
        Msg.REC_COMMIT,
        text=text,
        start=start,
        end=end,
        consumed=consumed,
        chunk=manager.job.chunk if chunk is None else chunk,
        segments=[{"start": start, "end": end, "text": " " + text}],
    )


class TestStarting:
    def test_the_transcript_path_exists_from_the_first_second(self, make):
        manager = make()
        result = manager.start_recording()
        path = Path(result["path"])
        assert result["ok"] and path.is_absolute()
        assert path.name.startswith("rec-") and path.suffix == ".txt"
        assert tx.is_placeholder(path.read_text(encoding="utf-8"))

    def test_the_placeholder_tells_an_agent_to_wait(self, make):
        manager = make()
        text = Path(manager.start_recording()["path"]).read_text(encoding="utf-8")
        assert "not the user's prompt" in text
        assert "read this same file again" in text

    def test_it_lives_beside_the_dictation_logs(self, make, tmp_path):
        manager = make()
        path = Path(manager.start_recording()["path"])
        assert path.parent.parent == (tmp_path / "logs").resolve()

    def test_the_microphone_opens_and_the_square_shows(self, make):
        manager = make()
        manager.start_recording()
        assert manager.mics[0].started
        assert manager.indicator.visible

    def test_the_worker_is_handed_the_job_at_once(self, make):
        """So the model is loading while the user talks, not after."""
        manager = make()
        manager.start_recording()
        sent = manager.worker.started[0]
        assert sent["job"] == manager.job.stem
        assert Path(sent["wav"]).exists()
        assert sent["resume"] == {"consumed": 0, "chunk": 0}

    def test_recordings_cut_at_their_own_longer_cap(self, make):
        """Pauses close chunks as for the hotkey; only the forced cut is later."""
        manager = make()
        manager.worker_settings = lambda: {
            "session": 0, "sample_rate": 16000,
            "chunking": {"silence_gap_ms": 1000, "max_chunk_s": 12.0},
        }
        manager.start_recording()
        sent = manager.worker.started[0]["chunking"]
        assert sent == {"silence_gap_ms": 1000, "max_chunk_s": 28.0}

    def test_a_second_recording_is_refused_while_one_is_running(self, make):
        manager = make()
        first = manager.start_recording()
        second = manager.start_recording()
        assert not second["ok"] and "busy" in second["error"]
        assert second["path"] == first["path"]

    def test_a_second_recording_is_refused_while_the_last_is_transcribing(self, make):
        manager = make()
        manager.start_recording()
        manager.stop_recording()
        assert not manager.start_recording()["ok"]

    def test_a_microphone_failure_leaves_nothing_behind(self, make, tmp_path):
        manager = make()

        def broken(**kwargs):
            raise OSError("no device")

        manager.recorder_factory = broken
        result = manager.start_recording()
        assert not result["ok"]
        assert manager.job is None
        assert not list((tmp_path / "logs").rglob("rec-*"))

    def test_disabled_in_config(self, make):
        manager = make(recording__enabled=False)
        assert not manager.start_recording()["ok"]


class TestRecording:
    def test_microphone_audio_goes_to_the_wav_as_it_arrives(self, make):
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x01\x00" * 800
        manager.tick()
        assert wavfile.pcm_bytes_on_disk(manager.job.wav) == 1600

    def test_status_while_recording(self, make):
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x00" * (SECOND * 10)
        manager.tick()
        reply(manager, Msg.REC_READY)
        commit(manager, "hello", 0.5, 2.0, consumed=SECOND * 4)
        status = manager.status()
        assert status.state == "recording"
        assert status.worker_ready
        assert status.audio_s == pytest.approx(10)
        assert status.remaining_s == pytest.approx(6)

    def test_a_microphone_that_goes_silent_is_reopened(self, make):
        """Sleep, or a headset unplugged, can leave waveIn delivering nothing."""
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x01\x00" * 800
        manager.tick()
        manager.job.last_audio -= 10
        manager.tick()
        assert len(manager.mics) == 2 and manager.mics[0].stopped and manager.mics[1].started
        assert manager.job.recorder is manager.mics[1]
        manager.mics[1].pending = b"\x02\x00" * 800
        manager.tick()
        assert wavfile.pcm_bytes_on_disk(manager.job.wav) == 3200, "nothing lost either side"

    def test_a_working_microphone_is_left_alone(self, make):
        manager = make()
        manager.start_recording()
        for _ in range(5):
            manager.mics[0].pending = b"\x01\x00" * 800
            manager.tick()
        assert len(manager.mics) == 1

    def test_a_reopen_that_fails_keeps_the_recording_going(self, make):
        manager = make()
        manager.start_recording()
        manager.job.last_audio -= 10

        def no_device(**kwargs):
            raise OSError("no device")

        manager.recorder_factory = no_device
        manager.tick()
        assert manager.status().state == "recording"
        assert manager.stop_recording()["ok"], "it can still be stopped normally"

    def test_a_runaway_recording_stops_itself(self, make):
        manager = make(recording__max_minutes=1)
        manager.start_recording()
        manager.mics[0].pending = b"\x00" * (SECOND * 61)
        manager.tick()
        assert manager.status().state == "transcribing"


class TestStopping:
    def test_stop_hands_back_the_same_path_immediately(self, make):
        manager = make()
        started = manager.start_recording()
        stopped = manager.stop_recording()
        assert stopped == {"ok": True, "path": started["path"]}

    def test_stop_flushes_the_last_of_the_microphone(self, make):
        """The tail is what the user said as they reached for Stop."""
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x02\x00" * 100
        manager.stop_recording()
        assert manager.job.total == 200
        assert manager.worker.ended == [(manager.job.stem, 200)]

    def test_stop_closes_the_microphone_and_hides_the_square(self, make):
        manager = make()
        manager.start_recording()
        manager.stop_recording()
        assert manager.mics[0].stopped
        assert not manager.indicator.visible

    def test_the_placeholder_says_transcription_is_under_way(self, make):
        manager = make()
        path = Path(manager.start_recording()["path"])
        manager.stop_recording()
        text = path.read_text(encoding="utf-8")
        assert tx.is_placeholder(text)
        assert "has stopped" in text

    def test_the_wav_header_is_valid_after_stop(self, make):
        import wave

        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x00\x00" * 16000
        manager.stop_recording()
        with wave.open(str(manager.job.wav)) as handle:
            assert handle.getnframes() == 16000


class TestFinishing:
    def finish(self, manager, chunks):
        manager.start_recording()
        total = SECOND * 30
        manager.mics[0].pending = b"\x00" * total
        manager.stop_recording()
        consumed = 0
        for text, start, end in chunks:
            consumed = int(end * SECOND)
            commit(manager, text, start, end, consumed=consumed)
        reply(manager, Msg.REC_DONE, consumed=total)

    def test_the_transcript_is_just_the_words(self, make):
        manager = make()
        self.finish(manager, [("Hello there.", 0.5, 2.0), ("How are you?", 2.5, 4.0)])
        path = Path(manager.status().path)
        assert path.read_text(encoding="utf-8") == "Hello there. How are you?\n"

    def test_long_pauses_become_paragraphs(self, make):
        manager = make()
        self.finish(manager, [("One.", 0.5, 2.0), ("Two.", 9.0, 10.0)])
        assert Path(manager.status().path).read_text(encoding="utf-8") == "One.\n\nTwo.\n"

    def test_finishing_frees_the_recorder_for_the_next_one(self, make):
        manager = make()
        self.finish(manager, [("Hello.", 0.5, 2.0)])
        status = manager.status()
        assert status.state == "idle" and status.last_state == "done"
        assert manager.start_recording()["ok"]

    def test_metadata_is_kept_beside_it(self, make):
        manager = make()
        self.finish(manager, [("Hello.", 0.5, 2.0)])
        meta_path = Path(manager.status().path).with_suffix(".json")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["kind"] == "recording"
        assert meta["complete"] is True
        assert meta["segments"][0]["text"] == " Hello."

    def test_the_audio_is_compressed_and_the_journal_removed(self, make):
        manager = make()
        self.finish(manager, [("Hello.", 0.5, 2.0)])
        path = Path(manager.status().path)
        assert manager.encoded == [path.with_suffix(".wav")]
        assert not path.with_suffix(".progress.jsonl").exists()

    def test_no_speech_says_so(self, make):
        manager = make()
        self.finish(manager, [])
        assert "No speech" in Path(manager.status().path).read_text(encoding="utf-8")

    def test_a_failed_chunk_is_marked_where_it_happened(self, make):
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x00" * (SECOND * 30)
        manager.stop_recording()
        commit(manager, "Before.", 0.5, 2.0, consumed=SECOND * 3)
        reply(manager, Msg.REC_COMMIT, text="", failed="CUDA error", start=3.0, end=9.0,
              consumed=SECOND * 10, chunk=1, segments=[])
        commit(manager, "After.", 10.5, 12.0, consumed=SECOND * 13)
        reply(manager, Msg.REC_DONE, consumed=SECOND * 30)
        text = Path(manager.status().path).read_text(encoding="utf-8")
        assert text.index("Before.") < text.index("transcription failed") < text.index("After.")

    def test_done_before_every_byte_is_accounted_for_resumes(self, make):
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x00" * (SECOND * 30)
        manager.stop_recording()
        reply(manager, Msg.REC_DONE, consumed=SECOND * 10)
        assert manager.job is not None, "an early DONE must not finish the job"


class TestStaleReplies:
    def test_replies_from_an_earlier_epoch_are_ignored(self, make):
        manager = make()
        manager.start_recording()
        job = manager.job
        manager.on_worker_message(
            Msg.REC_COMMIT,
            {"job": job.stem, "epoch": job.epoch - 1, "text": "ghost", "start": 0, "end": 1,
             "consumed": SECOND},
        )
        assert job.chunks == [] and job.consumed == 0

    def test_replies_for_another_job_are_ignored(self, make):
        manager = make()
        manager.start_recording()
        manager.on_worker_message(Msg.REC_DONE, {"job": "rec-other", "epoch": 1, "consumed": 0})
        assert manager.job is not None


class TestSurvivingTheWorker:
    def test_a_new_worker_resumes_where_the_last_left_off(self, make):
        manager = make()
        manager.start_recording()
        commit(manager, "Kept.", 0.5, 2.0, consumed=SECOND * 3)
        first_epoch = manager.job.epoch
        manager.worker.crash_and_respawn()
        manager.job.retry_at = 0
        manager.tick()
        resent = manager.worker.started[-1]
        assert resent["resume"] == {"consumed": SECOND * 3, "chunk": 1}
        assert resent["epoch"] == first_epoch + 1

    def test_a_resume_after_stop_carries_the_total(self, make):
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x00" * 3200
        manager.stop_recording()
        manager.worker.crash_and_respawn()
        manager.job.retry_at = 0
        manager.tick()
        assert manager.worker.started[-1]["total"] == 3200

    def test_progress_resets_the_attempt_count(self, make):
        manager = make()
        manager.start_recording()
        for i in range(MAX_ATTEMPTS + 2):
            manager.worker.crash_and_respawn()
            manager.job.retry_at = 0
            manager.tick()
            commit(manager, f"chunk {i}.", i * 3.0, i * 3.0 + 1, consumed=SECOND * 3 * (i + 1))
        assert manager.job is not None

    def test_it_gives_up_on_a_job_that_keeps_killing_the_worker(self, make):
        manager = make()
        path = Path(manager.start_recording()["path"])
        manager.mics[0].pending = b"\x00" * (SECOND * 20)
        manager.tick()
        commit(manager, "Partial.", 0.5, 2.0, consumed=SECOND * 3)
        for _ in range(MAX_ATTEMPTS + 1):
            manager.worker.crash_and_respawn()
            manager.job.retry_at = 0
            manager.tick()
        assert manager.job is None
        text = path.read_text(encoding="utf-8")
        assert text.startswith("Partial.")
        assert tx.INCOMPLETE_MARK in text
        assert manager.status().last_state == "incomplete"
        assert manager.mics[0].stopped, "giving up must not leave the microphone open"


class TestWedgedWorker:
    def stalled(self, make, **kw):
        manager = make()
        manager.start_recording()
        reply(manager, Msg.REC_READY)
        manager.mics[0].pending = b"\x00" * (SECOND * 20)
        manager.tick()
        manager.job.last_reply -= 1000
        return manager

    def test_a_silent_worker_with_audio_waiting_is_restarted(self, make):
        manager = self.stalled(make)
        manager.tick()
        assert not manager.worker.alive, "a wedged worker must be replaced"

    def test_the_job_then_resumes_in_the_new_one(self, make):
        manager = self.stalled(make)
        manager.tick()
        manager.worker.alive = True
        manager.worker.crash_and_respawn()
        manager.job.retry_at = 0
        manager.tick()
        assert manager.worker.started[-1]["epoch"] == manager.job.epoch

    def test_never_while_a_live_dictation_has_the_worker(self, make):
        """Starving the recording during a dictation is the design, not a hang."""
        manager = self.stalled(make)
        manager.live_active = lambda: True
        manager.tick()
        assert manager.worker.alive

    def test_not_before_the_limit(self, make):
        manager = make()
        manager.start_recording()
        reply(manager, Msg.REC_READY)
        manager.mics[0].pending = b"\x00" * (SECOND * 20)
        manager.tick()
        manager.tick()
        assert manager.worker.alive

    def test_replies_keep_it_alive(self, make):
        manager = self.stalled(make)
        commit(manager, "Fine.", 0.5, 2.0, consumed=SECOND * 3)
        manager.tick()
        assert manager.worker.alive


class TestRecovery:
    def interrupted(self, tmp_path, consumed_chunks):
        """Lay out what an app killed mid-transcription leaves on disk."""
        day = tmp_path / "logs" / "2026-12-05"
        day.mkdir(parents=True)
        stem = "rec-101500-abcdef"
        writer = wavfile.GrowingWav(day / f"{stem}.wav")
        writer.append(b"\x00" * (SECOND * 20))
        writer._handle.close()  # never closed properly: header still says 0
        (day / f"{stem}.txt").write_text(
            tx.placeholder_text(tx.started_at_from(day / f"{stem}.txt"), still_recording=True),
            encoding="utf-8",
        )
        lines = [json.dumps({"started_at": "2026-12-05T10:15:00", "sample_rate": 16000})]
        for text, start, end, consumed in consumed_chunks:
            lines.append(json.dumps({"start": start, "end": end, "text": text, "segments": [],
                                     "consumed": consumed, "chunk": 1}))
        lines.append('{"start": 9.0, "end"')  # torn by the crash
        (day / f"{stem}.progress.jsonl").write_text("\n".join(lines), encoding="utf-8")
        return day / f"{stem}.txt"

    def test_an_interrupted_recording_resumes_on_start(self, make, tmp_path):
        txt = self.interrupted(tmp_path, [("Already done.", 0.5, 2.0, SECOND * 3)])
        manager = make()
        manager.recover_interrupted()
        manager.tick()
        job = manager.job
        assert job is not None and job.recovering
        assert job.consumed == SECOND * 3
        assert job.total == SECOND * 20
        assert manager.worker.started[-1]["resume"]["consumed"] == SECOND * 3
        commit(manager, "Then this.", 4.0, 6.0, consumed=SECOND * 7)
        reply(manager, Msg.REC_DONE, consumed=SECOND * 20)
        assert txt.read_text(encoding="utf-8") == "Already done. Then this.\n"

    def test_the_new_placeholder_is_not_taken_for_an_interrupted_one(self, make, tmp_path):
        manager = make()
        manager.start()
        try:
            manager.start_recording()
            time.sleep(0.3)
            assert manager.job is not None and not manager.job.recovering
        finally:
            manager.shutdown()

    def test_the_latest_transcript_is_offered_after_a_restart(self, make, tmp_path):
        day = tmp_path / "logs" / "2026-12-05"
        day.mkdir(parents=True)
        (day / "rec-090000-aaaaaa.txt").write_text("Older.\n", encoding="utf-8")
        (day / "rec-100000-bbbbbb.txt").write_text("Newest.\n", encoding="utf-8")
        manager = make()
        manager.start()
        try:
            status = manager.status()
            assert status.path.endswith("rec-100000-bbbbbb.txt")
            assert status.last_state == "done"
        finally:
            manager.shutdown()

    def test_a_deleted_transcript_is_never_offered(self, make, tmp_path):
        """Copying a path whose file is gone would hand an agent nothing."""
        day = tmp_path / "logs" / "2026-12-05"
        day.mkdir(parents=True)
        older = day / "rec-090000-aaaaaa.txt"
        newest = day / "rec-100000-bbbbbb.txt"
        older.write_text("Older.\n", encoding="utf-8")
        newest.write_text("Newest.\n", encoding="utf-8")
        manager = make()
        assert manager.status().path == str(newest)
        newest.unlink()
        manager._last_scan = float("-inf")
        assert manager.status().path == str(older)
        older.unlink()
        manager._last_scan = float("-inf")
        assert manager.status().path == ""

    def test_a_placeholder_whose_audio_is_gone_is_marked_incomplete(self, make, tmp_path):
        txt = self.interrupted(tmp_path, [])
        txt.with_suffix(".wav").unlink()
        manager = make()
        manager.recover_interrupted()
        assert txt.read_text(encoding="utf-8").startswith(tx.INCOMPLETE_MARK)
        assert manager.job is None

    def test_shutdown_leaves_a_resumable_recording(self, make):
        manager = make()
        manager.start_recording()
        manager.mics[0].pending = b"\x00" * 6400
        manager.tick()
        job = manager.job
        manager.shutdown()
        assert manager.mics[0].stopped
        assert job.wav.exists() and job.journal.exists()
        assert tx.is_placeholder(job.txt.read_text(encoding="utf-8"))


class TestSupervisorIntegration:
    def test_recording_replies_bypass_the_supervisor_lock(self, sup):
        """The live dictation's lock must never stand between the worker and
        the recording -- nor the other way round."""
        held = threading.Event()
        release = threading.Event()

        def hold():
            with sup._lock:
                held.set()
                release.wait(5)

        threading.Thread(target=hold, daemon=True).start()
        assert held.wait(2)
        returned = threading.Event()

        def deliver():
            sup._on_worker_message(Msg.REC_READY, {"job": "none", "epoch": 0})
            returned.set()

        threading.Thread(target=deliver, daemon=True).start()
        try:
            assert returned.wait(2), "a recording reply waited on the supervisor lock"
        finally:
            release.set()

    def test_the_worker_is_not_evicted_mid_recording(self, sup, monkeypatch):
        sup.worker.idle_seconds = lambda: 10_000.0
        monkeypatch.setattr(type(sup.recordings), "busy", property(lambda self: True))
        sup._evict_if_idle()
        assert not sup.worker.stopped

    def test_the_worker_is_still_evicted_when_nothing_needs_it(self, sup):
        sup.worker.idle_seconds = lambda: 10_000.0
        sup._evict_if_idle()
        assert sup.worker.stopped

    def test_the_recorder_drives_whatever_worker_the_supervisor_holds(self, sup):
        assert sup.recordings.get_worker() is sup.worker
