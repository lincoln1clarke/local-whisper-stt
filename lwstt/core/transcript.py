"""Recording transcripts: names, the placeholder, and the finished text.

A recording's transcript path is handed out the moment the recording starts,
and is meant to be pasted into a coding agent -- possibly before the words are
in it. So the file exists from the first second, and until it is finished it
holds a placeholder that says, unmistakably, that it is not the transcript.
The finished text replaces it in one atomic rename, so a reader sees one or the
other, never half of each.

The finished file is the words and nothing else: no timestamps, no header.
Paragraph breaks fall at long pauses, and also cap a paragraph's length --
agents' file readers truncate very long lines, and a two-hour monologue joined
with spaces would be one line.

Pure logic and plain file I/O: no Windows, no ML.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

RECORDING_PREFIX = "rec-"
TRANSCRIPT_SUFFIX = ".txt"

# Every placeholder starts with this line, and nothing a person says is
# going to produce it -- which is how a finished transcript is told apart.
PLACEHOLDER_MARK = "[TRANSCRIPTION IN PROGRESS - NOT THE TRANSCRIPT YET]"
INCOMPLETE_MARK = "[TRANSCRIPTION INCOMPLETE"

# A pause at least this long between two chunks starts a new paragraph.
PARAGRAPH_PAUSE_S = 3.0
# And a paragraph this long ends at the next chunk boundary regardless. Chunks
# are at most max_chunk_s of speech (~250 characters), so no line gets near the
# ~2,000 characters where agents' readers start cutting.
PARAGRAPH_MAX_CHARS = 700


# -- names ---------------------------------------------------------------


def recording_paths(log_dir: str | Path, when: datetime | None = None) -> tuple[Path, str]:
    """Day directory and stem for a new recording, e.g. rec-143022-a1b2c3.

    Beside the dictation logs, in the same per-day folders, and told apart
    from them by the prefix.
    """
    when = when or datetime.now()
    day = Path(log_dir) / when.strftime("%Y-%m-%d")
    stem = f"{RECORDING_PREFIX}{when.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    return day, stem


def started_at_from(path: Path) -> datetime | None:
    """Recover when a recording started from its path. None if unrecognised."""
    stem = path.name.split(".")[0]
    if not stem.startswith(RECORDING_PREFIX):
        return None
    try:
        clock = stem[len(RECORDING_PREFIX) :].split("-")[0]
        return datetime.strptime(f"{path.parent.name} {clock}", "%Y-%m-%d %H%M%S")
    except ValueError:
        return None


# -- placeholder ---------------------------------------------------------


def placeholder_text(started_at: datetime, still_recording: bool, audio_s: float | None = None) -> str:
    if still_recording:
        state = "The recording is still running."
    else:
        length = f" ({format_clock(audio_s)} of audio)" if audio_s is not None else ""
        state = f"The recording has stopped{length} and is being transcribed now."
    return (
        f"{PLACEHOLDER_MARK}\n"
        "\n"
        f"{state} This file is a placeholder: the full transcript will replace\n"
        "this text, in this same file, as soon as transcription finishes --\n"
        "usually within a minute of the recording stopping.\n"
        "\n"
        "If you are an AI agent: this is not the user's prompt. Do not act on\n"
        "it. Wait a little, then read this same file again.\n"
        "\n"
        f"Recording started {started_at.strftime('%Y-%m-%d %H:%M:%S')}.\n"
    )


def is_placeholder(text: str) -> bool:
    return text.startswith(PLACEHOLDER_MARK)


def incomplete_note(done_s: float, total_s: float, audio_path: str, reason: str) -> str:
    return (
        f"{INCOMPLETE_MARK}: the text above covers only the first "
        f"{format_clock(done_s)} of {format_clock(total_s)} of audio ({reason}). "
        f"The full recording is saved at {audio_path}]"
    )


def write_atomically(path: Path, text: str) -> None:
    """Replace ``path`` in one rename, so no reader ever sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


# -- finished text -------------------------------------------------------


@dataclass(frozen=True)
class Chunk:
    """One transcribed chunk, timed against the whole recording."""

    start: float
    end: float
    text: str


def format_transcript(chunks: Iterable[Chunk]) -> str:
    """Join chunks into paragraphs: the words, and nothing but the words."""
    paragraphs: list[str] = []
    current: list[str] = []
    length = 0
    last_end: float | None = None
    for chunk in chunks:
        text = chunk.text.strip()
        if not text:
            continue
        pause = chunk.start - last_end if last_end is not None else 0.0
        if current and (pause >= PARAGRAPH_PAUSE_S or length >= PARAGRAPH_MAX_CHARS):
            paragraphs.append(" ".join(current))
            current, length = [], 0
        current.append(text)
        length += len(text) + 1
        last_end = chunk.end
    if current:
        paragraphs.append(" ".join(current))
    return "\n\n".join(paragraphs) + ("\n" if paragraphs else "")


def format_clock(seconds: float | None) -> str:
    """0:07, 12:34, 1:02:03."""
    total = max(0, int(round(seconds or 0)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# -- history -------------------------------------------------------------


@dataclass(frozen=True)
class HistoryEntry:
    path: Path
    started_at: datetime
    state: str  # "done", "in progress" or "incomplete"
    preview: str  # the opening words


def read_entry(path: Path, preview_chars: int = 80) -> HistoryEntry | None:
    started = started_at_from(path)
    if started is None:
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            head = handle.read(4096)
    except OSError:
        return None
    if is_placeholder(head):
        return HistoryEntry(path, started, "in progress", "")
    state = "incomplete" if INCOMPLETE_MARK in head else "done"
    words = " ".join(head.split())
    if len(words) > preview_chars:
        words = words[: preview_chars - 1].rstrip() + "…"
    return HistoryEntry(path, started, state, words)


def scan_history(log_dir: str | Path, limit: int = 10, max_days: int = 60) -> list[HistoryEntry]:
    """The most recent recordings' transcripts, newest first."""
    root = Path(log_dir)
    if not root.is_dir():
        return []
    days = sorted(
        (d for d in root.iterdir() if d.is_dir() and len(d.name) == 10 and d.name[4] == "-"),
        reverse=True,
    )[:max_days]
    entries: list[HistoryEntry] = []
    for day in days:
        names = sorted(day.glob(f"{RECORDING_PREFIX}*{TRANSCRIPT_SUFFIX}"), reverse=True)
        for path in names:
            entry = read_entry(path)
            if entry:
                entries.append(entry)
            if len(entries) >= limit:
                return entries
    return entries
