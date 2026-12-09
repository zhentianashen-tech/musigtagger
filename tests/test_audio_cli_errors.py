"""CLI error path for the audio slice (MUSI-47 F2).

A missing/broken ffmpeg must surface as a clean ``error:`` line (or a single
JSON error object under ``--json``) on stderr with a nonzero exit — never as an
unhandled Python traceback. These drive the real ``main()`` entry point (not
``run_command``) so the exception-to-exit-code mapping in the CLI error handler
is what is asserted. No ffmpeg is required: the missing-binary path is exactly
the case under test.
"""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from musigtagger.app.__main__ import _error_code, main
from musigtagger.app.ingest import ScanCancelled
from musigtagger.app.staging import (
    FfmpegUnavailableError,
    StagingCancelled,
    StagingDecodeError,
)

from support import TAXONOMY_DIR


class AudioCliErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="musictagger-audio-cli-"))
        (self.tempdir / "library").mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _argv(self, *extra: str) -> list[str]:
        return [
            "scan",
            "--audio",
            "--ffmpeg",
            str(self.tempdir / "no-such-ffmpeg"),
            "--taxonomy-dir",
            str(TAXONOMY_DIR),
            "--taxonomy-version",
            "1.1.0",
            "--library-root",
            str(self.tempdir / "library"),
            "--db",
            str(self.tempdir / "library.sqlite3"),
            "--backup-dir",
            str(self.tempdir / "backups"),
            "--events",
            str(self.tempdir / "events.jsonl"),
            "--staging-root",
            str(self.tempdir / "staging"),
            "--no-network",
            *extra,
        ]

    def _run(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_missing_ffmpeg_is_a_clean_human_error(self) -> None:
        code, out, err = self._run(*self._argv())
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)
        self.assertIn("error: ", err)
        self.assertIn("ffmpeg", err.lower())

    def test_missing_ffmpeg_is_a_clean_json_error(self) -> None:
        code, out, err = self._run(*self._argv("--json"))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)
        payload = json.loads(err)
        self.assertEqual(payload["schema_version"], 1)
        error = payload["error"]
        self.assertEqual(error["code"], "ffmpeg_unavailable")
        self.assertIn("ffmpeg", error["message"].lower())

    def test_audio_error_code_mapping(self) -> None:
        self.assertEqual(_error_code(FfmpegUnavailableError("x")), "ffmpeg_unavailable")
        self.assertEqual(_error_code(StagingDecodeError("x")), "audio_decode")
        self.assertEqual(_error_code(StagingCancelled("x")), "cancelled")
        self.assertEqual(_error_code(ScanCancelled("x")), "cancelled")


if __name__ == "__main__":
    unittest.main()
