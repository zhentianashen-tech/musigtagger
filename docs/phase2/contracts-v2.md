# Music Tagger — Application Contracts v2 (Phase 2 proposal)

**Status:** proposal for review — **not frozen, not implemented.** This document is a
contracts **delta** on top of `CONTRACTS.md` v1 (Phase 1 interface freeze). It proposes the
application-layer contract changes required for the approved Phase 2 audio-analysis design;
it ships no production code and changes no production schema. The current `CONTRACTS.md`
remains the governing document until this proposal is approved.

**Owner:** Application & Integration Engineer. **Audience for review:** Lead Architect,
Tag Taxonomy Designer (taxonomy re-pin §4), Tagging Engine Engineer (extractor seam §2,
audio payload §2.2), Evaluation & Review Agent (observability §6, gates §1.2).

---

## 0. How to read this document

Every section follows the same shape:

1. **Current state** — the exact v1 code/doc this proposal changes, with file references.
2. **Proposed state** — the exact interface / schema / event delta.
3. **Backward compatibility** — why existing Phase 1 libraries keep working.
4. **Unresolved interface fields** — marked `[UNRESOLVED — owned by X]`; these are **not**
   guessed here. They must be settled through the parent issue (MUSI-27) by the owning
   specialist before implementation.

Conventions used below:

- **Additive** = a new optional field, table, event family, or config flag that older
  data and older code can ignore.
- **Contract change** = changing a field's meaning, making an optional field required, or
  removing a field (per `CONTRACTS.md` §5). This proposal introduces **no** contract changes
  to existing fields; every existing field keeps its meaning.

---

## 1. Governing decisions (binding, carried from history)

These decisions were already made in earlier threads. This proposal does not re-litigate
them; it only specifies how the application layer carries them out.

| # | Decision | Source (binding) |
|---|---|---|
| D1 | Audio engine selection: **LAION CLAP zero-shot** is the primary audio provider (`audio.model`); **musicnn** (`audio.model.musicnn`) and **deterministic DSP rules** (`audio.dsp-rules`) are the fallback path — three distinct `source` values (MUSI-29 ruling). The earlier DSP-only plan is superseded. | MUSI-18 operator decision threads (`01a1ecd0-7ccd-7019-840a-2feb67c911c8`, `01a1ecc8-c3a0-72f9-96c6-8c2e10ba5f1e`); MUSI-29 |
| D2 | Model weights are **fetched-not-bundled**, **SHA-256-pinned**, and cached under `~/Library/Application Support/musigtagger/models/<model>@<sha256>/`. | MUSI-18 / MUSI-21 |
| D3 | Audio confidence is **squashed, capped at 0.70** until post-deployment calibration raises it. | MUSI-18 |
| D4 | **No free-form reference/enrichment panel**; no ambient free-text UI descriptions. Taxonomy-constrained tag suggestions are the only suggestion lane. | MUSI-18 operator ruling |
| D5 | When the audio model **materially disagrees** with existing track evidence beyond paraphrase (see §9.2 for the full paraphrase definition), raise **exactly one review item** instead of silently resolving. | MUSI-18 / MUSI-22 |
| D6 | Evaluation gates (binding thresholds): audio-proxy agreement **≥ 75%**, combined **≥ 85%**, post-deployment **human-outcome calibration**, and **repeatability** within a pinned model/runtime/device configuration. | MUSI-30 |
| D7 | Taxonomy **1.0.0 remains fully operational**; **1.1.0 is a per-library opt-in re-pin** that must preserve historical suggestions/events. | MUSI-27 / this issue |
| D8 | This stage proposes **model download / manual placement only**; **no automatic acquisition** of weights. | this issue |
| D9 | **Missing or unverified weights → fallback down the approved chain** (CLAP primary → musicnn fallback → deterministic DSP floor), landing on the **first step whose weights are present and verify** and surfaced under that step's exact `source` value — **surfaced, never silent** — day-one shipped behaviour. | MUSI-21 rev-2 Q4; MUSI-30 acceptance matrix; MUSI-27 parent; MUSI-29 leader ruling |

Thresholds in D6 are **evaluator-owned** and are listed here only so the app knows they will
be measured; the app does not implement or police them (it must not hard-code them into
suggestion logic).

**License labels (verified from MUSI-29 wheel metadata / MUSI-38 F8):** musicnn is
**ISC**-licensed (`License: ISC` in the wheel metadata), not MIT. The LAION CLAP **music**
checkpoint is **cc0-1.0** and lives only in the `laion_clap` package; the native
`transformers` CLAP checkpoints are **apache-2.0** and are a *different* (general-audio)
training target. The CLAP checkpoint/license choice therefore stays **open** (MUSI-38 F1) —
an operator decision. This document keeps `audio.model` as the LAION CLAP music checkpoint
and does **not** substitute a native `transformers` checkpoint.

---

## 2. Analysis-before-pure-suggest wiring

### 2.1 Current state

`IngestionService.scan()` (`src/musigtagger/app/ingest.py`) iterates scanner results and calls
`provider.suggest(item.descriptor)` directly. The scanner builds a `TrackDescriptor` with
`features=None`; Phase 1 providers receive `None` and must not require features
(`src/musigtagger/contracts/track.py`, `src/musigtagger/contracts/provider.py`).

`SuggestionProvider.suggest` is a **pure** function: no file writes, no network, no database,
no UI, no log emission *inside the call* (`contracts/provider.py`; `CONTRACTS.md` §2).

### 2.2 Proposed state

Introduce a **feature-extractor port** so that all Phase 2 I/O and inference happens *before*
the pure provider call, once per track, and providers stay pure:

```python
class FeatureExtractor(Protocol):
    """Port: read + analyse one audio file, returning a descriptor with features.

    This is the ONLY Phase 2 boundary where running model inference over decoded
    audio is allowed, and it is read-only and WAV-PCM-only: it consumes the
    already-decoded PCM staged by the app ingest layer (see below) and never
    decodes source formats itself. It must not write audio files, write tags,
    write the database, or emit events; it returns data only.
    """
    def extract(self, descriptor: TrackDescriptor) -> TrackDescriptor: ...
```

Wiring (in `ingest.py`, the same per-track loop that already calls providers):

1. If an extractor is configured, run `descriptor = extractor.extract(descriptor)` **once**
   per track, before the first provider runs. The result carries
   `descriptor.features = AudioFeatures(...)` (built with `dataclasses.replace`, since both
   types are frozen).
2. Pass the feature-bearing descriptor to every configured provider, in order.
3. Persist `features` with the track row (the `tracks.features_json` column already exists
   and already serialises `descriptor.features.extra` — see `store.upsert_track`). Full
   `AudioFeatures` persistence is a v4 schema proposal (§5).
4. Emit suggestions from outside the provider call, exactly as today.

**Config delta (additive):** add `feature_extractor_spec: str | None = None` to
`AppConfig` and a `--feature-extractor module:attr` CLI flag, resolved by the same
`load_object` / `instantiate` machinery already used for `--scanner` / `--provider`.
When absent, the loop is byte-for-byte the Phase 1 path.

**Backward compatibility:** the extractor is optional. No change to `SuggestionProvider`,
`TrackDescriptor`, or `AudioFeatures` is required; Phase 1 providers continue to receive
`features=None` when no extractor is configured.

**Invariants preserved:** the engine extractor is a *reader*, not a writer, and is **read-only
and WAV-PCM-only** — it consumes the decoded PCM staged by the app ingest layer and never
decodes source formats itself. The app remains the **sole audio-file writer**: it writes the
bounded temporary WAV PCM (below) and, on apply, the `ApplyService`/`BackupManager` (§8) path.
An extractor that writes audio files is a contract violation, same as a provider that does.

**Source decode → bounded temporary WAV PCM staging (app ingest layer).** Source MP3/FLAC/Ogg
is not decoded by the engine. Before `AudioFeatureExtractor.extract` — and before any pure
`suggest` call — the application ingest layer decodes each source file into a **bounded,
temporary WAV PCM** staging file via a **verified local decoder capability** (**ffmpeg**,
detected and version-checked at startup in the same verified-local pattern as model weights
and the NCM decoder; it is a **local** capability, **not an automatic download and not a
universal assumption** — an absent or unverifiable decoder is an actionable error, mirroring
the existing missing-NCM-decoder handling). The staging is:

- **local** — decode runs on-machine, never through a network service;
- **cancellable** — a track-level cancellation request aborts the decode and removes the
  staged file;
- **self-cleaning** — the staged WAV is removed on success, error, or cancel (best-effort,
  so no staged file is left behind);
- **bounded and out-of-the-way** — it is written only under the app's own temporary area,
  **outside** the source tree and **outside** `protected_roots`;
- **non-mutating** — the conversion never mutates the source file; the source stays
  read-only throughout and the staged WAV is discarded after extraction.

**Unresolved interface fields:**

- `[UNRESOLVED — owned by Tagging Engine Engineer]` The exact per-tag score payload the audio
  model produces, and how it is encoded into `AudioFeatures.extra`
  (`Mapping[str, float | str]`). The application treats `extra` keys as **opaque**: it
  persists them verbatim and never interprets their naming, to avoid re-implementing
  classification. The engine owns the key convention (e.g. whether it is
  `clap.mood.melancholy` or something else).
- `[UNRESOLVED — owned by Tagging Engine Engineer]` The constructor signature of the real
  audio extractor (weights path, device, runtime). The app must not guess it; it is wired
  through the `--feature-extractor` port exactly like the engine scanner/provider are today
  (`CONTRACTS.md` §3.10), with any engine-specific constructor arguments supplied by an
  app-layer adapter, never by duplicating engine logic.

---

## 3. Local weights: location, version, checksum, missing-weight behaviour

### 3.1 Current state

Phase 1 has no model weights. The only network capability is the MusicBrainz release-year
provider, which uses a SQLite cache, not weights (`engine/network.py`,
`db/schema_v2.sql`/`v3.sql`).

### 3.2 Proposed state

**Location (binding D2, macOS default):**

```
~/Library/Application Support/musigtagger/models/<model>@<sha256>/<weights-file>
```

The `musigtagger` application-data base is overridable via a new config field
`models_root: Path` (default = platform app-data dir). The cache is **content-addressed by
SHA-256**, so a different checksum is a *different directory* and can never overwrite a
pinned download.

**Manifest (proposal — shape open for review):** one JSON manifest per model directory,
`<model>@<sha256>/manifest.json`, carrying at minimum:

```json
{
  "model": "laion-clap-audio-v1",
  "version": "1",
  "sha256": "<64-hex>",
  "source_url": "https://... (informational only)",
  "expected_bytes": 123456789
}
```

The app reads the manifest to verify a placement; it never interprets `source_url` beyond
displaying it to the operator.

**Checksum verification:** before first use of a weights directory, the app recomputes
SHA-256 of the weights file and compares it to the manifest. A mismatch means the weights
are **never used** and the pinned directory is **never mutated**; the affected provider is
then treated as **unavailable**, and the same fallback + surfacing in the missing-weight
behaviour below applies. There is **one rule** for "absent" and "corrupt/partial" weights
alike: verification fails → provider unavailable → fallback down the chain → surfaced
summary + provenance. The app never proceeds with unverified weights under any circumstance.

**Missing-weight behaviour (this is the important part):** audio analysis is opt-in (§4).
When a run requests audio analysis but the CLAP weights are **absent or fail verification**,
the run **does not fail fast** — it proceeds down the approved fallback chain (binding
D1/D9):

- **Chain (three distinct `source` values, MUSI-29 ruling):** LAION CLAP zero-shot
  (`audio.model`) → musicnn fallback (`audio.model.musicnn`) → deterministic DSP floor
  (`audio.dsp-rules`, no weights). The run lands on the **first step whose weights are
  present and verify**; the producing provider is surfaced under that step's exact `source`
  value — `audio.model.musicnn` when CLAP is absent/corrupt but musicnn weights are present,
  and `audio.dsp-rules` only when **no** weights are available at all. This is **day-one
  shipped behaviour** (MUSI-21 rev-2 Q4; MUSI-30 matrix).
- **Outcomes available to the operator:**
  1. **Place the weights** — full chain (CLAP primary → musicnn → DSP floor).
  2. **Run metadata-only** (the default) — always available, no audio analysis.
  3. **Run `--audio` without weights** — completes on `audio.dsp-rules`, visibly labeled as
     such.
- **No silent downgrade (the preserved kernel).** The run must **surface** which path
  produced the suggestions, so the evaluation gates (D6) are never corrupted by a hidden
  fallback:
  - a **one-line run summary** names the unavailable `model@version@sha256`, the reason
    (absent vs. verification mismatch), the manual-placement path, and the provider actually
    used (the MUSI-30 matrix check);
  - **per-suggestion provenance** carries the exact producing step's `source` value
    (`audio.model` / `audio.model.musicnn` / `audio.dsp-rules`) — the `source` field already
    exists on `TagSuggestion`;
  - the **run record** persists the actual providers/models and analysis configuration used,
    so repeatability (pinned configuration) and per-provider agreement reflect real
    behaviour;
  - a run that requested audio but produced **no** audio-derived suggestions must never be
    presented as an audio run, and metadata-only suggestions must never silently stand in
    for audio ones.
- **No auto-download** of weights as a side effect (binding D8). The run never hits the
  network to obtain a model.

**Config delta (additive):** `models_root: Path`, and the audio-mode flag below.

**Backward compatibility:** Phase 1 never touches `models_root`; no weights exist, no
manifest is read, nothing changes.

---

## 4. Opt-in audio mode

### 4.1 Current state

Phase 1 is metadata-only by construction; the default provider wiring is
`MetadataSuggestionProvider` + (unless `--no-network`) `MusicBrainzReleaseYearProvider`
(`app/ingest.py::default_providers`).

### 4.2 Proposed state

- **Config flag:** `audio_enabled: bool = False` (`--audio` on the CLI). Default `False`, so
  the default run is exactly Phase 1.
- **Taxonomy-pin gate:** audio mode requires a library pinned to taxonomy **≥ `1.1.0`** (the
  version that carries the `phase2_available` markers — see §5.2). `--audio` against a
  `1.0.0`-pinned library is a **hard, explained error**, never a silent no-op; a `1.0.0`-
  pinned library structurally never sees an audio provider (MUSI-30 matrix).
- **When enabled:** the default wiring adds the engine audio feature extractor + the engine
  audio suggestion provider(s) — `audio.model` (CLAP primary) → `audio.model.musicnn`
  (fallback) → `audio.dsp-rules` (deterministic DSP floor, binding D1/D9) — in addition to
  the metadata provider. The metadata provider remains so Phase 1 suggestions are never
  lost.
- **Run record:** an audio run persists the **analysis configuration** that produced its
  results — model id, model version, weights SHA-256, and the runtime/device identifier —
  so repeatability (D6) can be verified. This lives in the proposed v4 `runs` table (§6).
- **Weights prerequisite:** enabling audio when weights are absent or fail verification
  follows §3.2 — the run completes on the first step whose weights are present and verify
  (`audio.model.musicnn` when only CLAP is unavailable; `audio.dsp-rules` when no weights
  exist), surfaced by the one-line summary + per-suggestion provenance + run record. There
  is no fail-fast and no silent downgrade; unverified weights are never loaded.

**Backward compatibility:** `audio_enabled=False` (the default) changes nothing; existing
libraries, events, and tests run exactly as today.

**Unresolved interface fields:**

- `[UNRESOLVED — owned by Tagging Engine Engineer]` The runtime/device identifier string
  format stored on the run record (e.g. `"cpu"/"mps"/"cuda:0"` plus driver/model info).
  The app stores whatever string the engine reports verbatim and never invents one.
- `[UNRESOLVED — owned by Tagging Engine Engineer]` The availability-probe shape behind the
  evaluator's `model_available() → (bool, reason)` wording, and how the app learns a
  provider-unavailable reason (absent vs. verification mismatch) for the one-line summary.

---

## 5. Per-library opt-in taxonomy `1.1.0` re-pin

### 5.1 Current state

- `AppConfig.taxonomy_version` defaults to `"1.0.0"` (`app/config.py`); `TaxonomyService`
  loads exactly that version (`app/taxonomy_service.py`, `PHASE1_TAXONOMY_VERSION`).
- `LibraryStore._pin_taxonomy` pins once, insert-only, and raises `TaxonomyPinError` if the
  configured version differs (`app/store.py`). There is no re-pin path.
- Every persisted suggestion already records its `taxonomy_version` in the `suggestions`
  row (`store.add_suggestion`), and every event carries `taxonomy_version` (§7). This is the
  property that makes a safe re-pin possible.

### 5.2 Proposed state

Add a **deliberate, auditable, opt-in re-pin** operation. It is a command the operator runs,
never an automatic side effect of opening the library:

- `LibraryStore.repin_taxonomy(from_version, to_version, *, actor, clock)` (or a thin
  `TaxonomyService`/CLI wrapper around it). It:
  1. Refuses to run unless `from_version` equals the currently pinned version.
  2. Enforces the taxonomy bump table (`taxonomy/FORMAT.md`):
     - **PATCH / MINOR forward** (`1.0.0` → `1.1.0`): allowed. MINOR adds a facet/marker and
       never renames or removes existing tag ids, so every existing applied/suggested tag id
       remains valid in the new version.
     - **Downgrade** (any `new < old`): refused — the older version may not know newer tag
       ids, and a library must never silently accept unknown tags.
     - **MAJOR** (rename/remove/remap): refused here; that requires a separate leader-owned
       remap task (out of scope for this proposal).
  3. Writes the new active pin and appends an **audit record** to a new `taxonomy_pins`
     table (proposed v4, §6): `(from_version, to_version, actor, at)`.
  4. Emits a new **`taxonomy_repin` event** (additive event family, §7) with
     `from_version` / `to_version` / `actor` / timestamp.

**Preserving historical suggestions/events:** re-pin changes **only the active pin for
future rows**. Existing `suggestions.taxonomy_version` values and emitted events keep their
original version — the app must **never rewrite** them. Because each row already carries its
own version, evaluation can still tell which version produced which suggestion/outcome after
a re-pin. The same "active pin vs. recorded pin" distinction already exists today: validation
uses the *active* pin at write time, and history uses the *recorded* pin.

**`1.0.0` keeps operating:** nothing in this proposal removes or degrades `1.0.0`. A
`1.0.0`-pinned library keeps running exactly as today; the re-pin to `1.1.0` is a separate,
explicit operator action.

**Backward compatibility:** libraries pinned at `1.0.0` are untouched. The app still refuses
to mix versions (`TaxonomyPinError`) unless the explicit re-pin command is used. No existing
table changes; `taxonomy_pins` is additive.

**`1.1.0` content is settled (not unresolved).** The published
`taxonomy/taxonomy-1.1.0.json` (MUSI-28, on `main`) is the accepted Phase 2 taxonomy:
per-facet `phase2_available` markers only (`genre`, `mood`, `activity` = true; `era`,
`origin`, `personal` = false), `schema_version` 1, the unchanged 160-tag vocabulary, and
**no `texture` facet**. The app consumes this document as-accepted and does not re-guess its
content; the `phase2_available` marker is the per-facet opt-in the app reads for
audio-derived suggestions, and it is the pin target that gates audio mode (§4.2).

**Unresolved interface fields:**

- `[UNRESOLVED — owned by Evaluation & Review Agent]` Whether the evaluator requires the
  `taxonomy_repin` event, and the exact envelope fields it wants. The app proposes a minimal
  additive envelope (§7); the evaluator owns any additional required fields.

---

## 6. Versioned result/cache storage with fingerprint invalidation

### 6.1 Current state

Schema is at **v3** (`db/migrations.py::SCHEMA_VERSION = 3`). Caching that exists today:

- `release_date_cache` (v2) + `query_version` (v3) — the MusicBrainz lookup cache.
- `tracks.features_json` — already stores `AudioFeatures.extra` JSON (the *extra* map only,
  not the typed feature slots).

There is no audio-analysis result cache and no run-state table.

### 6.2 Proposed state (proposed schema **v4**, additive)

Two new tables plus one audit table, all additive and forward-only through the existing
migration runner (`db/migrations.py`):

1. **`analysis_cache`** — versioned audio-analysis results, keyed by fingerprint.

   | Column | Purpose |
   |---|---|
   | `fingerprint` | `sha256(size ‖ mtime_ns ‖ analysis_config)` — see below |
   | `track_id` | FK to `tracks` (nullable for cache rows created before track upsert) |
   | `analysis_config_json` | `{model, model_version, weights_sha256, extractor_version, runtime_device}` |
   | `features_json` | full `AudioFeatures` (typed slots + `extra`) as JSON |
   | `created_at`, `updated_at` | audit |

   **Fingerprint** = `sha256(file_size_bytes ‖ mtime_ns ‖ sha256(analysis_config_json))`.
   Any change to the file (size/mtime) or to the analysis configuration (model, version,
   weights, extractor, device) is a cache miss → re-analyse. Two different configurations
   can never share a row. The `analysis_config_json` must record the **actual** provider
   step used (not merely the requested chain), so an `audio.model.musicnn` or
   `audio.dsp-rules` fallback result is never reused under an `audio.model` identity and
   vice versa — provider identity feeds the cache key.

   The cache stores **results only, never audio bytes**; it is disposable — deleting it only
   costs re-analysis, never correctness, and never touches a source file.

2. **`runs`** — progress / cancellation / resumption state (§7).

3. **`taxonomy_pins`** — the re-pin audit trail (§5.2).

**Cache-invalidation semantics (the contract, not an implementation choice):**

- A cache row is valid **iff** its fingerprint matches the current file and configuration.
- A mismatch means *re-analyse*, never *reuse*. There is no "stale but acceptable" mode for
  audio results, because audio results feed evaluation gates (D6).
- Cache reads/writes are best-effort for performance but correctness never depends on a
  cache hit.

### 6.3 Migration numbering — read carefully

This document is a **contracts** delta, not a SQLite migration. The only schema change it
proposes is the **next free migration, v4** (after v1 index/review/batches, v2
`release_date_cache`, v3 `query_version`). Per `CONTRACTS.md` §5, schema changes after v1 are
**escalated before merge**; this PR does **not** allocate v4 in production code, does not add
`schema_v4.sql`, and does not bump `SCHEMA_VERSION`. It only records that v4 is the next free
number and what it would contain, so the reviewer can approve the *shape* without the
implementation landing here.

**Unresolved interface fields:**

- `[UNRESOLVED — integration decision, propose default for review]` Fingerprint strength:
  this proposal defaults to `size + mtime` (cheap, correct for the app's single-writer
  model). A content-hash mode (`--verify-cache`) is proposed as an opt-in for paranoid
  verification. The final default is an integration decision, not an app-internal guess.
- `[UNRESOLVED — owned by Tagging Engine Engineer]` Whether the audio extractor needs to
  expose a "re-extract this single track" entry point for cache misses, or whether the app
  calls the same `extract()` port and the cache lives entirely app-side. The app-side cache
  is proposed here so the engine stays read-only; the engine owns the extraction entry point
  contract.

---

## 7. Progress, cancellation, and resumption

### 7.1 Current state

`IngestionService.scan()` is a synchronous loop; there is no progress reporting, no
cancellation, and no resumption. `ScanReport` is returned only when the loop finishes
(`app/ingest.py`). Apply/undo already have resumable batches (`pending/completed/failed/
undone` — `store.py::BATCH_STATES`).

### 7.2 Proposed state (all additive, all app-owned)

**Progress.** The proposed v4 `runs` table records one row per run:

| Column | Purpose |
|---|---|
| `id` | run id (the existing `run_id`) |
| `kind` | `scan` / `analyze` / `apply` / `undo` |
| `status` | `running` / `completed` / `failed` / `cancelled` |
| `progress_done`, `progress_total` | per-track counters |
| `analysis_config_json` | for `analyze` runs: the §6 config **plus the actual providers/models used** (which fallback step produced the audio suggestions) |
| `started_at`, `updated_at`, `finished_at` | timestamps |

The UI polls `runs` (no polling library needed — the existing webapp already serves local
state). The **one-line run summary** (§3.2) is persisted on the run record (e.g. a `summary`
text column), so the surfaced fallback reason is retained rather than printed and lost.
Progress is also emitted as best-effort events (§8), so a broken event log can never block a
run (`CONTRACTS.md` §4.5).

**Cancellation.** A cooperative cancel token (`threading.Event`) is checked **between tracks**
in the scan/analyze loop. On cancel: the run row is marked `cancelled`, partial results are
kept (mirroring a `failed` batch), and no file is left half-written. Cancellation never
bypasses the backup/write atomicity guarantees (§8).

**Resumption.** A `cancelled`/`failed` `analyze`/`scan` run can be resumed: the app reads
`runs.progress` (the set of completed track paths) and re-processes only unfinished tracks.
Apply/undo resume through the existing `failed`-batch retry path; this proposal does not
change it.

**Backward compatibility:** Phase 1 runs create no `runs` rows (or lazily create one per
scan); no existing table changes, so an existing DB migrates to v4 without touching old
data.

**Unresolved interface fields:**

- `[UNRESOLVED — owned by Tagging Engine Engineer]` Cancellation granularity *inside* a
  single file's extraction/inference. The app proposes track-level cancellation; if the
  engine wants to make a long inference cancellable mid-file, it must expose that hook.
  Until it does, the app checks cancellation between tracks only and documents that
  limitation.

---

## 8. Provenance / evidence / confidence display

### 8.1 Current state

`TagSuggestion` carries `tag_id`, `confidence`, `source`, `evidence`; the review UI shows one
row per suggestion with facet, label, confidence, source, evidence, and status
(`contracts/suggestion.py`, `docs/APP.md` "Review workflow"). Events carry the same fields.

### 8.2 Proposed state (display contract only — no suggestion logic)

- **Provenance line.** For audio-derived suggestions the review card shows, per suggestion:
  the exact producing step's `source` (`audio.model` / `audio.model.musicnn` /
  `audio.dsp-rules`), the model id + version + weights SHA-256 (read from the §6 run record,
  never guessed), and the provider's `confidence` and `evidence` verbatim.
- **Evidence stays specific and honest.** Evidence for audio suggestions must be a short,
  self-contained justification (e.g. `"CLAP audio match (laion-clap-audio-v1@<sha256>): top
  genre.hip-hop score 0.62"`), never a free-form paragraph. The app displays `evidence`
  verbatim; it does not generate or rewrite it.
- **Confidence squash is engine-owned.** The app displays whatever `confidence` the provider
  reports. The binding 0.70 cap (D3) is applied by the **engine** before the suggestion
  reaches the app; the app must not recompute or re-cap confidence itself.
- **No free-form reference/enrichment panel (binding D4).** The UI has exactly one
  suggestion lane: taxonomy-constrained tag suggestions. No ambient free-text description,
  no reference pane, no model-explanation box. This is a "must not" carried from the
  operator ruling and enforced by not building the surface.

**Backward compatibility:** no event/schema field changes; this is rendering and a
non-functional requirement.

---

## 9. Discrepancy review items (one per material discrepancy)

### 9.1 Current state

There is no discrepancy concept. Review states are the five frozen states
(`suggested/accepted/edited/rejected/applied`); transitions are
`suggested → accepted | edited | rejected` and `accepted | edited → edited | rejected`
(`app/review.py`), with `accepted|edited → applied` happening in the write path.

### 9.2 Proposed state

**The application raises at most one review item per (track, facet) where the audio model
*materially* disagrees with existing track evidence.** "Material" means the model's claim and
the existing evidence map to **different canonical tags** under the pinned taxonomy, **and**
the difference is **not** one of the binding paraphrase cases from the MUSI-30 matrix §5
discrepancy rule:

- **Synonym/alias folding is an app capability, not classification.** The app already
  resolves canonical labels and aliases (`TaxonomyService.tag_id_for_label`). If the model's
  tag and the existing tag resolve to the same id or are aliases of each other, that is a
  *paraphrase*, **not** a discrepancy, and **no** review item is raised.
- **Ancestor–descendant hierarchy is paraphrase, not discrepancy.** If the model's tag and
  the existing tag are in an ancestor–descendant relationship under the pinned taxonomy
  (e.g. a genre parent vs. its child), that is a *paraphrase*, **not** a discrepancy, and
  **no** review item is raised.
- **Embedding-similarity ≥ τ is paraphrase, not discrepancy — `[UNRESOLVED — owned by
  Evaluation & Review Agent]`.** The matrix §5 also excludes claims whose embedding
  similarity is at or above a threshold τ. This criterion cannot be implemented by
  `tag_id_for_label` + taxonomy-hierarchy folding alone (it needs an embedding model), and
  τ is undefined; the matrix assigns **no τ** and this document assigns **none**. Until the
  operator chooses the τ value and embedding scope, **U4 cannot implement or claim a
  complete material-discrepancy rule** — the exclusion stays open and is not silently
  retired.
- **High-confidence existing evidence only.** A review item is raised only when the existing
  evidence's stored `suggestions.confidence` is **≥ 0.70 (inclusive)** — the operator-approved
  cutoff. Existing evidence below 0.70 does **not** trigger (0.69 is below the cutoff; 0.70
  triggers). This threshold applies to the **existing** evidence's own stored confidence and
  is **distinct from** the engine's D3 audio-confidence cap of 0.70, which caps the audio
  model's *emitted* confidence and does **not** set the existing-evidence cutoff — the two
  0.70 values are independent decisions.
- **Exactly one item.** When a material discrepancy exists, the app emits a single review
  item for that (track, facet), not one per conflicting suggestion and not a merged
  "best guess". The item carries: the facet, the model's claim (`tag_id`, `confidence`,
  `evidence`), the conflicting existing evidence (`tag_id`, `source`), and a
  `needs_review` marker. The human resolves it through the ordinary review state machine;
  the discrepancy item is not a new review state (the five states stay exactly as they are).
- **Deduplication:** multiple models/sources disagreeing on the *same* facet collapse to the
  same single item, listing the claims.

**Backward compatibility:** no change to the five review states or to `suggestions`; the
discrepancy item is additive (a proposed v4 `review_items` table + a new event family, §8).

**Unresolved interface fields — coordinate through the parent (MUSI-27), do not guess:**

- `[UNRESOLVED — owned by Tagging Engine Engineer]` The **proposed payload**: whether the
  engine returns a structured `Discrepancy` value (with the model's claim + the evidence it
  contradicts) for the app to render, or whether the app must derive disagreement from raw
  suggestions + existing embedded metadata. The app **must not** invent a disagreement rule;
  it consumes the engine-owned payload if one is defined, and until then treats each
  conflicting suggestion as an ordinary suggestion (review resolves it) rather than guessing
  a discrepancy.
- `[UNRESOLVED — owned by Evaluation & Review Agent]` The **observations**: how the
  evaluator counts/scopes "material discrepancy" for the D6 gates, and what fields it needs
  in the discrepancy event. The app proposes a minimal additive envelope; the evaluator owns
  the semantics.
- `[UNRESOLVED — owned by Evaluation & Review Agent]` The **embedding-similarity ≥ τ
  paraphrase exclusion** (§9.2): the τ threshold value and the embedding model/scope. The
  matrix leaves τ open and the app cannot compute embedding similarity today, so U4 cannot
  claim a complete material-discrepancy rule until the operator decides.

---

## 10. Preserved Phase 1 invariants (not negotiable)

This proposal adds a *reader* (the feature extractor) and additive storage; it changes none
of the following, which remain exactly as in `CONTRACTS.md` §3 and `docs/APP.md`:

1. **Sole writer.** The application (`ApplyService`/`BackupManager`) remains the only
   component allowed to modify audio files. The engine/extractor may read audio for
   analysis; it may never write.
2. **Mandatory backup before any write batch.** Unchanged. Audio features never trigger a
   write by themselves; writes still flow through the backed-up apply path.
3. **Byte-exact undo.** Unchanged. Audio analysis adds no tag writes outside the existing
   backup/undo machinery.
4. **Five review states.** `suggested/accepted/edited/rejected/applied` — unchanged. The
   discrepancy item (§9) is a *review item*, not a sixth state.
5. **Original music protection.** `protected_roots` (default `/test-data/music-source`)
   still refuse every write, including any path the audio extractor or cache might touch.
   Cache/weights live under the app-data/models roots, never inside a protected library.
6. **Engine never writes; app never classifies.** The extractor/provider do inference and
   return data; the app orchestrates, persists, displays, and writes. No layer duplicates the
   other's job.

---

## 11. Model download / manual placement (concrete proposals, no auto-acquisition)

**Manual placement (supported in this proposal's target stage):**

1. Operator obtains weights out-of-band and places them at
   `<models_root>/<model>@<sha256>/<weights-file>` plus a `manifest.json` (§3.2).
2. A verification command (`models verify <model>@<version>`) recomputes SHA-256 and prints
   pass/fail. **No network access.**
3. A successful verify is the only way audio mode enables for that model.

**Download (proposal only, explicitly NOT implemented in this stage):**

- A future `models fetch <model>@<version>` command that downloads from the manifest's
  `source_url`, verifies SHA-256, and writes into the content-addressed cache layout.
- This is a **proposal for a later stage**; it must never run automatically as a side effect
  of `scan`/`analyze`, and it is out of scope for the implementation plan below.

**Non-negotiable:** no automatic acquisition of weights in this stage (binding D8). A scan
must never hit the network to obtain a model.

---

## 12. Event-stream deltas (additive)

All additions bump nothing; existing families keep `event_version: 1`. New families use a
new additive shape. Removing/renaming existing fields remains a contract change
(`CONTRACTS.md` §4).

Proposed new event families (envelopes minimal, evaluator may require more fields — §13):

```json
// analysis: one per analysed track, emitted outside the extractor/provider calls
{ "event": "analysis", "event_version": 1, "occurred_at": "...", "run_id": "...",
  "track": { "path": "...", "format": "flac" },
  "analysis_config": { "model": "laion-clap-audio-v1", "version": "1",
                       "weights_sha256": "...", "runtime_device": "..." } }

// taxonomy_repin: one per explicit re-pin
{ "event": "taxonomy_repin", "event_version": 1, "occurred_at": "...",
  "from_version": "1.0.0", "to_version": "1.1.0", "actor": "local-user" }

// discrepancy: one per material discrepancy (single review item)
{ "event": "discrepancy", "event_version": 1, "occurred_at": "...", "run_id": "...",
  "track_path": "...", "facet": "genre",
  "claims": [ { "tag_id": "genre.hip-hop", "confidence": 0.62,
                "source": "audio.model", "evidence": "..." },
              { "tag_id": "genre.rock", "source": "metadata.embedded",
                "evidence": "ID3 TCON='Rock'" } ] }
```

`analysis` and `discrepancy` are best-effort like all events (§4.5); a broken log cannot
block a run.

---

## 13. Summary of unresolved interface fields

These are deliberately **not guessed** in this proposal. Each must be settled through the
parent issue (MUSI-27) by the owning specialist before the corresponding implementation
unit starts. Rows 6 and 12 are now **settled** (MUSI-28 and the MUSI-29 leader ruling
respectively) and are retained only so the field numbers referenced by the implementation
plan stay stable.

| # | Field | Owner |
|---|---|---|
| 1 | `AudioFeatures.extra` per-tag score key naming/encoding | Tagging Engine Engineer |
| 2 | Audio extractor constructor signature (weights path, device, runtime) | Tagging Engine Engineer |
| 3 | Runtime/device identifier string on run records | Tagging Engine Engineer |
| 4 | Structured discrepancy **proposed payload** (who computes material disagreement) | Tagging Engine Engineer (coordinated via parent) |
| 5 | Cancellation granularity inside extraction/inference | Tagging Engine Engineer |
| 6 | ~~Taxonomy `1.1.0` content~~ **settled**: per-facet `phase2_available` markers only (`genre`/`mood`/`activity` true; `era`/`origin`/`personal` false), `schema_version` 1, unchanged 160-tag vocabulary, **no `texture` facet** — see `taxonomy/taxonomy-1.1.0.json` | Tag Taxonomy Designer (accepted, MUSI-28) |
| 7 | Discrepancy/audio **observations** + event fields the evaluator requires. The **numeric high-confidence threshold** for existing evidence is **settled** at stored `suggestions.confidence ≥ 0.70` (inclusive); the **embedding-similarity ≥ τ** paraphrase exclusion in §9.2 remains open (no τ assigned) | Evaluation & Review Agent |
| 8 | `taxonomy_repin` event necessity and envelope | Evaluation & Review Agent |
| 9 | Cache fingerprint default (size+mtime vs content hash) | Integration decision (proposed default: size+mtime + opt-in `--verify-cache`) |
| 10 | Model `manifest.json` exact schema | Integration decision (minimal shape proposed in §3.2) |
| 11 | Availability-probe shape / how the app learns a provider-unavailable reason (`model_available()→(bool,reason)`) | Tagging Engine Engineer |
| 12 | ~~Provider-id granularity~~ **settled**: three distinct `source` values — `audio.model` (CLAP primary) → `audio.model.musicnn` (musicnn fallback) → `audio.dsp-rules` (deterministic DSP floor); the run lands on the first step whose weights are present and verify | Tagging Engine Engineer (leader ruling, MUSI-29) |

---

## 14. Out of scope for this proposal

- Implementation of any of the above (this is a contracts + plan PR only).
- Allocating/creating migration v4 in production (`schema_v4.sql`, `SCHEMA_VERSION` bump).
- Automatic weight acquisition / network download in this stage.
- Confidence-squash implementation (engine-owned; the app only displays).
- The evaluation harness itself and the D6 gate implementation (evaluator-owned).
- MAJOR-taxonomy remap tooling (leader-owned, separate task).
