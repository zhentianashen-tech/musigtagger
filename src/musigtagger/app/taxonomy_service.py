"""Taxonomy access for the application layer: pinned load, labels, validation.

The application never edits the taxonomy. It loads exactly the version pinned in
``library_meta('taxonomy_version')``, uses it to validate every tag it persists
or writes, and uses canonical labels as the values written to audio files.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..contracts import (
    Taxonomy,
    TaxonomyLoader,
    TaxonomyTag,
    TaxonomyVersionMismatch,
)

#: The vocabulary version this Phase 1 application pins. Taxonomy v1.0.0 is the
#: frozen Phase 1 document (MUSI-5); v0 remains readable for tooling but is not
#: an acceptable write target.
PHASE1_TAXONOMY_VERSION = "1.0.0"

#: Taxonomy versions the application understands. 1.1.0 is the accepted,
#: opt-in Phase 2 availability release (MUSI-28): identical vocabulary plus
#: per-facet ``phase2_available`` markers, reached only through an explicit
#: re-pin (see :func:`phase2_available_facets`).
PHASE2_TAXONOMY_VERSION = "1.1.0"
SUPPORTED_TAXONOMY_VERSIONS = (PHASE1_TAXONOMY_VERSION, PHASE2_TAXONOMY_VERSION)


class TaxonomyService:
    """Read-only taxonomy access keyed by the pinned version."""

    def __init__(self, taxonomy_dir: str | Path, version: str) -> None:
        self.directory = Path(taxonomy_dir)
        self.taxonomy: Taxonomy = TaxonomyLoader.load(self.directory, version=version)

    @property
    def version(self) -> str:
        return self.taxonomy.version

    def tag(self, tag_id: str) -> TaxonomyTag:
        """Return a tag, raising ``UnknownTagError`` outside the pinned version."""
        return self.taxonomy.tag(tag_id)

    def validate(self, tag_ids: list[str]) -> None:
        self.taxonomy.validate_tag_ids(tag_ids)

    def label(self, tag_id: str, language: str | None = None) -> str:
        return self.tag(tag_id).display_label(language)

    def facet_for(self, tag_id: str) -> str:
        return self.tag(tag_id).facet

    def tag_id_for_label(self, facet: str, label: str) -> str | None:
        """Resolve a canonical label or alias to a tag id, within one facet."""
        wanted = label.strip().casefold()
        for tag in self.taxonomy.tags_in_facet(facet):
            if tag.canonical_label.casefold() == wanted:
                return tag.id
            for alias in tag.aliases:
                if alias.casefold() == wanted:
                    return tag.id
        return None

    def facet_tags(self, facet: str, language: str | None = None) -> list[dict[str, str]]:
        """Enumerated choices for the edit control, ordered by label."""
        choices = [
            {"id": tag.id, "label": tag.display_label(language)}
            for tag in self.taxonomy.tags_in_facet(facet)
        ]
        choices.sort(key=lambda choice: (choice["label"].casefold(), choice["id"]))
        return choices

    def choices_for_facets(
        self, facets: list[str] | None = None, language: str | None = None
    ) -> dict[str, list[dict[str, str]]]:
        selected = facets or list(self.taxonomy.facet_ids)
        return {
            facet: self.facet_tags(facet, language)
            for facet in selected
            if self.taxonomy.has_facet(facet)
        }

    def facet_labels(self) -> dict[str, str]:
        return {facet.id: facet.label for facet in self.taxonomy.facets}


def phase2_available_facets(
    taxonomy_dir: str | Path, version: str
) -> tuple[str, ...]:
    """Return the facet ids marked ``phase2_available`` in a taxonomy document.

    This reads the *additive marker* directly from the canonical JSON; it does
    not change the contract loader and does not alter any taxonomy semantics.
    The loader intentionally ignores ``phase2_available`` (schema_version stays
    1), so the application owns this narrow, opt-in read. Used to gate the audio
    path and to cross-check the engine's pinned facet set so they never drift.
    """
    directory = Path(taxonomy_dir)
    for path in sorted(directory.glob("taxonomy-*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if document.get("version") == version:
            return tuple(
                str(facet["id"])
                for facet in document.get("facets", [])
                if facet.get("phase2_available") is True
            )
    raise TaxonomyVersionMismatch(
        version, [p.name for p in sorted(directory.glob("taxonomy-*.json"))]
    )


def assert_repin_safe(current: Taxonomy, target: Taxonomy) -> list[str]:
    """Return tag ids in ``current`` that no longer resolve in ``target``.

    A forward PATCH/MINOR re-pin is only safe when every currently-known tag id
    still exists in the target; any missing id would be a rename/removal (a
    MAJOR change) and must be refused. Empty result means the re-pin is safe.
    """
    return list(target.unknown_tag_ids(tag.id for tag in current.tags))
