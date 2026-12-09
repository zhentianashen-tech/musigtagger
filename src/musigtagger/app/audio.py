"""Opt-in audio analysis wiring: the extractor port, the staging seam, and the
accepted DSP provider, assembled into one :class:`AudioPipeline`.

The application owns this wiring. It never re-implements DSP or classification;
it constructs the engine's :class:`~musigtagger.engine.audio.AudioFeatureExtractor`
and :class:`~musigtagger.engine.audio.DspSuggestionProvider`, decodes non-WAV
containers through :mod:`musigtagger.app.staging`, and publishes a run summary
that says plainly which analysis actually ran (the "no silent downgrade" rule).

The weight-free DSP floor is the only accepted audio path in this slice. Neural
inference is explicitly out of scope: no weights are loaded, no model is
imported, and no discrepancy claim is made. The summary therefore always
reports the DSP floor and tells the operator where verified weights would go.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ..contracts import SuggestionProvider, Taxonomy, TrackDescriptor
from .config import AppConfig
from .staging import AudioStaging, FfmpegInfo, verify_ffmpeg
from .util import taxonomy_version_tuple

#: Stable provider identifier for the accepted DSP floor (matches the engine).
AUDIO_PROVIDER_SOURCE = "audio.dsp-rules"

#: The lowest taxonomy version whose document carries ``phase2_available``.
MIN_AUDIO_TAXONOMY_VERSION = "1.1.0"


class AudioConfigError(Exception):
    """Audio analysis cannot be configured as requested."""


@runtime_checkable
class FeatureExtractor(Protocol):
    """Port: populate ``TrackDescriptor.features`` without mutating the source."""

    def extract(self, descriptor: TrackDescriptor) -> TrackDescriptor:
        ...


@dataclass(frozen=True)
class AudioPipeline:
    """The assembled, per-run audio path (extractor + staging + provider)."""

    extractor: Any
    staging: AudioStaging
    provider: SuggestionProvider
    provider_source: str
    analysis_config: dict[str, Any]
    summary: str


def build_feature_extractor(config: AppConfig, *, cancel: Any = None) -> Any:
    """Build the extractor: a configured ``--feature-extractor`` port or the
    engine's accepted :class:`AudioFeatureExtractor` (weight-free DSP floor)."""
    if config.feature_extractor_spec:
        from .ingest import instantiate, load_object

        spec = config.feature_extractor_spec
        extractor = instantiate(load_object(spec, kind="feature-extractor"))
        if not hasattr(extractor, "extract"):
            raise AudioConfigError(
                f"configured feature extractor {spec!r} has no extract() method"
            )
        return extractor
    from ..engine import AudioFeatureExtractor

    return AudioFeatureExtractor(
        models_root=config.models_root,
        device=config.audio_device,
        cancel=cancel,
    )


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _containment_probes(path: Path) -> tuple[Path, ...]:
    """A path plus its symlink-resolved form, for containment checks.

    Resolution is best-effort: a path that cannot be resolved (e.g. a staging
    root that does not exist yet) is checked only in its literal form.
    """
    resolved = path
    try:
        resolved = path.resolve(strict=False)
    except OSError:  # pragma: no cover - defensive
        pass
    if resolved == path:
        return (path,)
    return (path, resolved)


def _assert_staging_root_safe(config: AppConfig) -> None:
    """Refuse a staging root placed under the library or a protected root.

    The staged WAV is the one file this slice writes during analysis, and it
    must live **outside** the source library and every protected read-only root
    (MUSI-47). A misconfigured ``--staging-root`` is surfaced up front as an
    audio configuration error rather than discovered after a decode collides
    with the files being scanned.
    """
    staging = config.staging_root
    protected = config.protected_root_for(staging)
    if protected is not None:
        raise AudioConfigError(
            f"staging root {str(staging)!r} is under the protected read-only "
            f"source root {str(protected)!r}; choose a staging root outside "
            "every source/protected root (the temporary WAV must never be "
            "written into the files being scanned)"
        )
    for probe in _containment_probes(staging):
        for library in _containment_probes(config.library_root):
            if _is_under(probe, library):
                raise AudioConfigError(
                    f"staging root {str(staging)!r} is under the library root "
                    f"{str(config.library_root)!r}; choose a staging root "
                    "outside the scanned library (the temporary WAV must never "
                    "be written into the files being scanned)"
                )


def dsp_fallback_summary(config: AppConfig) -> str:
    """The one-line, persisted disclosure of which analysis actually ran."""
    return (
        "audio: weight-free DSP floor used (source=audio.dsp-rules); no neural "
        f"model weights present — place verified weights under {config.models_root} "
        "to enable audio.model / audio.model.musicnn analysis"
    )


def _analysis_config(
    config: AppConfig,
    ffmpeg: FfmpegInfo,
    audio_facets: tuple[str, ...],
) -> dict[str, Any]:
    return {
        "provider_source": AUDIO_PROVIDER_SOURCE,
        "model": None,
        "model_version": None,
        "weights_sha256": None,
        "extractor": "musigtagger.engine.audio.AudioFeatureExtractor",
        "runtime_device": config.audio_device,
        "ffmpeg_version": ffmpeg.version,
        "audio_facets": list(audio_facets),
    }


def build_audio_pipeline(
    config: AppConfig,
    taxonomy: Taxonomy,
    *,
    cancel: Any = None,
) -> AudioPipeline | None:
    """Build the audio path for one run, or ``None`` when audio is off.

    Raises :class:`AudioConfigError` when audio is requested but the pinned
    taxonomy predates ``phase2_available``, or when the canonical document and
    the engine's pinned facet set disagree (they must never drift silently).
    """
    if not config.audio_enabled:
        return None

    from ..engine import DspSuggestionProvider
    from ..engine.audio import PHASE2_AUDIO_FACETS
    from .taxonomy_service import phase2_available_facets

    if taxonomy_version_tuple(taxonomy.version) < taxonomy_version_tuple(
        MIN_AUDIO_TAXONOMY_VERSION
    ):
        raise AudioConfigError(
            f"audio analysis requires taxonomy {MIN_AUDIO_TAXONOMY_VERSION!r}, "
            f"but this library is pinned to {taxonomy.version!r}. Run "
            f"'python -m musigtagger.app taxonomy upgrade --to "
            f"{MIN_AUDIO_TAXONOMY_VERSION}' first (an explicit, opt-in re-pin)."
        )

    # Contract consistency is checked before touching the environment: a drift
    # between the taxonomy document and the engine's pinned facet set must
    # never be masked by (or dependent on) a decoder being present.
    document_facets = phase2_available_facets(config.taxonomy_dir, taxonomy.version)
    if set(document_facets) != set(PHASE2_AUDIO_FACETS):
        raise AudioConfigError(
            "the taxonomy document's phase2_available facets "
            f"{sorted(document_facets)} disagree with the engine's pinned set "
            f"{sorted(PHASE2_AUDIO_FACETS)}; refusing to run audio analysis "
            "until the accepted set is reconciled"
        )

    # The temporary WAV must live outside the source library and every
    # protected read-only root; refuse a misconfigured staging root before
    # touching the decoder or any source file.
    _assert_staging_root_safe(config)

    ffmpeg = verify_ffmpeg(config.ffmpeg_path)
    staging = AudioStaging(
        ffmpeg=ffmpeg.path,
        temp_root=config.staging_root,
        cancel=cancel,
    )
    extractor = build_feature_extractor(config, cancel=cancel)
    provider = DspSuggestionProvider(taxonomy)

    return AudioPipeline(
        extractor=extractor,
        staging=staging,
        provider=provider,
        provider_source=AUDIO_PROVIDER_SOURCE,
        analysis_config=_analysis_config(config, ffmpeg, document_facets),
        summary=dsp_fallback_summary(config),
    )
