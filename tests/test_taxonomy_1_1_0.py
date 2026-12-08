"""MUSI-28: the taxonomy 1.1.0 release contract.

``taxonomy-1.1.0.json`` is the approved Phase 2 availability release: the same
vocabulary as ``1.0.0`` plus per-facet ``phase2_available`` markers. The leader
approved it as an *optional schema-1 facet extension* (design + decision on
MUSI-19, thread 01a1ec9e-170e-7a38-8382-9a838e2fed41; parent MUSI-27): the
loader ignores the field, ``schema_version`` stays ``1``, and no loader or
SQLite change is allowed.

These tests are the machine-verifiable comparison MUSI-28 asks for. They fail
on ANY difference between the two committed documents beyond the approved delta
(version bump, release bookkeeping, and the six availability markers), and they
load both versions through the existing pinned loader unchanged.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any, Iterator

from musigtagger.contracts import TaxonomyFacet, TaxonomyLoader

REPO_ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_DIR = REPO_ROOT / "taxonomy"
V1_0_0_PATH = TAXONOMY_DIR / "taxonomy-1.0.0.json"
V1_1_0_PATH = TAXONOMY_DIR / "taxonomy-1.1.0.json"

OLD_VERSION = "1.0.0"
NEW_VERSION = "1.1.0"

# The leader-approved availability table (MUSI-19 design + leader decision).
APPROVED_PHASE2_AVAILABLE = {
    "genre": True,
    "mood": True,
    "era": False,
    "activity": True,
    "origin": False,
    "personal": False,
}

# Every phase1_available value is preserved from 1.0.0, untouched.
FROZEN_PHASE1_AVAILABLE = {
    "genre": True,
    "mood": False,
    "era": True,
    "activity": False,
    "origin": True,
    "personal": True,
}

DESCRIPTION_SUFFIX = (
    " 1.1.0 adds per-facet Phase 2 availability markers for audio-derived "
    "suggestions (genre, mood, activity: true; era, origin, personal: false) "
    "with the vocabulary unchanged from 1.0.0 (MUSI-28)."
)

ABSENT = "<absent in this version>"


def _structural_diff(old: Any, new: Any, path: str = "$") -> Iterator[tuple[str, Any, Any]]:
    """Yield ``(path, old_value, new_value)`` for every structural difference.

    Additions and removals report ``ABSENT`` for the missing side, so a key
    added to 1.1.0 (``phase2_available``) is visible as a diff, not silent.
    """
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            yield from _structural_diff(
                old.get(key, ABSENT), new.get(key, ABSENT), f"{path}.{key}"
            )
    elif isinstance(old, list) and isinstance(new, list):
        if len(old) != len(new):
            yield (path, old, new)
            return
        for index, (old_item, new_item) in enumerate(zip(old, new)):
            yield from _structural_diff(old_item, new_item, f"{path}[{index}]")
    elif old != new:
        yield (path, old, new)


class Taxonomy110DeltaTests(unittest.TestCase):
    """The committed 1.1.0 document differs from 1.0.0 ONLY by the approved delta."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.old = json.loads(V1_0_0_PATH.read_text(encoding="utf-8"))
        cls.new = json.loads(V1_1_0_PATH.read_text(encoding="utf-8"))
        cls.diffs = dict(
            (path, (old_value, new_value))
            for path, old_value, new_value in _structural_diff(cls.old, cls.new)
        )

    def test_document_diff_is_exactly_the_approved_release(self) -> None:
        """Exhaustive comparison: no diff path outside the approved delta.

        Allowed top-level changes: the version bump and release bookkeeping.
        Allowed facet changes: one ``phase2_available`` marker per facet.
        Everything else -- ``schema_version``, ``name``, policy blocks,
        every facet field, and all 160 tags -- must be identical.
        """
        facet_index = {facet["id"]: index for index, facet in enumerate(self.old["facets"])}
        expected_paths = {
            "$.version",
            "$.description",
            "$.released",
            "$.supersedes",
            "$.frozen_by",
        } | {
            f"$.facets[{index}].phase2_available"
            for index in facet_index.values()
        }
        self.assertEqual(
            set(self.diffs),
            expected_paths,
            "the 1.1.0 document contains changes beyond the approved delta: "
            f"{sorted(set(self.diffs) - expected_paths) or sorted(expected_paths - set(self.diffs))}",
        )

    def test_version_bump(self) -> None:
        self.assertEqual(self.diffs["$.version"], (OLD_VERSION, NEW_VERSION))
        self.assertEqual(self.new["schema_version"], self.old["schema_version"])
        self.assertEqual(self.new["schema_version"], 1)

    def test_release_bookkeeping(self) -> None:
        self.assertEqual(self.diffs["$.released"], ("2026-11-17", "2026-12-08"))
        self.assertEqual(self.diffs["$.supersedes"], ("0.1.0-draft", "1.0.0"))
        self.assertEqual(
            self.diffs["$.frozen_by"],
            (
                "MUSI-5 (human decisions recorded on MUSI-2)",
                "MUSI-28 (design + leader approval on MUSI-19; parent MUSI-27)",
            ),
        )
        # The description keeps the 1.0.0 text and appends exactly one sentence.
        self.assertEqual(
            self.diffs["$.description"],
            (self.old["description"], self.old["description"] + DESCRIPTION_SUFFIX),
        )
        self.assertEqual(self.new["status"], self.old["status"])

    def test_phase2_markers_match_the_approved_table(self) -> None:
        markers = {
            facet["id"]: facet["phase2_available"] for facet in self.new["facets"]
        }
        self.assertEqual(markers, APPROVED_PHASE2_AVAILABLE)

    def test_phase1_availability_is_untouched(self) -> None:
        phase1 = {
            facet["id"]: facet["phase1_available"] for facet in self.new["facets"]
        }
        self.assertEqual(phase1, FROZEN_PHASE1_AVAILABLE)
        self.assertEqual(
            {facet["id"]: facet["phase1_available"] for facet in self.old["facets"]},
            FROZEN_PHASE1_AVAILABLE,
        )

    def test_vocabulary_is_unchanged_160_tags(self) -> None:
        """No tag added, renamed, removed, reparented, relabelled, or re-aliased."""
        self.assertEqual(len(self.old["tags"]), len(self.new["tags"]))
        self.assertEqual(len(self.new["tags"]), 160)
        self.assertEqual(self.old["tags"], self.new["tags"])

    def test_both_files_are_in_canonical_json_form(self) -> None:
        for path in (V1_0_0_PATH, V1_1_0_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                text,
                json.dumps(json.loads(text), ensure_ascii=False, indent=2) + "\n",
                f"{path.name} is not in its canonical serialization form",
            )


class Taxonomy110LoaderTests(unittest.TestCase):
    """Both versions load through the existing pinned loader, unchanged."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.v1_0_0 = TaxonomyLoader.load(TAXONOMY_DIR, version=OLD_VERSION)
        cls.v1_1_0 = TaxonomyLoader.load(TAXONOMY_DIR, version=NEW_VERSION)

    def test_pinned_load_of_both_versions(self) -> None:
        self.assertEqual(self.v1_0_0.version, OLD_VERSION)
        self.assertEqual(self.v1_1_0.version, NEW_VERSION)
        self.assertEqual(self.v1_1_0.schema_version, 1)
        self.assertEqual(self.v1_1_0.name, self.v1_0_0.name)
        # Discovery by filename + selection by pinned version: coexistence is a
        # design property (FORMAT.md), and adding 1.1.0 must not disturb the
        # 1.0.0 pin any existing consumer holds.
        self.assertEqual(
            set(TaxonomyLoader.available_versions(TAXONOMY_DIR)),
            {"0.1.0-draft", OLD_VERSION, NEW_VERSION},
        )

    def test_loaded_vocabulary_is_identical_across_versions(self) -> None:
        self.assertEqual(self.v1_0_0.facet_ids, self.v1_1_0.facet_ids)
        self.assertEqual(self.v1_0_0.tags, self.v1_1_0.tags)
        self.assertEqual(self.v1_0_0.facets, self.v1_1_0.facets)
        self.assertEqual(len(self.v1_1_0), 160)
        for tag_id in (tag.id for tag in self.v1_0_0.tags):
            self.assertEqual(self.v1_0_0.tag(tag_id), self.v1_1_0.tag(tag_id))
        # Every canonical id of 1.0.0 validates against 1.1.0: a re-pin can
        # never require a stored-tag rewrite.
        self.v1_1_0.validate_tag_ids([tag.id for tag in self.v1_0_0.tags])

    def test_loader_does_not_expose_or_enforce_the_extension(self) -> None:
        """The approved limitation: the marker is declared, not loader-enforced.

        ``TaxonomyFacet`` has no such attribute, so 1.1.0 must never be
        presented as loader-enforced availability; the committed JSON file is
        the artifact of record.
        """
        for facet in self.v1_1_0.facets:
            self.assertIsInstance(facet, TaxonomyFacet)
            self.assertFalse(hasattr(facet, "phase2_available"))
        dumps = TaxonomyLoader.dumps(self.v1_1_0)
        self.assertNotIn("phase2_available", dumps)
        # A loader round-trip loses the marker entirely: identical in-memory
        # document except for the version and description bookkeeping.
        normalised = self.v1_1_0.to_dict()
        normalised["version"] = OLD_VERSION
        normalised["description"] = self.v1_0_0.description
        self.assertEqual(normalised, self.v1_0_0.to_dict())

    def test_phase1_facets_are_unchanged_by_the_release(self) -> None:
        self.assertEqual(
            {facet.id for facet in self.v1_0_0.phase1_facets()},
            {facet.id for facet in self.v1_1_0.phase1_facets()},
        )
        self.assertEqual(
            {facet.id for facet in self.v1_1_0.phase1_facets()},
            {"genre", "era", "origin", "personal"},
        )


if __name__ == "__main__":
    unittest.main()
