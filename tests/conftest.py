"""Test-environment wiring shared by the whole suite.

This module runs before any test module is imported (pytest loads ``conftest.py``
during collection), which is the timing the two fixes below require: ``tempfile``
resolves its temporary root lazily, and the network layer reads proxy settings
per request.

Two macOS-specific environmental details otherwise leak into test results:

1. **Path canonicalization.** macOS symlinks ``/var`` -> ``/private/var`` and
   ``/tmp`` -> ``/private/tmp``. ``tempfile`` reports the *raw* ``TMPDIR``
   string while the application records ``realpath``-resolved paths, so tests
   that compare expected paths built from ``tempfile`` against the
   writer/ingestion's resolved paths fail with
   ``'/var/folders/…' != '/private/var/folders/…'``. Canonicalizing ``TMPDIR``
   once, before any test module imports, makes the two agree without moving the
   temporary location.

2. **Loopback proxy exclusion.** macOS system-scoped proxies (present even when
   no ``http_proxy``/``https_proxy`` environment variables are set) intercept
   loopback traffic to the fake HTTP servers the network-provider failure tests
   run. That turns a connection-refused into a 5-attempt retry and a 0.25 s
   timeout into a multi-second hang. Adding loopback addresses to ``NO_PROXY``
   restores the raw connection-refused/timeout semantics those tests assert.

Both adjustments are idempotent and no-ops on platforms where the values are
already canonical (Linux, CI, or an already-``/private/tmp`` ``TMPDIR``). They
touch only this process's environment for the duration of the test run; nothing
here changes production code or what any test verifies.
"""

from __future__ import annotations

import os
import tempfile

#: Loopback addresses that must never be sent through a proxy. The fake HTTP
#: servers in the failure-transport tests bind to ``127.0.0.1``.
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _canonicalize_tmpdir() -> None:
    """Resolve ``TMPDIR`` through ``realpath`` so ``tempfile`` and the
    application's resolved paths share one string representation.

    This keeps whatever temporary location the harness/OS assigned — only the
    path *string* is canonicalized — and is a no-op wherever ``TMPDIR`` is
    already symlink-free (including ``/private/tmp`` itself, Linux, and CI).
    """
    raw = os.environ.get("TMPDIR")
    if not raw:
        return
    canonical = os.path.realpath(raw)
    if canonical == raw:
        return
    os.environ["TMPDIR"] = canonical
    # ``tempfile`` caches its resolved temporary root; drop the cache so
    # ``mkdtemp``/``mkstemp``/``TemporaryDirectory`` re-read ``TMPDIR`` and
    # report the canonical path string.
    tempfile.tempdir = None


def _exclude_loopback_from_proxy() -> None:
    """Merge loopback addresses into the proxy bypass list.

    ``urllib`` scans ``no_proxy`` first and falls back to ``NO_PROXY``; setting
    both keeps the value visible whichever scan the runtime uses. Existing
    entries are preserved, and the merge is idempotent.
    """
    for var in ("no_proxy", "NO_PROXY"):
        existing = os.environ.get(var, "")
        entries = [entry.strip() for entry in existing.split(",") if entry.strip()]
        for host in _LOOPBACK_HOSTS:
            if host not in entries:
                entries.append(host)
        os.environ[var] = ",".join(entries)


_canonicalize_tmpdir()
_exclude_loopback_from_proxy()
