"""The tray recorder, seen from the supervisor.

A long recording -- minutes to hours -- transcribed to a text file instead of
typed. It is started and stopped from the tray, so nothing needs holding down,
and its transcript path is known from the first second so it can be handed to a
coding agent straight away.

How it fits around the live dictation:

* **Same worker, same model.** The recording is a second job inside the one
  worker process, on the same loaded weights, and that worker gives the live
  dictation first claim on the GPU. Nothing here touches the live typing state
  or the supervisor's lock: worker replies for the recording are routed here
  before that lock is taken.
* **Audio goes to disk as it is captured.** A WAV file grows beside the logs and
  the worker reads it from there. So the recording outlives the worker -- an
  eviction, a crash, a poisoned pipe -- and transcription resumes from the last
  finished chunk in a new one. Progress is journalled beside it, so even a
  restart of the whole app resumes rather than starting over.
* **Each chunk is transcribed once.** No previews: same VAD chunking as the
  live path, final pass only, so the work keeps pace with the speech and
  stopping leaves only the last chunk to do.

Stdlib and ctypes only, like the rest of the supervisor.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .core import transcript as tx
from .core import wavfile
from .core.config import Config
from .core.protocol import Msg

TICK_S = 0.1
# waveIn delivers a buffer every ~100 ms while it works. Silence from it this
# long means the device is gone: the laptop slept, or a headset came out.
MIC_STALL_S = 3.0
# Restarts of the worker in a row without progress before giving up on the job.
MAX_ATTEMPTS = 3
RETRY_DELAY_S = 2.0
# Unfinished recordings older than this are not resumed at startup, only
# marked as incomplete.
RECOVER_DAYS = 7
# A healthy job replies at least once per ~13 s of audio -- a commit, or
# progress for dropped silence -- so this much silence from a worker that has
# audio waiting and no live dictation to serve means it is wedged. Loading the
# model gets longer, since a cold first load can be slow.
STALL_S = 90.0
LOAD_STALL_S = 240.0


@dataclass
class RecordingStatus:
    """A snapshot for the tray UI. Plain values only."""

    state: str = "idle"  # idle | recording | transcribing
    path: str = ""  # transcript of the current job, or of the last one
    elapsed_s: float = 0.0  # recording time so far
    audio_s: float = 0.0  # audio captured
    remaining_s: float = 0.0  # audio not yet transcribed
    worker_ready: bool = False
    recovering: bool = False  # finishing a recording interrupted by a restart
    last_state: str = ""  # "done" or "incomplete" for the finished job
    message: str = ""


@dataclass
class Job:
    stem: str
    day: Path
    started_at: datetime
    sample_rate: int
    started_mono: float = field(default_factory=time.monotonic)
    recorder: object | None = None
    writer: wavfile.GrowingWav | None = None
    total: int | None = None  # PCM bytes, once stopped
    consumed: int = 0
    chunk: int = 0
    chunks: list = field(default_factory=list)
    segments: list = field(default_factory=list)
    epoch: int = 0
    generation: int | None = None  # worker generation the job was handed to
    ready: bool = False
    attempts: int = 0
    retry_at: float = 0.0
    recovering: bool = False
    last_reply: float = field(default_factory=time.monotonic)
    last_audio: float = field(default_factory=time.monotonic)

    @property
    def wav(self) -> Path:
        return self.day / f"{self.stem}.wav"

    @property
    def txt(self) -> Path:
        return self.day / f"{self.stem}{tx.TRANSCRIPT_SUFFIX}"

    @property
    def meta(self) -> Path:
        return self.day / f"{self.stem}.json"

    @property
    def journal(self) -> Path:
        return self.day / f"{self.stem}.progress.jsonl"

    @property
    def bytes_per_s(self) -> int:
        return self.sample_rate * wavfile.BYTES_PER_SAMPLE

    def recorded_bytes(self) -> int:
        if self.total is not None:
            return self.total
        return self.writer.data_bytes if self.writer else 0


class RecordingManager:
    def __init__(
        self,
        config: Config,
        config_dir: Path,
        get_worker: Callable[[], object],
        worker_settings: Callable[[], dict],
        recorder_factory: Callable[..., object],
        log: Callable[[str], None] = lambda _m: None,
        encode: Callable[[Path, int], bool] | None = None,
        live_active: Callable[[], bool] = lambda: False,
    ) -> None:
        self.live_active = live_active
        self.config = config
        self.config_dir = config_dir
        self.get_worker = get_worker
        self.worker_settings = worker_settings
        self.recorder_factory = recorder_factory
        self.log = log
        self._encode = encode
        self.indicator = None  # set by the tray UI, which owns the window
        self._lock = threading.RLock()
        self.job: Job | None = None
        self._last_path = ""
        self._last_state = ""
        self._last_scan = float("-inf")
        self._message = ""
        self._recover_queue: list[Path] = []
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None

    # -- paths -----------------------------------------------------------

    @property
    def log_dir(self) -> Path:
        return (self.config_dir / self.config.logging.dir).resolve()

    # -- public, called from the tray UI and the control pipe ------------

    @property
    def busy(self) -> bool:
        """True while a job needs the worker: the idle eviction must wait."""
        return self.job is not None

    def _refresh_last(self) -> None:
        """Offer the newest transcript that still exists.

        A path whose file was deleted would copy fine and lead nowhere.
        """
        if self._last_path and Path(self._last_path).exists():
            return
        # The tray asks twice a second; with no recordings at all, do not
        # rescan the log folders every time.
        now = time.monotonic()
        if now - self._last_scan < 5.0:
            return
        self._last_scan = now
        try:
            latest = self.history(limit=1)
        except OSError:
            latest = []
        self._last_path = str(latest[0].path) if latest else ""
        self._last_state = (
            latest[0].state if latest and latest[0].state != "in progress" else ""
        )

    def status(self) -> RecordingStatus:
        with self._lock:
            if self.job is None:
                self._refresh_last()
            job = self.job
            status = RecordingStatus(
                path=self._last_path,
                last_state=self._last_state,
                message=self._message,
            )
            if job is None:
                return status
            recorded = job.recorded_bytes()
            status.state = "recording" if job.recorder is not None else "transcribing"
            status.path = str(job.txt)
            status.last_state = ""
            status.elapsed_s = (
                time.monotonic() - job.started_mono if job.recorder is not None else 0.0
            )
            status.audio_s = recorded / job.bytes_per_s
            status.remaining_s = max(0, recorded - job.consumed) / job.bytes_per_s
            status.worker_ready = job.ready
            status.recovering = job.recovering
            return status

    def start_recording(self) -> dict:
        with self._lock:
            if not self.config.recording.enabled:
                return {"ok": False, "error": "recording is disabled in config.json"}
            if self.job is not None:
                state = "recording" if self.job.recorder is not None else "transcribing"
                return {"ok": False, "error": f"busy: still {state}", "path": str(self.job.txt)}
            started = datetime.now()
            day, stem = tx.recording_paths(self.log_dir, started)
            job = Job(stem=stem, day=day, started_at=started, sample_rate=self.config.audio.sample_rate)
            try:
                day.mkdir(parents=True, exist_ok=True)
                tx.write_atomically(job.txt, tx.placeholder_text(started, still_recording=True))
                job.writer = wavfile.GrowingWav(job.wav, job.sample_rate)
                self._journal(job, {"started_at": started.isoformat(timespec="seconds"),
                                    "sample_rate": job.sample_rate})
                recorder = self.recorder_factory(
                    sample_rate=job.sample_rate, device=self.config.audio.input_device
                )
                recorder.start()
                job.recorder = recorder
            except Exception as exc:
                self.log(f"recording: could not start: {exc}")
                self._discard_files(job)
                self._message = f"Could not start: {exc}"
                return {"ok": False, "error": str(exc)}
            self.job = job
            self._message = ""
            self.log(f"recording started: {job.txt}")
            if self.indicator is not None and self.config.recording.indicator:
                self.indicator.show()
            # Spawn the worker now, so the model is loading while you talk.
            self._ensure_worker(job)
            return {"ok": True, "path": str(job.txt)}

    def stop_recording(self) -> dict:
        with self._lock:
            job = self.job
            if job is None or job.recorder is None:
                return {"ok": False, "error": "not recording"}
            self._finish_capture(job)
            self.log(
                f"recording stopped after {tx.format_clock(job.total / job.bytes_per_s)}; "
                f"{tx.format_clock((job.total - job.consumed) / job.bytes_per_s)} left to transcribe"
            )
            worker = self.get_worker()
            if job.generation is not None and job.generation == getattr(worker, "generation", None):
                worker.end_recording(job.stem, job.total)
            return {"ok": True, "path": str(job.txt)}

    def history(self, limit: int = 10) -> list[tx.HistoryEntry]:
        return tx.scan_history(self.log_dir, limit=limit)

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        # Before anything can start a new recording, so the scan can never
        # mistake that recording's fresh placeholder for an interrupted one.
        try:
            self.recover_interrupted()
        except Exception as exc:
            self.log(f"recording: recovery scan failed: {exc}")
        # The popup always offers the most recent transcript, even straight
        # after a restart -- it is the path most likely to be wanted again.
        with self._lock:
            self._refresh_last()
        self._thread = threading.Thread(target=self._run, name="lwstt-recording", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        """Stop capturing and leave everything resumable on the next start."""
        self._stopping.set()
        with self._lock:
            job = self.job
            if job and job.recorder is not None:
                try:
                    job.recorder.stop()
                    if job.writer:
                        job.writer.append(job.recorder.read_available())
                except Exception:
                    pass
                job.recorder = None
            if job and job.writer:
                job.writer.close()
            if self.indicator is not None:
                self.indicator.hide()

    def _run(self) -> None:
        while not self._stopping.is_set():
            time.sleep(TICK_S)
            try:
                self.tick()
            except Exception as exc:
                self.log(f"recording: tick failed: {exc}")

    def tick(self) -> None:
        wedged = None
        with self._lock:
            job = self.job
            if job is None:
                self._start_next_recovery()
                return
            if job.recorder is not None:
                data = job.recorder.read_available()
                now = time.monotonic()
                if data and job.writer:
                    job.writer.append(data)
                    job.last_audio = now
                elif now - job.last_audio > MIC_STALL_S:
                    self._reopen_microphone(job)
                limit = self.config.recording.max_minutes * 60
                if job.writer and job.writer.seconds > limit:
                    self.log("recording: hit recording.max_minutes; stopping")
                    self.stop_recording()
            self._ensure_worker(job)
            wedged = self._wedged_worker(job)
        if wedged is not None:
            # Outside the lock: stopping waits on the process, and the popup
            # reads status through this lock. The next tick finds a new
            # generation (or none) and resumes the job from its last result.
            self.log("recording: no word from the worker; restarting it")
            wedged.stop(timeout=3.0)

    def _reopen_microphone(self, job: Job) -> None:
        """The microphone stopped delivering mid-recording; open it again.

        Sleep and resume, or unplugging a headset, can leave waveIn silently
        dead -- the recording would carry on capturing nothing at all. What was
        captured is already on disk; this only gets the rest. If no device can
        be opened, try again after the next stall interval rather than ending
        the recording, which the user may come back to.
        """
        job.last_audio = time.monotonic()
        old, job.recorder = job.recorder, None
        try:
            old.stop()
            if job.writer:
                job.writer.append(old.read_available())
        except Exception:
            pass
        try:
            recorder = self.recorder_factory(
                sample_rate=job.sample_rate, device=self.config.audio.input_device
            )
            recorder.start()
            job.recorder = recorder
            self.log("recording: the microphone stopped delivering audio; reopened it")
        except Exception as exc:
            job.recorder = old  # keep the slot "recording"; retried next stall
            self.log(f"recording: the microphone stopped and could not be reopened: {exc}")

    def _wedged_worker(self, job: Job):
        """The worker, if it holds this job and has stopped answering for it."""
        now = time.monotonic()
        if self.live_active() or job.recorded_bytes() <= job.consumed:
            # Starved on purpose while a dictation runs; or nothing to do.
            job.last_reply = now
            return None
        worker = self.get_worker()
        if job.generation is None or not getattr(worker, "alive", False):
            return None
        if getattr(worker, "generation", None) != job.generation:
            return None
        if now - job.last_reply < (STALL_S if job.ready else LOAD_STALL_S):
            return None
        job.last_reply = now  # once per stall, not on every tick
        return worker

    # -- the worker ------------------------------------------------------

    def _settings_for(self, job: Job) -> dict:
        settings = self.worker_settings()
        settings.update(
            {
                "job": job.stem,
                "epoch": job.epoch,
                "wav": str(job.wav),
                "sample_rate": job.sample_rate,
                "resume": {"consumed": job.consumed, "chunk": job.chunk},
            }
        )
        if job.total is not None:
            settings["total"] = job.total
        # Same pause rule as the hotkey, a longer cap: see RecordingSection.
        settings["chunking"] = {
            **settings.get("chunking", {}),
            "max_chunk_s": self.config.recording.max_chunk_s,
        }
        return settings

    def _ensure_worker(self, job: Job) -> None:
        """Make sure the worker process holds this job, resuming it if not.

        A job lives in one worker generation. If that process has gone --
        evicted, crashed, replaced after a broken pipe -- the job is handed to
        a new one, starting from the last byte whose result already arrived.
        """
        worker = self.get_worker()
        alive = getattr(worker, "alive", False)
        generation = getattr(worker, "generation", None)
        if alive and job.generation is not None and job.generation == generation:
            return
        now = time.monotonic()
        if now < job.retry_at:
            return
        if job.generation is not None:
            # It was handed over before, and that process is gone.
            job.attempts += 1
            if job.attempts > MAX_ATTEMPTS:
                self._give_up(job, "the transcriber stopped repeatedly")
                return
            self.log(f"recording: resuming {job.stem} in a new worker (attempt {job.attempts})")
        job.epoch += 1
        job.ready = False
        job.retry_at = now + RETRY_DELAY_S
        job.last_reply = now
        if worker.start_recording(self._settings_for(job)):
            job.generation = getattr(worker, "generation", None)
        else:
            job.generation = None

    def on_worker_message(self, msg: Msg, obj: dict) -> None:
        """Replies for the recording job. Called on the worker's reader thread."""
        with self._lock:
            job = self.job
            if job is None or obj.get("job") != job.stem or int(obj.get("epoch", -1)) != job.epoch:
                return  # a reply for a job, or a worker, that is gone
            job.last_reply = time.monotonic()
            if msg is Msg.REC_READY:
                job.ready = True
            elif msg is Msg.REC_COMMIT:
                self._on_commit(job, obj)
            elif msg is Msg.REC_PROGRESS:
                self._advance(job, int(obj.get("consumed", job.consumed)))
                self._journal(job, {"consumed": job.consumed, "chunk": job.chunk})
            elif msg is Msg.REC_DONE:
                if job.total is not None and int(obj.get("consumed", 0)) >= job.total:
                    self._complete(job)
                else:
                    self.log("recording: worker finished early; resuming")
                    job.generation = None
            elif msg is Msg.REC_ERROR:
                self.log(f"recording: worker dropped the job: {obj.get('message')}")
                job.generation = None
                job.attempts += 1
                if job.attempts > MAX_ATTEMPTS:
                    self._give_up(job, f"transcription error: {obj.get('message')}")

    def _advance(self, job: Job, consumed: int) -> None:
        if consumed > job.consumed:
            job.consumed = consumed
            job.attempts = 0  # progress: the job is not stuck

    def _on_commit(self, job: Job, obj: dict) -> None:
        start = float(obj.get("start", 0.0))
        end = float(obj.get("end", start))
        text = obj.get("text", "")
        failed = obj.get("failed")
        if failed:
            self.log(f"recording: chunk at {tx.format_clock(start)} failed: {failed}")
            text = (
                f"[transcription failed for {tx.format_clock(start)}"
                f"–{tx.format_clock(end)} of the recording]"
            )
        entry = {"start": start, "end": end, "text": text, "segments": obj.get("segments", [])}
        job.chunks.append(tx.Chunk(start, end, text))
        job.segments.extend(entry["segments"])
        job.chunk = int(obj.get("chunk", job.chunk)) + 1
        self._advance(job, int(obj.get("consumed", job.consumed)))
        self._journal(job, {**entry, "consumed": job.consumed, "chunk": job.chunk})

    # -- finishing -------------------------------------------------------

    def _finish_capture(self, job: Job) -> None:
        """Close the microphone and the WAV; the job carries on transcribing."""
        recorder, job.recorder = job.recorder, None
        if recorder is not None:
            try:
                # stop() first: it flushes the buffer the driver was filling.
                recorder.stop()
                if job.writer:
                    job.writer.append(recorder.read_available())
            except Exception as exc:
                self.log(f"recording: microphone did not stop cleanly: {exc}")
        if job.writer:
            job.writer.close()
            job.total = job.writer.data_bytes
        if self.indicator is not None:
            self.indicator.hide()
        try:
            tx.write_atomically(
                job.txt,
                tx.placeholder_text(
                    job.started_at, still_recording=False, audio_s=job.total / job.bytes_per_s
                ),
            )
        except OSError as exc:
            self.log(f"recording: could not update the placeholder: {exc}")

    def _complete(self, job: Job, note: str = "") -> None:
        body = tx.format_transcript(job.chunks)
        if not body.strip():
            body = "[No speech was detected in this recording.]\n"
        if note:
            body = body.rstrip("\n") + ("\n\n" if body.strip() else "") + note + "\n"
        try:
            tx.write_atomically(job.txt, body)
        except OSError as exc:
            self.log(f"recording: could not write the transcript: {exc}")
        total = job.total if job.total is not None else job.consumed
        settings = {k: v for k, v in self.worker_settings().items() if k != "session"}
        try:
            job.meta.write_text(
                json.dumps(
                    {
                        "kind": "recording",
                        "recorded_at": job.started_at.isoformat(timespec="seconds"),
                        "duration_s": round(total / job.bytes_per_s, 3),
                        "complete": not note,
                        "transcript": job.txt.name,
                        "text": body,
                        "segments": job.segments,
                        "settings": settings,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            self.log(f"recording: could not write metadata: {exc}")
        try:
            job.journal.unlink()
        except OSError:
            pass
        self._compress(job.wav)
        self._last_path = str(job.txt)
        self._last_state = "incomplete" if note else "done"
        self.job = None
        self.log(f"recording transcribed: {job.txt}" + (" (incomplete)" if note else ""))

    def _give_up(self, job: Job, reason: str) -> None:
        self.log(f"recording: giving up on {job.stem}: {reason}")
        if job.recorder is not None:
            self._finish_capture(job)
        worker = self.get_worker()
        if getattr(worker, "alive", False):
            worker.abort_recording(job.stem)
        total = job.total if job.total is not None else job.consumed
        audio = job.day / f"{job.stem}.opus"
        if self.config.logging.format != "opus":
            audio = job.wav
        note = tx.incomplete_note(
            job.consumed / job.bytes_per_s, total / job.bytes_per_s, str(audio), reason
        )
        self._message = f"Transcription stopped early: {reason}"
        self._complete(job, note=note)

    def _compress(self, wav: Path) -> None:
        if self.config.logging.format != "opus" or not wav.exists():
            return
        encode = self._encode
        if encode is None:
            # Shared with the dictation logs, so the ffmpeg flags that keep it
            # off any inherited pipe (-nostdin, stdin=DEVNULL) live in one place.
            from .worker.audio_log import encode_opus as encode
        bitrate = self.config.logging.bitrate_kbps

        def run() -> None:
            try:
                if not encode(wav, bitrate):
                    self.log(f"recording: kept {wav.name} as WAV (ffmpeg unavailable or failed)")
            except Exception as exc:
                self.log(f"recording: compression failed: {exc}")

        threading.Thread(target=run, name="lwstt-recording-encode", daemon=True).start()

    # -- journal and recovery ---------------------------------------------

    def _journal(self, job: Job, entry: dict) -> None:
        try:
            with open(job.journal, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            self.log(f"recording: journal write failed: {exc}")

    def _discard_files(self, job: Job) -> None:
        if job.writer:
            job.writer.close()
        for path in (job.wav, job.txt, job.journal):
            try:
                path.unlink()
            except OSError:
                pass

    def recover_interrupted(self) -> None:
        """Find recordings the app stopped part-way through, and queue them.

        Their audio is on disk and their progress is journalled, so they can
        finish exactly as if nothing had happened -- the transcript lands in
        the same file whose path was already handed out.
        """
        root = self.log_dir
        if not root.is_dir():
            return
        cutoff = time.time() - RECOVER_DAYS * 86400
        found: list[Path] = []
        for day in sorted(root.iterdir()):
            if not day.is_dir():
                continue
            for txt in sorted(day.glob(f"{tx.RECORDING_PREFIX}*{tx.TRANSCRIPT_SUFFIX}")):
                try:
                    head = txt.read_text(encoding="utf-8", errors="replace")[:200]
                except OSError:
                    continue
                if not tx.is_placeholder(head):
                    continue
                stem = txt.name[: -len(tx.TRANSCRIPT_SUFFIX)]
                wav = day / f"{stem}.wav"
                if wav.exists() and txt.stat().st_mtime >= cutoff:
                    found.append(txt)
                    continue
                where = (
                    f"The audio is saved at {wav}" if wav.exists() else "Its audio could not be found"
                )
                tx.write_atomically(
                    txt,
                    f"{tx.INCOMPLETE_MARK}: the app stopped before this recording was "
                    f"transcribed. {where}.]\n",
                )
        with self._lock:
            self._recover_queue.extend(found)
        if found:
            self.log(f"recording: {len(found)} interrupted recording(s) to finish")

    def _start_next_recovery(self) -> None:
        while self._recover_queue and self.job is None:
            txt = self._recover_queue.pop(0)
            try:
                job = self._load_job(txt)
            except Exception as exc:
                self.log(f"recording: could not resume {txt.name}: {exc}")
                continue
            self.job = job
            self.log(f"recording: resuming interrupted {txt.name}")
            self._ensure_worker(job)

    def _load_job(self, txt: Path) -> Job:
        stem = txt.name[: -len(tx.TRANSCRIPT_SUFFIX)]
        day = txt.parent
        started = tx.started_at_from(txt) or datetime.now()
        job = Job(stem=stem, day=day, started_at=started, sample_rate=self.config.audio.sample_rate,
                  recovering=True)
        if job.journal.exists():
            for line in job.journal.read_text(encoding="utf-8").splitlines():
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    break  # a torn last line from the interruption
                if "sample_rate" in entry:
                    job.sample_rate = int(entry["sample_rate"])
                if "text" in entry:
                    job.chunks.append(tx.Chunk(entry["start"], entry["end"], entry["text"]))
                    job.segments.extend(entry.get("segments", []))
                if "consumed" in entry:
                    job.consumed = max(job.consumed, int(entry["consumed"]))
                    job.chunk = int(entry.get("chunk", job.chunk))
        job.total = wavfile.finalize_header(job.wav, job.sample_rate)
        job.consumed = min(job.consumed, job.total)
        tx.write_atomically(
            job.txt,
            tx.placeholder_text(started, still_recording=False, audio_s=job.total / job.bytes_per_s),
        )
        return job
