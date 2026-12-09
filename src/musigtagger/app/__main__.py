"""Command line entry point: ``python -m musigtagger.app <command>``.

Commands mirror what the web UI does, so the whole workflow is scriptable and
the safety path can be exercised without a browser:

``serve``        — start the local review app (default 127.0.0.1:8765)
``scan``         — scan the library and persist suggestions (``--audio`` opts in)
``status``       — counts of tracks, review states, batches, pin/audio state
``convert``      — convert .ncm containers into a persistent MP3/FLAC tree
``review list``  — paginated review queue (one row per suggestion)
``review show``  — full record for one suggestion
``review accept``/``reject``/``edit`` — single or batch review transitions
``apply``        — apply every accepted/edited suggestion (or selected tracks)
``retry``        — retry the remaining tracks of a failed apply batch
``undo``         — undo an apply batch, restoring the exact prior bytes
``history``      — show write batches and the event log tail
``taxonomy status``/``upgrade`` — inspect the pin and re-pin to 1.1.0 (audio)
``runs``         — list analysis runs and the configuration that produced them

Human-readable output is the default. ``--json`` (available on the top-level
parser and every command) emits a single JSON object to stdout with a stable
``schema_version`` and ``command`` field for automation. Errors go to stderr —
as JSON ``{"schema_version": 1, "error": {"code": ..., "message": ...}}`` when
``--json`` is active — and exit with a nonzero status.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .audio import AudioConfigError
from .backup import BackupError
from .config import AppConfig, ProtectedPathError
from .events import taxonomy_repin_event
from .factory import AppContext, build_context
from .ingest import IngestError, ScanCancelled
from .review import ReviewError
from .staging import (
    AudioStagingError,
    FfmpegUnavailableError,
    StagingCancelled,
    StagingDecodeError,
)
from .store import REVIEW_STATES, StoreError, TaxonomyRepinError
from .taxonomy_service import (
    PHASE2_TAXONOMY_VERSION,
    SUPPORTED_TAXONOMY_VERSIONS,
    assert_repin_safe,
    phase2_available_facets,
)
from .writer import NothingToApplyError, WriteError
from ..contracts import (
    TaxonomyLoader,
    TaxonomyVersionMismatch,
    UnknownTagError,
)

DEFAULT_PORT = 8765

#: Fields of a suggestion exposed by ``review list`` (the Lead Architect's
#: automation contract). ``review show`` returns these plus timestamps.
LIST_FIELDS = (
    "id",
    "track_id",
    "track_path",
    "facet",
    "tag_id",
    "tag_label",
    "final_tag_id",
    "final_tag_label",
    "confidence",
    "source",
    "evidence",
    "taxonomy_version",
    "engine_run_id",
    "status",
)


class UsageError(Exception):
    """A command-line argument is invalid (exit status 2)."""


def _common_options(parser: argparse.ArgumentParser) -> None:
    # SUPPRESS keeps a value given before the subcommand from being overwritten
    # by the subparser's defaults.
    parser.add_argument(
        "--library-root", default=argparse.SUPPRESS, help="library directory to scan"
    )
    parser.add_argument(
        "--db", dest="database_path", default=argparse.SUPPRESS, help="SQLite index path"
    )
    parser.add_argument(
        "--backup-dir", dest="backup_root", default=argparse.SUPPRESS, help="backup root"
    )
    parser.add_argument(
        "--events", dest="events_path", default=argparse.SUPPRESS, help="JSONL event log"
    )
    parser.add_argument(
        "--taxonomy-dir", default=argparse.SUPPRESS, help="taxonomy data directory"
    )
    parser.add_argument(
        "--taxonomy-version",
        default=argparse.SUPPRESS,
        help="pinned taxonomy version (default 1.0.0)",
    )
    parser.add_argument(
        "--provider",
        dest="provider_spec",
        default=argparse.SUPPRESS,
        help="suggestion provider as 'module:Attribute' (comma-separate for several)",
    )
    parser.add_argument(
        "--scanner",
        dest="scanner_spec",
        default=argparse.SUPPRESS,
        help="scanner as 'module:Attribute' (default: the engine library scanner)",
    )
    parser.add_argument(
        "--no-network",
        dest="no_network",
        action="store_true",
        default=argparse.SUPPRESS,
        help="disable the MusicBrainz release-date provider (local metadata only)",
    )
    parser.add_argument(
        "--ncm-converter",
        dest="ncm_converter_spec",
        default=argparse.SUPPRESS,
        help=(
            "NCM decoder as 'module:Attribute' for the convert command "
            "(default: the MUSI-12 musigtagger.ncm module adapter)"
        ),
    )
    parser.add_argument(
        "--protect",
        dest="protected_roots",
        action="append",
        default=argparse.SUPPRESS,
        help="read-only source root that must never be written (repeatable)",
    )
    parser.add_argument(
        "--language", default=argparse.SUPPRESS, help="label language (e.g. en, zh)"
    )
    parser.add_argument(
        "--page-size", type=int, default=argparse.SUPPRESS, help="review UI page size"
    )
    parser.add_argument(
        "--audio",
        dest="audio_enabled",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "opt-in local DSP audio scan (WAV/MP3/FLAC/Ogg); requires the library "
            "to be re-pinned to taxonomy 1.1.0 first"
        ),
    )
    parser.add_argument(
        "--feature-extractor",
        dest="feature_extractor_spec",
        default=argparse.SUPPRESS,
        help="audio feature extractor as 'module:Attribute' (default: engine DSP floor)",
    )
    parser.add_argument(
        "--models-root",
        default=argparse.SUPPRESS,
        help="verified model weights root (the DSP floor loads no weights)",
    )
    parser.add_argument(
        "--ffmpeg",
        dest="ffmpeg_path",
        default=argparse.SUPPRESS,
        help="ffmpeg binary path used for MP3/FLAC/Ogg WAV staging",
    )
    parser.add_argument(
        "--audio-device",
        default=argparse.SUPPRESS,
        help="runtime device for the future model chain (DSP floor runs on CPU)",
    )
    parser.add_argument(
        "--staging-root",
        default=argparse.SUPPRESS,
        help="temporary WAV staging root (default: system temp)",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit one JSON object to stdout instead of human-readable text",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="musigtagger-app",
        description="Music Tagger Phase 1 review app and safe tag-write path",
    )
    _common_options(parser)
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="start the local review web app")
    _common_options(serve)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)

    scan = subparsers.add_parser("scan", help="scan a library and record suggestions")
    _common_options(scan)
    scan.add_argument("--root", default=None, help="directory to scan (default library root)")

    status = subparsers.add_parser("status", help="show index and review counts")
    _common_options(status)

    convert = subparsers.add_parser(
        "convert", help="convert .ncm containers into a persistent MP3/FLAC tree"
    )
    _common_options(convert)
    convert.add_argument(
        "--source",
        default=None,
        help="directory containing .ncm files (default: library root)",
    )
    convert.add_argument(
        "--output",
        required=True,
        help="persistent output directory; must be outside the source tree",
    )
    convert.add_argument(
        "--force", action="store_true", help="overwrite already-converted files"
    )
    convert.add_argument(
        "--limit", type=int, default=None, help="convert at most N files (sample run)"
    )

    _add_review_commands(subparsers)

    apply_cmd = subparsers.add_parser("apply", help="apply reviewed tags")
    _common_options(apply_cmd)
    apply_cmd.add_argument(
        "--track-id", action="append", type=int, default=None, help="limit to a track id"
    )
    apply_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="preview what apply would write without touching any file",
    )
    apply_cmd.add_argument("--note", default=None, help="free-form note for the batch")

    retry = subparsers.add_parser("retry", help="retry a failed apply batch")
    _common_options(retry)
    retry.add_argument("--batch", type=int, required=True)

    undo = subparsers.add_parser("undo", help="undo an apply batch")
    _common_options(undo)
    undo.add_argument("--batch", type=int, required=True)

    history = subparsers.add_parser("history", help="show batches and event log")
    _common_options(history)
    history.add_argument("--limit", type=int, default=20)
    history.add_argument(
        "--run", dest="run_id", default=None, help="show one analysis run's full record"
    )

    taxonomy_cmd = subparsers.add_parser(
        "taxonomy", help="inspect and re-pin the library taxonomy"
    )
    _common_options(taxonomy_cmd)
    taxonomy_sub = taxonomy_cmd.add_subparsers(dest="taxonomy_command", required=True)

    tax_status = taxonomy_sub.add_parser(
        "status", help="show the pinned version and what is available on disk"
    )
    _common_options(tax_status)

    tax_upgrade = taxonomy_sub.add_parser(
        "upgrade",
        help="re-pin to a newer taxonomy version (forward PATCH/MINOR only)",
    )
    _common_options(tax_upgrade)
    tax_upgrade.add_argument("--to", required=True, help="target version, e.g. 1.1.0")

    runs_cmd = subparsers.add_parser(
        "runs", help="list analysis/scan runs and their configuration"
    )
    _common_options(runs_cmd)
    runs_cmd.add_argument("--limit", type=int, default=50)

    return parser


def _add_review_commands(subparsers: argparse._SubParsersAction) -> None:
    review = subparsers.add_parser(
        "review", help="review the suggestion queue (list/show/accept/edit/reject)"
    )
    _common_options(review)
    review_sub = review.add_subparsers(dest="review_command", required=True)

    list_cmd = review_sub.add_parser("list", help="list the review queue")
    _common_options(list_cmd)
    list_cmd.add_argument(
        "--status",
        default="suggested",
        choices=(*REVIEW_STATES, "all"),
        help="filter by review state (default: suggested)",
    )
    list_cmd.add_argument("--facet", default=None, help="filter by facet id")
    list_cmd.add_argument(
        "--min-confidence",
        type=float,
        default=None,
        help="only show suggestions at or above this confidence",
    )
    list_cmd.add_argument(
        "--query",
        default=None,
        help="case-insensitive search across track path/title/artist/album",
    )
    list_cmd.add_argument("--limit", type=int, default=None, help="page size")
    list_cmd.add_argument("--offset", type=int, default=None, help="page offset (0-based)")

    show_cmd = review_sub.add_parser("show", help="show one suggestion's full record")
    _common_options(show_cmd)
    show_cmd.add_argument("id", type=int, help="numeric suggestion id")

    accept_cmd = review_sub.add_parser(
        "accept", help="accept suggestion(s), a track, or the filtered queue"
    )
    _common_options(accept_cmd)
    accept_cmd.add_argument("ids", nargs="*", type=int, help="suggestion ids to accept")
    accept_cmd.add_argument(
        "--track", action="append", type=int, default=None, help="accept a whole track"
    )
    accept_cmd.add_argument(
        "--all", action="store_true", help="accept every matching suggested record"
    )
    accept_cmd.add_argument("--facet", default=None, help="batch filter (with --all)")
    accept_cmd.add_argument(
        "--min-confidence", type=float, default=None, help="batch filter (with --all)"
    )
    accept_cmd.add_argument("--query", default=None, help="batch filter (with --all)")
    accept_cmd.add_argument("--reason", default=None, help="reviewer note")

    reject_cmd = review_sub.add_parser(
        "reject", help="reject suggestion(s), a track, or the filtered queue"
    )
    _common_options(reject_cmd)
    reject_cmd.add_argument("ids", nargs="*", type=int, help="suggestion ids to reject")
    reject_cmd.add_argument(
        "--track", action="append", type=int, default=None, help="reject a whole track"
    )
    reject_cmd.add_argument(
        "--all", action="store_true", help="reject every matching suggested record"
    )
    reject_cmd.add_argument("--facet", default=None, help="batch filter (with --all)")
    reject_cmd.add_argument(
        "--min-confidence", type=float, default=None, help="batch filter (with --all)"
    )
    reject_cmd.add_argument("--query", default=None, help="batch filter (with --all)")
    reject_cmd.add_argument("--reason", default=None, help="reviewer note")

    edit_cmd = review_sub.add_parser(
        "edit", help="replace a suggestion with another tag in the same facet"
    )
    _common_options(edit_cmd)
    edit_cmd.add_argument("id", type=int, help="numeric suggestion id")
    edit_cmd.add_argument(
        "--tag-id", dest="tag_id", required=True, help="replacement tag id in the same facet"
    )
    edit_cmd.add_argument("--reason", default=None, help="reviewer note")


def _args_to_mapping(args: argparse.Namespace) -> dict[str, object]:
    values: dict[str, object] = {}
    for name in (
        "library_root",
        "database_path",
        "backup_root",
        "events_path",
        "taxonomy_dir",
        "taxonomy_version",
        "provider_spec",
        "scanner_spec",
        "ncm_converter_spec",
        "language",
        "feature_extractor_spec",
        "ffmpeg_path",
        "audio_device",
        "models_root",
        "staging_root",
    ):
        value = getattr(args, name, None)
        if value is not None:
            values[name] = value
    if getattr(args, "no_network", False):
        values["network_enabled"] = False
    if getattr(args, "audio_enabled", False):
        values["audio_enabled"] = True
    if getattr(args, "page_size", None) is not None:
        values["page_size"] = args.page_size
    protected = getattr(args, "protected_roots", None)
    if protected is not None:
        values["protected_roots"] = protected
    return values


def build_config(args: argparse.Namespace) -> AppConfig:
    return AppConfig.from_mapping(_args_to_mapping(args), base=Path.cwd())


def _json_requested(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json_output", False))


def _emit_json(payload: dict[str, object]) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")


def _report_error(exc: Exception, *, code: str, json_mode: bool) -> None:
    if json_mode:
        json.dump(
            {"schema_version": 1, "error": {"code": code, "message": str(exc)}},
            sys.stderr,
            ensure_ascii=False,
        )
        sys.stderr.write("\n")
    else:
        print(f"error: {exc}", file=sys.stderr)


def _error_code(exc: Exception) -> str:
    if isinstance(exc, UsageError):
        return "usage"
    if isinstance(exc, ReviewError):
        return "invalid_review"
    if isinstance(exc, NothingToApplyError):
        return "nothing_to_apply"
    if isinstance(exc, ProtectedPathError):
        return "protected_path"
    if isinstance(exc, BackupError):
        return "backup"
    if isinstance(exc, IngestError):
        return "ingest"
    if isinstance(exc, StoreError):
        return "store"
    if isinstance(exc, UnknownTagError):
        return "unknown_tag"
    if isinstance(exc, AudioConfigError):
        return "audio"
    if isinstance(exc, FfmpegUnavailableError):
        return "ffmpeg_unavailable"
    if isinstance(exc, StagingDecodeError):
        return "audio_decode"
    if isinstance(exc, (StagingCancelled, ScanCancelled)):
        return "cancelled"
    if isinstance(exc, AudioStagingError):
        return "audio"
    if isinstance(exc, TaxonomyVersionMismatch):
        return "taxonomy"
    return "write"


# -- rendering helpers ---------------------------------------------------


def _row_value(row, key: str, default=None):
    """sqlite3.Row has no ``.get``; read a key that may be absent from a join."""
    return row[key] if key in row.keys() else default


def _tag_label(taxonomy, tag_id: str) -> str:
    try:
        return taxonomy.label(tag_id)
    except Exception:  # noqa: BLE001 - fall back to the id, never fabricate
        return tag_id


def _track_identity(row) -> str:
    parts = [
        part
        for part in (_row_value(row, "track_artist"), _row_value(row, "track_title"))
        if part
    ]
    return " — ".join(str(part) for part in parts)


def _suggestion_record(taxonomy, row) -> dict[str, object]:
    tag_id = str(row["tag_id"])
    final = row["final_tag_id"]
    return {
        "id": int(row["id"]),
        "track_id": int(row["track_id"]),
        "track_path": row["track_path"],
        "track_title": _row_value(row, "track_title"),
        "track_artist": _row_value(row, "track_artist"),
        "track_album": _row_value(row, "track_album"),
        "facet": tag_id.split(".", 1)[0],
        "tag_id": tag_id,
        "tag_label": _tag_label(taxonomy, tag_id),
        "final_tag_id": str(final) if final else None,
        "final_tag_label": _tag_label(taxonomy, str(final)) if final else None,
        "confidence": float(row["confidence"]),
        "source": str(row["source"]),
        "evidence": str(row["evidence"]),
        "taxonomy_version": str(row["taxonomy_version"]),
        "engine_run_id": row["engine_run_id"],
        "status": str(row["status"]),
        "reviewed_at": row["reviewed_at"],
        "applied_at": row["applied_at"],
        "created_at": row["created_at"],
    }


def _list_record(record: dict[str, object]) -> dict[str, object]:
    return {field: record.get(field) for field in LIST_FIELDS}


def _batch_record(row) -> dict[str, object]:
    return {
        "id": int(row["id"]),
        "kind": row["kind"],
        "status": row["status"],
        "taxonomy_version": row["taxonomy_version"],
        "backup_dir": row["backup_dir"],
        "track_count": int(row["track_count"]),
        "note": row["note"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }


def _run_record(row) -> dict[str, object]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "status": row["status"],
        "taxonomy_version": row["taxonomy_version"],
        "analysis_config": (
            json.loads(row["analysis_config_json"])
            if row["analysis_config_json"]
            else None
        ),
        "summary": row["summary"],
        "progress_done": int(row["progress_done"]),
        "progress_total": int(row["progress_total"]),
        "started_at": row["started_at"],
        "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
    }


def _batch_payload(command: str, result) -> dict[str, object]:
    return {
        "schema_version": 1,
        "command": command,
        "batch_id": result.batch_id,
        "kind": result.kind,
        "status": result.status,
        "track_count": result.track_count,
        "succeeded": result.succeeded,
        "failed": len(result.failures),
        "outcomes": [
            {
                "track_id": outcome.track_id,
                "path": outcome.path,
                "ok": outcome.ok,
                "error": outcome.error,
            }
            for outcome in result.outcomes
        ],
    }


def _print_suggestion_human(record: dict[str, object]) -> None:
    final = record["final_tag_id"]
    print(f"suggestion {record['id']}  [{record['status']}]")
    print(f"  track: {record['track_id']}  {record['track_path']}")
    print(f"  facet: {record['facet']}")
    print(f"  tag: {record['tag_id']}  {record['tag_label']!r}")
    if final:
        print(f"  final tag: {final}  {record['final_tag_label']!r}")
    else:
        print("  final tag: —")
    print(f"  confidence: {record['confidence']:.2f}")
    print(f"  source: {record['source']}")
    print(f"  evidence: {record['evidence']}")
    print(f"  taxonomy version: {record['taxonomy_version']}")
    if record["engine_run_id"]:
        print(f"  engine run: {record['engine_run_id']}")
    print(
        f"  created: {record['created_at']}  reviewed: {record['reviewed_at'] or '—'}  "
        f"applied: {record['applied_at'] or '—'}"
    )


def _validate_facet(taxonomy, facet: str | None) -> None:
    if facet and not taxonomy.taxonomy.has_facet(facet):
        raise UsageError(
            f"unknown facet {facet!r}; available: {', '.join(taxonomy.taxonomy.facet_ids)}"
        )


def _validate_confidence(value: float | None) -> None:
    if value is not None and not (0.0 <= value <= 1.0):
        raise UsageError(f"--min-confidence must be between 0 and 1, got {value}")


# -- review commands -----------------------------------------------------


def _review_list(context: AppContext, config: AppConfig, args) -> int:
    taxonomy = context.taxonomy
    _validate_facet(taxonomy, args.facet)
    _validate_confidence(args.min_confidence)
    if args.limit is not None and args.limit < 1:
        raise UsageError("--limit must be >= 1")
    if args.offset is not None and args.offset < 0:
        raise UsageError("--offset must be >= 0")
    limit = args.limit if args.limit is not None else config.page_size
    offset = args.offset or 0
    statuses = REVIEW_STATES if args.status == "all" else (args.status,)
    rows, total = context.store.queue_suggestions(
        statuses=statuses,
        facet=args.facet,
        min_confidence=args.min_confidence,
        query=args.query,
        limit=limit,
        offset=offset,
    )
    records = [_suggestion_record(taxonomy, row) for row in rows]
    if _json_requested(args):
        _emit_json(
            {
                "schema_version": 1,
                "command": "review list",
                "total": total,
                "limit": limit,
                "offset": offset,
                "suggestions": [_list_record(record) for record in records],
            }
        )
        return 0
    if not rows:
        print("no suggestions match the filters")
        return 0
    for row, record in zip(rows, records):
        identity = _track_identity(row)
        print(
            f"suggestion {record['id']}  [{record['status']}]  {record['tag_id']}  "
            f"{record['tag_label']!r}  conf={record['confidence']:.2f}  "
            f"source={record['source']}"
        )
        suffix = f"  ({identity})" if identity else ""
        print(f"    {record['track_path']}{suffix}")
    print(f"-- {len(rows)} suggestion(s) shown; {total} total")
    return 0


def _review_show(context: AppContext, config: AppConfig, args) -> int:
    row = context.store.get_suggestion_with_track(args.id)
    if row is None:
        raise ReviewError(f"suggestion {args.id} does not exist")
    record = _suggestion_record(context.taxonomy, row)
    if _json_requested(args):
        _emit_json({"schema_version": 1, "command": "review show", "suggestion": record})
        return 0
    _print_suggestion_human(record)
    return 0


def _review_accept(context: AppContext, config: AppConfig, args) -> int:
    return _review_transition(context, config, args, action="accept")


def _review_reject(context: AppContext, config: AppConfig, args) -> int:
    return _review_transition(context, config, args, action="reject")


def _review_transition(
    context: AppContext, config: AppConfig, args, *, action: str
) -> int:
    review = context.review

    if args.ids:
        changed: list[dict[str, object]] = []
        for suggestion_id in args.ids:
            before = context.store.get_suggestion(suggestion_id)
            if before is None:
                raise ReviewError(f"suggestion {suggestion_id} does not exist")
            if action == "accept":
                updated = review.accept(suggestion_id, reason=args.reason)
            else:
                updated = review.reject(suggestion_id, reason=args.reason)
            changed.append(
                {
                    "id": int(updated["id"]),
                    "status": str(updated["status"]),
                    "final_tag_id": updated["final_tag_id"],
                    "transition": {
                        "from": str(before["status"]),
                        "to": str(updated["status"]),
                    },
                }
            )
        if _json_requested(args):
            if len(changed) == 1:
                one = changed[0]
                _emit_json(
                    {
                        "schema_version": 1,
                        "command": f"review {action}",
                        "suggestion": {
                            "id": one["id"],
                            "status": one["status"],
                            "final_tag_id": one["final_tag_id"],
                        },
                        "transition": one["transition"],
                    }
                )
            else:
                _emit_json(
                    {
                        "schema_version": 1,
                        "command": f"review {action}",
                        "changed": len(changed),
                        "suggestions": [
                            {
                                "id": item["id"],
                                "status": item["status"],
                                "final_tag_id": item["final_tag_id"],
                            }
                            for item in changed
                        ],
                    }
                )
        else:
            verb = "accepted" if action == "accept" else "rejected"
            if len(changed) == 1:
                one = changed[0]
                print(f"{verb} suggestion {one['id']}: {one['final_tag_id'] or '—'}")
            else:
                print(f"{verb} {len(changed)} suggestion(s)")
        return 0

    if args.track is not None or args.all:
        if args.track is not None and args.all:
            raise UsageError("use only one of --track or --all")
        if args.track is not None:
            track_ids = list(args.track)
            selection: dict[str, object] = {"kind": "track", "track_ids": track_ids}
            if action == "accept":
                changed = review.batch_accept(track_ids=track_ids, reason=args.reason)
            else:
                changed = review.batch_reject(track_ids=track_ids, reason=args.reason)
        else:
            _validate_facet(context.taxonomy, args.facet)
            _validate_confidence(args.min_confidence)
            rows, _total = context.store.queue_suggestions(
                statuses=("suggested",),
                facet=args.facet,
                min_confidence=args.min_confidence,
                query=args.query,
            )
            suggestion_ids = [int(row["id"]) for row in rows]
            if not suggestion_ids:
                raise ReviewError("no suggestions match that batch selection")
            selection = {
                "kind": "all",
                "facet": args.facet,
                "min_confidence": args.min_confidence,
                "query": args.query,
            }
            if action == "accept":
                changed = review.batch_accept(suggestion_ids=suggestion_ids, reason=args.reason)
            else:
                changed = review.batch_reject(suggestion_ids=suggestion_ids, reason=args.reason)
        to_status = "accepted" if action == "accept" else "rejected"
        if _json_requested(args):
            _emit_json(
                {
                    "schema_version": 1,
                    "command": f"review {action}",
                    "changed": changed,
                    "transition": {"from": "suggested", "to": to_status},
                    "selection": selection,
                }
            )
        else:
            verb = "accepted" if action == "accept" else "rejected"
            print(f"{verb} {changed} suggestion(s) ({selection['kind']} selection)")
        return 0

    raise UsageError(f"review {action} needs a suggestion id, --track <id>, or --all")


def _review_edit(context: AppContext, config: AppConfig, args) -> int:
    before = context.store.get_suggestion(args.id)
    if before is None:
        raise ReviewError(f"suggestion {args.id} does not exist")
    updated = context.review.edit(args.id, args.tag_id, reason=args.reason)
    suggestion = {
        "id": int(updated["id"]),
        "status": str(updated["status"]),
        "final_tag_id": str(updated["final_tag_id"]),
    }
    transition = {"from": str(before["status"]), "to": str(updated["status"])}
    if _json_requested(args):
        _emit_json(
            {
                "schema_version": 1,
                "command": "review edit",
                "suggestion": suggestion,
                "transition": transition,
            }
        )
    else:
        print(
            f"edited suggestion {suggestion['id']}: "
            f"{before['tag_id']} -> {suggestion['final_tag_id']}"
        )
    return 0


# -- application commands ------------------------------------------------


def _cmd_scan(context: AppContext, config: AppConfig, args) -> int:
    report = context.ingestion.scan(args.root)
    payload = {
        "schema_version": 1,
        "command": "scan",
        "run_id": report.run_id,
        "root": report.root,
        "indexed": report.indexed,
        "skipped": [
            {"path": item.path, "reason": item.reason, "code": item.code}
            for item in report.skipped
        ],
        "suggestions_new": report.suggestions_new,
        "suggestions_duplicate": report.suggestions_duplicate,
        "suggestions_unknown": report.suggestions_unknown,
        "providers": list(report.providers),
        "run_kind": report.run_kind,
        "run_status": report.run_status,
        "run_summary": report.run_summary,
    }
    if _json_requested(args):
        _emit_json(payload)
        return 0
    if report.run_kind == "analyze":
        print(f"scan (audio) {report.root}: {report.indexed} indexed, ")
    else:
        print(
            f"scan {report.root}: {report.indexed} indexed, "
        )
    print(
        f"  {report.skipped_count} skipped, "
        f"{report.suggestions_new} new suggestion(s), "
        f"{report.suggestions_duplicate} duplicate(s)"
    )
    if report.run_summary:
        print(f"  {report.run_summary}")
    if not report.providers:
        print(
            "warning: no --provider configured, so no suggestions were "
            "produced; the review queue will be empty",
            file=sys.stderr,
        )
    if report.ncm_requires_conversion:
        print(
            f"note: {report.ncm_requires_conversion} .ncm file(s) were "
            "skipped — conversion is step 0. Run "
            "'python -m musigtagger.app convert --source <dir> "
            "--output <persistent dir>' first, then scan that output with "
            "--library-root. The app never tags an encrypted .ncm.",
            file=sys.stderr,
        )
    for skipped in report.skipped[:20]:
        print(f"  skipped {skipped.path}: {skipped.reason}")
    if len(report.skipped) > 20:
        print(f"  ... {len(report.skipped) - 20} more skipped")
    return 0


def _cmd_status(context: AppContext, config: AppConfig, args) -> int:
    counts = context.store.review_counts()
    totals = context.store.counts()
    recent_runs = context.store.list_runs(limit=1)
    payload = {
        "schema_version": 1,
        "command": "status",
        "tracks": totals["tracks"],
        "suggested": counts["suggested"],
        "accepted": counts["accepted"],
        "edited": counts["edited"],
        "rejected": counts["rejected"],
        "applied": counts["applied"],
        "batches": totals["batches"],
        "taxonomy_version": context.taxonomy.version,
        "audio_enabled": config.audio_enabled,
        "last_run_id": recent_runs[0]["id"] if recent_runs else None,
    }
    if _json_requested(args):
        _emit_json(payload)
        return 0
    print(f"tracks: {totals['tracks']}")
    for state in ("suggested", "accepted", "edited", "rejected", "applied"):
        print(f"{state}: {counts[state]}")
    print(f"batches: {totals['batches']}")
    print(f"taxonomy: {context.taxonomy.version}")
    print(f"audio: {'enabled' if config.audio_enabled else 'disabled (metadata-only default)'}")
    return 0


def _cmd_apply(context: AppContext, config: AppConfig, args) -> int:
    if args.dry_run:
        preview = context.writer.preview(track_ids=args.track_id)
        tracks = [
            {
                "track_id": track.track_id,
                "path": track.path,
                "format": track.format,
                "tags": [
                    {"facet": tag.facet, "tag_id": tag.tag_id, "label": tag.label}
                    for tag in track.tags
                ],
                "error": track.error,
            }
            for track in preview.tracks
        ]
        problems = [
            {"track_id": track.track_id, "path": track.path, "error": track.error}
            for track in preview.problems
        ]
        if _json_requested(args):
            _emit_json(
                {
                    "schema_version": 1,
                    "command": "apply",
                    "dry_run": True,
                    "track_count": preview.track_count,
                    "tag_count": preview.tag_count,
                    "tracks": tracks,
                    "problems": problems,
                }
            )
            return 0 if not problems else 1
        for track in preview.tracks:
            if track.error:
                print(f"would fail  {track.path}: {track.error}")
            else:
                labels = ", ".join(
                    f"{tag.tag_id} ({tag.label})" for tag in track.tags
                )
                print(f"would write  {track.path}  [{track.format or '?'}]  {labels}")
        print(
            f"-- dry run: {preview.tag_count} tag(s) across "
            f"{preview.track_count} track(s); no files written"
        )
        if problems:
            print(f"-- {len(problems)} track(s) would fail", file=sys.stderr)
            return 1
        return 0

    result = context.writer.apply(track_ids=args.track_id, note=args.note)
    if _json_requested(args):
        _emit_json(_batch_payload("apply", result))
        return 0 if result.status == "completed" else 1
    print(
        f"batch {result.batch_id} {result.status}: "
        f"{result.succeeded}/{result.track_count} track(s) written"
    )
    for outcome in result.outcomes:
        if not outcome.ok:
            print(f"  failed {outcome.path}: {outcome.error}")
    return 0 if result.status == "completed" else 1


def _cmd_retry(context: AppContext, config: AppConfig, args) -> int:
    result = context.writer.retry(args.batch)
    if _json_requested(args):
        _emit_json(_batch_payload("retry", result))
        return 0 if result.status == "completed" else 1
    print(
        f"batch {result.batch_id} {result.status}: "
        f"{result.succeeded}/{result.track_count} track(s) written"
    )
    for outcome in result.outcomes:
        if not outcome.ok:
            print(f"  failed {outcome.path}: {outcome.error}")
    return 0 if result.status == "completed" else 1


def _cmd_undo(context: AppContext, config: AppConfig, args) -> int:
    result = context.writer.undo(args.batch)
    if _json_requested(args):
        _emit_json(_batch_payload("undo", result))
        return 0 if result.status == "completed" else 1
    print(
        f"undo batch {result.batch_id} {result.status}: "
        f"{result.succeeded}/{result.track_count} track(s) restored"
    )
    for outcome in result.outcomes:
        if not outcome.ok:
            print(f"  failed {outcome.path}: {outcome.error}")
    return 0 if result.status == "completed" else 1


def _cmd_history(context: AppContext, config: AppConfig, args) -> int:
    from .events import read_events

    if args.run_id is not None:
        run = context.store.get_run(args.run_id)
        if run is None:
            raise StoreError(f"run {args.run_id!r} does not exist")
        if _json_requested(args):
            _emit_json(
                {"schema_version": 1, "command": "history", "run": _run_record(run)}
            )
            return 0
        record = _run_record(run)
        print(f"run {record['id']}  [{record['kind']}]  {record['status']}")
        print(f"  taxonomy version: {record['taxonomy_version']}")
        print(f"  progress: {record['progress_done']}/{record['progress_total']}")
        print(f"  started: {record['started_at']}  finished: {record['finished_at'] or '—'}")
        if record["summary"]:
            print(f"  {record['summary']}")
        if record["analysis_config"]:
            print("  analysis_config:")
            print(json.dumps(record["analysis_config"], indent=2, ensure_ascii=False))
        return 0

    batches = context.store.list_batches(limit=args.limit)
    events = read_events(config.events_path, limit=args.limit)
    if _json_requested(args):
        _emit_json(
            {
                "schema_version": 1,
                "command": "history",
                "batches": [_batch_record(batch) for batch in batches],
                "events": events,
            }
        )
        return 0
    for batch in batches:
        print(
            f"batch {batch['id']}: {batch['kind']} {batch['status']} "
            f"{batch['track_count']} track(s) at {batch['created_at']}"
        )
    print("\nevents (tail):")
    for event in events:
        print(
            f"  {event.get('occurred_at', '')} {event.get('event', '')} "
            f"{event.get('track_path') or (event.get('track') or {}).get('path', '')}"
        )
    return 0


def _cmd_runs(context: AppContext, config: AppConfig, args) -> int:
    rows = context.store.list_runs(limit=args.limit)
    if _json_requested(args):
        _emit_json(
            {
                "schema_version": 1,
                "command": "runs",
                "runs": [_run_record(row) for row in rows],
            }
        )
        return 0
    if not rows:
        print("no analysis runs recorded yet")
        return 0
    for row in rows:
        record = _run_record(row)
        print(
            f"run {record['id']}  [{record['kind']}]  {record['status']}  "
            f"taxonomy={record['taxonomy_version']}  "
            f"{record['progress_done']}/{record['progress_total']} indexed"
        )
        if record["summary"]:
            print(f"  {record['summary']}")
    return 0


def _cmd_taxonomy_status(context: AppContext, config: AppConfig, args) -> int:
    available = TaxonomyLoader.available_versions(config.taxonomy_dir)
    pinned = context.taxonomy.version
    phase2_facets: tuple[str, ...] = ()
    if PHASE2_TAXONOMY_VERSION in available:
        try:
            phase2_facets = phase2_available_facets(
                config.taxonomy_dir, PHASE2_TAXONOMY_VERSION
            )
        except TaxonomyVersionMismatch:
            phase2_facets = ()
    recent_pins = [dict(row) for row in context.store.list_taxonomy_pins(limit=10)]
    if _json_requested(args):
        _emit_json(
            {
                "schema_version": 1,
                "command": "taxonomy status",
                "pinned_version": pinned,
                "available_versions": list(available),
                "supported_versions": list(SUPPORTED_TAXONOMY_VERSIONS),
                "phase2_available_facets": list(phase2_facets),
                "recent_pins": recent_pins,
            }
        )
        return 0
    print(f"pinned taxonomy version: {pinned}")
    print("available on disk:")
    for version in available:
        marker = "  <— pinned" if version == pinned else ""
        print(f"  {version}{marker}")
    print(f"supported by this application: {', '.join(SUPPORTED_TAXONOMY_VERSIONS)}")
    if phase2_facets:
        print(
            f"phase2_available facets (audio-capable, taxonomy {PHASE2_TAXONOMY_VERSION}): "
            f"{', '.join(phase2_facets)}"
        )
    return 0


def _cmd_taxonomy_upgrade(context: AppContext, config: AppConfig, args) -> int:
    from_version = context.taxonomy.version
    to_version = args.to
    if to_version not in SUPPORTED_TAXONOMY_VERSIONS:
        raise UsageError(
            f"unsupported target version {to_version!r}; supported: "
            f"{', '.join(SUPPORTED_TAXONOMY_VERSIONS)}"
        )
    if to_version == from_version:
        raise UsageError(f"library is already pinned to {from_version!r}")
    try:
        target = TaxonomyLoader.load(config.taxonomy_dir, version=to_version)
    except TaxonomyVersionMismatch as exc:
        raise UsageError(str(exc)) from exc
    missing = assert_repin_safe(context.taxonomy.taxonomy, target)
    if missing:
        raise TaxonomyRepinError(
            f"target taxonomy {to_version!r} does not define these current tag ids "
            f"(rename/removal is a MAJOR change): {', '.join(sorted(missing))}"
        )
    pinned = context.store.repin_taxonomy(from_version, to_version, actor=config.actor)
    context.events.emit(
        taxonomy_repin_event(
            from_version=from_version, to_version=pinned, actor=config.actor
        )
    )
    if _json_requested(args):
        _emit_json(
            {
                "schema_version": 1,
                "command": "taxonomy upgrade",
                "from_version": from_version,
                "to_version": pinned,
            }
        )
        return 0
    print(f"re-pinned taxonomy {from_version} -> {pinned}")
    if pinned == PHASE2_TAXONOMY_VERSION:
        facets = phase2_available_facets(config.taxonomy_dir, pinned)
        print(
            f"audio analysis now available for facets: {', '.join(facets)}; "
            "use 'python -m musigtagger.app scan --audio'"
        )
    return 0


def run_command(context: AppContext, config: AppConfig, args) -> int:
    """Execute a parsed command against an already-built application context.

    Factored out of ``main`` so tests can drive the full command logic with an
    injected fake scanner/codec/provider and assert on the result.
    """
    if args.command == "review":
        sub = args.review_command
        if sub == "list":
            return _review_list(context, config, args)
        if sub == "show":
            return _review_show(context, config, args)
        if sub == "accept":
            return _review_accept(context, config, args)
        if sub == "edit":
            return _review_edit(context, config, args)
        if sub == "reject":
            return _review_reject(context, config, args)
        raise UsageError(f"unknown review command {sub!r}")

    if args.command == "taxonomy":
        sub = args.taxonomy_command
        if sub == "status":
            return _cmd_taxonomy_status(context, config, args)
        if sub == "upgrade":
            return _cmd_taxonomy_upgrade(context, config, args)
        raise UsageError(f"unknown taxonomy command {sub!r}")

    if args.command == "scan":
        return _cmd_scan(context, config, args)
    if args.command == "status":
        return _cmd_status(context, config, args)
    if args.command == "runs":
        return _cmd_runs(context, config, args)
    if args.command == "apply":
        return _cmd_apply(context, config, args)
    if args.command == "retry":
        return _cmd_retry(context, config, args)
    if args.command == "undo":
        return _cmd_undo(context, config, args)
    if args.command == "history":
        return _cmd_history(context, config, args)
    raise UsageError(f"unknown command {args.command!r}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    json_mode = _json_requested(args)
    try:
        config = build_config(args)
    except Exception as exc:  # noqa: BLE001 - configuration errors are user-facing
        _report_error(exc, code="config", json_mode=json_mode)
        return 2

    if args.command == "convert":
        # Step 0 does not need the library database or taxonomy: it only writes
        # the persistent converted tree that a later scan will index.
        from .convert import ConversionError, ConversionService, load_converter

        try:
            converter = load_converter(getattr(args, "ncm_converter_spec", None))
            report = ConversionService(config, converter).convert_tree(
                args.source or config.library_root,
                args.output,
                force=args.force,
                limit=args.limit,
            )
        except (ConversionError, ProtectedPathError, OSError) as exc:
            _report_error(exc, code="convert", json_mode=json_mode)
            return 1
        print(
            f"convert {report.source_root} -> {report.output_root}: "
            f"{report.converted_count} converted, {len(report.skipped)} skipped, "
            f"{len(report.failed)} failed"
        )
        for outcome in report.failed[:20]:
            print(f"  failed {outcome.source}: {outcome.error}")
        if report.report_path:
            print(f"report: {report.report_path}")
        print(f"next: --library-root {report.output_root}")
        return 0 if not report.failed else 1

    if args.command == "serve":
        from .webapp import make_server

        context = build_context(config)
        server = make_server(context, args.host, args.port)
        host, port = server.server_address[:2]
        print(f"Music Tagger review app: http://{host}:{port}/")
        print(f"library: {config.library_root}")
        print(f"database: {config.database_path}")
        print(f"backups: {config.backup_root}")
        print("Ctrl-C to stop.")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nstopping")
        finally:
            server.server_close()
            context.close()
        return 0

    try:
        context = build_context(config)
    except Exception as exc:  # noqa: BLE001 - startup errors are user-facing
        _report_error(exc, code="open", json_mode=json_mode)
        return 1

    try:
        return run_command(context, config, args)
    except UsageError as exc:
        _report_error(exc, code="usage", json_mode=json_mode)
        return 2
    except (
        WriteError,
        NothingToApplyError,
        BackupError,
        ProtectedPathError,
        ReviewError,
        StoreError,
        IngestError,
        UnknownTagError,
        AudioConfigError,
        AudioStagingError,
        ScanCancelled,
        TaxonomyVersionMismatch,
    ) as exc:
        _report_error(exc, code=_error_code(exc), json_mode=json_mode)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        context.close()


if __name__ == "__main__":
    raise SystemExit(main())
