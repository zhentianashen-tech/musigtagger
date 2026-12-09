"""Read-only local audio feature extraction (the pre-suggest I/O boundary).

:class:`AudioFeatureExtractor` is the only place in the DSP floor that reads a
file. It decodes PCM, hands the samples to the pure DSP recipes in ``dsp``, and
returns a *new* :class:`TrackDescriptor` whose ``features`` slot is populated.
It never mutates the source file, the input descriptor, or any application
state.

Real-container decoding (MP3/FLAC/OGG) is the application-integration (U3)
concern. This engine slice decodes uncompressed WAV with the standard library
and stays dependency-free, so it remains deterministic on the pinned runtime. A
future decoder plugs into the same PCM seam without changing the provider
contract. When a container cannot be decoded, the extractor abstains (returns
the descriptor unchanged, ``features=None``) rather than guessing.

The decoder is memory-bounded: it never materializes more than
:data:`MAX_MONO_SAMPLES` decoded mono samples at once. Tracks longer than that
are covered by a deterministic set of strided windows spread across the whole
file, and the sampling is disclosed in ``AudioFeatures.extra`` (``dsp.sampling``
= ``"strided-windows"`` plus the total/analyzed frame counts) so a partial read
is never presented as full-track evidence.
"""

from __future__ import annotations

import logging
import sys
import wave
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from musigtagger.contracts import TrackDescriptor

from .dsp import compute_dsp_features, to_audio_features

LOGGER = logging.getLogger(__name__)

#: Hard memory/work bound for the DSP floor: the maximum number of decoded mono
#: samples materialized at once (~90 s of 44.1 kHz mono audio, or ~8 MB of
#: 16-bit mono PCM). Longer tracks are covered by :data:`SAMPLE_WINDOW_COUNT`
#: strided windows instead of a full decode, keeping memory finite regardless
#: of track length.
MAX_MONO_SAMPLES = 4_000_000

#: Number of evenly-spread windows used when a track exceeds
#: :data:`MAX_MONO_SAMPLES`. Each window decodes
#: ``MAX_MONO_SAMPLES // SAMPLE_WINDOW_COUNT`` mono samples, so the total
#: materialized size stays within the bound while still covering intro, body
#: and outro.
SAMPLE_WINDOW_COUNT = 8


class AnalysisCancelled(Exception):
    """Raised when a cancellation token is set between extraction steps."""


def runtime_identifier(device: str) -> str:
    """Deterministic runtime fingerprint for the evaluation run record.

    The DSP floor runs on the CPU (no accelerator), so the identifier pins the
    declared device plus the Python runtime only. Model providers append their
    own framework versions; the floor never imports a framework.
    """
    python_version = ".".join(str(part) for part in sys.version_info[:3])
    return f"{device};python={python_version}"


@dataclass(frozen=True, slots=True)
class _DecodedPcm:
    samples: list[float]
    sample_rate: int
    sampled: bool = False
    total_frames: int = 0


class AudioFeatureExtractor:
    """Populate ``TrackDescriptor.features`` from a local audio file (read-only).

    ``models_root`` and ``device`` are part of the accepted extractor seam from
    MUSI-29; the weight-free floor keeps them for the future chain (CLAP /
    musicnn) but reads no weights. ``cancel`` is any object with an ``is_set()``
    method (e.g. ``threading.Event``) or a truthy/falsey value; it is checked
    between steps, never mid-computation.
    """

    def __init__(
        self, *, models_root: str | Path, device: str, cancel: Any = None
    ) -> None:
        self.models_root = Path(models_root)
        self.device = device
        self.cancel = cancel

    def extract(self, descriptor: TrackDescriptor) -> TrackDescriptor:
        """Return a new descriptor with ``features`` populated, or unchanged.

        Abstains (returns the input descriptor with ``features=None``) when the
        audio cannot be decoded. Raises :class:`AnalysisCancelled` if the
        cancellation token is set between steps.
        """
        self._check_cancel()
        pcm = self._load_pcm(descriptor)
        if pcm is None:
            LOGGER.debug(
                "No DSP features for %s (format=%s)", descriptor.path, descriptor.format
            )
            return descriptor
        self._check_cancel()

        measurement = compute_dsp_features(pcm.samples, pcm.sample_rate)
        self._check_cancel()

        features = to_audio_features(
            measurement,
            runtime_id=runtime_identifier(self.device),
            sampled=pcm.sampled,
            total_frames=pcm.total_frames if pcm.sampled else None,
            analyzed_frames=len(pcm.samples) if pcm.sampled else None,
        )
        return replace(descriptor, features=features)

    # -- internals --------------------------------------------------------

    def _check_cancel(self) -> None:
        token = self.cancel
        if token is None:
            return
        cancelled = token.is_set() if hasattr(token, "is_set") else bool(token)
        if cancelled:
            raise AnalysisCancelled("audio feature extraction cancelled")

    def _load_pcm(self, descriptor: TrackDescriptor) -> _DecodedPcm | None:
        path = Path(descriptor.path)
        if not path.is_file():
            return None
        if path.suffix.lower() != ".wav":
            return None
        try:
            return self._read_wav(path)
        except (OSError, ValueError, EOFError, wave.Error):
            LOGGER.debug("Cannot decode WAV %s", path, exc_info=True)
            return None

    @staticmethod
    def _read_wav(path: Path) -> _DecodedPcm | None:
        with wave.open(str(path), "rb") as wav_file:
            sample_rate = wav_file.getframerate()
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            frame_count = wav_file.getnframes()
            comptype = wav_file.getcomptype()
            if sample_rate <= 0 or channels <= 0 or frame_count <= 0:
                return None
            if comptype != "NONE":
                # Uncompressed integer PCM only; float / µ-law / A-law / ADPCM
                # containers are out of scope for this floor and abstain.
                return None
            if sample_width not in (1, 2, 3, 4):
                return None

            if frame_count <= MAX_MONO_SAMPLES:
                raw = wav_file.readframes(frame_count)
                samples = _decode_pcm(raw, sample_width, channels)
                if not samples:
                    return None
                return _DecodedPcm(
                    samples=samples,
                    sample_rate=sample_rate,
                    sampled=False,
                    total_frames=frame_count,
                )

            # Bounded strided sampling: cover the whole file with
            # SAMPLE_WINDOW_COUNT windows whose combined size is capped at
            # MAX_MONO_SAMPLES mono samples. Offsets are integer-computed, so
            # the selection is deterministic for a given file/constant.
            window_frames = MAX_MONO_SAMPLES // SAMPLE_WINDOW_COUNT
            samples: list[float] = []
            for index in range(SAMPLE_WINDOW_COUNT):
                start = (frame_count - window_frames) * index // (
                    SAMPLE_WINDOW_COUNT - 1
                )
                wav_file.setpos(start)
                raw = wav_file.readframes(window_frames)
                window = _decode_pcm(raw, sample_width, channels)
                if window:
                    samples.extend(window)
            if not samples:
                return None
            return _DecodedPcm(
                samples=samples,
                sample_rate=sample_rate,
                sampled=True,
                total_frames=frame_count,
            )


def _decode_pcm(raw: bytes, sample_width: int, channels: int) -> list[float]:
    """Decode little-endian integer PCM to mono floats in ``[-1.0, 1.0]``."""
    import array

    if sample_width == 1:  # 8-bit unsigned
        scale = 1.0 / 127.5
        floats = [(value - 127.5) * scale for value in raw]
    elif sample_width == 2:  # 16-bit signed
        values = array.array("h")
        values.frombytes(raw)
        if sys.byteorder == "big":
            values.byteswap()
        scale = 1.0 / 32768.0
        floats = [value * scale for value in values]
    elif sample_width == 3:  # 24-bit signed
        scale = 1.0 / 8388608.0
        floats = []
        for i in range(0, len(raw) - 2, 3):
            value = int.from_bytes(raw[i : i + 3], "little", signed=True)
            floats.append(value * scale)
    elif sample_width == 4:  # 32-bit signed
        values = array.array("i")
        values.frombytes(raw)
        if sys.byteorder == "big":
            values.byteswap()
        scale = 1.0 / 2147483648.0
        floats = [value * scale for value in values]
    else:
        return []

    if channels <= 1:
        return floats

    mono: list[float] = []
    for start in range(0, len(floats) - channels + 1, channels):
        mono.append(sum(floats[start : start + channels]) / channels)
    return mono
