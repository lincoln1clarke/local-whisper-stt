"""A WAV file that is written and read at the same time.

The tray recorder writes its audio straight to disk as it is captured, and the
worker transcribes it by reading the same file as it grows. Keeping the audio
on disk rather than in either process is what lets a recording survive the
worker being restarted -- or the whole app -- part-way through a two-hour take.

The header is always exactly 44 bytes, so PCM byte ``n`` lives at file offset
``44 + n`` from the moment the file exists. Its size fields are only patched
when the file is closed; until then a reader works from the file's length,
which is also how an interrupted recording is recovered.

Plain stdlib: both the supervisor and the worker use this.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

HEADER_BYTES = 44
BYTES_PER_SAMPLE = 2


def header(sample_rate: int, data_bytes: int) -> bytes:
    """A canonical 16-bit mono PCM header."""
    return (
        b"RIFF"
        + struct.pack("<I", 36 + data_bytes)
        + b"WAVEfmt "
        + struct.pack(
            "<IHHIIHH",
            16,  # fmt chunk size
            1,  # PCM
            1,  # mono
            sample_rate,
            sample_rate * BYTES_PER_SAMPLE,
            BYTES_PER_SAMPLE,
            16,
        )
        + b"data"
        + struct.pack("<I", data_bytes)
    )


def pcm_bytes_on_disk(path: str | Path) -> int:
    """How much PCM the file holds now, from its length rather than its header.

    Rounded down to a whole sample: a reader can catch the writer between the
    two bytes of one.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    data = max(0, size - HEADER_BYTES)
    return data - data % BYTES_PER_SAMPLE


def read_pcm(path: str | Path, offset: int, max_bytes: int) -> bytes:
    """Read up to ``max_bytes`` of PCM starting at PCM byte ``offset``."""
    if max_bytes <= 0:
        return b""
    with open(path, "rb") as handle:
        handle.seek(HEADER_BYTES + offset)
        data = handle.read(max_bytes)
    return data[: len(data) - len(data) % BYTES_PER_SAMPLE]


class GrowingWav:
    """Append-only writer whose output is readable at every moment."""

    def __init__(self, path: str | Path, sample_rate: int = 16000, append: bool = False) -> None:
        self.path = Path(path)
        self.sample_rate = sample_rate
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if append and self.path.exists():
            # Resuming after a restart: keep what is there, drop a torn sample.
            self.data_bytes = pcm_bytes_on_disk(self.path)
            self._handle = open(self.path, "r+b")
            self._handle.truncate(HEADER_BYTES + self.data_bytes)
            self._handle.seek(HEADER_BYTES + self.data_bytes)
        else:
            self.data_bytes = 0
            self._handle = open(self.path, "wb")
            self._handle.write(header(sample_rate, 0))
        self._handle.flush()

    @property
    def seconds(self) -> float:
        return self.data_bytes / (self.sample_rate * BYTES_PER_SAMPLE)

    def append(self, pcm: bytes) -> None:
        if not pcm or self._handle is None:
            return
        self._handle.write(pcm)
        # Flushed every time: the worker is reading this file, and only what
        # has reached the OS is visible to it.
        self._handle.flush()
        self.data_bytes += len(pcm)

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            self._handle.write(header(self.sample_rate, self.data_bytes))
            self._handle.flush()
        finally:
            self._handle.close()
            self._handle = None

    @property
    def closed(self) -> bool:
        return self._handle is None


def finalize_header(path: str | Path, sample_rate: int = 16000) -> int:
    """Make the header of a file whose writer never closed it match its length."""
    data = pcm_bytes_on_disk(path)
    with open(path, "r+b") as handle:
        handle.truncate(HEADER_BYTES + data)
        handle.seek(0)
        handle.write(header(sample_rate, data))
    return data
