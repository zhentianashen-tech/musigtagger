"""Taxonomy pin/re-pin (MUSI-47): additive forward bumps, audit trail, CLI.

Re-pinning is the opt-in gate for audio analysis. Only forward same-MAJOR
PATCH/MINOR bumps are allowed; backwards and MAJOR re-pins are refused, and a
re-pin that would drop a currently-known tag id is refused as a data-loss/
remap change. These tests cover the repository, the policy helper, the safety
cross-check, and the CLI commands that expose them.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from musigtagger.app.factory import build_context
from musigtagger.app.store import TaxonomyRepinError
from musigtagger.app.taxonomy_service import (
    SUPPORTED_TAXONOMY_VERSIONS,
    assert_repin_safe,
)
from musigtagger.app.util import is_taxonomy_repin_allowed, taxonomy_version_tuple
from musigtagger.contracts import TaxonomyLoader

from support import TAXONOMY_DIR, TAXONOMY_VERSION, AppTestCase

PHASE2 = "1.1.0"


class RepinPolicyTests(unittest.TestCase):
    def test_version_tuple_ordering_and_suffix(self) -> None:
        self.assertLess(taxonomy_version_tuple("0.1.0-draft"), taxonomy_version_tuple("1.0.0"))
        self.assertLess(taxonomy_version_tuple("1.0.0"), taxonomy_version_tuple("1.1.0"))
        self.assertEqual(taxonomy_version_tuple("1.1.0"), taxonomy_version_tuple("1.1.0"))
        self.assertEqual(taxonomy_version_tuple("1.1.0-alpha"), (1, 1, 0))

    def test_repin_allowed_forward_patch_minor_only(self) -> None:
        self.assertTrue(is_taxonomy_repin_allowed("1.0.0", "1.0.1"))
        self.assertTrue(is_taxonomy_repin_allowed("1.0.0", "1.1.0"))
        self.assertFalse(is_taxonomy_repin_allowed("1.0.0", "1.0.0"))
        self.assertFalse(is_taxonomy_repin_allowed("1.1.0", "1.0.0"))
        self.assertFalse(is_taxonomy_repin_allowed("1.0.0", "2.0.0"))

    def test_repin_safe_when_tag_ids_are_identical(self) -> None:
        current = TaxonomyLoader.load(TAXONOMY_DIR, version="1.0.0")
        target = TaxonomyLoader.load(TAXONOMY_DIR, version=PHASE2)
        self.assertEqual(assert_repin_safe(current, target), [])


class RepinStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="musictagger-repin-"))
        self.database = self.tempdir / "library.sqlite3"

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _context(self, version: str = TAXONOMY_VERSION):
        from musigtagger.app.config import AppConfig

        context = build_context(
            AppConfig(
                library_root=self.tempdir / "library",
                database_path=self.database,
                backup_root=self.tempdir / "backups",
                events_path=self.tempdir / "events.jsonl",
                taxonomy_dir=TAXONOMY_DIR,
                taxonomy_version=version,
                protected_roots=(),
            )
        )
        self.addCleanup(context.close)
        return context

    def test_repin_records_audit_and_updates_pin(self) -> None:
        context = self._context(TAXONOMY_VERSION)
        pinned = context.store.repin_taxonomy(TAXONOMY_VERSION, PHASE2, actor="local-user")
        self.assertEqual(pinned, PHASE2)
        self.assertEqual(context.store.pinned_taxonomy_version(), PHASE2)
        pins = context.store.list_taxonomy_pins()
        self.assertEqual(len(pins), 1)
        self.assertEqual(pins[0]["from_version"], TAXONOMY_VERSION)
        self.assertEqual(pins[0]["to_version"], PHASE2)
        self.assertEqual(pins[0]["actor"], "local-user")

    def test_repin_backwards_is_refused(self) -> None:
        context = self._context(PHASE2)
        with self.assertRaises(TaxonomyRepinError):
            context.store.repin_taxonomy(PHASE2, TAXONOMY_VERSION, actor="local-user")
        self.assertEqual(context.store.pinned_taxonomy_version(), PHASE2)

    def test_repin_major_is_refused(self) -> None:
        context = self._context(TAXONOMY_VERSION)
        with self.assertRaises(TaxonomyRepinError):
            context.store.repin_taxonomy(TAXONOMY_VERSION, "2.0.0", actor="local-user")
        self.assertEqual(context.store.pinned_taxonomy_version(), TAXONOMY_VERSION)

    def test_repin_from_wrong_current_version_is_refused(self) -> None:
        context = self._context(TAXONOMY_VERSION)
        with self.assertRaises(TaxonomyRepinError):
            context.store.repin_taxonomy("0.1.0-draft", PHASE2, actor="local-user")


class RepinCliTests(AppTestCase):
    """Drive the real taxonomy commands through the CLI with the fake wiring."""

    def run_cli(self, *argv: str):
        from musigtagger.app.__main__ import build_parser, run_command

        from musigtagger.app.__main__ import (
            UsageError,
            _error_code,
            _report_error,
        )
        import io
        from contextlib import redirect_stderr, redirect_stdout

        args = build_parser().parse_args(list(argv))
        json_mode = bool(getattr(args, "json_output", False))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = run_command(self.context, self.config, args)
            except UsageError as exc:
                _report_error(exc, code="usage", json_mode=json_mode)
                code = 2
            except Exception as exc:  # noqa: BLE001 - CLI handles known types
                _report_error(exc, code=_error_code(exc), json_mode=json_mode)
                code = 1
        return code, out.getvalue(), err.getvalue()

    def test_taxonomy_status_json_shape(self) -> None:
        code, out, err = self.run_cli("taxonomy", "status", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["pinned_version"], TAXONOMY_VERSION)
        self.assertEqual(payload["supported_versions"], list(SUPPORTED_TAXONOMY_VERSIONS))
        self.assertIn(PHASE2, payload["available_versions"])
        self.assertEqual(payload["phase2_available_facets"], ["genre", "mood", "activity"])

    def test_taxonomy_upgrade_success_and_event(self) -> None:
        code, out, err = self.run_cli("taxonomy", "upgrade", "--to", PHASE2)
        self.assertEqual(code, 0, err)
        self.assertIn("1.0.0 -> 1.1.0", out)
        self.assertEqual(self.context.store.pinned_taxonomy_version(), PHASE2)
        events = self.events()
        repins = [event for event in events if event["event"] == "taxonomy_repin"]
        self.assertEqual(len(repins), 1)
        self.assertEqual(repins[0]["to_version"], PHASE2)

    def test_taxonomy_upgrade_already_pinned(self) -> None:
        # After a re-pin, a *fresh* context adopts the library pin (1.1.0), so a
        # second upgrade to the same version is reported as already-pinned.
        self.run_cli("taxonomy", "upgrade", "--to", PHASE2)
        self.context.close()
        self.context = build_context(
            self.config,
            codec=self.tagger,
            scanner=self.scanner,
            providers=[("test.stub", self.provider)],
        )
        code, out, err = self.run_cli("taxonomy", "upgrade", "--to", PHASE2)
        self.assertEqual(code, 2)
        self.assertIn("already pinned", err)

    def test_taxonomy_upgrade_unsupported_target(self) -> None:
        code, out, err = self.run_cli("taxonomy", "upgrade", "--to", "0.1.0-draft")
        self.assertEqual(code, 2)
        self.assertIn("unsupported target version", err)


if __name__ == "__main__":
    unittest.main()
