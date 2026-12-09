"""Focused tests for the read-only audio feature extractor (DSP floor)."""

from __future__ import annotations

import array
import math
import random
import struct
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

from musigtagger.contracts import AudioFeatures, TrackDescriptor
from musigtagger.engine.audio import (
    AnalysisCancelled,
    AudioFeatureExtractor,
    runtime_identifier,
)
from musigtagger.engine.audio import extractor as extractor_mod


def _write_wav(
    path: Path,
    samples: list[float],
    sample_rate: int,
    channels: int = 1,
) -> bytes:
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        frames = array.array("h")
        for value in samples:
            frames.append(int(max(-1.0, min(1.0, value)) * 32767))
        wav_file.writeframes(frames.tobytes())
    return path.read_bytes()


def _pcm_frames(samples_float: list[float], sample_width: int) -> bytes:
    """Encode mono float samples ``[-1, 1]`` as little-endian integer PCM."""
    if sample_width == 1:  # 8-bit unsigned
        out = bytearray()
        for value in samples_float:
            out.append(int(max(0.0, min(1.0, (value + 1.0) / 2.0)) * 255))
        return bytes(out)
    if sample_width == 2:  # 16-bit signed
        frames = array.array("h")
        for value in samples_float:
            frames.append(int(max(-1.0, min(1.0, value)) * 32767))
        return frames.tobytes()
    if sample_width == 3:  # 24-bit signed
        out = bytearray()
        for value in samples_float:
            out += int(max(-1.0, min(1.0, value)) * 8388607).to_bytes(
                3, "little", signed=True
            )
        return bytes(out)
    if sample_width == 4:  # 32-bit signed
        frames = array.array("i")
        for value in samples_float:
            frames.append(int(max(-1.0, min(1.0, value)) * 2147483647))
        return frames.tobytes()
    raise ValueError(f"unsupported sample_width {sample_width}")


def _write_wav_pcm(
    path: Path,
    channels_data: list[list[float]],
    sample_rate: int,
    sample_width: int = 2,
) -> None:
    """Write an integer-PCM WAV from one float list per channel."""
    channels = len(channels_data)
    count = len(channels_data[0])
    if any(len(channel) != count for channel in channels_data):
        raise ValueError("all channels must have the same length")
    interleaved = [
        channels_data[channel][i] for i in range(count) for channel in range(channels)
    ]
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(sample_width)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(_pcm_frames(interleaved, sample_width))


def _write_float_wav(path: Path, samples: list[float], sample_rate: int) -> None:
    """Hand-craft an IEEE-float WAV (format tag 3, non-PCM) for abstention."""
    data = array.array("f", samples).tobytes()
    fmt = struct.pack("<HHIIHH", 3, 1, sample_rate, sample_rate * 4, 4, 32)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt)) + fmt
    data_chunk = b"data" + struct.pack("<I", len(data)) + data
    wav = (
        b"RIFF"
        + struct.pack("<I", 4 + len(fmt_chunk) + len(data_chunk))
        + b"WAVE"
        + fmt_chunk
        + data_chunk
    )
    path.write_bytes(wav)


def _sine(sample_rate: int, seconds: float, freq: float = 440.0, amp: float = 0.5):
    count = int(sample_rate * seconds)
    return [
        amp * math.sin(2.0 * math.pi * freq * i / sample_rate) for i in range(count)
    ]


def _beat_track(
    sample_rate: int,
    seconds: float,
    bpm: float = 120.0,
    burst_hz: float = 120.0,
    amp: float = 0.9,
):
    """Metronome-like clicks with strong onsets, used for tempo detection."""
    count = int(sample_rate * seconds)
    out = [0.0] * count
    period = sample_rate * 60.0 / bpm
    burst = int(sample_rate * 0.08)
    t = 0.0
    while t < count:
        start = int(t)
        for j in range(burst):
            index = start + j
            if index >= count:
                break
            envelope = 1.0 - j / burst
            out[index] = (
                amp * envelope * math.sin(2.0 * math.pi * burst_hz * j / sample_rate)
            )
        t += period
    return out


def _extractor(cancel=None):
    return AudioFeatureExtractor(
        models_root=Path("/unused/models"), device="cpu", cancel=cancel
    )


class AudioFeatureExtractorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="musictagger-audio-"))
        self.sample_rate = 22050

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _descriptor(self, path: Path, fmt: str = "wav") -> TrackDescriptor:
        return TrackDescriptor(
            path=str(path),
            title="Test Track",
            duration_seconds=2.0,
            format=fmt,
        )

    # -- extraction ---------------------------------------------------------

    def test_extract_populates_features_from_a_wav(self) -> None:
        path = self.tempdir / "beat.wav"
        _write_wav(path, _beat_track(self.sample_rate, 4.0, bpm=120), self.sample_rate)
        descriptor = _extractor().extract(self._descriptor(path))

        self.assertIsInstance(descriptor.features, AudioFeatures)
        self.assertIsNotNone(descriptor.features.energy)
        self.assertIsNotNone(descriptor.features.valence)
        self.assertIsNotNone(descriptor.features.tempo_bpm)
        self.assertIn("dsp.runtime_id", descriptor.features.extra)

    def test_tempo_tracks_the_beat_and_stays_monotonic(self) -> None:
        tempos = {}
        for bpm in (60.0, 120.0, 180.0):
            path = self.tempdir / f"beat-{int(bpm)}.wav"
            _write_wav(path, _beat_track(self.sample_rate, 4.0, bpm=bpm), self.sample_rate)
            features = _extractor().extract(self._descriptor(path)).features
            self.assertIsNotNone(features.tempo_bpm)
            tempos[bpm] = features.tempo_bpm

        self.assertTrue(45.0 <= tempos[60.0] <= 90.0, tempos)
        self.assertTrue(90.0 <= tempos[120.0] <= 150.0, tempos)
        self.assertTrue(150.0 <= tempos[180.0] <= 220.0, tempos)
        self.assertLess(tempos[60.0], tempos[120.0])
        self.assertLess(tempos[120.0], tempos[180.0])

    def test_sustained_tone_abstains_from_tempo(self) -> None:
        # A flat tone has no onset flux, so tempo (and its downstream rules)
        # must abstain rather than autocorrelate frame ripple into a BPM.
        path = self.tempdir / "sine.wav"
        _write_wav(path, _sine(self.sample_rate, 2.0), self.sample_rate)
        features = _extractor().extract(self._descriptor(path)).features

        self.assertIsNotNone(features)
        self.assertIsNone(features.tempo_bpm)

    def test_stereo_wav_is_downmixed(self) -> None:
        path = self.tempdir / "stereo.wav"
        left = _beat_track(self.sample_rate, 2.0, bpm=120)
        right = _beat_track(self.sample_rate, 2.0, bpm=120)
        interleaved: list[float] = []
        for l, r in zip(left, right):
            interleaved.extend((l, r))
        _write_wav(path, interleaved, self.sample_rate, channels=2)

        features = _extractor().extract(self._descriptor(path)).features
        self.assertIsNotNone(features)
        self.assertIsNotNone(features.tempo_bpm)

    def test_decodes_all_integer_sample_widths(self) -> None:
        # 8/16/24/32-bit PCM must all decode with the same energy scaling.
        for sample_width in (1, 2, 3, 4):
            with self.subTest(sample_width=sample_width):
                path = self.tempdir / f"tone-{sample_width}bit.wav"
                _write_wav_pcm(
                    path,
                    [_sine(self.sample_rate, 2.0)],
                    self.sample_rate,
                    sample_width,
                )
                features = _extractor().extract(self._descriptor(path)).features
                self.assertIsNotNone(features)
                self.assertIsNotNone(features.energy)
                self.assertIsNotNone(features.valence)
                # A 0.5-amplitude sine has RMS ~0.354 -> energy ~0.59.
                self.assertTrue(
                    0.3 <= features.energy <= 0.8,
                    (sample_width, features.energy),
                )

    def test_three_channel_wav_is_downmixed(self) -> None:
        path = self.tempdir / "three-channel.wav"
        tone = _sine(self.sample_rate, 2.0, freq=330.0)
        _write_wav_pcm(path, [tone, tone, tone], self.sample_rate, sample_width=2)

        features = _extractor().extract(self._descriptor(path)).features
        self.assertIsNotNone(features)
        self.assertIsNotNone(features.energy)
        # Averaging (not summing) three channels keeps the level sane: summing
        # would triple the RMS and push energy to its 1.0 clamp.
        self.assertTrue(0.3 <= features.energy <= 0.8, features.energy)

    # -- purity / read-only -------------------------------------------------

    def test_extract_is_read_only(self) -> None:
        path = self.tempdir / "beat.wav"
        before = _write_wav(path, _beat_track(self.sample_rate, 3.0), self.sample_rate)
        descriptor = self._descriptor(path)

        result = _extractor().extract(descriptor)

        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(descriptor.features)  # input unchanged
        self.assertIsNot(result, descriptor)  # a new value object is returned

    def test_extract_is_deterministic(self) -> None:
        path = self.tempdir / "beat.wav"
        _write_wav(path, _beat_track(self.sample_rate, 3.0, bpm=120), self.sample_rate)
        descriptor = self._descriptor(path)

        first = _extractor().extract(descriptor)
        second = _extractor().extract(descriptor)
        self.assertEqual(first, second)

    # -- abstention on undecodable input ------------------------------------

    def test_abstains_on_missing_file(self) -> None:
        descriptor = self._descriptor(self.tempdir / "does-not-exist.wav")
        self.assertIsNone(_extractor().extract(descriptor).features)

    def test_abstains_on_non_wav_container(self) -> None:
        path = self.tempdir / "track.mp3"
        path.write_bytes(b"\xff\xfb" + b"\x00" * 64)
        descriptor = self._descriptor(path, fmt="mp3")
        self.assertIsNone(_extractor().extract(descriptor).features)

    def test_abstains_on_corrupt_wav_without_raising(self) -> None:
        path = self.tempdir / "corrupt.wav"
        path.write_bytes(b"not really a wave file")
        descriptor = self._descriptor(path)
        self.assertIsNone(_extractor().extract(descriptor).features)

    def test_abstains_on_non_pcm_wav(self) -> None:
        # IEEE-float WAV (format tag 3) is a decodable-by-header container that
        # is not integer PCM; the floor must abstain rather than mis-decode it.
        path = self.tempdir / "float.wav"
        _write_float_wav(path, _sine(self.sample_rate, 1.0), self.sample_rate)
        descriptor = self._descriptor(path)
        self.assertIsNone(_extractor().extract(descriptor).features)

    # -- cancellation -------------------------------------------------------

    def test_cancellation_raises_between_steps(self) -> None:
        path = self.tempdir / "beat.wav"
        _write_wav(path, _beat_track(self.sample_rate, 4.0), self.sample_rate)
        token = threading.Event()
        token.set()

        with self.assertRaises(AnalysisCancelled):
            _extractor(cancel=token).extract(self._descriptor(path))

    def test_unset_cancellation_token_extracts_normally(self) -> None:
        path = self.tempdir / "beat.wav"
        _write_wav(path, _beat_track(self.sample_rate, 2.0), self.sample_rate)
        result = _extractor(cancel=threading.Event()).extract(self._descriptor(path))
        self.assertIsNotNone(result.features)

    # -- feature validity ---------------------------------------------------

    def test_features_stay_in_contract_ranges(self) -> None:
        rng = random.Random(7)
        path = self.tempdir / "random.wav"
        _write_wav(path, [rng.uniform(-1, 1) for _ in range(22050 * 2)], self.sample_rate)
        features = _extractor().extract(self._descriptor(path)).features

        self.assertIsNotNone(features)
        for name in ("energy", "valence"):
            value = getattr(features, name)
            self.assertIsNotNone(value)
            self.assertTrue(0.0 <= value <= 1.0, (name, value))

        if features.danceability is not None:
            self.assertTrue(0.0 <= features.danceability <= 1.0)

        if features.tempo_bpm is not None:
            self.assertGreater(features.tempo_bpm, 0.0)
            self.assertLessEqual(features.tempo_bpm, 220.0)

        for key in (
            "dsp.rms",
            "dsp.zero_crossing_rate",
            "dsp.spectral_centroid_hz",
            "dsp.spectral_flatness",
            "dsp.onset_strength",
            "dsp.runtime_id",
        ):
            self.assertIn(key, features.extra)

    def test_long_track_uses_bounded_strided_sampling(self) -> None:
        # F1: tracks longer than the sample bound must be covered by a bounded,
        # deterministic set of strided windows and disclose the sampling.
        path = self.tempdir / "long.wav"
        _write_wav(path, _beat_track(self.sample_rate, 4.0, bpm=120), self.sample_rate)
        descriptor = self._descriptor(path)
        bound = 8000

        with mock.patch.object(extractor_mod, "MAX_MONO_SAMPLES", bound):
            features = _extractor().extract(descriptor).features

        self.assertIsNotNone(features)
        self.assertEqual(features.extra["dsp.sampling"], "strided-windows")
        self.assertEqual(
            features.extra["dsp.total_frames"], int(self.sample_rate * 4)
        )
        self.assertLessEqual(features.extra["dsp.analyzed_frames"], bound)

        with mock.patch.object(extractor_mod, "MAX_MONO_SAMPLES", bound):
            again = _extractor().extract(descriptor).features
        self.assertEqual(features, again)

    def test_runtime_identifier_pins_device_and_python(self) -> None:
        identifier = runtime_identifier("cpu")
        self.assertRegex(identifier, r"^cpu;python=\d+\.\d+\.\d+$")
        self.assertEqual(identifier, runtime_identifier("cpu"))


if __name__ == "__main__":
    unittest.main()
