"""Weight-free, deterministic audio DSP floor for Phase 2 tagging.

This module is the "no weights, no inference" audio signal path. Every value it
produces comes from deterministic numeric recipes over decoded PCM samples, or
from the typed audio features the extractor already populated. It never reads
files, never touches the network, and never imports a learned model.

Two independent halves live here on purpose:

* :func:`compute_dsp_features` — pure DSP over a mono PCM buffer
  (``[-1.0, 1.0]``). Pure Python only (standard library), so the floor runs
  anywhere the engine runs and is deterministic by construction: same samples +
  sample rate -> same features. These are *heuristic proxies*, not trained
  estimates; the floor makes no accuracy claim about them.

* :class:`DspSuggestionProvider` — pure mapping from
  ``TrackDescriptor.features`` to canonical taxonomy suggestions. It consumes
  only the reserved :class:`AudioFeatures` slots plus the ``dsp.*`` extras the
  extractor wrote, performs no I/O, and performs no inference of its own.

The floor is deliberately conservative: it abstains when evidence is weak,
emits only tags in the ``phase2_available`` facets (genre, mood, activity),
obeys the accepted per-facet cardinality, and caps every confidence at
:data:`DSP_CONFIDENCE_CAP` (the binding D3 squash).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from musigtagger.contracts import (
    AudioFeatures,
    SuggestionProvider,
    TagSuggestion,
    Taxonomy,
    TrackDescriptor,
)

#: Taxonomy version this provider consumes. The ``phase2_available`` facets
#: only exist in the accepted 1.1.0 taxonomy, so the provider refuses others.
DSP_TAXONOMY_VERSION = "1.1.0"

#: Stable provider identifier written into every produced suggestion.
DSP_SOURCE = "audio.dsp-rules"

#: Binding D3 confidence squash/cap for every audio-derived suggestion.
DSP_CONFIDENCE_CAP = 0.70

#: Facets the accepted 1.1.0 taxonomy marks ``phase2_available``. The taxonomy
#: loader does not currently expose that marker, so the engine pins the
#: accepted set here (data provenance: ``taxonomy/taxonomy-1.1.0.json``).
PHASE2_AUDIO_FACETS: tuple[str, ...] = ("genre", "mood", "activity")

#: Per-facet cardinality maxima from ``taxonomy/taxonomy-1.1.0.json`` (genre
#: 1-3, mood 0-4, activity 0-3). The loader does not expose ``cardinality``,
#: so the engine pins the accepted maxima here.
_CARDINALITY_MAX: dict[str, int] = {"genre": 3, "mood": 4, "activity": 3}

# ---------------------------------------------------------------------------
# Pure DSP feature computation (no I/O, no weights)
# ---------------------------------------------------------------------------

_FFT_SIZE = 2048
_FFT_HOP = _FFT_SIZE // 2
_MAX_SPECTRAL_FRAMES = 16

_ONSET_FRAME = 1024
_ONSET_HOP = 512

#: Hann window, precomputed once so frame analysis stays deterministic and fast.
_HANN: tuple[float, ...] = tuple(
    0.5 - 0.5 * math.cos(2.0 * math.pi * i / (_FFT_SIZE - 1))
    for i in range(_FFT_SIZE)
)


@dataclass(frozen=True, slots=True)
class DspMeasurement:
    """Raw deterministic DSP values before mapping onto :class:`AudioFeatures`."""

    tempo_bpm: float | None
    energy: float
    valence: float
    danceability: float | None
    rms: float
    zero_crossing_rate: float
    spectral_centroid_hz: float
    spectral_flatness: float
    onset_strength: float


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _fft(values: list[complex]) -> list[complex]:
    """In-place iterative radix-2 Cooley-Tukey FFT (deterministic, stdlib only)."""
    n = len(values)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            values[i], values[j] = values[j], values[i]

    length = 2
    while length <= n:
        angle = -2.0 * math.pi / length
        wlen = complex(math.cos(angle), math.sin(angle))
        half = length // 2
        for start in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(start, start + half):
                u = values[k]
                v = values[k + half] * w
                values[k] = u + v
                values[k + half] = u - v
                w *= wlen
        length <<= 1
    return values


def _spectral_frame_starts(sample_count: int) -> list[int]:
    """Deterministic start offsets for the capped spectral-frame budget.

    Returns up to :data:`_MAX_SPECTRAL_FRAMES` start indices spread evenly across
    the whole ``[0, sample_count - _FFT_SIZE]`` range, so the spectrum reflects
    the entire buffer (intro, body and outro) instead of only its first ~0.4 s.
    The first and last valid offsets are always included when more than one
    frame fits, which keeps the selection bounded and repeatable for any length.
    """
    if sample_count < _FFT_SIZE:
        return [0]
    max_start = sample_count - _FFT_SIZE
    if max_start <= 0:
        return [0]
    count = min(_MAX_SPECTRAL_FRAMES, max_start // _FFT_HOP + 1)
    if count <= 1:
        return [0]
    return [max_start * i // (count - 1) for i in range(count)]


def _average_magnitude_spectrum(samples: Sequence[float]) -> list[float]:
    """Frame-averaged magnitude spectrum (Hann window, capped frame count).

    The fixed frame budget is spread evenly across the whole buffer (see
    :func:`_spectral_frame_starts`), so a long track contributes body/outro
    timbre rather than only its opening frames.
    """
    n = len(samples)
    bins = _FFT_SIZE // 2 + 1
    totals = [0.0] * bins
    frame_count = 0

    for start in _spectral_frame_starts(n):
        frame = list(samples[start : start + _FFT_SIZE])
        if len(frame) < _FFT_SIZE:
            frame.extend([0.0] * (_FFT_SIZE - len(frame)))
        windowed = [frame[i] * _HANN[i] for i in range(_FFT_SIZE)]
        spectrum = _fft([complex(x, 0.0) for x in windowed])
        for k in range(bins):
            totals[k] += abs(spectrum[k])
        frame_count += 1

    if frame_count == 0:
        return [0.0] * bins
    return [value / frame_count for value in totals]


def _spectral_centroid(mag: Sequence[float], sample_rate: int) -> float:
    total = sum(mag)
    if total <= 0.0:
        return 0.0
    bin_hz = sample_rate / _FFT_SIZE
    weighted = sum(k * bin_hz * mag[k] for k in range(len(mag)))
    return weighted / total


def _spectral_flatness(mag: Sequence[float]) -> float:
    eps = 1e-12
    bins = [value for value in mag if value > eps]
    if not bins:
        return 1.0
    log_mean = sum(math.log(value) for value in bins) / len(bins)
    arith_mean = sum(bins) / len(bins)
    if arith_mean <= 0.0:
        return 1.0
    return _clamp(math.exp(log_mean) / arith_mean)


def _rms(samples: Sequence[float]) -> float:
    if not samples:
        return 0.0
    return math.sqrt(sum(x * x for x in samples) / len(samples))


def _zero_crossing_rate(samples: Sequence[float]) -> float:
    if len(samples) < 2:
        return 0.0
    crossings = 0
    previous = samples[0]
    for value in samples[1:]:
        if (previous < 0.0 <= value) or (value < 0.0 <= previous):
            crossings += 1
        previous = value
    return crossings / (len(samples) - 1)


def _onset_envelope(samples: Sequence[float]) -> tuple[list[float], int]:
    """Half-wave-rectified frame-RMS flux, the input to tempo detection."""
    n = len(samples)
    rms_values: list[float] = []
    if n >= _ONSET_FRAME:
        for start in range(0, n - _ONSET_FRAME + 1, _ONSET_HOP):
            frame = samples[start : start + _ONSET_FRAME]
            rms_values.append(math.sqrt(sum(x * x for x in frame) / _ONSET_FRAME))
    if not rms_values:
        rms_values = [math.sqrt(sum(x * x for x in samples) / max(1, len(samples)))]
    onset = [
        max(0.0, rms_values[i] - rms_values[i - 1]) for i in range(1, len(rms_values))
    ]
    return onset, _ONSET_HOP


def _tempo_bpm(
    onset: Sequence[float], hop: int, sample_rate: int
) -> float | None:
    """Autocorrelation-based tempo over the onset envelope; ``None`` if unclear."""
    if len(onset) < 8:
        return None
    min_bpm, max_bpm = 40.0, 200.0
    min_lag = int((60.0 / max_bpm) * sample_rate / hop)
    max_lag = min(int((60.0 / min_bpm) * sample_rate / hop), len(onset) - 1)
    if min_lag >= max_lag:
        return None

    zero_lag = sum(o * o for o in onset)
    if zero_lag <= 1e-12:
        return None

    best_lag = min_lag
    best = -1.0
    for lag in range(min_lag, max_lag + 1):
        value = sum(onset[t] * onset[t - lag] for t in range(lag, len(onset)))
        if value > best:
            best = value
            best_lag = lag

    if best <= 0.0 or best / zero_lag < 0.10:
        return None

    # Octave correction: prefer the half-period lag when its correlation is
    # nearly as strong, so double-time signals don't report 2x the tempo.
    half = best_lag // 2
    if half >= min_lag:
        half_value = sum(onset[t] * onset[t - half] for t in range(half, len(onset)))
        if half_value >= 0.7 * best:
            best_lag = half

    bpm = 60.0 * sample_rate / (best_lag * hop)
    if not (min_bpm * 0.9 <= bpm <= max_bpm * 1.1):
        return None
    return bpm


def compute_dsp_features(
    samples: Sequence[float], sample_rate: int
) -> DspMeasurement:
    """Compute the deterministic DSP floor features for a mono PCM buffer.

    ``samples`` are floats in ``[-1.0, 1.0]`` (the extractor decodes, downmixes
    and normalises). ``sample_rate`` is in Hz. No I/O happens here.
    """
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate!r}")

    values = [float(x) for x in samples]
    if not values:
        return DspMeasurement(
            tempo_bpm=None,
            energy=0.0,
            valence=0.5,
            danceability=None,
            rms=0.0,
            zero_crossing_rate=0.0,
            spectral_centroid_hz=0.0,
            spectral_flatness=1.0,
            onset_strength=0.0,
        )

    rms = _rms(values)
    energy = _clamp(rms / 0.6)
    zcr = _zero_crossing_rate(values)

    mag = _average_magnitude_spectrum(values)
    centroid = _spectral_centroid(mag, sample_rate)
    flatness = _spectral_flatness(mag)

    onset, hop = _onset_envelope(values)
    onset_strength = (sum(onset) / len(onset)) if onset else 0.0

    # Only attempt tempo estimation when the onset flux is a meaningful
    # fraction of the signal level. This rejects flat tones and noise, whose
    # tiny frame-RMS ripple would otherwise autocorrelate into a spurious
    # tempo and leak through to dance/workout rules.
    tempo = None
    if onset_strength >= 0.02 * rms:
        tempo = _tempo_bpm(onset, hop, sample_rate)

    # Heuristic valence proxy (documented, not a trained estimate): brighter
    # and higher-energy audio trends positive, noisier (flatter spectrum)
    # trends negative. ``0.5`` is neutral.
    centroid_norm = _clamp(centroid / 4000.0)
    valence = _clamp(
        0.5
        + 0.4 * (energy - 0.5)
        + 0.25 * (centroid_norm - 0.5)
        - 0.25 * (flatness - 0.5)
    )

    # Heuristic danceability proxy: tempo proximity to a ~118 BPM dance range,
    # plus energy and onset strength. Requires a detected tempo.
    danceability: float | None = None
    if tempo is not None:
        tempo_score = 1.0 - min(1.0, abs(tempo - 118.0) / 60.0)
        onset_score = _clamp(onset_strength / 0.05)
        danceability = _clamp(
            0.5 * tempo_score + 0.35 * energy + 0.15 * onset_score
        )

    return DspMeasurement(
        tempo_bpm=tempo,
        energy=energy,
        valence=valence,
        danceability=danceability,
        rms=rms,
        zero_crossing_rate=zcr,
        spectral_centroid_hz=centroid,
        spectral_flatness=flatness,
        onset_strength=onset_strength,
    )


def to_audio_features(
    measurement: DspMeasurement,
    *,
    runtime_id: str,
    sampled: bool = False,
    total_frames: int | None = None,
    analyzed_frames: int | None = None,
) -> AudioFeatures:
    """Map a :class:`DspMeasurement` onto the reserved contract value object.

    When the extractor used bounded strided sampling for a long track
    (``sampled=True``), the sampling is disclosed here under ``dsp.sampling``
    plus the total/analyzed frame counts, so the run summary never presents a
    partial read as a full-track analysis.
    """
    extra: dict[str, float | str] = {
        "dsp.rms": round(measurement.rms, 6),
        "dsp.zero_crossing_rate": round(measurement.zero_crossing_rate, 6),
        "dsp.spectral_centroid_hz": round(measurement.spectral_centroid_hz, 3),
        "dsp.spectral_flatness": round(measurement.spectral_flatness, 6),
        "dsp.onset_strength": round(measurement.onset_strength, 6),
        "dsp.runtime_id": runtime_id,
        "dsp.sampling": "strided-windows" if sampled else "full",
    }
    if sampled:
        extra["dsp.total_frames"] = (
            int(total_frames) if total_frames is not None else 0
        )
        extra["dsp.analyzed_frames"] = (
            int(analyzed_frames) if analyzed_frames is not None else 0
        )
    return AudioFeatures(
        tempo_bpm=(
            round(measurement.tempo_bpm, 3)
            if measurement.tempo_bpm is not None
            else None
        ),
        energy=round(measurement.energy, 6),
        valence=round(measurement.valence, 6),
        danceability=(
            round(measurement.danceability, 6)
            if measurement.danceability is not None
            else None
        ),
        key=None,
        mode=None,
        extra=extra,
    )


# ---------------------------------------------------------------------------
# Deterministic suggestion rules (pure, taxonomy-bound)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _DspRule:
    tag_id: str
    confidence: float
    when: Callable[[AudioFeatures], bool]
    evidence: Callable[[AudioFeatures], str]


def _extra_float(features: AudioFeatures, key: str) -> float | None:
    value = features.extra.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _ge(value: float | None, threshold: float) -> bool:
    return value is not None and value >= threshold


def _le(value: float | None, threshold: float) -> bool:
    return value is not None and value <= threshold


def _between(value: float | None, low: float, high: float) -> bool:
    return value is not None and low <= value <= high


def _energy_txt(f: AudioFeatures) -> str:
    return f"energy={f.energy:.2f}"


def _valence_txt(f: AudioFeatures) -> str:
    return f"valence={f.valence:.2f}"


def _tempo_txt(f: AudioFeatures) -> str:
    if f.tempo_bpm is None:
        return "tempo=n/a"
    return f"tempo={f.tempo_bpm:.1f} BPM"


def _flatness_txt(f: AudioFeatures) -> str:
    flatness = _extra_float(f, "dsp.spectral_flatness")
    if flatness is None:
        return "flatness=n/a"
    return f"flatness={flatness:.2f}"


def _flatness(f: AudioFeatures) -> float | None:
    return _extra_float(f, "dsp.spectral_flatness")


# Confidence per rule is a fixed, conservative constant (all well below the
# 0.70 cap). Each rule is a deterministic threshold over measured features;
# evidence strings quote the measured values so every suggestion is reviewable.
_RULES: tuple[_DspRule, ...] = (
    # -- mood ----------------------------------------------------------------
    _DspRule(
        "mood.energetic",
        0.55,
        when=lambda f: _ge(f.energy, 0.65),
        evidence=lambda f: f"{_energy_txt(f)} (>=0.65) -> energetic",
    ),
    _DspRule(
        "mood.calm",
        0.55,
        when=lambda f: _le(f.energy, 0.30)
        and (f.tempo_bpm is None or f.tempo_bpm <= 90.0),
        evidence=lambda f: f"{_energy_txt(f)} (<=0.30), {_tempo_txt(f)} -> calm",
    ),
    _DspRule(
        "mood.aggressive",
        0.50,
        when=lambda f: _ge(f.energy, 0.70) and _le(f.valence, 0.35),
        evidence=lambda f: (
            f"{_energy_txt(f)} (>=0.70), {_valence_txt(f)} (<=0.35) -> aggressive"
        ),
    ),
    _DspRule(
        "mood.melancholy",
        0.45,
        when=lambda f: _le(f.valence, 0.30) and _le(f.energy, 0.50),
        evidence=lambda f: (
            f"{_valence_txt(f)} (<=0.30), {_energy_txt(f)} (<=0.50) -> melancholy"
        ),
    ),
    _DspRule(
        "mood.uplifting",
        0.45,
        when=lambda f: _ge(f.valence, 0.70) and _ge(f.energy, 0.45),
        evidence=lambda f: (
            f"{_valence_txt(f)} (>=0.70), {_energy_txt(f)} (>=0.45) -> uplifting"
        ),
    ),
    _DspRule(
        "mood.somber",
        0.40,
        when=lambda f: _le(f.valence, 0.22) and _le(f.energy, 0.38),
        evidence=lambda f: (
            f"{_valence_txt(f)} (<=0.22), {_energy_txt(f)} (<=0.38) -> somber"
        ),
    ),
    _DspRule(
        "mood.dark",
        0.40,
        when=lambda f: _le(f.valence, 0.30) and _ge(f.energy, 0.55),
        evidence=lambda f: (
            f"{_valence_txt(f)} (<=0.30), {_energy_txt(f)} (>=0.55) -> dark"
        ),
    ),
    _DspRule(
        "mood.dreamy",
        0.35,
        when=lambda f: _ge(_flatness(f), 0.40) and _le(f.energy, 0.50),
        evidence=lambda f: (
            f"{_flatness_txt(f)} (>=0.40), {_energy_txt(f)} (<=0.50) -> dreamy"
        ),
    ),
    # -- activity ------------------------------------------------------------
    _DspRule(
        "activity.workout",
        0.55,
        when=lambda f: _ge(f.tempo_bpm, 125.0) and _ge(f.energy, 0.50),
        evidence=lambda f: (
            f"{_tempo_txt(f)} (>=125), {_energy_txt(f)} (>=0.50) -> workout"
        ),
    ),
    _DspRule(
        "activity.dance",
        0.50,
        when=lambda f: _between(f.tempo_bpm, 105.0, 145.0) and _ge(f.energy, 0.45),
        evidence=lambda f: (
            f"{_tempo_txt(f)} (105-145), {_energy_txt(f)} (>=0.45) -> dance"
        ),
    ),
    _DspRule(
        "activity.party",
        0.45,
        when=lambda f: _ge(f.tempo_bpm, 118.0)
        and _ge(f.energy, 0.60)
        and _ge(f.valence, 0.40),
        evidence=lambda f: (
            f"{_tempo_txt(f)} (>=118), {_energy_txt(f)} (>=0.60), "
            f"{_valence_txt(f)} (>=0.40) -> party"
        ),
    ),
    _DspRule(
        "activity.sleep",
        0.50,
        when=lambda f: _le(f.tempo_bpm, 70.0) and _le(f.energy, 0.28),
        evidence=lambda f: (
            f"{_tempo_txt(f)} (<=70), {_energy_txt(f)} (<=0.28) -> sleep"
        ),
    ),
    _DspRule(
        "activity.focus",
        0.45,
        when=lambda f: _between(f.tempo_bpm, 60.0, 110.0) and _le(f.energy, 0.50),
        evidence=lambda f: (
            f"{_tempo_txt(f)} (60-110), {_energy_txt(f)} (<=0.50) -> focus"
        ),
    ),
    _DspRule(
        "activity.background",
        0.40,
        when=lambda f: _le(f.energy, 0.40) and _le(f.tempo_bpm, 115.0),
        evidence=lambda f: (
            f"{_energy_txt(f)} (<=0.40), {_tempo_txt(f)} (<=115) -> background"
        ),
    ),
    # -- genre (deliberately sparse: DSP timbre is weak genre evidence) --------
    _DspRule(
        "genre.electronic",
        0.32,
        when=lambda f: _ge(_flatness(f), 0.30) and _ge(f.tempo_bpm, 95.0),
        evidence=lambda f: (
            f"{_flatness_txt(f)} (>=0.30), {_tempo_txt(f)} (>=95) "
            "-> synthetic/electronic timbre"
        ),
    ),
    _DspRule(
        "genre.ambient",
        0.35,
        when=lambda f: _le(f.energy, 0.18) and _le(f.tempo_bpm, 80.0),
        evidence=lambda f: (
            f"{_energy_txt(f)} (<=0.18), {_tempo_txt(f)} (<=80) -> ambient dynamics"
        ),
    ),
)


class DspSuggestionProvider(SuggestionProvider):
    """Map the reserved audio-feature slots onto canonical Phase 2 tags.

    Pure and deterministic: :meth:`suggest` reads only
    ``track_descriptor.features`` (already populated by the extractor), applies
    the fixed threshold rules above, and returns suggestions with source
    ``audio.dsp-rules`` and bounded confidence. No file, network, or model I/O.
    """

    def __init__(self, taxonomy: Taxonomy) -> None:
        taxonomy.require_version(DSP_TAXONOMY_VERSION)
        self.taxonomy = taxonomy
        taxonomy.validate_tag_ids(rule.tag_id for rule in _RULES)

    def suggest(self, track_descriptor: TrackDescriptor) -> list[TagSuggestion]:
        features = track_descriptor.features
        if features is None:
            return []

        fired: dict[str, TagSuggestion] = {}
        for rule in _RULES:
            if rule.when(features):
                fired[rule.tag_id] = TagSuggestion(
                    tag_id=rule.tag_id,
                    confidence=min(rule.confidence, DSP_CONFIDENCE_CAP),
                    source=DSP_SOURCE,
                    evidence=rule.evidence(features),
                )

        return self._rank_and_cap(fired)

    @staticmethod
    def _rank_and_cap(fired: dict[str, TagSuggestion]) -> list[TagSuggestion]:
        by_facet: dict[str, list[TagSuggestion]] = {}
        for suggestion in fired.values():
            facet = suggestion.tag_id.partition(".")[0]
            by_facet.setdefault(facet, []).append(suggestion)

        result: list[TagSuggestion] = []
        for facet in PHASE2_AUDIO_FACETS:
            items = sorted(
                by_facet.get(facet, ()), key=lambda s: (-s.confidence, s.tag_id)
            )
            result.extend(items[: _CARDINALITY_MAX.get(facet, len(items))])
        return result
