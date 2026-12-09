"""End-to-end opt-in audio workflow (MUSI-47) with real containers and ffmpeg.

Generates tiny FLAC/MP3/Ogg-Vorbis files with a local ffmpeg, runs the full
opt-in scan → DSP suggestions → review accept → apply → undo cycle, and proves:

* metadata-only stays the default (no ``audio.dsp-rules`` suggestions);
* the audio opt-in is refused until the library is re-pinned to 1.1.0;
* real-container decode is bounded temporary WAV staging and sources are
  unchanged after undo (byte-exact);
* run provenance records the exact analysis configuration and the "no silent
  downgrade" disclosure.

Skipped (with a clear message) when ffmpeg is not installed.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from musigtagger.app.__main__ import build_parser, run_command
from musigtagger.app.audio import AudioConfigError
from musigtagger.app.config import AppConfig
from musigtagger.app.factory import build_context
from musigtagger.app.staging import FfmpegUnavailableError, verify_ffmpeg
from musigtagger.app.tagio import MutagenTagger

from support import TAXONOMY_DIR

try:  # pragma: no cover - environment dependent
    verify_ffmpeg()
    HAS_FFMPEG = True
except FfmpegUnavailableError:  # pragma: no cover - environment dependent
    HAS_FFMPEG = False

PHASE2 = "1.1.0"


def _sample(root: Path, name: str, *, codec: str, extra: tuple[str, ...]) -> Path:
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
        *extra,
        "-c:a",
        codec,
        str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return path


def _library(root: Path) -> tuple[Path, Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    return (
        _sample(root, "one.flac", codec="flac", extra=()),
        _sample(root, "two.mp3", codec="libmp3lame", extra=()),
        _sample(root, "three.ogg", codec="vorbis", extra=("-ac", "2", "-strict", "experimental")),
    )


def _config(tempdir: Path, *, audio_enabled: bool, taxonomy_version: str) -> AppConfig:
    return AppConfig(
        library_root=tempdir / "library",
        database_path=tempdir / "library.sqlite3",
        backup_root=tempdir / "backups",
        events_path=tempdir / "events.jsonl",
        taxonomy_dir=TAXONOMY_DIR,
        taxonomy_version=taxonomy_version,
        protected_roots=(),
        network_enabled=False,
        audio_enabled=audio_enabled,
        staging_root=tempdir / "staging",
    )


@unittest.skipUnless(HAS_FFMPEG, "no local ffmpeg available for audio workflow tests")
class AudioWorkflowE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="musictagger-audio-e2e-"))
        self.library = self.tempdir / "library"
        self.paths = _library(self.library)
        self.originals = {path: path.read_bytes() for path in self.paths}

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _audio_suggestion_sources(self, context) -> list[str]:
        rows = context.store.suggestions_with_status(
            ("suggested", "accepted", "edited", "rejected", "applied")
        )
        return [str(row["source"]) for row in rows]

    def _run_cli(self, context, config, *argv):
        args = build_parser().parse_args(list(argv))
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = run_command(context, config, args)
        return code, out.getvalue(), err.getvalue()

    def test_audio_opt_in_refused_until_repin(self) -> None:
        context = build_context(
            _config(self.tempdir, audio_enabled=True, taxonomy_version="1.0.0"),
            codec=MutagenTagger(),
        )
        try:
            with self.assertRaises(AudioConfigError) as caught:
                context.ingestion.scan(self.library)
            self.assertIn("requires taxonomy '1.1.0'", str(caught.exception))
        finally:
            context.close()

    def test_metadata_default_scan_produces_no_audio_suggestions(self) -> None:
        context = build_context(
            _config(self.tempdir, audio_enabled=False, taxonomy_version="1.0.0"),
            codec=MutagenTagger(),
        )
        try:
            report = context.ingestion.scan(self.library)
            self.assertEqual(report.run_kind, "scan")
            self.assertEqual(report.indexed, 3)
            self.assertNotIn("audio.dsp-rules", self._audio_suggestion_sources(context))
            self.assertEqual(len(context.store.list_runs()), 1)
            self.assertEqual(context.store.list_runs()[0]["kind"], "scan")
        finally:
            context.close()

    def test_cli_scan_audio_json_discloses_the_dsp_floor(self) -> None:
        config = _config(self.tempdir, audio_enabled=True, taxonomy_version=PHASE2)
        context = build_context(config, codec=MutagenTagger())
        try:
            code, out, err = self._run_cli(context, config, "scan", "--audio", "--json")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["command"], "scan")
            self.assertEqual(payload["run_kind"], "analyze")
            self.assertEqual(payload["run_status"], "completed")
            self.assertEqual(payload["indexed"], 3)
            self.assertEqual(payload["suggestions_new"], 3)
            self.assertIn("audio.dsp-rules", payload["providers"])
            self.assertIn("weight-free DSP floor", payload["run_summary"])
            self.assertIn("no neural model weights", payload["run_summary"])
        finally:
            context.close()

    def test_full_audio_workflow_scan_review_apply_undo(self) -> None:
        context = build_context(
            _config(self.tempdir, audio_enabled=True, taxonomy_version=PHASE2),
            codec=MutagenTagger(),
        )
        try:
            # Opt-in audio scan: real containers decoded via bounded WAV staging.
            report = context.ingestion.scan(self.library)
            self.assertEqual(report.run_kind, "analyze")
            self.assertEqual(report.indexed, 3)
            self.assertEqual(report.suggestions_new, 3)  # one DSP suggestion per track
            self.assertEqual(report.skipped_count, 0)

            sources = set(self._audio_suggestion_sources(context))
            self.assertIn("audio.dsp-rules", sources)

            # Run provenance: configuration and the no-silent-downgrade summary.
            runs = context.store.list_runs()
            self.assertEqual(len(runs), 1)
            run = runs[0]
            self.assertEqual(run["kind"], "analyze")
            self.assertEqual(run["status"], "completed")
            self.assertEqual(run["taxonomy_version"], PHASE2)
            self.assertIn("audio.dsp-rules", run["summary"])
            self.assertIn("no neural model weights", run["summary"])
            self.assertIsNotNone(run["analysis_config_json"])
            analysis = json.loads(run["analysis_config_json"])
            self.assertEqual(analysis["audio_facets"], ["genre", "mood", "activity"])
            self.assertEqual(analysis["model"], None)

            # Review and apply: accept all DSP suggestions and write real tags.
            track_ids = [int(row["id"]) for row in context.store.list_tracks(limit=10)]
            accepted = context.review.batch_accept(track_ids=track_ids)
            self.assertEqual(accepted, 3)
            result = context.writer.apply()
            self.assertEqual(result.status, "completed", result.outcomes)
            self.assertEqual(result.succeeded, 3)

            # Real tag frames are written (Vorbis comments for FLAC/Ogg, ID3 for MP3).
            tagger = MutagenTagger()
            self.assertIn("Calm", str(tagger.read(self.paths[0]).get("MOOD")))
            self.assertIn("Calm", str(tagger.read(self.paths[1]).get("TXXX:MOOD")))
            self.assertIn("Calm", str(tagger.read(self.paths[2]).get("MOOD")))

            # Byte-exact undo: sources return to their pre-apply bytes.
            undo = context.writer.undo(result.batch_id)
            self.assertEqual(undo.status, "completed", undo.outcomes)
            for path, original in self.originals.items():
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    hashlib.sha256(original).hexdigest(),
                )
            self.assertEqual(context.store.suggestions_with_status(("applied",)), [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
