# Phase 2 acceptance matrix — Mac (independent)

Author: Evaluation & Review Agent. Issue: MUSI-30. Status: independent acceptance
plan, **not** final product acceptance. This document is the single authoritative
reconciliation of the Phase 2 acceptance gates; it separates what is operator-approved
and binding from what is still proposed, and it does not settle any product/acceptance
change itself — those are surfaced as a bounded decision list (§8).

**Revision (MUSI-44, 2026-12-08):** incorporates the operator's newly approved
existing-metadata discrepancy cutoff — stored pre-existing
`suggestions.confidence ≥ 0.70`, inclusive — and corrects the musicnn license label
from MIT to **ISC**. τ and the embedding model/scope remain **unresolved and
operator-owned**. See §2(a), §5, §5.1, §8.

**Revision (MUSI-44 addendum, leader reconciliation, 2026-12-08):** §2(d) now
records the **verified** license identity — the LAION CLAP music checkpoint is
**cc0-1.0**, the native `transformers` general-audio checkpoints are **apache-2.0** —
while the checkpoint/backend choice stays an open operator decision; §5 gains a
traceable **U3/F4** staging/safety row (app-owned local MP3/FLAC/Ogg → bounded
temporary WAV PCM via verified local ffmpeg, before read-only WAV-only `extract`
and pure `suggest`). See §2(a), §2(d), §5.

Sources reconciled: MUSI-20 rev-2 / addendum / consolidation thread
(`01a1ecbb-29e2-7117-b371-c80efd7c16eb`), MUSI-18 operator decisions
(`01a1ecb5`, `01a1ecbb-8461`, `01a1ecc1`, `01a1ecc8`, `01a1ecd0`), MUSI-21 rev-2 +
leader rulings (`01a1ecc0-cef7-7056-a691-edce8cf75aea`), MUSI-19 leader approval
(`01a1ec9e-170e-7a38-8382-9a838e2fed41`), MUSI-22 rev-1 design
(`01a1ecd0-37d4-7e8d-9d99-ca3a249e19a9`), and the current repository
(`CONTRACTS.md`, `evaluation/evalharness/thresholds.py`, checked-in v0.3 report).

---

## 1. Baseline verification (read-only, this run)

- **Unit suite reproduced on this worktree: 245 passed + 1 optional PyYAML skip
  (246 total), `OK`** — but only with the macOS-specific environment already
  documented in MUSI-24: `TMPDIR=/private/tmp` and loopback
  `NO_PROXY=127.0.0.1,localhost,::1`. Without those, 4 failures + 4 errors appear
  (see §7 finding F1).
- **Checked-in v0.3 Phase 1 report (47-track set) read and confirmed** as the
  recorded baseline: precision 93.6% (44/47), coverage 93.6%, batch completion
  100%, taxonomy conformance 100%, safety pass, era recall 47/47. The 47-track
  audio data itself is not present in this worktree (it lives in the Mac
  `data/` directory, outside Git), so the end-to-end 47-track run was **not**
  re-executed here — labelled unavailable in §2(d).

---

## 2. The authoritative matrix

### (a) Operator-approved binding gates — may not be weakened

**Phase 1 baseline (approved 2026-11-17, `thresholds.py`):**

| Gate | Approved value |
|---|---|
| Suggestion precision (overall) | ≥ 75% |
| Coverage (tracks with ≥1 usable tag) | ≥ 85% |
| Batch completion | = 100% |
| Taxonomy conformance | = 100% |
| Source-root writes | 0 |
| Corruption incidents | 0 |
| Undo success | 100% |

**Phase 2 decision #4 thresholds (approved 2026-11-18, `01a1ecb5`):**

| Feature gate | Approved value |
|---|---|
| Tempo MAE | ≤ 1.0 BPM |
| Tempo within ±2 BPM | ≥ 90% |
| Tempo octave error | ≤ 5% (reported separately) |
| Key accuracy (enharmonic-normalized) | ≥ 80% |
| Mode accuracy (on correct-key clips) | ≥ 85% |
| Energy rank correlation (Spearman) | ≥ 0.90 |
| Mapping conformance | 100% |
| Determinism | 100% |

| Tag-level gate | Approved value |
|---|---|
| Audio-source precision (per facet) | ≥ 60% |
| Combined precision (all sources) | ≥ 75% |
| Coverage on metadata-empty tracks | ≥ 70% |
| Calibration | ECE ≤ 0.10 **and** monotone **and** bin extremes |

**Binding non-numeric decisions (all operator-made 2026-11-18):**

- **Option B:** a local SOTA audio-tagging model ships as the product provider.
  **Primary = LAION CLAP music checkpoint (zero-shot); fallback = musicnn (ISC);
  DSP/rule floor** always available (MUSI-18 `01a1ecd0`, MUSI-21 ruling `01a1eccf`).
  musicnn license corrected from MIT to **ISC** per verified `musicnn-0.1.0` wheel
  metadata (MUSI-38/MUSI-42); the LAION CLAP music-checkpoint license is verified
  **cc0-1.0** (the native `transformers` general-audio checkpoints are
  **apache-2.0**, a *different* training target), and the checkpoint/backend
  choice remains a separate unresolved operator decision — the matrix does not
  substitute a native checkpoint.
- **Runtime budget approved as provisional** — ≤ 10 s/track CPU, ≤ 3 s/track MPS;
  binding only after the implementation spike measures real numbers.
- **Taxonomy 1.1.0:** additive `phase2_available` facet markers
  (genre/mood/activity true; era/origin/personal false), schema_version stays 1,
  **opt-in per-library re-pin, no automatic migration, history preserved**
  (decision #6; MUSI-19 `01a1eca7`).
- **Discrepancy flag:** when the model materially contradicts existing track
  evidence *beyond paraphrase* (synonyms/aliases and same-canonical-id excluded),
  raise **one review item**; engine owns the comparison rule, app owns surfacing
  (MUSI-18 `01a1ecc8`, MUSI-21 `01a1eccf`).
- **Discrepancy — high-confidence existing evidence (approved 2026-12-08, operator
  comment `01a2553b-1511`):** an existing metadata claim is high-confidence when its
  stored pre-existing `suggestions.confidence` is **≥ 0.70**, inclusive. This is the
  confidence of the **existing metadata evidence**, distinct from the separate
  **0.70 cap on new audio-suggestion confidence** (engine-design D3 squash/cap,
  unchanged). Material contradictions still collapse to exactly **one review item
  per (track, facet)**. This approval settles only the existing-evidence cutoff — it
  is **not** approval for PR #8 merge or for any CLAP/musicnn implementation path.
- **Reference/enrichment lane cancelled.** No ambient free-form content; taxonomy
  constrained tag suggestions are the only suggestion lane (MUSI-18 `01a1ecc8`).
- **First increment ships model + DSP fallback together**; the weights-missing path
  (`audio.dsp-rules`) is a day-one shipped behavior (MUSI-21 `01a1eccf`).
- **Contracts-v2 §3.1–§3.8** land as one revision, single change window
  (MUSI-21 `01a1eccf`).

### (b) Proposed semantic/numerical changes awaiting approval

| # | Item | Proposal | Recommendation | Consequence if declined |
|---|---|---|---|---|
| P1 | Reference-agreement thresholds | Rename "precision" → **reference-agreement rate (RAR)**; raise to **audio RAR ≥ 75% vs disjoint 2-of-2 consensus, combined RAR ≥ 85%** (replacing 60/75) | Approve 75/85; keep 60/75 as floor | Holding 60/75 under agreement semantics is weaker than the original precision intent (model–model agreement overstates human precision) |
| P2 | Calibration timing | Pre-ship calibration runs against reference labels (proxy); **binding ECE ≤ 0.10 verdict moves post-deployment** (confidence → live accept-rate), with a reference-drift check (>20 pts over ≥100 suggestions) as the safety net | Approve post-deployment sign-off + drift check | Pre-ship calibration is unverifiable without human outcomes; this is a genuine pre-ship weakening |
| P3 | Determinism for a neural provider | Restate "100%" as **pinned model + pinned runtime + same device class ⇒ identical output**; CPU-float32 default deterministic; MPS opt-in = device-stable; cross-version = versioned-stability report, not a hard gate | Approve pinned-runtime restatement | The unconditional 100% gate is unsatisfiable for any neural provider |
| P4 | Evaluation dataset size/resources | Reference-labeled real subset **150 tracks** (90 metadata-empty / 60 metadata-bearing); local panel **Essentia + musicnn [+ Qwen optional]**; ~9 GB disk / 16 GB RAM; $0 marginal | Approve 150 + local panel; API fallback (Gemini) needs separate privacy sign-off (default no) | 47-track set cannot carry per-facet RAR/coverage with usable confidence |
| P5 | Weights acquisition | **Opt-in pinned download with recorded SHA-256 + license display** (bundled / manual placement are the alternatives) | Approve opt-in pinned download | First-run download is a network call in setup (not tagging); cold-start must include it |
| P6 | Runtime budget | Keep ≤10 s CPU / ≤3 s MPS **provisional**; bind cold/warm separately after MUSI-29 spike; add `duration_ms` to events | Keep provisional; never average cold+warm | Binding without measurement would make an unsupported gate |

### (c) Post-deployment observations (armed now, fired later)

- **Reference-drift check:** observed live accept-rate on audio suggestions vs
  pre-ship RAR diverging > 20 points over ≥ 100 suggestions → flag "reference
  layer miscalibrated".
- **True precision / true calibration / true correction burden** — only measurable
  from `review_outcome` events after ship (requires operator's opt-in local event
  log export).
- **Provider-characterization data** (shipped model's own synthesized-set scores) —
  reported to the leader as selection evidence, not a gate.

### (d) Unavailable evidence (labelled precisely)

- 47-track audio input not in this worktree → end-to-end re-run not performed here
  (unit suite + checked-in report only).
- No measured CLAP/musicnn latency on the Mac yet → runtime numbers are provisional
  until MUSI-29's spike.
- License labels verified (MUSI-38 F8 / PR #9): the LAION CLAP **music**
  checkpoint is **cc0-1.0** (in the `laion_clap` package); the native
  `transformers` CLAP checkpoints are **apache-2.0** and are a *different*
  general-audio training target. The CLAP checkpoint/license choice therefore
  stays **open** — an operator decision — and the matrix keeps `audio.model` as
  the LAION CLAP music checkpoint; it does **not** substitute a native
  `transformers` checkpoint.
- Reference-panel per-pair agreement (κ) and reference-validation score: not
  measurable until the panel runs.

---

## 3. Reference-agreement reconciliation (60/75 vs 75/85)

- **60/75** is the operator-approved decision #4 (audio precision ≥ 60%, combined
  precision ≥ 75%), originally anchored to *human* labels.
- The redesign (no hand-labeling) re-anchors those to *model consensus*, which is
  systematically easier to hit (shared training-data bias). The two rev-2 postings
  split on whether to rename-only (60/75) or raise (80/85 single-model, 75/85
  two-model).
- **Reconciled recommendation (adopted from the consolidation `01a1ecc6`):**
  **audio RAR ≥ 75% vs a disjoint 2-of-2 panel; combined RAR ≥ 85%.** The approved
  60/75 remain the floor if the operator declines. This is P1 above and is **not**
  settled here.

## 4. Disjoint reference panel (the shipped model must not grade itself)

Rule (MUSI-20 addendum §1): **reference panel ∩ shipped provider = ∅.** Shipped
providers are **CLAP (primary) and musicnn (fallback)**, so a disjoint panel is
**{Essentia (+ Qwen2.5-Omni optional)}**, consensus **2-of-2** when Qwen is added.

⚠️ **F2 — latent conflict to reconcile:** the leader's MUSI-21 Q5 ruling named the
panel as "Essentia + musicnn [+ Qwen]", which includes **musicnn** — the shipped
fallback. Under the circularity rule that is self-grading for the fallback. See §7.

---

## 5. Concrete Mac acceptance checks

Each check is a pass/fail observable for the implementation/review issues; none
weakens a Phase 1 gate.

| Area | Concrete check |
|---|---|
| **No-audio mode** | Default scan stays metadata-only and byte-identical to Phase 1 with all new flags at defaults; `--no-audio` / `audio_enabled=False` yields zero `audio.*` rows/events; `--analyze` against a 1.0.0-pinned library is a hard, explained error (not a silent no-op) |
| **Missing weights** | Factory probe `model_available()→(bool, reason)` reports unavailable; scan continues on DSP fallback with a one-line summary; corrupt/hash-mismatch/partial weights are never loaded; **no network at `suggest()` time** |
| **Audio staging / source decode safety (U3/F4)** | App-owned ingest decodes source MP3/FLAC/Ogg into a **bounded temporary WAV PCM** staging file via **verified local ffmpeg** (detected and version-checked; an absent/unverifiable decoder is an **actionable error**, never an automatic download or universal assumption), **before** the read-only WAV-only engine `extract` and before any pure `suggest` call; staging writes **only outside the source tree and `protected_roots`**, is **cancellable**, is removed on **success/error/cancel** (no staged file left behind), and **never mutates the source**; the engine extractor stays read-only/WAV-PCM-only and the app remains the sole audio writer |
| **Cache identity / invalidation** | Cache key `(path, size, mtime, extractor_id, extractor_version, model_id, model_revision, device_class)`; any field change (incl. CPU↔MPS) forces recompute; unchanged track is an O(1) hit |
| **Cancellation / resume** | Cooperative per-track cancel; a track's cache row + suggestions commit **together** after the track completes (no half-analyzed track); re-run resumes from the first uncached track; analysis writes no audio files and creates no write batch |
| **One discrepancy item** | At most one flag per **(track, facet)**; alias-table / same-canonical-id / ancestor–descendant / embedding-similarity ≥ τ count as paraphrase (NOT a flag); a flag requires **high-confidence existing evidence** = stored pre-existing `suggestions.confidence ≥ 0.70` (inclusive), distinct from the separate 0.70 cap on **new audio-suggestion** confidence (engine-design D3 squash/cap); multiple contradictory sources on one facet collapse to **one** item; resolution routes through normal review/apply, never a direct write |
| **Source protection** | Zero writes under the protected source root; analysis opens audio read-only; app remains sole writer (extractor returns values, never persists) |
| **Taxonomy re-pin / history** | Re-pin is the *only* code path that updates the pin (`repin_taxonomy`); validates every persisted tag id against 1.1.0 first and aborts on any `UnknownTagError`; per-row `taxonomy_version` history preserved; 1.0.0 libraries structurally never see an audio provider |
| **Backup / byte-exact undo** | Every tag write batch is preceded by a backup; undo restores byte-exact tag-frame data; failed batch keeps backups; feature cache + discrepancy rows are analysis state **outside** `tag_backups` |

### 5.1 Discrepancy boundary tests (existing-evidence cutoff)

The high-confidence cutoff is inclusive at 0.70 and applies to **pre-existing**
metadata confidence only. Pass/fail cases for implementation/review:

| Case | Stored existing `suggestions.confidence` | Discrepancy outcome |
|---|---|---|
| Just below cutoff | 0.69 | **Excluded** — no flag |
| At cutoff | 0.70 | **Included** — flags if materially contradictory |
| No existing claim | — (absent) | **Excluded** — cannot contradict an audio claim |
| Alias / same-canonical-id | ≥ 0.70 | **No flag** — paraphrase exclusion takes precedence |
| Ancestor–descendant | ≥ 0.70 | **No flag** — hierarchy exclusion takes precedence |
| Embedding-similarity ≥ τ | ≥ 0.70 | **No flag** — paraphrase exclusion takes precedence |
| Multiple contradictory sources, one facet | mixed ≥ 0.70 | **Collapse to exactly one item** |

**Unresolved (operator-owned):** τ and the embedding model/scope behind the
`embedding-similarity ≥ τ` exclusion are **not** assigned here and remain an open
operator decision. The exclusion itself is retained; only its numeric trigger is
unresolved.

---

## 6. Executable acceptance/checklist plan

**Phase A — pre-implementation (now):** leader reconciles the four stage-1 designs;
operator decides §8 D1–D6; implementation issues gated on accepted taxonomy /
engine / evaluation contracts.

**Phase B — implementation acceptance (when code lands):**
1. Unit/contract suite green with the `TMPDIR`/`NO_PROXY` environment pinned.
2. Feature-level gates on the synthesized set: tempo/key/mode/energy, mapping
   conformance 100%, determinism (DSP path).
3. Reference-agreement on the 150-track subset vs the disjoint panel (per facet,
   with counts), plus panel-diversity κ and reference-validation score.
4. Arm A (metadata-only) reproduces the Phase 1 baseline exactly; Arm B
   (audio-only) / Arm C (all) give coverage gain, precision cost, burden delta.
5. Runtime: cold and warm latency measured separately; `duration_ms` present.
6. Every §5 Mac check executed once, plus the Phase 1 safety smoke re-run.

**Phase C — post-deployment (after ship):** calibration ECE ≤ 0.10 vs live
outcomes; drift check armed; true precision / correction burden from
`review_outcome`; final independent review (assigned later) and re-run after
defect fixes.

---

## 7. Findings (severity order, with responsibility)

| # | Severity | Classification | Finding | Responsibility |
|---|---|---|---|---|
| F2 | **Medium** | architectural / cross-component | Leader Q5 names `musicnn` in the reference panel, but musicnn is the shipped fallback → self-grading for the fallback under the "panel ∩ shipped = ∅" rule. Recommend panel = {Essentia (+ Qwen)}. | Leader (reconcile MUSI-20 rule vs MUSI-21 Q5) |
| F1 | Low | application / integration (test wiring) | Test suite needs `TMPDIR=/private/tmp` + loopback `NO_PROXY` to pass on macOS (else 4F+4E: `/tmp`→`/private/tmp` symlink in `test_writer_safety`, proxy intercept in `test_network_provider`). No production behavior affected. | Application & Integration Engineer (pin env in CI/runner) |
| F3 | Low (evidence gap) | evaluation-data | 47-track audio input absent from this worktree → end-to-end re-run not performed here; baseline asserted from checked-in report + unit suite. | Evaluation (re-run when data path is available) |
| F4 | Info | evaluation-data | Historical "18 mood tags" (MUSI-20 rev-1) is stale; frozen 1.0.0 has **16 mood / 10 activity / 97 genre / 8 era / 29 origin = 160 tags**. Authoritative count confirmed against the file. | none (record only) |

No production code was modified, and no threshold was silently changed.

## 8. Bounded operator decision list

Recommendations are mine to *propose*; each is the operator's to make.

| # | Decision | Recommend | Consequence of the recommendation |
|---|---|---|---|
| D1 | Reference-agreement threshold re-set (P1) | Approve audio RAR ≥ 75% / combined RAR ≥ 85%; 60/75 remain floor if declined | Honest naming; no silent weakening; 60/75 under agreement semantics would otherwise over-claim |
| D2 | Calibration timing (P2) | Approve post-deployment binding calibration + drift check | Pre-ship calibration is proxy-only; drift check is the eventual R measurement |
| D3 | Pinned-runtime determinism (P3) | Approve device-class-scoped determinism, CPU default | Neural providers cannot meet unconditional 100%; cache/undo keys need device_class |
| D4 | Dataset size + reference panel (P4) | Approve 150-track subset + disjoint local panel {Essentia (+ Qwen)} | Rejects hand-labeling as a dependency; local, reproducible, $0 |
| D5 | Weights acquisition (P5) | Approve opt-in pinned download + SHA-256 + license display | First-run network call is setup-only, user-consented |
| D6 | Runtime budget (P6) | Keep ≤10 s CPU / ≤3 s MPS provisional; bind after MUSI-29 spike; cold/warm separate | No unsupported gate; runtime is a measured acceptance dimension |
| D7 | Embedding-paraphrase τ + model/scope | Keep **unresolved**; operator owns τ and the embedding model/scope; do not retire the exclusion | The `embedding-similarity ≥ τ` exclusion stays, but U4/engine code must not invent a τ before the operator decides |
