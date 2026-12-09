"""Library ingestion: the scan trigger, provider execution, and suggestion events.

Boundary: the scanner turns files into :class:`TrackDescriptor`s (ingestion), the
provider turns a descriptor into :class:`TagSuggestion`s (the engine's job), and
this service persists both, emits the §4 suggestion events **outside** the pure
provider call, and skips-and-logs per-track failures instead of aborting a batch.

The scanner and provider are ports: configure them with ``--scanner module:attr``
and ``--provider module:attr``. The engine engineer's scanner/provider drop in
without an application change. A small mutagen-based scanner is bundled as a
stopgap so the app is runnable before that lands; it builds descriptors only and
contains no classification logic.
"""

from __future__ import annotations

import importlib
import json
import os
import secrets
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Protocol, Sequence, runtime_checkable

from ..contracts import SuggestionProvider, TagSuggestion, TrackDescriptor
from .audio import (
    AUDIO_PROVIDER_SOURCE,
    MIN_AUDIO_TAXONOMY_VERSION,
    AudioPipeline,
    build_audio_pipeline,
)
from .config import AppConfig
from .events import EventLog, analysis_event, suggestion_event
from .staging import StagingCancelled, StagingDecodeError
from .store import LibraryStore
from .taxonomy_service import TaxonomyService
from .util import Clock, utc_now_iso


class IngestError(Exception):
    """A configured scanner or provider could not be loaded."""


class ScanCancelled(Exception):
    """The run's cancellation token was set (operator interrupt or cancel())."""


@dataclass(frozen=True)
class ScanItem:
    """One scanner result: a descriptor, or a logged skip reason."""

    path: Path
    descriptor: TrackDescriptor | None = None
    error: str | None = None
    file_size_bytes: int | None = None
    mtime_ns: int | None = None
    #: Machine-readable skip category, e.g. ``ncm_requires_conversion``.
    code: str | None = None


@dataclass(frozen=True)
class SkippedPath:
    path: str
    reason: str
    code: str = "unreadable"


#: Skip codes the UI/CLI can turn into an actionable next step.
SKIP_NCM_REQUIRES_CONVERSION = "ncm_requires_conversion"


@dataclass(frozen=True)
class ScanReport:
    run_id: str
    root: str
    indexed: int
    skipped: tuple[SkippedPath, ...] = ()
    suggestions_new: int = 0
    suggestions_duplicate: int = 0
    suggestions_unknown: int = 0
    providers: tuple[str, ...] = field(default_factory=tuple)
    run_kind: str = "scan"
    run_status: str = "completed"
    run_summary: str | None = None

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)

    @property
    def ncm_requires_conversion(self) -> int:
        """How many skipped files are encrypted NCM containers, not audio.

        Conversion is **step 0** of the pipeline: the operator converts `.ncm`
        containers to FLAC/MP3 and scans the converted tree. Scanning the raw
        container cannot work — ``mutagen`` cannot read it and the write path
        must never try to tag an encrypted file.
        """
        return sum(
            1 for item in self.skipped if item.code == SKIP_NCM_REQUIRES_CONVERSION
        )


@runtime_checkable
class Scanner(Protocol):
    """Port: a local directory walk that yields descriptors (no writes)."""

    def scan(self, root: Path) -> Iterable[ScanItem]:
        ...


def load_object(spec: str, *, kind: str) -> Any:
    """Load ``module:attr`` (a class or callable) for the scanner/provider port."""
    if ":" not in spec:
        raise IngestError(
            f"{kind} spec {spec!r} must look like 'python.module:Attribute'"
        )
    module_name, attribute = spec.split(":", 1)
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise IngestError(f"cannot import {module_name!r} for the {kind}: {exc}") from exc
    try:
        target = getattr(module, attribute)
    except AttributeError as exc:
        raise IngestError(
            f"{module_name!r} has no attribute {attribute!r} (needed for the {kind})"
        ) from exc
    return target


def instantiate(target: Any) -> Any:
    """Instantiate a configured class, or return a ready-made object."""
    if isinstance(target, type):
        return target()
    if not callable(target):
        return target
    if hasattr(target, "suggest") or hasattr(target, "scan"):
        return target
    return target()


class MutagenScanner:
    """Bundled fallback scanner: descriptor construction only (no tag logic).

    **Stopgap.** The Phase 1 scanner is MUSI-7's deliverable; this adapter exists
    so the review/write path can be exercised end to end before that merges.
    Configure the real one with ``--scanner`` and this becomes dead code.

    Every file is attempted; unsupported or unreadable files yield a
    :class:`ScanItem` with an ``error`` rather than an exception, so a batch
    survives malformed files.
    """

    def scan(self, root: Path) -> Iterable[ScanItem]:
        root = Path(root)
        if not root.is_dir():
            raise IngestError(f"scan root is not a directory: {root}")
        for directory, subdirectories, filenames in os.walk(root):
            subdirectories[:] = sorted(
                name for name in subdirectories if not name.startswith(".")
            )
            for filename in sorted(filenames):
                if filename.startswith("."):
                    continue
                path = Path(directory) / filename
                yield self._item(path)

    def _item(self, path: Path) -> ScanItem:
        try:
            stat = path.stat()
        except OSError as exc:
            return ScanItem(path=path, error=f"cannot stat: {exc}")
        if path.suffix.lower() == ".ncm":
            # Conversion is step 0. The encrypted container is not an audio file
            # and must never be a write target; tell the operator what to do.
            return ScanItem(
                path=path,
                error=(
                    "NetEase .ncm encrypted container: convert to FLAC/MP3 "
                    "first (step 0), then scan the converted tree"
                ),
                file_size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                code=SKIP_NCM_REQUIRES_CONVERSION,
            )
        try:
            descriptor = self._descriptor(path)
        except Exception as exc:  # noqa: BLE001 - per-file isolation
            return ScanItem(
                path=path,
                error=f"{type(exc).__name__}: {exc}",
                file_size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
            )
        return ScanItem(
            path=path,
            descriptor=descriptor,
            file_size_bytes=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
        )

    @staticmethod
    def _descriptor(path: Path) -> TrackDescriptor:
        try:
            import mutagen  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise IngestError(
                "mutagen is not installed; cannot scan audio descriptors"
            ) from exc
        audio = mutagen.File(str(path), easy=True)
        if audio is None:
            raise IngestError("not a recognised audio container")
        tags = audio.tags or {}

        def first(*keys: str) -> str | None:
            for key in keys:
                try:
                    values = tags.get(key)
                except Exception:  # noqa: BLE001 - odd tag implementations
                    values = None
                if values:
                    for value in values:
                        text = str(value).strip()
                        if text:
                            return text
            return None

        date_text = first("date", "year", "originaldate")
        year = None
        if date_text:
            digits = "".join(
                character for character in date_text[:4] if character.isdigit()
            )
            if len(digits) == 4:
                year = int(digits)
        info = getattr(audio, "info", None)
        duration = getattr(info, "length", None)
        return TrackDescriptor(
            path=str(path),
            title=first("title"),
            artist=first("artist", "albumartist"),
            album=first("album"),
            genre=first("genre"),
            year=year,
            duration_seconds=float(duration) if duration is not None else None,
            format=_format_name(audio),
        )


def _format_name(audio: object) -> str | None:
    mapping = {
        "MP3": "mp3",
        # ``mutagen.File(easy=True)`` yields ``EasyMP3`` for MP3 containers, not
        # ``MP3``; without this entry the descriptor reports ``easymp3`` and the
        # write path refuses it (MUSI-15 finding 1).
        "EasyMP3": "mp3",
        "FLAC": "flac",
        "OggVorbis": "ogg",
        "OggOpus": "opus",
        "MP4": "m4a",
        "WAVE": "wav",
        "AIFF": "aiff",
    }
    return mapping.get(type(audio).__name__, type(audio).__name__.lower())


class IngestionService:
    """Runs the scanner and providers, persists tracks/suggestions, logs events."""

    def __init__(
        self,
        config: AppConfig,
        store: LibraryStore,
        taxonomy: TaxonomyService,
        events: EventLog,
        *,
        scanner: Scanner | None = None,
        providers: Sequence[tuple[str, SuggestionProvider]] = (),
        clock: Clock = utc_now_iso,
        run_id_factory=None,
        audio_pipeline: AudioPipeline | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.taxonomy = taxonomy
        self.events = events
        self.scanner = scanner or MutagenScanner()
        self.providers = tuple(providers)
        self._clock = clock
        self._run_id_factory = run_id_factory or new_run_id
        #: Injected audio path (tests / custom extractor); when None and audio
        #: is enabled, the accepted DSP floor is built lazily per scan.
        self.audio_pipeline = audio_pipeline
        self._cancel = threading.Event()

    def cancel(self) -> None:
        """Request cancellation of an in-flight scan (cooperative)."""
        self._cancel.set()

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise ScanCancelled("scan cancelled")

    def _audio_pipeline(self) -> AudioPipeline | None:
        if self.audio_pipeline is not None:
            return self.audio_pipeline
        if not self.config.audio_enabled:
            return None
        return build_audio_pipeline(
            self.config, self.taxonomy.taxonomy, cancel=self._cancel
        )

    def _providers_for(
        self, audio_pipeline: AudioPipeline | None
    ) -> tuple[tuple[str, SuggestionProvider], ...]:
        if audio_pipeline is None:
            return self.providers
        if any(name == audio_pipeline.provider_source for name, _ in self.providers):
            return self.providers
        return self.providers + (
            (audio_pipeline.provider_source, audio_pipeline.provider),
        )

    def _analyze(
        self, descriptor: TrackDescriptor, audio_pipeline: AudioPipeline
    ) -> tuple[TrackDescriptor, str | None]:
        """Populate audio features for one track; never mutates the source.

        WAV is decoded by the engine directly. MP3/FLAC/Ogg are decoded into a
        bounded temporary WAV and that WAV is removed before returning. A
        decode failure abstains (features stay ``None``) and returns a skip
        reason, so the metadata path still runs for that file.
        """
        path = Path(descriptor.path)
        if path.suffix.lower() == ".wav":
            return audio_pipeline.extractor.extract(descriptor), None
        try:
            staged = audio_pipeline.staging.decode_to_wav(path)
        except StagingCancelled:
            raise
        except StagingDecodeError as exc:
            return descriptor, f"audio decode failed: {exc}"
        try:
            staged_descriptor = replace(descriptor, path=str(staged), format="wav")
            result = audio_pipeline.extractor.extract(staged_descriptor)
            return replace(descriptor, features=result.features), None
        finally:
            audio_pipeline.staging.cleanup(staged)

    def scan(self, root: str | Path | None = None) -> ScanReport:
        # Engine import is lazy by convention: it pulls in mutagen.
        from ..engine.audio.extractor import AnalysisCancelled

        scan_root = (
            Path(root).expanduser().resolve() if root else self.config.library_root
        )
        run_id = self._run_id_factory()
        audio_pipeline = self._audio_pipeline()
        providers = self._providers_for(audio_pipeline)
        run_kind = "analyze" if audio_pipeline is not None else "scan"
        config_json: str | None = None
        summary: str | None = None
        if audio_pipeline is not None:
            config_json = json.dumps(
                audio_pipeline.analysis_config, sort_keys=True
            )
            summary = audio_pipeline.summary

        self.store.start_run(
            run_id=run_id,
            kind=run_kind,
            taxonomy_version=self.taxonomy.version,
            analysis_config_json=config_json,
            summary=summary,
        )
        indexed = 0
        skipped: list[SkippedPath] = []
        created = duplicates = unknown = 0
        try:
            for item in self.scanner.scan(scan_root):
                self._check_cancel()
                if item.descriptor is None:
                    skipped.append(
                        SkippedPath(
                            path=str(item.path),
                            reason=item.error or "unreadable",
                            code=item.code or "unreadable",
                        )
                    )
                    continue
                descriptor = item.descriptor
                if audio_pipeline is not None:
                    descriptor, audio_skip = self._analyze(descriptor, audio_pipeline)
                    if audio_skip is not None:
                        skipped.append(
                            SkippedPath(
                                path=str(descriptor.path),
                                reason=audio_skip,
                                code="audio_decode_error",
                            )
                        )
                    elif descriptor.features is not None:
                        self.events.emit(
                            analysis_event(
                                run_id=run_id,
                                taxonomy_version=self.taxonomy.version,
                                track_path=descriptor.path,
                                track_format=descriptor.format,
                                analysis_config=audio_pipeline.analysis_config,
                            )
                        )
                track_id = self.store.upsert_track(
                    descriptor,
                    file_size_bytes=item.file_size_bytes,
                    mtime_ns=item.mtime_ns,
                )
                indexed += 1
                self.store.update_run(run_id, progress_done=indexed)
                for source_name, provider in providers:
                    try:
                        suggestions = provider.suggest(descriptor)
                    except Exception as exc:  # noqa: BLE001 - per-track isolation
                        skipped.append(
                            SkippedPath(
                                path=str(descriptor.path),
                                reason=f"provider {source_name} failed: {exc}",
                                code="provider_error",
                            )
                        )
                        continue
                    for suggestion in suggestions:
                        if not isinstance(suggestion, TagSuggestion):
                            skipped.append(
                                SkippedPath(
                                    path=str(descriptor.path),
                                    reason=(
                                        f"provider {source_name} returned a non-"
                                        f"TagSuggestion: {suggestion!r}"
                                    ),
                                    code="provider_contract",
                                )
                            )
                            continue
                        try:
                            self.taxonomy.validate([suggestion.tag_id])
                        except Exception as exc:  # noqa: BLE001 - unknown tag is data
                            unknown += 1
                            skipped.append(
                                SkippedPath(
                                    path=str(descriptor.path),
                                    reason=(
                                        f"provider {source_name} suggested unknown "
                                        f"tag {suggestion.tag_id!r}: {exc}"
                                    ),
                                    code="unknown_tag",
                                )
                            )
                            continue
                        self.events.emit(
                            suggestion_event(
                                run_id=run_id,
                                taxonomy_version=self.taxonomy.version,
                                track_path=descriptor.path,
                                track_format=descriptor.format,
                                suggestion=suggestion,
                            )
                        )
                        suggestion_id = self.store.add_suggestion(
                            track_id,
                            tag_id=suggestion.tag_id,
                            confidence=suggestion.confidence,
                            source=suggestion.source,
                            evidence=suggestion.evidence,
                            taxonomy_version=self.taxonomy.version,
                            engine_run_id=run_id,
                        )
                        if suggestion_id is None:
                            duplicates += 1
                        else:
                            created += 1
        except (ScanCancelled, AnalysisCancelled, StagingCancelled):
            self.store.finish_run(run_id, status="cancelled", summary=summary)
            raise
        except KeyboardInterrupt:
            self.store.finish_run(run_id, status="cancelled", summary=summary)
            raise
        except Exception:  # noqa: BLE001 - run must be failed before re-raising
            self.store.finish_run(run_id, status="failed", summary=summary)
            raise
        self.store.update_run(run_id, progress_total=indexed)
        self.store.finish_run(run_id, status="completed", summary=summary)
        return ScanReport(
            run_id=run_id,
            root=str(scan_root),
            indexed=indexed,
            skipped=tuple(skipped),
            suggestions_new=created,
            suggestions_duplicate=duplicates,
            suggestions_unknown=unknown,
            providers=tuple(name for name, _provider in providers),
            run_kind=run_kind,
            run_status="completed",
            run_summary=summary,
        )


def new_run_id() -> str:
    stamp = utc_now_iso().replace("-", "").replace(":", "").replace(".", "")
    return f"run-{stamp}-{secrets.token_hex(3)}"


class EngineLibraryScannerAdapter:
    """Adapt the engine's ``LibraryScanner.scan_directory`` to the ``Scanner`` port.

    The engine scanner parses supported audio files and upserts tracks into the
    SQLite connection it is handed; its ``scan_directory`` returns descriptors
    without file size/mtime, which the app's ``ScanItem`` carries. This adapter
    delegates to the engine scanner and then re-reads the size/mtime of each
    descriptor's path so the application can persist the full record. It never
    re-implements parsing or classification (CONTRACTS.md §3: adapters only
    construct and delegate).
    """

    def __init__(self, connection: object) -> None:
        from ..engine import LibraryScanner  # lazy: engine pulls in mutagen

        self._scanner = LibraryScanner(connection)

    def scan(self, root: Path) -> Iterable[ScanItem]:
        result = self._scanner.scan_directory(root)
        for track in result.tracks:
            path = Path(track.path)
            size = mtime_ns = None
            try:
                stat = path.stat()
            except OSError:  # pragma: no cover - path existed when scanned
                pass
            else:
                size = stat.st_size
                mtime_ns = stat.st_mtime_ns
            yield ScanItem(
                path=path,
                descriptor=track,
                file_size_bytes=size,
                mtime_ns=mtime_ns,
            )
        for failure in result.failures:
            yield ScanItem(path=Path(failure.path), error=failure.reason)


def default_scanner(connection: object) -> Scanner:
    """The app's default scanner: the engine ``LibraryScanner`` behind an adapter."""
    return EngineLibraryScannerAdapter(connection)


def default_providers(
    taxonomy: object,
    connection: object,
    *,
    include_network: bool = True,
    network_transport: object | None = None,
) -> list[tuple[str, SuggestionProvider]]:
    """The app's default providers: engine metadata + MusicBrainz release-year.

    ``taxonomy`` is the pinned :class:`~musigtagger.contracts.Taxonomy` (the
    engine provider's constructor argument). ``include_network=False`` and/or a
    ``network_transport`` are the test and offline seam; production uses the
    engine's real MusicBrainz transport with its default pacing and retries.
    The local metadata provider is always included and is what yields the
    genre/era suggestions the default scan path must produce.
    """
    from ..engine import MetadataSuggestionProvider  # lazy: engine pulls in mutagen
    from ..engine.network import (  # lazy
        MusicBrainzReleaseYearProvider,
        ReleaseDateCache,
    )

    providers: list[tuple[str, SuggestionProvider]] = [
        ("metadata", MetadataSuggestionProvider(taxonomy)),
    ]
    if include_network:
        providers.append(
            (
                "network.musicbrainz",
                MusicBrainzReleaseYearProvider(
                    taxonomy, ReleaseDateCache(connection), network_transport
                ),
            )
        )
    return providers


def build_scanner(config: AppConfig, connection: object | None = None) -> Any:
    if config.scanner_spec:
        return instantiate(load_object(config.scanner_spec, kind="scanner"))
    if connection is None:
        return MutagenScanner()
    return default_scanner(connection)


def _provider_taxonomy(config: AppConfig, taxonomy: TaxonomyService):
    """Return the taxonomy to hand to the pinned metadata/network providers.

    The engine metadata provider pins ``PINNED_TAXONOMY_VERSION == "1.0.0"``
    (its frozen vocabulary) and calls ``require_version``. When the library is
    explicitly re-pinned to 1.1.0 for the opt-in audio path, those providers
    still receive the 1.0.0 document (identical tag-id set; 1.1.0 is an
    additive availability release), so they never see a version they did not
    agree to. The app-level review/validation still uses the library's pinned
    1.1.0 taxonomy.
    """
    if taxonomy.version == MIN_AUDIO_TAXONOMY_VERSION:
        from ..contracts import TaxonomyLoader  # lazy: engine-adjacent import

        return TaxonomyLoader.load(config.taxonomy_dir, version="1.0.0")
    return taxonomy.taxonomy


def build_providers(
    config: AppConfig,
    taxonomy: TaxonomyService | None = None,
    connection: object | None = None,
) -> list[tuple[str, SuggestionProvider]]:
    if config.provider_spec:
        specs = [part for part in config.provider_spec.split(",") if part.strip()]
        providers: list[tuple[str, SuggestionProvider]] = []
        for spec in specs:
            spec = spec.strip()
            name = spec.split(":", 1)[-1]
            provider = instantiate(load_object(spec, kind="provider"))
            if not hasattr(provider, "suggest"):
                raise IngestError(f"configured provider {spec!r} has no suggest() method")
            providers.append((name, provider))
        return providers
    if taxonomy is None or connection is None:
        return []
    return default_providers(
        _provider_taxonomy(config, taxonomy),
        connection,
        include_network=config.network_enabled,
    )
