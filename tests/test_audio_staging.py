"""Bounded temporary WAV staging (MUSI-47): verified ffmpeg, decode, cleanup.

Real-container decode tests are gated on a local ffmpeg and skipped (with a
clear message) when it is missing, so the suite still runs on machines without
a decoder. The source-immutability and cleanup assertions run whenever ffmpeg
is present; the error paths run unconditionally.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from musigtagger.app.staging import (
    AudioStaging,
    FfmpegUnavailableError,
    StagingCancelled,
    StagingDecodeError,
    find_ffmpeg,
    verify_ffmpeg,
)


def _ffmpeg() -> str | None:
    try:
        return str(verify_ffmpeg().path)
    except FfmpegUnavailableError:
        return None


FFMPEG = _ffmpeg()


def _sample(root: Path, name: str, *, codec: str, args: tuple[str, ...]) -> Path:
    path = root / name
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=0.2",
        *args,
        "-c:a",
        codec,
        str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return path


@unittest.skipUnless(FFMPEG, "no local ffmpeg available for staging tests")
class AudioStagingDecodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="musictagger-staging-"))
        self.staging_root = self.tempdir / "staging"
        self.source = self.tempdir / "source"
        self.source.mkdir()

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _staging(self, **kwargs) -> AudioStaging:
        return AudioStaging(
            ffmpeg=FFMPEG,
            temp_root=self.staging_root,
            cancel=kwargs.get("cancel"),
        )

    def test_verify_ffmpeg_reports_a_version(self) -> None:
        info = verify_ffmpeg()
        self.assertTrue(info.version)
        self.assertTrue(Path(info.path).is_file())

    def test_decode_mp3_flac_ogg_to_bounded_wav_and_cleanup(self) -> None:
        for name, codec, extra in (
            ("one.mp3", "libmp3lame", ()),
            ("two.flac", "flac", ()),
            ("three.ogg", "vorbis", ("-ac", "2", "-strict", "experimental")),
        ):
            with self.subTest(name=name):
                source = _sample(self.source, name, codec=codec, args=extra)
                original = source.read_bytes()
                staging = self._staging()
                wav = staging.decode_to_wav(source)
                try:
                    self.assertTrue(wav.is_file())
                    self.assertTrue(wav.stat().st_size > 0)
                    # The staged WAV is decoded to the bounded target shape.
                    info = _probe_wav(wav)
                    self.assertEqual(info["channels"], 1)
                    self.assertEqual(info["sample_rate"], 44100)
                    self.assertEqual(info["codec"], "pcm_s16le")
                finally:
                    staging.cleanup(wav)
                # Source file is only ever read, never mutated or replaced.
                self.assertEqual(source.read_bytes(), original)
                # Cleanup removed the temporary WAV.
                self.assertFalse(wav.exists())

    def test_cancel_token_aborts_before_decode(self) -> None:
        source = _sample(self.source, "one.mp3", codec="libmp3lame", args=())

        class Cancelled:
            def is_set(self) -> bool:
                return True

        staging = self._staging(cancel=Cancelled())
        with self.assertRaises(StagingCancelled):
            staging.decode_to_wav(source)
        # Nothing was staged: the staging root was never created (or is empty).
        self.assertFalse(
            self.staging_root.exists() and list(self.staging_root.iterdir())
        )

    def test_decode_failure_raises_and_leaves_no_temp_file(self) -> None:
        garbage = self.source / "broken.mp3"
        garbage.write_bytes(b"this is not an audio file")
        staging = self._staging()
        with self.assertRaises(StagingDecodeError):
            staging.decode_to_wav(garbage)
        # The failed decode cleaned up after itself.
        self.assertEqual(list(self.staging_root.iterdir()), [])


class FfmpegDiscoveryTests(unittest.TestCase):
    def test_find_ffmpeg_missing_path_raises(self) -> None:
        with self.assertRaises(FfmpegUnavailableError):
            find_ffmpeg("/no/such/ffmpeg-binary")

    def test_verify_ffmpeg_broken_binary_raises(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fake = Path(raw) / "ffmpeg"
            fake.write_text("#!/bin/sh\nexit 1\n")
            fake.chmod(0o755)
            with self.assertRaises(FfmpegUnavailableError):
                verify_ffmpeg(fake)


def _probe_wav(path: Path) -> dict[str, object]:
    """Parse the WAV header enough to assert the bounded target shape."""
    data = path.read_bytes()
    assert data[:4] == b"RIFF"
    assert data[8:12] == b"WAVE"
    # Walk chunks to find fmt and confirm pcm_s16le + channels + rate.
    offset = 12
    fmt: dict[str, object] = {}
    while offset + 8 <= len(data):
        chunk_id = data[offset : offset + 4]
        size = int.from_bytes(data[offset + 4 : offset + 8], "little")
        body = data[offset + 8 : offset + 8 + size]
        if chunk_id == b"fmt ":
            audio_format = int.from_bytes(body[0:2], "little")
            channels = int.from_bytes(body[2:4], "little")
            sample_rate = int.from_bytes(body[4:8], "little")
            bits = int.from_bytes(body[14:16], "little")
            fmt = {
                "codec": "pcm_s16le" if (audio_format == 1 and bits == 16) else f"format={audio_format}",
                "channels": channels,
                "sample_rate": sample_rate,
            }
            break
        offset += 8 + size + (size & 1)
    return fmt


if __name__ == "__main__":
    unittest.main()
