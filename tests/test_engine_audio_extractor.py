"""Focused tests for the read-only audio feature extractor (DSP floor)."""

from __future__ import annotations

import array
import math
import random
import tempfile
import threading
import unittest
import wave
from pathlib import Path

from musigtagger.contracts import AudioFeatures, TrackDescriptor
from musigtagger.engine.audio import (
    AnalysisCancelled,
    AudioFeatureExtractor,
    runtime_identifier,
)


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

    def test_runtime_identifier_pins_device_and_python(self) -> None:
        identifier = runtime_identifier("cpu")
        self.assertRegex(identifier, r"^cpu;python=\d+\.\d+\.\d+$")
        self.assertEqual(identifier, runtime_identifier("cpu"))


if __name__ == "__main__":
    unittest.main()
