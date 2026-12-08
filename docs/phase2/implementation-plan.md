# Phase 2 Application — Implementation Plan

**Companion to** `docs/phase2/contracts-v2.md`. This is a plan for review; it ships no
production code. It lists the delivery units in dependency order, maps each to files and
tests, and names the unresolved inputs (from `contracts-v2.md` §13) each unit blocks on.

## Guiding rules

1. **One issue, one PR** per delivery unit — each unit below is independently mergeable and
   verifiable (see the sub-issue guidance in the platform reference).
2. **No production implementation in this PR.** The first two units below (contracts
   approval + design freeze) must land before any code.
3. **Contracts before code.** No unit may start until the unresolved field it consumes is
   settled through MUSI-27 by the owning specialist.
4. **Additive only.** No existing field, table, event field, or review state changes meaning.
5. **App never classifies.** The app orchestrates, persists, displays, writes; the engine
   extracts/classifies; the evaluator observes.

## Unit map (dependency order)

| Unit | Depends on | Unresolved inputs consumed | Scope | Type |
|---|---|---|---|---|
| U0 | — | — | Approve `contracts-v2.md` + this plan (Lead Architect + specialists) | review |
| U1 | U0 | #6 (designer) | Freeze taxonomy `1.1.0` (designer-owned; app only consumes) | designer |
| U2 | U0 | #1, #2, #3, #5 (engine) | Engine audio extractor + providers + discrepancy payload | engine |
| U3 | U1, U2 | #9, #10 (integration) | App: extractor port wiring + opt-in audio mode + models root/manifest | app |
| U4 | U3 | #4 (engine, via parent) | App: single discrepancy review item | app |
| U5 | U3 | #6 (designer) | App: per-library taxonomy `1.1.0` re-pin (audited) | app |
| U6 | U3 | #9 | DB: propose migration v4 (`analysis_cache`, `runs`, `taxonomy_pins`) | app/db |
| U7 | U3, U6 | #3 (engine) | App: progress / cancellation / resumption | app |
| U8 | U3, U6 | #7 (evaluator) | App: provenance/evidence/confidence display + no-enrichment-panel guard | app |
| U9 | U3 | #10 | App: models verify + (proposal only) fetch command | app |
| U10 | all | #7, #8 (evaluator) | Evaluation harness observations + D6 gates | evaluator |

Units are ordered so that the two *other-layer* deliverables (U1, U2) and the two
*integration decisions* (#9, #10) are settled before the app writes code that depends on
them.

## Unit detail

### U0 — Approve contracts + plan

- **Owner:** Application & Integration Engineer (this PR), reviewed by Lead Architect,
  Designer, Engine Engineer, Evaluator.
- **Deliverable:** approval of `docs/phase2/contracts-v2.md` and this plan; resolution of
  the §13 unresolved fields by their owners in MUSI-27.
- **Definition of done:** every §13 field has a recorded owner decision; no code started.

### U1 — Freeze taxonomy `1.1.0` (designer-owned)

- **Owner:** Tag Taxonomy Designer. The app consumes, does not author.
- **Deliverable:** `taxonomy/taxonomy-1.1.0.json` + `taxonomy/CHANGELOG.md` entry, following
  `taxonomy/FORMAT.md` (MINOR bump: additive facet/marker, no rename/remove of existing
  ids). Assumed content: a per-facet opt-in marker for audio-derived suggestions (the app
  refers to it as `phase2_available`, but the exact name is the designer's call — field #6).
- **App check (no code until U0):** load `1.1.0` through the existing
  `TaxonomyLoader.load(directory, version="1.1.0")`; confirm all `1.0.0` tag ids still
  resolve (the MINOR re-pin safety property).
- **Definition of done:** `1.1.0` loads; `1.0.0` and `1.1.0` both load side-by-side with the
  existing loader; CHANGELOG records the bump decision.

### U2 — Engine audio extractor + providers + discrepancy payload (engine-owned)

- **Owner:** Tagging Engine Engineer.
- **Deliverable:** the audio `FeatureExtractor` (read-only, returns `AudioFeatures`) and the
  `audio.model` (LAION CLAP zero-shot) / `audio.dsp-rules` (musicnn/DSP fallback) providers,
  conforming to the existing `SuggestionProvider` protocol; the structured discrepancy
  payload (field #4) if the engine owns material-disagreement computation; the runtime/device
  identifier string (field #3); the `AudioFeatures.extra` key convention (field #1); any
  mid-file cancellation hook (field #5).
- **App check (no code until U0):** the extractor/provider must be pure-at-suggest (all I/O
  in `extract`, not `suggest`); confidence squash capped at 0.70 (D3) applied engine-side.
- **Definition of done:** engine conformance tests pass against `contracts/` unchanged.

### U3 — Extractor port wiring + opt-in audio mode + models root/manifest

- **Owner:** Application & Integration Engineer.
- **Files:** `app/config.py` (add `feature_extractor_spec`, `audio_enabled`, `models_root`),
  `app/ingest.py` (`FeatureExtractor` protocol + `build_extractor` + run-once-per-track in
  `scan()`), `app/__main__.py` (CLI `--feature-extractor`, `--audio`, `--models-root`),
  a new `app/models.py` (manifest read + SHA-256 verify, no network).
- **Tests:** extractor runs once per track and before every provider; `features=None` when
  no extractor configured (Phase 1 unchanged); audio mode with **missing or unverified
  weights completes on the `audio.dsp-rules` fallback** (no fail-fast) and emits the one-line
  summary naming the unavailable `model@version@sha256`, the reason (absent vs. mismatch),
  the manual-placement path, and the provider actually used; per-suggestion `source` carries
  the producing provider (e.g. `audio.dsp-rules`); unverified weights are **never loaded**;
  weights dir is content-addressed and never overwritten.
- **Definition of done:** `audio_enabled=False` path is byte-for-byte Phase 1; opt-in audio
  path completes down the fallback chain with surfaced summary + provenance, and never loads
  unverified weights.

### U4 — Single discrepancy review item

- **Owner:** Application & Integration Engineer.
- **Files:** `app/review.py` (or a new `app/discrepancy.py`) + store methods for a new
  `review_items` table (schema in U6) + `app/events.py` (additive `discrepancy` event).
- **Tests:** synonym/alias-equivalent claims raise **no** item; a material disagreement
  raises **exactly one** item per (track, facet); multiple sources on the same facet collapse
  to one item; the five review states are unchanged.
- **Definition of done:** alias folding uses `TaxonomyService.tag_id_for_label` only (no
  classification in the app); the engine-owned payload (field #4) is consumed, not
  re-derived.

### U5 — Per-library taxonomy `1.1.0` re-pin

- **Owner:** Application & Integration Engineer.
- **Files:** `app/store.py` (`repin_taxonomy` + `taxonomy_pins` rows, schema in U6),
  `app/taxonomy_service.py` (supported-versions constant), `app/__main__.py` (a `taxonomy
  upgrade --to 1.1.0` command), `app/events.py` (additive `taxonomy_repin` event).
- **Tests:** forward MINOR re-pin allowed; downgrade refused; MAJOR refused; re-pin changes
  only the active pin and never rewrites existing `suggestions.taxonomy_version` or event
  versions; `TaxonomyPinError` still fires when a mis-matched `--taxonomy-version` is given
  without an explicit upgrade.
- **Definition of done:** a `1.0.0` library continues to operate unchanged; an explicit
  upgrade to `1.1.0` preserves all historical suggestions/events and records the audit row.

### U6 — Migration v4 (proposed shape only here)

- **Owner:** Application & Integration Engineer (with `db/migrations.py` owner review).
- **Deliverable:** escalated proposal for additive `schema_v4.sql` + `SCHEMA_VERSION = 4`
  containing `analysis_cache`, `runs`, `taxonomy_pins` (and `review_items` if U4 needs it).
  **This PR does not create these files**; U6 is the escalation that allocates v4 after
  review.
- **Tests (when implemented):** forward-only, single-transaction, idempotent; existing v3 DB
  migrates with no data loss; `analysis_cache` fingerprint invalidation.
- **Definition of done:** v4 approved via the §5 escalation rule before any feature branch
  writes `schema_v4.sql`.

### U7 — Progress / cancellation / resumption

- **Owner:** Application & Integration Engineer.
- **Files:** `app/ingest.py` (run rows + cancel token + resume), `app/__main__.py`/`app/webapp.py`
  (progress surface + cancel + resume actions).
- **Tests:** progress counters advance per track; cancel between tracks marks `cancelled` and
  leaves no half-written file; resume processes only unfinished tracks; apply/undo retry
  unchanged.
- **Definition of done:** a `cancelled`/`failed` analyze/scan resumes without redoing
  finished tracks; cancellation never bypasses backup/write atomicity.

### U8 — Provenance/evidence/confidence display + no-enrichment-panel guard

- **Owner:** Application & Integration Engineer.
- **Files:** `app/render.py`, `app/webapp.py` (provenance line per suggestion; verbatim
  evidence; confidence shown as-reported).
- **Tests:** audio suggestion card shows model id+version+weights sha from the run record;
  evidence rendered verbatim; no free-form reference/enrichment pane exists (a "must not"
  surface test).
- **Definition of done:** display-only change; app never recomputes or re-caps confidence.

### U9 — Models verify + (proposal only) fetch

- **Owner:** Application & Integration Engineer.
- **Deliverable:** `models verify <model>@<version>` (offline SHA-256 check). The `fetch`
  command is a **proposal** only — not implemented in this stage and never auto-run.
- **Tests:** verify passes on matching digest, fails loudly on mismatch, never mutates the
  pinned dir.
- **Definition of done:** manual placement + verify is the only weight-acquisition path
  shipped; no network code added.

### U10 — Evaluation observations + D6 gates (evaluator-owned)

- **Owner:** Evaluation & Review Agent.
- **Deliverable:** consume the additive `analysis`/`discrepancy`/`taxonomy_repin` events;
  implement the audio-proxy ≥ 75% / combined ≥ 85% / human-outcome calibration /
  repeatability gates.
- **App check:** the app's event emitters are unchanged in behaviour (best-effort), and no
  gate threshold is hard-coded app-side.

## Integration / end-to-end checks (after U3–U8 land)

1. **Phase 1 regression:** full existing suite (176 tests) passes with `audio_enabled=False`;
   a `1.0.0` library open, scan, review, apply, backup, undo all unchanged.
2. **Opt-in audio e2e:** convert a two-file sample, scan with `--audio` and placed weights,
   confirm suggestions carry `audio.model`/`audio.dsp-rules` provenance, confidence ≤ 0.70,
   and the run record pins model/version/sha/device.
3. **Missing weights (fallback):** `--audio` without weights completes on `audio.dsp-rules`,
   surfaced by the one-line summary (unavailable model + reason + placement path + provider
   used) and per-suggestion provenance; absent and corrupt/partial weights behave identically
   (provider unavailable → fallback); unverified weights are never loaded; `--no-audio`
   (default) still works.
4. **Re-pin e2e:** upgrade `1.0.0` → `1.1.0`, confirm historical rows keep `1.0.0`, new rows
   use `1.1.0`, and `taxonomy_repin` is emitted.
5. **Discrepancy e2e:** a track whose embedded genre materially disagrees with the audio
   claim yields exactly one review item; an alias-only disagreement yields none.
6. **Safety e2e:** a write aimed at `protected_roots` is still refused; backup/undo remain
   byte-exact with audio analysis enabled.
7. **MUSI-30 matrix alignment:** no-audio mode (`audio_enabled=False`) leaves no audio config
   on the run record; audio runs persist the actual providers/models used and the analysis
   config; the analysis-cache key includes the **actual** provider identity, so a fallback
   run never reuses a full-model cache entry and vice versa.

## Assumptions, limits, unresolved dependencies

1. This plan assumes the §13 unresolved fields are settled in MUSI-27 before the unit that
   consumes them starts; no unit guesses a value.
2. U2 (engine) and U1 (designer) are owned by other specialists; the Application &
   Integration Engineer delivers the app-side units (U3–U9) and the contracts proposal (U0).
3. Migration v4 is proposed, not allocated; it lands only after the §5 escalation rule.
4. Weight acquisition is manual placement + offline verify in this stage; `fetch` is a
   documented proposal, not implemented.
5. Audio mode is opt-in and default-off; metadata-only Phase 1 behaviour is the guaranteed
   baseline throughout.
