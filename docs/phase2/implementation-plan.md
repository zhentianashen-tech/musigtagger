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
| U1 | U0 | — (settled, MUSI-28) | Freeze taxonomy `1.1.0` (published on `main`; app only consumes) | designer |
| U2 | U0 | #1, #2, #3, #5 (engine) | Engine audio extractor + providers + discrepancy payload | engine |
| U3 | U1, U2 | #9, #10 (integration) | App: extractor port wiring + opt-in audio mode + models root/manifest | app |
| U4 | U3 | #4 (engine, via parent) | App: single discrepancy review item | app |
| U5 | U3 | — (settled #6) | App: per-library taxonomy `1.1.0` re-pin (audited) | app |
| U6 | U3 | #9 | DB: propose migration v4 (`analysis_cache`, `runs`, `taxonomy_pins`) | app/db |
| U7 | U3, U6 | #3 (engine) | App: progress / cancellation / resumption | app |
| U8 | U3, U6 | #7 (evaluator) | App: provenance/evidence/confidence display + no-enrichment-panel guard | app |
| U9 | U3 | #10 | App: models verify + (proposal only) fetch command | app |
| U10 | all | #7, #8 (evaluator) | Evaluation harness observations + D6 gates | evaluator |

Units are ordered so that the two *other-layer* deliverables (U1, U2) and the two
*integration decisions* (#9, #10) are settled before the app writes code that depends on
them.

## Unit detail

### U0 — Approve contracts + plan (consolidation)

- **Owner:** Application & Integration Engineer (this PR), reviewed by Lead Architect,
  Designer, Engine Engineer, Evaluator.
- **Deliverable:** approval of `docs/phase2/contracts-v2.md` and this plan; resolution of
  the §13 unresolved fields by their owners in MUSI-27; consolidation of the settled
  `1.1.0` taxonomy content (MUSI-28, `taxonomy/taxonomy-1.1.0.json`) and the audio-mode
  taxonomy-pin gate (F2, §4.2) so no later unit consumes a stale or underspecified field.
- **Definition of done:** every §13 field has a recorded owner decision (row 6 settled,
  retained for numbering); the settled `1.1.0` content and the pin gate are reflected in
  `contracts-v2.md`; no code started.

### U1 — Freeze taxonomy `1.1.0` (settled by MUSI-28)

- **Owner:** Tag Taxonomy Designer. The app consumes, does not author.
- **Deliverable (done, on `main`):** `taxonomy/taxonomy-1.1.0.json` + `taxonomy/CHANGELOG.md`
  entry — per-facet `phase2_available` markers only (`genre`, `mood`, `activity` true;
  `era`, `origin`, `personal` false), `schema_version` 1, the unchanged 160-tag vocabulary,
  **no `texture` facet**.
- **App check:** load `1.1.0` through the existing `TaxonomyLoader.load(directory,
  version="1.1.0")`; confirm all `1.0.0` tag ids still resolve (the MINOR re-pin safety
  property) and the `phase2_available` markers match the accepted set.
- **Definition of done:** `1.1.0` and `1.0.0` both load side-by-side with the existing
  loader; the accepted `phase2_available` markers are read as the per-facet opt-in for
  audio-derived suggestions.

### U2 — Engine audio extractor + providers + discrepancy payload (engine-owned)

- **Owner:** Tagging Engine Engineer.
- **Deliverable:** the audio `FeatureExtractor` (read-only, returns `AudioFeatures`) and the
  three providers — `audio.model` (LAION CLAP zero-shot), `audio.model.musicnn` (musicnn
  fallback), `audio.dsp-rules` (deterministic DSP floor) — conforming to the existing
  `SuggestionProvider` protocol; the structured discrepancy payload (field #4) if the engine
  owns material-disagreement computation; the runtime/device identifier string (field #3);
  the `AudioFeatures.extra` key convention (field #1); any mid-file cancellation hook
  (field #5).
- **App check (no code until U0):** the extractor/provider must be pure-at-suggest (all I/O
  in `extract`, not `suggest`); confidence squash capped at 0.70 (D3) applied engine-side.
- **Definition of done:** engine conformance tests pass against `contracts/` unchanged.

### U3 — Extractor port wiring + opt-in audio mode + models root/manifest

- **Owner:** Application & Integration Engineer.
- **Files:** `app/config.py` (add `feature_extractor_spec`, `audio_enabled`, `models_root`),
  `app/ingest.py` (`FeatureExtractor` protocol + `build_extractor` + run-once-per-track in
  `scan()`), a new `app/staging.py` (source MP3/FLAC/Ogg → bounded temporary WAV PCM before
  `extract`, via a verified-local ffmpeg; cancellable, self-cleaning, never mutates the
  source), `app/__main__.py` (CLI `--feature-extractor`, `--audio`, `--models-root`),
  a new `app/models.py` (manifest read + SHA-256 verify, no network).
- **Tests:** extractor runs once per track and before every provider; `features=None` when
  no extractor configured (Phase 1 unchanged); the source decode → WAV PCM staging runs once
  per track, **before** `extract` and before any provider, writes only under the app temp
  area (never the source tree or `protected_roots`), never mutates the source, and is removed
  on success/error/cancel; an absent or unverifiable local decoder is an actionable error
  (no automatic download); audio mode requires a `≥ 1.1.0` taxonomy pin and `--audio` on a
  `1.0.0`-pinned library is a hard, explained error with no audio provider run; audio mode
  with **missing or unverified weights completes on the first step whose weights verify**
  (no fail-fast) and emits the one-line summary naming the unavailable
  `model@version@sha256`, the reason (absent vs. mismatch), the manual-placement path, and
  the step actually used; per-suggestion `source` carries the exact producing step
  (`audio.model` / `audio.model.musicnn` / `audio.dsp-rules`); unverified weights are
  **never loaded**; weights dir is content-addressed and never overwritten.
- **Definition of done:** `audio_enabled=False` path is byte-for-byte Phase 1; opt-in audio
  path completes down the fallback chain with surfaced summary + provenance, and never loads
  unverified weights; source decode/staging is app-owned, cancellable, self-cleaning, writes
  only outside the source tree and `protected_roots`, and never mutates the source; the
  engine extractor stays read-only and WAV-PCM-only, and the app remains the sole audio
  writer.

### U4 — Single discrepancy review item

- **Owner:** Application & Integration Engineer.
- **Files:** `app/review.py` (or a new `app/discrepancy.py`) + store methods for a new
  `review_items` table (schema in U6) + `app/events.py` (additive `discrepancy` event).
- **Tests:** synonym/alias-equivalent claims raise **no** item; ancestor–descendant claims
  (a genre parent vs. its child) raise **no** item; embedding-similarity ≥ τ equivalent
  claims raise **no** item (once τ and embedding scope are operator-pinned); a material
  disagreement with existing evidence at stored `suggestions.confidence` **0.70 raises
  exactly one item** and **0.69 raises none** (inclusive boundary); **no existing evidence
  raises none**; after all paraphrase exclusions, a remaining material disagreement raises
  **exactly one** item per (track, facet); multiple sources on the same facet collapse to
  one item; the five review states are unchanged.
- **Definition of done:** alias and ancestor–descendant folding uses
  `TaxonomyService.tag_id_for_label` + the taxonomy hierarchy only (no classification in the
  app); the operator-approved existing-evidence threshold (stored `suggestions.confidence ≥
  0.70`, inclusive — contracts-v2 §9.2) is applied and kept distinct from the D3
  audio-confidence cap; the embedding-similarity ≥ τ exclusion is consumed from the
  evaluator-owned definition once the operator pins τ/embedding scope; the engine-owned
  payload (field #4) is consumed, not re-derived; **U4 does not claim a complete
  material-discrepancy rule until the operator decides τ/embedding scope.**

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

1. **Phase 1 regression:** full existing suite (246 test methods: 245 passing + 1 optional
   PyYAML skip) passes with `audio_enabled=False`; a `1.0.0` library open, scan, review,
   apply, backup, undo all unchanged.
2. **Opt-in audio e2e (≥ 1.1.0 pin):** on a `1.1.0`-pinned library, convert a two-file
   sample, scan with `--audio` and placed weights, confirm suggestions carry the exact
   producing step's `source` (`audio.model` / `audio.model.musicnn` / `audio.dsp-rules`),
   confidence ≤ 0.70, and the run record pins model/version/sha/device.
3. **Missing weights (fallback):** `--audio` without any weights completes on
   `audio.dsp-rules`; CLAP-absent with musicnn weights present completes on
   `audio.model.musicnn` — each surfaced by the one-line summary (unavailable step + reason +
   placement path + step actually used) and per-suggestion provenance carrying the exact
   `source` value; absent and corrupt/partial weights behave identically (provider
   unavailable → fallback); unverified weights are never loaded; `--no-audio` (default) still
   works.
4. **Re-pin e2e:** upgrade `1.0.0` → `1.1.0`, confirm historical rows keep `1.0.0`, new rows
   use `1.1.0`, and `taxonomy_repin` is emitted.
5. **Discrepancy e2e:** a track whose embedded genre materially disagrees with a
   high-confidence audio claim yields exactly one review item; an alias-only disagreement
   yields none; an ancestor–descendant-only disagreement (genre parent vs. child) yields
   none; an embedding-similarity ≥ τ equivalence yields none (once τ is operator-pinned);
   existing evidence at stored `suggestions.confidence` **0.70 yields one item** and **0.69
   yields none**; a track with **no existing evidence yields none**.
6. **Safety e2e:** a write aimed at `protected_roots` is still refused; backup/undo remain
   byte-exact with audio analysis enabled.
7. **MUSI-30 matrix alignment:** a `1.0.0`-pinned library structurally never sees an audio
   provider, and `--audio` on a `1.0.0`-pinned library is a hard, explained error (no silent
   no-op); no-audio mode (`audio_enabled=False`) leaves no audio config on the run record;
   audio runs persist the actual providers/models used and the analysis config; the
   analysis-cache key includes the **actual** provider identity, so a fallback run never
   reuses a full-model cache entry and vice versa.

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
