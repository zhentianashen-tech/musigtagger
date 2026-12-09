"""CLI-first product slice (MUSI-48): review queue commands, batch triage,
apply dry-run, JSON automation mode, and the CLI/GUI hybrid workflow.

These tests drive the real command handlers from ``musigtagger.app.__main__``
through ``run_command`` with the fake scanner/provider/codec from ``support``,
so the full review + safe-write path is exercised without mutagen or the
network. ``run_cli`` mirrors ``main``'s error handling so exit codes, stdout,
and stderr are asserted the way an operator sees them.
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from musigtagger.app.__main__ import (
    UsageError,
    _error_code,
    _report_error,
    build_parser,
    run_command,
)
from musigtagger.app.backup import BackupError
from musigtagger.app.config import ProtectedPathError
from musigtagger.app.ingest import IngestError
from musigtagger.app.review import ReviewError
from musigtagger.app.store import StoreError
from musigtagger.app.webapp import WebApp
from musigtagger.app.writer import NothingToApplyError, WriteError
from musigtagger.contracts import UnknownTagError

from support import AppTestCase, make_library

_HANDLED = (
    ReviewError,
    NothingToApplyError,
    ProtectedPathError,
    BackupError,
    StoreError,
    IngestError,
    WriteError,
    UnknownTagError,
)


class CliTestCase(AppTestCase):
    """Runs CLI commands against the wired fake context, mirroring main()."""

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        args = build_parser().parse_args(list(argv))
        json_mode = bool(getattr(args, "json_output", False))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = run_command(self.context, self.config, args)
            except UsageError as exc:
                _report_error(exc, code="usage", json_mode=json_mode)
                code = 2
            except _HANDLED as exc:
                _report_error(exc, code=_error_code(exc), json_mode=json_mode)
                code = 1
        return code, out.getvalue(), err.getvalue()

    def run_json(self, *argv: str) -> tuple[int, dict]:
        code, out, err = self.run_cli(*argv)
        self.assertEqual(err, "", err)
        self.assertEqual(code, 0, (code, out, err))
        return code, json.loads(out)

    def suggestion_ids(self, tag_id: str | None = None) -> list[int]:
        rows = self.context.store.suggestions_with_status(("suggested",))
        if tag_id is not None:
            rows = [row for row in rows if row["tag_id"] == tag_id]
        return [int(row["id"]) for row in rows]


class ReviewListTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 3)
        self.scan()

    def test_list_json_shape_and_deterministic_order(self) -> None:
        code, payload = self.run_json("review", "list", "--json")
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["command"], "review list")
        self.assertEqual(payload["total"], 6)  # 3 tracks x 2 suggestions
        self.assertEqual(len(payload["suggestions"]), 6)
        self.assertEqual(payload["limit"], self.page_size)
        self.assertEqual(payload["offset"], 0)
        first = payload["suggestions"][0]
        for field in (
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
        ):
            self.assertIn(field, first)
        # Deterministic: ordered by path, then tag id. "era.1990s" < "genre.hip-hop".
        self.assertEqual(first["tag_id"], "era.1990s")
        self.assertEqual(first["confidence"], 0.6)
        self.assertIsNone(first["final_tag_id"])
        self.assertEqual(first["status"], "suggested")
        self.assertEqual(first["facet"], "era")

    def test_list_filters_and_pagination(self) -> None:
        code, payload = self.run_json(
            "review", "list", "--json", "--facet", "genre",
            "--min-confidence", "0.7", "--limit", "1", "--offset", "0",
        )
        self.assertEqual(payload["total"], 3)  # era (0.6) filtered out
        self.assertEqual(len(payload["suggestions"]), 1)
        self.assertEqual(payload["suggestions"][0]["tag_id"], "genre.hip-hop")
        _, page2 = self.run_json(
            "review", "list", "--json", "--facet", "genre", "--limit", "1", "--offset", "1"
        )
        self.assertEqual(page2["offset"], 1)
        self.assertEqual(page2["suggestions"][0]["track_id"], payload["suggestions"][0]["track_id"] + 1)

    def test_list_human_output(self) -> None:
        code, out, err = self.run_cli("review", "list")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("suggestion", out)
        self.assertIn("6 total", out)

    def test_list_empty_queue(self) -> None:
        self.context.review.batch_reject(track_ids=self.all_track_ids())
        code, out, err = self.run_cli("review", "list")
        self.assertEqual(code, 0)
        self.assertIn("no suggestions match", out)

    def test_invalid_facet_is_a_usage_error(self) -> None:
        code, out, err = self.run_cli("review", "list", "--facet", "bogus")
        self.assertEqual(code, 2)
        self.assertIn("unknown facet", err)
        code2, out2, err2 = self.run_cli("review", "list", "--facet", "bogus", "--json")
        self.assertEqual(code2, 2)
        error = json.loads(err2)["error"]
        self.assertEqual(error["code"], "usage")
        self.assertIn("unknown facet", error["message"])

    def test_min_confidence_out_of_range(self) -> None:
        code, out, err = self.run_cli("review", "list", "--min-confidence", "1.5")
        self.assertEqual(code, 2)
        self.assertIn("--min-confidence", err)


class ReviewShowTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 2)
        self.scan()

    def test_show_json_full_record(self) -> None:
        sid = self.suggestion_ids()[0]
        code, payload = self.run_json("review", "show", str(sid), "--json")
        self.assertEqual(payload["command"], "review show")
        record = payload["suggestion"]
        self.assertEqual(record["id"], sid)
        for field in ("track_path", "tag_id", "tag_label", "confidence", "source",
                      "evidence", "taxonomy_version", "engine_run_id", "status",
                      "created_at", "reviewed_at", "applied_at"):
            self.assertIn(field, record)

    def test_show_human_and_unknown_id(self) -> None:
        sid = self.suggestion_ids()[0]
        code, out, err = self.run_cli("review", "show", str(sid))
        self.assertEqual(code, 0)
        self.assertIn(f"suggestion {sid}", out)
        self.assertIn("confidence:", out)
        code2, out2, err2 = self.run_cli("review", "show", "999999")
        self.assertEqual(code2, 1)
        self.assertIn("does not exist", err2)


class ReviewTransitionTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 2)
        self.scan()

    def test_accept_single_json_shape(self) -> None:
        sid = self.suggestion_ids("genre.hip-hop")[0]
        code, payload = self.run_json("review", "accept", str(sid), "--json")
        self.assertEqual(payload["command"], "review accept")
        self.assertEqual(payload["suggestion"]["id"], sid)
        self.assertEqual(payload["suggestion"]["status"], "accepted")
        self.assertEqual(payload["suggestion"]["final_tag_id"], "genre.hip-hop")
        self.assertEqual(payload["transition"], {"from": "suggested", "to": "accepted"})
        self.assertEqual(self.context.store.get_suggestion(sid)["status"], "accepted")

    def test_accept_multiple_ids(self) -> None:
        ids = self.suggestion_ids("genre.hip-hop")
        code, payload = self.run_json(
            "review", "accept", str(ids[0]), str(ids[1]), "--json"
        )
        self.assertEqual(payload["changed"], 2)
        self.assertEqual(len(payload["suggestions"]), 2)

    def test_reject_json_shape(self) -> None:
        sid = self.suggestion_ids("era.1990s")[0]
        code, payload = self.run_json("review", "reject", str(sid), "--json")
        self.assertEqual(payload["suggestion"]["status"], "rejected")
        self.assertIsNone(payload["suggestion"]["final_tag_id"])
        self.assertEqual(payload["transition"], {"from": "suggested", "to": "rejected"})

    def test_edit_same_facet_json_shape(self) -> None:
        sid = self.suggestion_ids("genre.hip-hop")[0]
        code, payload = self.run_json(
            "review", "edit", str(sid), "--tag-id", "genre.funk", "--json"
        )
        self.assertEqual(payload["command"], "review edit")
        self.assertEqual(payload["suggestion"]["status"], "edited")
        self.assertEqual(payload["suggestion"]["final_tag_id"], "genre.funk")
        self.assertEqual(payload["transition"], {"from": "suggested", "to": "edited"})

    def test_edit_cross_facet_is_refused(self) -> None:
        sid = self.suggestion_ids("genre.hip-hop")[0]
        code, out, err = self.run_cli("review", "edit", str(sid), "--tag-id", "era.1990s")
        self.assertEqual(code, 1)
        self.assertIn("genre suggestion", err)

    def test_edit_unknown_tag_id_json_error(self) -> None:
        sid = self.suggestion_ids("genre.hip-hop")[0]
        code, out, err = self.run_cli(
            "review", "edit", str(sid), "--tag-id", "genre.nonexistent", "--json"
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)
        payload = json.loads(err)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["error"]["code"], "unknown_tag")
        self.assertIn("unknown tag id", payload["error"]["message"])
        # No state mutation on a rejected edit.
        stored = self.context.store.get_suggestion(sid)
        self.assertEqual(stored["status"], "suggested")
        self.assertIsNone(stored["final_tag_id"])

    def test_edit_unknown_tag_id_human_error(self) -> None:
        sid = self.suggestion_ids("genre.hip-hop")[0]
        code, out, err = self.run_cli(
            "review", "edit", str(sid), "--tag-id", "genre.nonexistent"
        )
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("unknown tag id", err)
        self.assertEqual(self.context.store.get_suggestion(sid)["status"], "suggested")

    def test_invalid_transition_is_refused(self) -> None:
        sid = self.suggestion_ids("genre.hip-hop")[0]
        self.run_cli("review", "accept", str(sid))
        code, out, err = self.run_cli("review", "accept", str(sid), "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["error"]["code"], "invalid_review")
        self.assertIn("cannot move", json.loads(err)["error"]["message"])

    def test_unknown_suggestion_id(self) -> None:
        code, out, err = self.run_cli("review", "accept", "999999")
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)

    def test_accept_needs_a_selection(self) -> None:
        code, out, err = self.run_cli("review", "accept")
        self.assertEqual(code, 2)
        self.assertIn("--track", err)


class ReviewBatchTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 3)
        self.scan()

    def test_accept_one_track(self) -> None:
        track_id = self.all_track_ids()[0]
        code, payload = self.run_json("review", "accept", "--track", str(track_id), "--json")
        self.assertEqual(payload["changed"], 2)  # both suggestions on that track
        self.assertEqual(payload["selection"]["kind"], "track")
        self.assertEqual(payload["transition"], {"from": "suggested", "to": "accepted"})

    def test_accept_all_filtered_by_facet(self) -> None:
        code, payload = self.run_json(
            "review", "accept", "--all", "--facet", "genre", "--json"
        )
        self.assertEqual(payload["changed"], 3)
        # era suggestions remain suggested
        self.assertEqual(len(self.context.store.suggestions_with_status(("suggested",))), 3)

    def test_reject_all(self) -> None:
        code, payload = self.run_json("review", "reject", "--all", "--json")
        self.assertEqual(payload["changed"], 6)
        self.assertEqual(self.context.store.suggestions_with_status(("suggested",)), [])

    def test_batch_selection_empty_is_reported(self) -> None:
        self.context.review.batch_reject(track_ids=self.all_track_ids())
        code, out, err = self.run_cli("review", "accept", "--all")
        self.assertEqual(code, 1)
        self.assertIn("no suggestions match", err)

    def test_batch_human_output(self) -> None:
        code, out, err = self.run_cli("review", "accept", "--all", "--facet", "genre")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("accepted 3 suggestion(s) (all selection)", out)


class ApplyDryRunTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 2)
        self.scan()
        self.context.review.batch_accept(track_ids=self.all_track_ids())

    def test_dry_run_json_previews_without_writing(self) -> None:
        paths = [str(row["path"]) for row in self.context.store.list_tracks(limit=10)]
        code, payload = self.run_json("apply", "--dry-run", "--json")
        self.assertEqual(payload["command"], "apply")
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["track_count"], 2)
        self.assertEqual(payload["tag_count"], 4)  # 2 tags per track
        self.assertEqual(payload["problems"], [])
        for path in paths:
            self.assertNotIn(b"<<MUSICTAGGER-TAGS>>", Path(path).read_bytes())

    def test_dry_run_human(self) -> None:
        code, out, err = self.run_cli("apply", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would write", out)
        self.assertIn("genre.hip-hop", out)
        self.assertIn("no files written", out)

    def test_dry_run_nothing_to_apply(self) -> None:
        for row in self.context.store.suggestions_with_status(("accepted",)):
            self.context.review.reject(int(row["id"]))
        code, out, err = self.run_cli("apply", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("no accepted or edited", err)


class ApplyUndoTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 2)
        self.scan()
        self.context.review.batch_accept(track_ids=self.all_track_ids())
        self.originals = {
            row["path"]: Path(row["path"]).read_bytes()
            for row in self.context.store.list_tracks(limit=10)
        }

    def test_apply_json_and_undo_byte_exact(self) -> None:
        code, payload = self.run_json("apply", "--json")
        self.assertEqual(payload["command"], "apply")
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["succeeded"], 2)
        for path in self.originals:
            self.assertIn(b"<<MUSICTAGGER-TAGS>>", Path(path).read_bytes())
        batch_id = payload["batch_id"]
        self.assertTrue(self.context.store.list_backups(batch_id))

        code2, undo = self.run_json("undo", "--batch", str(batch_id), "--json")
        self.assertEqual(code2, 0)
        self.assertEqual(undo["status"], "completed")
        for path, original in self.originals.items():
            self.assertEqual(Path(path).read_bytes(), original)
        self.assertEqual(self.context.store.suggestions_with_status(("applied",)), [])

    def test_apply_reports_failures_as_nonzero(self) -> None:
        paths = sorted(self.originals)
        self.tagger.write_error_on.add(paths[0])
        code, out, err = self.run_cli("apply", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["succeeded"], 1)
        self.assertEqual(payload["failed"], 1)


class ProtectedPathTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        # A track inside the read-only source root: writes must be refused.
        make_library(self.source, 1)
        self.context.ingestion.scan(self.source)
        self.context.review.batch_accept(track_ids=self.all_track_ids())

    def test_dry_run_reports_the_protected_path(self) -> None:
        code, out, err = self.run_cli("apply", "--dry-run", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(len(payload["problems"]), 1)
        self.assertIn("protected", payload["problems"][0]["error"])

    def test_apply_refuses_to_write_the_source(self) -> None:
        path = str(self.context.store.list_tracks(limit=10)[0]["path"])
        original = Path(path).read_bytes()
        code, out, err = self.run_cli("apply", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        error = json.loads(err)["error"]
        self.assertEqual(error["code"], "protected_path")
        self.assertIn("protected", error["message"])
        self.assertEqual(Path(path).read_bytes(), original)


class StatusHistoryTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 2)
        self.scan()

    def test_status_json_and_human(self) -> None:
        code, payload = self.run_json("status", "--json")
        self.assertEqual(payload["command"], "status")
        self.assertEqual(payload["tracks"], 2)
        self.assertEqual(payload["suggested"], 4)
        self.assertEqual(payload["taxonomy_version"], "1.0.0")
        code2, out, err = self.run_cli("status")
        self.assertEqual(code2, 0)
        self.assertIn("suggested: 4", out)

    def test_history_json_and_human(self) -> None:
        code, payload = self.run_json("history", "--json")
        self.assertEqual(payload["command"], "history")
        self.assertIn("batches", payload)
        self.assertIn("events", payload)
        code2, out, err = self.run_cli("history")
        self.assertEqual(code2, 0)
        self.assertIn("events (tail)", out)


class RunProvenanceCliTests(CliTestCase):
    """The scan now persists a run; ``runs`` and ``history --run`` expose it."""

    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 2)
        self.scan()

    def test_runs_json_lists_the_scan_run(self) -> None:
        code, payload = self.run_json("runs", "--json")
        self.assertEqual(payload["command"], "runs")
        self.assertEqual(len(payload["runs"]), 1)
        run = payload["runs"][0]
        self.assertEqual(run["kind"], "scan")
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["taxonomy_version"], "1.0.0")
        self.assertEqual(run["progress_done"], 2)
        self.assertIsNone(run["analysis_config"])

    def test_runs_human(self) -> None:
        code, out, err = self.run_cli("runs")
        self.assertEqual(code, 0)
        self.assertIn("[scan]", out)
        self.assertIn("completed", out)

    def test_history_run_json(self) -> None:
        run_id = self.context.store.list_runs()[0]["id"]
        code, payload = self.run_json("history", "--run", run_id, "--json")
        self.assertEqual(payload["command"], "history")
        self.assertEqual(payload["run"]["id"], run_id)
        self.assertEqual(payload["run"]["kind"], "scan")

    def test_history_run_unknown_id(self) -> None:
        code, out, err = self.run_cli("history", "--run", "nope")
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)


class RetryCliTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        make_library(self.library, 2)
        self.scan()
        self.context.review.batch_accept(track_ids=self.all_track_ids())

    def test_retry_completes_a_failed_apply_batch(self) -> None:
        paths = sorted(row["path"] for row in self.context.store.list_tracks(limit=10))
        self.tagger.write_error_on.add(paths[0])
        code, out, err = self.run_cli("apply", "--json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "failed")
        batch_id = payload["batch_id"]

        # Clear the failure and retry only the remaining track(s).
        self.tagger.write_error_on.clear()
        code2, out2, err2 = self.run_cli("retry", "--batch", str(batch_id), "--json")
        self.assertEqual(code2, 0)
        retried = json.loads(out2)
        self.assertEqual(retried["command"], "retry")
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(retried["succeeded"], 1)
        for path in paths:
            self.assertIn(b"<<MUSICTAGGER-TAGS>>", Path(path).read_bytes())


class HybridCliGuiE2ETests(CliTestCase):
    """CLI scan/triage -> GUI inspect and edit -> apply -> CLI byte-exact undo."""

    def test_cli_triage_gui_edit_apply_cli_undo(self) -> None:
        make_library(self.library, 2)

        code, out, err = self.run_cli("scan")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.context.store.suggestions_with_status(("suggested",))), 4)

        # CLI triage only: accept one genre, reject one era. The other genre and
        # era are left untouched for the operator's final GUI pass.
        genre_ids = self.suggestion_ids("genre.hip-hop")
        era_ids = self.suggestion_ids("era.1990s")
        self.run_cli("review", "accept", str(genre_ids[0]))
        self.run_cli("review", "reject", str(era_ids[0]))

        # GUI final pass: inspect the queue (source/confidence/evidence visible),
        # make a same-facet edit, and accept the remaining era suggestion.
        app = WebApp(self.context)
        html = app.handle_get("/", {}).text
        self.assertIn("Music Tagger", html)
        self.assertIn("conf 0.90 · test.stub", html)  # source + confidence visible
        self.assertIn("stub evidence", html)  # evidence visible

        edit_response = app.handle_post(
            "/review",
            {"id": [str(genre_ids[1])], "action": ["edit"], "tag_id": ["genre.funk"]},
        )
        self.assertEqual(edit_response.status, 303)
        edited = self.context.store.get_suggestion(genre_ids[1])
        self.assertEqual(edited["status"], "edited")
        self.assertEqual(edited["final_tag_id"], "genre.funk")

        accept_response = app.handle_post(
            "/review", {"id": [str(era_ids[1])], "action": ["accept"]}
        )
        self.assertEqual(accept_response.status, 303)
        self.assertEqual(self.context.store.get_suggestion(era_ids[1])["status"], "accepted")

        # The GUI queue shows the edited result (label + status) after the pass.
        edited_html = app.handle_get("/", {"status": ["edited"]}).text
        self.assertIn("edited", edited_html)
        self.assertIn("Funk", edited_html)
        self.assertIn("conf 0.90 · test.stub", edited_html)
        self.assertIn("stub evidence", edited_html)

        originals = {
            row["path"]: Path(row["path"]).read_bytes()
            for row in self.context.store.list_tracks(limit=10)
        }

        # Explicit apply through the GUI.
        self.assertEqual(app.handle_post("/apply", {}).status, 303)
        applied = self.context.store.suggestions_with_status(("applied",))
        self.assertEqual(len(applied), 3)  # accepted genre + edited genre + accepted era
        batch = self.context.store.list_batches()[0]
        self.assertEqual(batch["status"], "completed")

        # Byte-exact undo through the CLI.
        code, payload = self.run_json("undo", "--batch", str(batch["id"]), "--json")
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "completed")
        for path, original in originals.items():
            self.assertEqual(Path(path).read_bytes(), original)
        self.assertEqual(self.context.store.suggestions_with_status(("applied",)), [])


class ErrorReportingTests(unittest.TestCase):
    def test_json_error_shape_on_stderr(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            _report_error(
                ReviewError("suggestion 9 does not exist"),
                code="invalid_review",
                json_mode=True,
            )
        payload = json.loads(err.getvalue())
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["error"]["code"], "invalid_review")
        self.assertEqual(payload["error"]["message"], "suggestion 9 does not exist")

    def test_human_error_on_stderr(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            _report_error(ReviewError("boom"), code="invalid_review", json_mode=False)
        self.assertEqual(err.getvalue(), "error: boom\n")

    def test_error_code_mapping(self) -> None:
        self.assertEqual(_error_code(UsageError("x")), "usage")
        self.assertEqual(_error_code(ReviewError("x")), "invalid_review")
        self.assertEqual(_error_code(NothingToApplyError("x")), "nothing_to_apply")
        self.assertEqual(_error_code(ProtectedPathError("p", "r")), "protected_path")
        self.assertEqual(
            _error_code(UnknownTagError(["genre.nope"], taxonomy_version="1.0.0")),
            "unknown_tag",
        )
