"""Bounded temporary WAV staging (MUSI-47): verified ffmpeg, decode, cleanup.

Real-container decode tests are gated on a local ffmpeg and skipped (with a
clear message) when it is missing, so the suite still runs on machines without
a decoder. The source-immutability and cleanup assertions run whenever ffmpeg
is present; the error paths run unconditionally.
"""

from __future__ import annotations

import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import musigtagger.app.staging as staging_mod
from musigtagger.app.staging import (
    MAX_STAGED_BYTES,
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


def _sample(
    root: Path,
    name: str,
    *,
    codec: str,
    args: tuple[str, ...],
    duration: float = 0.2,
) -> Path:
    path = root / name
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration}",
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

    def test_long_input_is_truncated_to_the_sample_bound(self) -> None:
        # A source longer than the cap must decode to a bounded WAV (not the
        # full track) so the staging disk cannot be filled, and the source is
        # never mutated. The cap is shrunk so the regression is fast and
        # deterministic: a 1.0 s FLAC decodes to ~0.25 s.
        source = _sample(self.source, "long.flac", codec="flac", args=(), duration=1.0)
        original = source.read_bytes()
        with mock.patch.object(staging_mod, "MAX_STAGED_SECONDS", 0.25):
            staging = self._staging()
            wav = staging.decode_to_wav(source)
        try:
            self.assertTrue(wav.is_file())
            info = _probe_wav(wav)
            self.assertEqual(info["channels"], 1)
            self.assertEqual(info["sample_rate"], 44100)
            # Truncated to the 0.25 s cap (~11 025 samples), far short of the
            # full 1.0 s (~44 100 samples), and under the hard byte bound.
            self.assertLessEqual(info["frames"], int(0.25 * 44100) + 100)
            self.assertLess(info["frames"], 44100 // 2)
            self.assertLess(wav.stat().st_size, MAX_STAGED_BYTES)
        finally:
            staging.cleanup(wav)
        # Source file is only ever read, never mutated or replaced.
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse(wav.exists())

    def test_decode_timeout_removes_partial_output(self) -> None:
        # A decoder that writes a partial file and then hangs must not leave
        # that partial output behind when the wall-clock timeout fires.
        fake = self.tempdir / "slow-ffmpeg"
        fake.write_text(
            "#!/bin/sh\n"
            "for last do :; done\n"
            "printf 'partial' > \"$last\"\n"
            "sleep 30\n"
        )
        fake.chmod(0o755)
        source = self.source / "one.mp3"
        source.write_bytes(b"the fake decoder ignores the input")
        staging = AudioStaging(
            ffmpeg=fake, temp_root=self.staging_root, decode_timeout=0.3
        )
        with self.assertRaises(StagingDecodeError):
            staging.decode_to_wav(source)
        self.assertEqual(list(self.staging_root.iterdir()), [])

    def test_oversized_output_is_refused_and_removed(self) -> None:
        # Defense-in-depth: even if a decoder returns success, an output past
        # the hard byte bound must be refused and removed.
        fake = self.tempdir / "oversized-ffmpeg"
        fake.write_text(
            "#!/bin/sh\n"
            "for last do :; done\n"
            "dd if=/dev/zero of=\"$last\" bs=1048576 count=9 2>/dev/null\n"
        )
        fake.chmod(0o755)
        source = self.source / "one.mp3"
        source.write_bytes(b"the fake decoder ignores the input")
        staging = AudioStaging(ffmpeg=fake, temp_root=self.staging_root)
        with self.assertRaises(StagingDecodeError) as caught:
            staging.decode_to_wav(source)
        self.assertIn("oversized", str(caught.exception))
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


class StagingCancellationTests(unittest.TestCase):
    """F3 (MUSI-47): a cancel token set while ffmpeg is decoding stops it.

    Uses a fake decoder (no real ffmpeg) that writes a partial file and then
    blocks, so the test runs on any machine and is deterministic.
    """

    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="musictagger-cancel-"))
        self.staging_root = self.tempdir / "staging"
        self.source = self.tempdir / "one.mp3"
        self.source.write_bytes(b"the fake decoder ignores the input")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _blocking_decoder(self) -> Path:
        fake = self.tempdir / "blocking-ffmpeg"
        # Write a partial output then spin forever in the shell process itself,
        # so a SIGTERM to the decoder reliably stops it (no orphaned `sleep`).
        fake.write_text(
            "#!/bin/sh\n"
            "for last do :; done\n"
            "printf 'partial' > \"$last\"\n"
            "while :; do :; done\n"
        )
        fake.chmod(0o755)
        return fake

    def test_cancel_during_decode_terminates_promptly_and_cleans_up(self) -> None:
        cancel = threading.Event()

        def set_cancel() -> None:
            time.sleep(0.2)
            cancel.set()

        thread = threading.Thread(target=set_cancel, daemon=True)
        thread.start()
        try:
            staging = AudioStaging(
                ffmpeg=self._blocking_decoder(),
                temp_root=self.staging_root,
                cancel=cancel,
                decode_timeout=120.0,
            )
            started = time.monotonic()
            with self.assertRaises(StagingCancelled):
                staging.decode_to_wav(self.source)
            elapsed = time.monotonic() - started
        finally:
            thread.join(timeout=2.0)
        # Cancellation is responsive: it returned in ~0.2 s (plus the poll
        # interval), not after the 120 s wall-clock timeout.
        self.assertLess(elapsed, 5.0)
        # The partial WAV was removed on the cancellation path.
        self.assertFalse(self.staging_root.exists() and list(self.staging_root.iterdir()))


def _probe_wav(path: Path) -> dict[str, object]:
    """Parse the WAV header enough to assert the bounded target shape."""
    data = path.read_bytes()
    assert data[:4] == b"RIFF"
    assert data[8:12] == b"WAVE"
    # Walk chunks to find fmt (codec/channels/rate) and count data frames.
    offset = 12
    fmt: dict[str, object] = {}
    block_align = 0
    frames = 0
    while offset + 8 <= len(data):
        chunk_id = data[offset : offset + 4]
        size = int.from_bytes(data[offset + 4 : offset + 8], "little")
        body = data[offset + 8 : offset + 8 + size]
        if chunk_id == b"fmt ":
            audio_format = int.from_bytes(body[0:2], "little")
            channels = int.from_bytes(body[2:4], "little")
            sample_rate = int.from_bytes(body[4:8], "little")
            bits = int.from_bytes(body[14:16], "little")
            block_align = int.from_bytes(body[12:14], "little")
            fmt = {
                "codec": "pcm_s16le" if (audio_format == 1 and bits == 16) else f"format={audio_format}",
                "channels": channels,
                "sample_rate": sample_rate,
            }
        elif chunk_id == b"data" and block_align:
            frames = size // block_align
        offset += 8 + size + (size & 1)
    fmt["frames"] = frames
    return fmt


if __name__ == "__main__":
    unittest.main()
