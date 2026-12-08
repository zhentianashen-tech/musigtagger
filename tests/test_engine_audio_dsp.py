"""Focused tests for the deterministic, weight-free DSP suggestion provider."""

from __future__ import annotations

import unittest
from pathlib import Path

from musigtagger.contracts import (
    AudioFeatures,
    TaxonomyLoader,
    TaxonomyVersionMismatch,
    TrackDescriptor,
)
from musigtagger.engine.audio import (
    DSP_CONFIDENCE_CAP,
    DSP_SOURCE,
    DSP_TAXONOMY_VERSION,
    DspSuggestionProvider,
)

TAXONOMY_DIR = Path(__file__).resolve().parents[1] / "taxonomy"


def _descriptor(features: AudioFeatures | None) -> TrackDescriptor:
    return TrackDescriptor(path="/music/01 - Track.wav", features=features)


class DspSuggestionProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.taxonomy = TaxonomyLoader.load(TAXONOMY_DIR, version=DSP_TAXONOMY_VERSION)
        cls.provider = DspSuggestionProvider(cls.taxonomy)

    def _by_id(self, features):
        suggestions = self.provider.suggest(_descriptor(features))
        return {s.tag_id: s for s in suggestions}, suggestions

    # -- taxonomy pinning ---------------------------------------------------

    def test_pins_1_1_0_and_refuses_other_versions(self) -> None:
        for version in ("1.0.0", "0.1.0-draft"):
            with self.subTest(version=version):
                with self.assertRaises(TaxonomyVersionMismatch):
                    DspSuggestionProvider(
                        TaxonomyLoader.load(TAXONOMY_DIR, version=version)
                    )

    # -- abstention ---------------------------------------------------------

    def test_abstains_when_no_features_are_populated(self) -> None:
        self.assertEqual(self.provider.suggest(_descriptor(None)), [])

    def test_abstains_when_evidence_is_insufficient(self) -> None:
        neutral = AudioFeatures(tempo_bpm=100, energy=0.55, valence=0.5)
        self.assertEqual(self.provider.suggest(_descriptor(neutral)), [])

    # -- rule mapping -------------------------------------------------------

    def test_high_energy_fast_tempo_maps_to_energetic_and_activity(self) -> None:
        by_id, _ = self._by_id(
            AudioFeatures(tempo_bpm=130, energy=0.8, valence=0.5, danceability=0.7)
        )
        self.assertEqual(by_id["mood.energetic"].confidence, 0.55)
        self.assertEqual(by_id["activity.workout"].confidence, 0.55)
        self.assertEqual(by_id["activity.dance"].confidence, 0.50)
        self.assertEqual(by_id["activity.party"].confidence, 0.45)

    def test_low_energy_slow_tempo_maps_to_calm_and_activity(self) -> None:
        by_id, _ = self._by_id(
            AudioFeatures(tempo_bpm=60, energy=0.2, valence=0.4)
        )
        self.assertEqual(by_id["mood.calm"].confidence, 0.55)
        self.assertEqual(by_id["activity.sleep"].confidence, 0.50)
        self.assertEqual(by_id["activity.focus"].confidence, 0.45)
        self.assertEqual(by_id["activity.background"].confidence, 0.40)

    def test_aggressive_and_dark_moods_from_low_valence(self) -> None:
        by_id, _ = self._by_id(
            AudioFeatures(tempo_bpm=150, energy=0.8, valence=0.2)
        )
        self.assertIn("mood.aggressive", by_id)
        self.assertIn("mood.dark", by_id)

    def test_uplifting_from_positive_valence(self) -> None:
        by_id, _ = self._by_id(
            AudioFeatures(tempo_bpm=110, energy=0.6, valence=0.8)
        )
        self.assertEqual(by_id["mood.uplifting"].confidence, 0.45)

    def test_genre_signatures_fire_sparingly(self) -> None:
        electronic, _ = self._by_id(
            AudioFeatures(
                tempo_bpm=128,
                energy=0.7,
                valence=0.5,
                extra={"dsp.spectral_flatness": 0.4},
            )
        )
        self.assertEqual(electronic["genre.electronic"].confidence, 0.32)

        ambient, _ = self._by_id(
            AudioFeatures(tempo_bpm=60, energy=0.1, valence=0.45)
        )
        self.assertEqual(ambient["genre.ambient"].confidence, 0.35)

    def test_genre_abstains_without_distinctive_signature(self) -> None:
        # A typical pop-ish profile: no electronic flatness, no ambient quiet.
        by_id, _ = self._by_id(
            AudioFeatures(tempo_bpm=115, energy=0.5, valence=0.55)
        )
        self.assertFalse(any(s.tag_id.startswith("genre.") for s in by_id.values()))

    # -- contract conformance ----------------------------------------------

    def test_only_canonical_phase2_facets_are_emitted(self) -> None:
        scenarios = [
            AudioFeatures(tempo_bpm=130, energy=0.8, valence=0.5, danceability=0.7),
            AudioFeatures(tempo_bpm=60, energy=0.1, valence=0.45),
            AudioFeatures(
                tempo_bpm=128,
                energy=0.7,
                valence=0.5,
                extra={"dsp.spectral_flatness": 0.4},
            ),
        ]
        for features in scenarios:
            with self.subTest(features=features):
                _, suggestions = self._by_id(features)
                for suggestion in suggestions:
                    facet = suggestion.tag_id.partition(".")[0]
                    self.assertIn(facet, ("genre", "mood", "activity"))
                    self.assertTrue(self.taxonomy.has_tag(suggestion.tag_id))
                self.taxonomy.validate_tag_ids(s.tag_id for s in suggestions)

    def test_confidence_capped_and_source_provenance(self) -> None:
        features = AudioFeatures(
            tempo_bpm=130,
            energy=0.8,
            valence=0.5,
            danceability=0.7,
            extra={"dsp.spectral_flatness": 0.4},
        )
        _, suggestions = self._by_id(features)
        self.assertTrue(suggestions)
        for suggestion in suggestions:
            self.assertLessEqual(suggestion.confidence, DSP_CONFIDENCE_CAP)
            self.assertEqual(suggestion.source, DSP_SOURCE)

    def test_cardinality_limits_hold_across_scenarios(self) -> None:
        scenarios = [
            AudioFeatures(tempo_bpm=130, energy=0.8, valence=0.2),
            AudioFeatures(tempo_bpm=60, energy=0.1, valence=0.45),
            AudioFeatures(
                tempo_bpm=128,
                energy=0.7,
                valence=0.8,
                extra={"dsp.spectral_flatness": 0.4},
            ),
        ]
        for features in scenarios:
            with self.subTest(features=features):
                _, suggestions = self._by_id(features)
                by_facet: dict[str, int] = {}
                for s in suggestions:
                    facet = s.tag_id.partition(".")[0]
                    by_facet[facet] = by_facet.get(facet, 0) + 1
                self.assertLessEqual(by_facet.get("genre", 0), 3)
                self.assertLessEqual(by_facet.get("mood", 0), 4)
                self.assertLessEqual(by_facet.get("activity", 0), 3)

    def test_suggest_is_deterministic(self) -> None:
        features = AudioFeatures(
            tempo_bpm=130,
            energy=0.8,
            valence=0.5,
            danceability=0.7,
            extra={"dsp.spectral_flatness": 0.4},
        )
        first = self.provider.suggest(_descriptor(features))
        second = self.provider.suggest(_descriptor(features))
        self.assertEqual(first, second)

    def test_suggest_is_pure_and_consumes_only_features(self) -> None:
        features = AudioFeatures(tempo_bpm=130, energy=0.8, valence=0.5)
        # Identical features -> identical suggestions regardless of the path,
        # proving suggest never opens the file or touches the filesystem.
        on_wav = self.provider.suggest(
            TrackDescriptor(path="/music/01 - Track.wav", features=features)
        )
        on_missing = self.provider.suggest(
            TrackDescriptor(path="/nonexistent/not-a-file.mp3", features=features)
        )
        self.assertEqual(on_wav, on_missing)

    def test_evidence_is_concrete_and_reviewable(self) -> None:
        features = AudioFeatures(
            tempo_bpm=130, energy=0.8, valence=0.5, danceability=0.7
        )
        _, suggestions = self._by_id(features)
        for suggestion in suggestions:
            self.assertTrue(suggestion.evidence.strip())
            self.assertIn("->", suggestion.evidence)
            # Evidence quotes at least one measured value.
            self.assertRegex(
                suggestion.evidence,
                r"(energy|valence|tempo|flatness)=[\d.]",
            )


if __name__ == "__main__":
    unittest.main()
