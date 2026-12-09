"""Audio pipeline assembly (MUSI-47): opt-in gating, version gate, disclosure.

The pipeline is pure wiring: it must refuse audio when the library is not
re-pinned to 1.1.0, must cross-check the taxonomy's ``phase2_available`` facets
against the engine's pinned set, and must always disclose the weight-free DSP
floor (no silent downgrade). These assertions run without ffmpeg for the pure
gating paths; pipeline construction (which needs a verified decoder) is gated
on a local ffmpeg.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from musigtagger.app.audio import (
    AUDIO_PROVIDER_SOURCE,
    AudioConfigError,
    build_audio_pipeline,
    dsp_fallback_summary,
)
from musigtagger.app.config import AppConfig
from musigtagger.app.staging import FfmpegUnavailableError, verify_ffmpeg
from musigtagger.contracts import TaxonomyLoader

from support import TAXONOMY_DIR

try:  # pragma: no cover - environment dependent
    verify_ffmpeg()
    HAS_FFMPEG = True
except FfmpegUnavailableError:  # pragma: no cover - environment dependent
    HAS_FFMPEG = False


def _config(**overrides) -> AppConfig:
    with tempfile.TemporaryDirectory() as raw:
        base = Path(raw)
        values = dict(
            library_root=base / "library",
            database_path=base / "library.sqlite3",
            backup_root=base / "backups",
            events_path=base / "events.jsonl",
            taxonomy_dir=TAXONOMY_DIR,
            taxonomy_version="1.0.0",
            protected_roots=(),
            staging_root=base / "staging",
        )
        values.update(overrides)
        return AppConfig(**values)


def _taxonomy(version: str):
    return TaxonomyLoader.load(TAXONOMY_DIR, version=version)


class AudioPipelineGatingTests(unittest.TestCase):
    def test_audio_off_returns_none(self) -> None:
        config = _config(audio_enabled=False)
        self.assertIsNone(
            build_audio_pipeline(config, _taxonomy("1.1.0"))
        )

    def test_audio_requires_phase2_taxonomy(self) -> None:
        config = _config(audio_enabled=True, taxonomy_version="1.0.0")
        with self.assertRaises(AudioConfigError) as caught:
            build_audio_pipeline(config, _taxonomy("1.0.0"))
        message = str(caught.exception)
        self.assertIn("requires taxonomy '1.1.0'", message)
        self.assertIn("taxonomy upgrade --to 1.1.0", message)

    def test_facet_drift_between_document_and_engine_is_refused(self) -> None:
        from unittest import mock

        import musigtagger.engine.audio as engine_audio

        config = _config(audio_enabled=True, taxonomy_version="1.1.0")
        with mock.patch.object(engine_audio, "PHASE2_AUDIO_FACETS", ("genre",)):
            with self.assertRaises(AudioConfigError) as caught:
                build_audio_pipeline(config, _taxonomy("1.1.0"))
            self.assertIn("disagree", str(caught.exception))

    def test_dsp_fallback_summary_discloses_the_floor(self) -> None:
        config = _config(models_root=Path("/weights/root"))
        summary = dsp_fallback_summary(config)
        self.assertIn(AUDIO_PROVIDER_SOURCE, summary)
        self.assertIn("weight-free DSP floor", summary)
        self.assertIn("/weights/root", summary)
        self.assertIn("no neural model weights", summary)

    def test_staging_root_under_library_root_is_refused(self) -> None:
        # The temporary WAV must never be written into the scanned library, so a
        # staging root under the library root is a configuration error (checked
        # before ffmpeg is verified, so this runs without a decoder).
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            config = AppConfig(
                library_root=base / "library",
                database_path=base / "library.sqlite3",
                backup_root=base / "backups",
                events_path=base / "events.jsonl",
                taxonomy_dir=TAXONOMY_DIR,
                taxonomy_version="1.1.0",
                protected_roots=(),
                audio_enabled=True,
                staging_root=base / "library" / "staging",
            )
            with self.assertRaises(AudioConfigError) as caught:
                build_audio_pipeline(config, _taxonomy("1.1.0"))
            self.assertIn("library root", str(caught.exception))
            self.assertIn("staging root", str(caught.exception))

    def test_staging_root_under_protected_root_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            protected = base / "readonly-source"
            config = AppConfig(
                library_root=base / "library",
                database_path=base / "library.sqlite3",
                backup_root=base / "backups",
                events_path=base / "events.jsonl",
                taxonomy_dir=TAXONOMY_DIR,
                taxonomy_version="1.1.0",
                protected_roots=(protected,),
                audio_enabled=True,
                staging_root=protected / "staging",
            )
            with self.assertRaises(AudioConfigError) as caught:
                build_audio_pipeline(config, _taxonomy("1.1.0"))
            self.assertIn("protected", str(caught.exception))
            self.assertIn("staging root", str(caught.exception))


@unittest.skipUnless(HAS_FFMPEG, "no local ffmpeg available for pipeline construction")
class AudioPipelineConstructionTests(unittest.TestCase):
    def test_pipeline_builds_with_verified_ffmpeg_and_engine_extractor(self) -> None:
        config = _config(audio_enabled=True, taxonomy_version="1.1.0")
        pipeline = build_audio_pipeline(config, _taxonomy("1.1.0"))
        try:
            self.assertEqual(pipeline.provider_source, AUDIO_PROVIDER_SOURCE)
            self.assertIn("audio_facets", pipeline.analysis_config)
            self.assertEqual(
                pipeline.analysis_config["audio_facets"],
                ["genre", "mood", "activity"],
            )
            self.assertEqual(pipeline.analysis_config["model"], None)
            self.assertTrue(pipeline.analysis_config["ffmpeg_version"])
            self.assertEqual(
                pipeline.analysis_config["extractor"],
                "musigtagger.engine.audio.AudioFeatureExtractor",
            )
            self.assertIn(AUDIO_PROVIDER_SOURCE, pipeline.summary)
        finally:
            pass


if __name__ == "__main__":
    unittest.main()
