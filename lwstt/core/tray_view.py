"""What the tray recorder's popup says, for each state it can be in.

Kept apart from the drawing so the wording and the rules -- above all, that a
new recording cannot start while the last one is still transcribing -- are
testable without a window. ``status`` is anything shaped like
``lwstt.recording.RecordingStatus``.
"""

from __future__ import annotations

from dataclasses import dataclass

from .transcript import format_clock

# Behind by less than this while recording reads as keeping up.
KEEPING_UP_S = 15.0


@dataclass(frozen=True)
class View:
    title: str
    tone: str  # "idle" | "recording" | "busy" | "warn": colours the title
    button: str
    button_kind: str  # "record" | "stop" | "busy"
    button_enabled: bool
    path: str
    detail: str
    spinner: bool


def view_for(status) -> View:
    state = status.state
    if state == "recording":
        if not status.worker_ready:
            detail = "Starting the transcriber…"
        elif status.remaining_s >= KEEPING_UP_S:
            detail = f"Transcribing as you talk · {format_clock(status.remaining_s)} behind"
        else:
            detail = "Transcribing as you talk"
        return View(
            title=f"Recording  {format_clock(status.elapsed_s)}",
            tone="recording",
            button="Stop",
            button_kind="stop",
            button_enabled=True,
            path=status.path,
            detail=detail,
            spinner=False,
        )
    if state == "transcribing":
        if not status.worker_ready:
            detail = "Starting the transcriber…"
        else:
            detail = f"{format_clock(status.remaining_s)} of audio left to transcribe"
        if status.recovering:
            detail = f"Finishing an interrupted recording · {detail[0].lower()}{detail[1:]}"
        return View(
            title="Transcribing",
            tone="busy",
            # Disabled on purpose: one recording at a time, and the path above
            # is already usable -- it holds a placeholder until the text lands.
            button="Transcribing…",
            button_kind="busy",
            button_enabled=False,
            path=status.path,
            detail=detail,
            spinner=True,
        )
    # idle
    if status.message:
        detail, tone = status.message, "warn"
    elif status.last_state == "incomplete":
        detail, tone = "Transcript incomplete — the end of the file says why", "warn"
    elif status.last_state == "done":
        detail, tone = "Transcript ready", "idle"
    elif status.path:
        detail, tone = "Last recording", "idle"
    else:
        detail, tone = "Records until you stop it. Close this; it keeps going.", "idle"
    return View(
        title="Recorder",
        tone=tone,
        button="Record",
        button_kind="record",
        button_enabled=True,
        path=status.path,
        detail=detail,
        spinner=False,
    )


def tooltip_for(status) -> str:
    """Tray tooltip. Windows caps it at 127 characters."""
    if status.state == "recording":
        return f"Recording {format_clock(status.elapsed_s)} — local-whisper-stt"
    if status.state == "transcribing":
        return f"Transcribing — {format_clock(status.remaining_s)} of audio left"
    return "Recorder — local-whisper-stt"


def icon_state(status) -> str:
    return status.state if status.state in ("recording", "transcribing") else "idle"
