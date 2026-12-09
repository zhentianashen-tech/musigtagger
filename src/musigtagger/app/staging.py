"""Bounded temporary WAV staging for the opt-in audio scan.

The engine's accepted DSP floor decodes uncompressed WAV only. Real-container
decoding (MP3/FLAC/Ogg) is application-integration work, and this module does
it by shelling out to a *verified local* ``ffmpeg``: one bounded, temporary
16-bit mono 44.1 kHz WAV per track, used only for feature extraction and
deleted immediately afterwards.

Safety properties enforced here:

* the source file is only ever *read* (``ffmpeg -i source``) and is never
  mutated or replaced;
* the temporary WAV is written under a dedicated staging root that the caller
  places outside any protected source root;
* the decode is strictly bounded (sample rate/channels are forced, ffmpeg
  stops reading the source after :data:`MAX_STAGED_SECONDS`, the output is
  refused past :data:`MAX_STAGED_BYTES`, stderr is capped by ``-v error``,
  and the process is capped by a timeout), so a pathological file cannot
  exhaust memory or disk.

The staging step makes no tagging decision and no inference claim; it just
produces decoder PCM for the pure DSP recipes.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The fixed staging target shape: mono, 44.1 kHz, 16-bit integer PCM. The
#: engine's DSP floor reads at most ``MAX_MONO_SAMPLES`` (4_000_000) mono
#: samples, so staging decodes to this shape and never writes more than that
#: many samples to disk.
STAGING_SAMPLE_RATE = 44_100

#: Hard bound on the number of mono samples written to a staged WAV. This
#: mirrors the engine's ``engine.audio.extractor.MAX_MONO_SAMPLES`` so a staged
#: file is always fully readable by the extractor in one bounded pass.
MAX_STAGED_SAMPLES = 4_000_000

#: ffmpeg ``-t`` input cap, in whole seconds: at the fixed 44.1 kHz rate this
#: is ``90 * 44_100 = 3_969_000`` samples, safely within
#: :data:`MAX_STAGED_SAMPLES`. A longer source is truncated at decode time, so
#: the staged file can never grow without bound regardless of source length.
MAX_STAGED_SECONDS = MAX_STAGED_SAMPLES // STAGING_SAMPLE_RATE

#: Hard upper bound on the staged file size: :data:`MAX_STAGED_SAMPLES` of
#: 16-bit mono PCM plus slack for a non-standard WAV header. ffmpeg's ``-t``
#: cap keeps the real output far below this; the guard catches a misbehaving
#: decoder before it can fill the staging disk.
MAX_STAGED_BYTES = MAX_STAGED_SAMPLES * 2 + 4096

#: How often the decode loop polls the in-flight ffmpeg process and re-checks
#: the cancellation token. Small enough that a mid-decode cancel terminates the
#: decoder promptly, large enough to avoid busy-spinning.
_POLL_INTERVAL = 0.05

#: Time allowed for draining ffmpeg's (small, ``-v error``-capped) stderr once
#: it has exited. The real decode deadline is :data:`AudioStaging.decode_timeout`.
_COMMUNICATE_TIMEOUT = 10.0

#: Grace period after ``SIGTERM`` before the decoder is escalated to ``SIGKILL``.
_TERMINATE_GRACE = 5.0


class AudioStagingError(Exception):
    """Base class for decoder-staging failures."""


class FfmpegUnavailableError(AudioStagingError):
    """No usable local ffmpeg was found or it did not answer ``-version``."""


class StagingDecodeError(AudioStagingError):
    """ffmpeg failed to decode a source file into a temporary WAV."""


class StagingCancelled(AudioStagingError):
    """The run's cancellation token was set before or after a decode."""


@dataclass(frozen=True, slots=True)
class FfmpegInfo:
    """A verified local ffmpeg binary and the version it reported."""

    path: Path
    version: str


def find_ffmpeg(path: str | Path | None = None) -> Path:
    """Locate an ffmpeg binary without running it.

    ``path`` (from ``--ffmpeg``) may be a full binary path or a bare name on
    ``PATH``. When omitted, ``PATH`` is searched. Raises
    :class:`FfmpegUnavailableError` with the operator's next step.
    """
    if path is not None:
        candidate = Path(path)
        if candidate.is_file():
            return candidate.resolve()
        resolved = shutil.which(str(path))
        if resolved is None:
            raise FfmpegUnavailableError(
                f"ffmpeg not found at {str(path)!r}; install it "
                "(e.g. 'brew install ffmpeg') or pass --ffmpeg <path>"
            )
        return Path(resolved)
    resolved = shutil.which("ffmpeg")
    if resolved is None:
        raise FfmpegUnavailableError(
            "ffmpeg not found on PATH; install it (e.g. 'brew install ffmpeg') "
            "or pass --ffmpeg <path>. Audio scanning requires a local decoder."
        )
    return Path(resolved)


def verify_ffmpeg(path: str | Path | None = None, *, timeout: float = 10.0) -> FfmpegInfo:
    """Verify that a local ffmpeg answers ``-version`` and return its info.

    Version-checking proves a real decoder is available before any source file
    is touched; a missing or broken binary fails the whole audio scan up front
    instead of being discovered per-track.
    """
    binary = find_ffmpeg(path)
    try:
        completed = subprocess.run(
            [str(binary), "-version"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FfmpegUnavailableError(
            f"cannot run ffmpeg at {binary}: {exc}"
        ) from exc
    if completed.returncode != 0:
        raise FfmpegUnavailableError(
            f"ffmpeg at {binary} exited {completed.returncode}: "
            f"{completed.stderr.strip() or completed.stdout.strip()}"
        )
    first_line = completed.stdout.splitlines()[0] if completed.stdout else ""
    # "ffmpeg version 6.1.1 Copyright ..." -> "6.1.1"
    version = ""
    if first_line.lower().startswith("ffmpeg version "):
        version = first_line.split()[2]
    if not version:
        raise FfmpegUnavailableError(
            f"ffmpeg at {binary} did not report a version in -version output"
        )
    return FfmpegInfo(path=binary, version=version)


class AudioStaging:
    """Decode source containers to bounded temporary WAV files."""

    def __init__(
        self,
        *,
        ffmpeg: str | Path,
        temp_root: str | Path,
        cancel: Any = None,
        decode_timeout: float = 120.0,
    ) -> None:
        self.ffmpeg = Path(ffmpeg)
        self.temp_root = Path(temp_root)
        self.cancel = cancel
        self.decode_timeout = decode_timeout

    # -- cancellation ----------------------------------------------------

    def _check_cancel(self) -> None:
        token = self.cancel
        if token is None:
            return
        cancelled = token.is_set() if hasattr(token, "is_set") else bool(token)
        if cancelled:
            raise StagingCancelled("audio staging cancelled")

    # -- decode ----------------------------------------------------------

    def decode_to_wav(self, source: Path) -> Path:
        """Decode ``source`` to a temporary 16-bit mono 44.1 kHz WAV.

        Returns the temporary path; the caller owns deleting it via
        :meth:`cleanup`. The source is never written, and the output is bounded:
        ffmpeg stops reading the source after :data:`MAX_STAGED_SECONDS`, the
        result is checked against :data:`MAX_STAGED_BYTES`, and a partial output
        is removed on every failure/cancellation/timeout path.

        The decode runs under :class:`subprocess.Popen` with a poll loop (not a
        blocking :func:`subprocess.run`), so a cancellation token set *while
        ffmpeg is decoding* terminates the in-flight process within
        :data:`_POLL_INTERVAL` instead of waiting out the wall-clock timeout.
        """
        self._check_cancel()
        self.temp_root.mkdir(parents=True, exist_ok=True)
        output = self.temp_root / f"{source.name}-{secrets.token_hex(4)}.wav"
        command = [
            str(self.ffmpeg),
            "-v",
            "error",
            "-y",
            "-t",
            str(MAX_STAGED_SECONDS),
            "-i",
            str(source),
            "-ac",
            "1",
            "-ar",
            str(STAGING_SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(output),
        ]
        keep = False
        proc: subprocess.Popen | None = None
        stderr = ""
        try:
            try:
                proc = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except OSError as exc:
                raise StagingDecodeError(
                    f"ffmpeg failed to start for {source.name}: {exc}"
                ) from exc

            try:
                deadline = time.monotonic() + self.decode_timeout
                while True:
                    # A cancel token set mid-decode stops ffmpeg now, not after
                    # the wall-clock timeout elapses.
                    self._check_cancel()
                    returncode = proc.poll()
                    if returncode is not None:
                        break
                    if time.monotonic() >= deadline:
                        raise StagingDecodeError(
                            f"ffmpeg timed out decoding {source.name} "
                            f"(>{self.decode_timeout:.1f}s)"
                        )
                    time.sleep(_POLL_INTERVAL)
                _stdout, stderr = proc.communicate(timeout=_COMMUNICATE_TIMEOUT)
            finally:
                # Never leave ffmpeg running, whatever path exits the loop
                # (normal exit, timeout, or cancellation).
                if proc is not None and proc.poll() is None:
                    self._terminate(proc)

            if proc.returncode != 0:
                raise StagingDecodeError(
                    f"ffmpeg could not decode {source.name}: "
                    f"{stderr.strip() or 'unknown decoder error'}"
                )
            if not output.is_file():
                raise StagingDecodeError(
                    f"ffmpeg produced no audio for {source.name}"
                )
            size = output.stat().st_size
            if size == 0:
                raise StagingDecodeError(
                    f"ffmpeg produced no audio for {source.name}"
                )
            if size > MAX_STAGED_BYTES:
                raise StagingDecodeError(
                    f"ffmpeg produced an oversized staged WAV for {source.name} "
                    f"({size} bytes exceeds the {MAX_STAGED_BYTES}-byte bound); "
                    "refusing it"
                )
            keep = True
            return output
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise StagingDecodeError(
                f"ffmpeg failed to decode {source.name}: {exc}"
            ) from exc
        finally:
            if not keep:
                self.cleanup(output)

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        """Stop a running decoder, escalating to ``SIGKILL`` if it ignores
        ``SIGTERM``, and reap it so no zombie or runaway child is left behind."""
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=_TERMINATE_GRACE)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def cleanup(self, wav_path: Path) -> None:
        """Best-effort removal of a temporary staged WAV."""
        try:
            wav_path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - cleanup must never mask a result
            pass
