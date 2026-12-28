"""Stable tactical identities and frozen profiles shared by Research and Challenge."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

import yaml


class TacticalKind(str, Enum):
    ONLY_WINNING_MOVE = "only_winning_move"
    SMALL_CARD_BIG_GAIN = "small_card_big_gain"
    LARGE_CARD_SACRIFICE = "large_card_sacrifice"
    KABOUT_CREATION = "kabout_creation"
    KABOUT_PRESERVATION = "kabout_preservation"
    KABOUT_PREVENTION = "kabout_prevention"
    ENTRY_UNBLOCKING = "entry_unblocking"
    TRUMP_CONTROL = "trump_control"
    CONTRACT_RESCUE = "contract_rescue"
    PARTNER_ENABLEMENT = "partner_enablement"
    PROJECT_BIDDING = "project_bidding"
    DEBATE = "debate"


class InterestingPlayMotif(str, Enum):
    TRUMP_SACRIFICE = "trump_sacrifice"
    ASHKAL_SUN_TENSION = "ashkal_sun_tension"
    PARTNER_FINESSE = "partner_finesse"
    DISCARD_SQUEEZE = "discard_squeeze"
    PROJECT_BALOOT_TIMING = "project_baloot_timing"
    KABOUT_SAVE = "kaboot_save"
    KABOUT_CLINCH = "kaboot_clinch"
    LATE_TRICK_TEMPO = "late_trick_tempo"


DELAYED_PAYOFF_TACTIC_IDS = frozenset({
    TacticalKind.SMALL_CARD_BIG_GAIN.value, TacticalKind.LARGE_CARD_SACRIFICE.value,
})
NATIVE_PROFILE_TACTIC_IDS = DELAYED_PAYOFF_TACTIC_IDS | {
    TacticalKind.PROJECT_BIDDING.value, TacticalKind.TRUMP_CONTROL.value,
    TacticalKind.PARTNER_ENABLEMENT.value, TacticalKind.ENTRY_UNBLOCKING.value,
}


@dataclass(frozen=True, slots=True)
class TacticalDetectorProfileV1:
    profile_id: str
    revision: str
    low_card_max_strength: float
    high_card_min_strength: float
    minimum_delayed_gain: float
    minimum_causal_gain: float
    kabout_probability_delta: float
    contract_probability_delta: float
    project_consequence_delta: float
    debate_margin_gap: float
    debate_disagreement: float
    sha256: str
    native_delayed_gain_metric: str | None = None
    native_delayed_minimum_gain: float | None = None

    @classmethod
    def build(cls, value: Mapping[str, Any]) -> "TacticalDetectorProfileV1":
        allowed = {
            "schemaVersion", "id", "revision", "lowCardMaxStrength",
            "highCardMinStrength", "minimumDelayedGain", "minimumCausalGain",
            "kaboutProbabilityDelta", "contractProbabilityDelta",
            "projectConsequenceDelta", "debateMarginGap", "debateDisagreement",
            "nativeDelayedPayoff",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(f"unknown tactical detector profile keys: {sorted(unknown)}")
        if int(value.get("schemaVersion", 0)) != 1:
            raise ValueError("unsupported tactical detector profile schema")
        core = {
            "schemaVersion": 1,
            "id": str(value.get("id") or ""),
            "revision": str(value.get("revision") or ""),
            "lowCardMaxStrength": float(value.get("lowCardMaxStrength", -1)),
            "highCardMinStrength": float(value.get("highCardMinStrength", -1)),
            "minimumDelayedGain": float(value.get("minimumDelayedGain", -1)),
            "minimumCausalGain": float(value.get("minimumCausalGain", -1)),
            "kaboutProbabilityDelta": float(value.get("kaboutProbabilityDelta", -1)),
            "contractProbabilityDelta": float(value.get("contractProbabilityDelta", -1)),
            "projectConsequenceDelta": float(value.get("projectConsequenceDelta", -1)),
            "debateMarginGap": float(value.get("debateMarginGap", -1)),
            "debateDisagreement": float(value.get("debateDisagreement", -1)),
        }
        if not core["id"] or not core["revision"]:
            raise ValueError("tactical detector profile identity is required")
        if not 0 <= core["lowCardMaxStrength"] < core["highCardMinStrength"] <= 100:
            raise ValueError("tactical detector card-strength boundaries are invalid")
        for field in ("minimumDelayedGain", "minimumCausalGain", "projectConsequenceDelta", "debateMarginGap"):
            if not 0 <= core[field] <= 100:
                raise ValueError(f"tactical detector {field} is out of range")
        for field in ("kaboutProbabilityDelta", "contractProbabilityDelta", "debateDisagreement"):
            if not 0 <= core[field] <= 1:
                raise ValueError(f"tactical detector {field} is out of range")
        native_metric = native_gain = None
        if "nativeDelayedPayoff" in value:
            native = value["nativeDelayedPayoff"]
            if not isinstance(native, Mapping) or set(native) != {"gainMetric", "minimumGain"}:
                raise ValueError("native delayed payoff requires only gainMetric and minimumGain")
            native_metric = native["gainMetric"]
            native_gain = native["minimumGain"]
            if type(native_metric) is not str or native_metric not in {"raw_card_points", "awarded_point_margin"}:
                raise ValueError("native delayed payoff gainMetric is unsupported")
            if type(native_gain) not in (int, float) or not 0 <= native_gain <= 100:
                raise ValueError("native delayed payoff minimumGain must be a finite number in [0, 100]")
            native_gain = float(native_gain)
            core["nativeDelayedPayoff"] = {"gainMetric": native_metric, "minimumGain": native_gain}
        return cls(
            core["id"], core["revision"], core["lowCardMaxStrength"],
            core["highCardMinStrength"], core["minimumDelayedGain"],
            core["minimumCausalGain"], core["kaboutProbabilityDelta"],
            core["contractProbabilityDelta"], core["projectConsequenceDelta"],
            core["debateMarginGap"], core["debateDisagreement"],
            hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(),
            native_metric, native_gain,
        )
    @classmethod
    def defaults(cls) -> "TacticalDetectorProfileV1":
        return cls.build({
            "schemaVersion": 1,
            "id": "causal_tactical_detector_default_v1",
            "revision": "1",
            "lowCardMaxStrength": 35.0,
            "highCardMinStrength": 70.0,
            "minimumDelayedGain": 8.0,
            "minimumCausalGain": 0.01,
            "kaboutProbabilityDelta": 0.20,
            "contractProbabilityDelta": 0.20,
            "projectConsequenceDelta": 5.0,
            "debateMarginGap": 2.0,
            "debateDisagreement": 0.25,
        })

    def to_dict(self) -> dict[str, Any]:
        result = {
            "schemaVersion": 1,
            "id": self.profile_id,
            "revision": self.revision,
            "lowCardMaxStrength": self.low_card_max_strength,
            "highCardMinStrength": self.high_card_min_strength,
            "minimumDelayedGain": self.minimum_delayed_gain,
            "minimumCausalGain": self.minimum_causal_gain,
            "kaboutProbabilityDelta": self.kabout_probability_delta,
            "contractProbabilityDelta": self.contract_probability_delta,
            "projectConsequenceDelta": self.project_consequence_delta,
            "debateMarginGap": self.debate_margin_gap,
            "debateDisagreement": self.debate_disagreement,
            "sha256": self.sha256,
        }

        if self.native_delayed_gain_metric is not None or self.native_delayed_minimum_gain is not None:
            result["nativeDelayedPayoff"] = {
                "gainMetric": self.native_delayed_gain_metric,
                "minimumGain": self.native_delayed_minimum_gain,
            }
        return result

    def validate(self) -> None:
        raw = self.to_dict()
        raw.pop("sha256")
        if self != self.build(raw):
            raise ValueError("tactical detector profile content or hash mismatch")


TACTICAL_LOCALIZATION_KEYS = {
    TacticalKind.ONLY_WINNING_MOVE.value: "research_tactic_only_move",
    TacticalKind.SMALL_CARD_BIG_GAIN.value: "research_tactic_small_gain",
    TacticalKind.LARGE_CARD_SACRIFICE.value: "research_tactic_sacrifice",
    TacticalKind.KABOUT_CREATION.value: "research_tactic_kabout",
    TacticalKind.KABOUT_PRESERVATION.value: "research_tactic_kabout_preservation",
    TacticalKind.KABOUT_PREVENTION.value: "research_tactic_kabout_prevention",
    TacticalKind.ENTRY_UNBLOCKING.value: "research_tactic_entry",
    TacticalKind.TRUMP_CONTROL.value: "research_tactic_trump",
    TacticalKind.CONTRACT_RESCUE.value: "research_tactic_contract_rescue",
    TacticalKind.PARTNER_ENABLEMENT.value: "research_tactic_partner",
    TacticalKind.PROJECT_BIDDING.value: "research_tactic_project",
    TacticalKind.DEBATE.value: "research_tactic_debate",
}


INTERESTING_PLAY_MOTIFS = frozenset(
    item.value
    for item in (
        InterestingPlayMotif.TRUMP_SACRIFICE,
        InterestingPlayMotif.ASHKAL_SUN_TENSION,
        InterestingPlayMotif.PARTNER_FINESSE,
        InterestingPlayMotif.DISCARD_SQUEEZE,
        InterestingPlayMotif.PROJECT_BALOOT_TIMING,
        InterestingPlayMotif.KABOUT_SAVE,
        InterestingPlayMotif.KABOUT_CLINCH,
        InterestingPlayMotif.LATE_TRICK_TEMPO,
    )
)


@dataclass(frozen=True, slots=True)
class InterestingPlayProfileV1:
    """Versioned, observer-safe weighting and batch-coverage policy.

    Motif names describe evidence already visible in a projected decision.
    This profile never grants access to hidden hands or future actions.
    """

    profile_id: str
    revision: str
    motif_weights: tuple[tuple[str, float], ...]
    mode_quotas: tuple[tuple[str, int], ...]
    phase_quotas: tuple[tuple[str, int], ...]
    motif_quotas: tuple[tuple[str, int], ...]
    high_drama_minimum: float
    uniqueness_bonus: float
    sha256: str

    @classmethod
    def build(cls, value: Mapping[str, Any]) -> "InterestingPlayProfileV1":
        if not isinstance(value, Mapping):
            raise ValueError("interesting-play profile must be a mapping")
        allowed = {
            "schemaVersion", "id", "revision", "motifWeights", "modeQuotas",
            "phaseQuotas", "motifQuotas", "highDramaMinimum", "uniquenessBonus",
        }
        required = allowed
        missing = required - set(value)
        if missing:
            raise ValueError(
                f"interesting-play profile is missing keys: {sorted(missing)}"
            )
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(f"unknown interesting-play profile keys: {sorted(unknown)}")
        if type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1:
            raise ValueError("unsupported interesting-play profile schema")
        profile_id, revision = value["id"], value["revision"]
        if type(profile_id) is not str or type(revision) is not str:
            raise ValueError("interesting-play profile identity must be strings")
        if not profile_id or not revision:
            raise ValueError("interesting-play profile identity is required")

        def pairs(raw: Any, *, numeric: bool, name: str) -> tuple[tuple[str, Any], ...]:
            if not isinstance(raw, Mapping):
                raise ValueError(f"{name} must be a mapping")
            result = []
            for key, item in sorted(raw.items(), key=lambda pair: str(pair[0])):
                if type(key) is not str or not key:
                    raise ValueError(f"{name} keys must be non-empty strings")
                if numeric:
                    if isinstance(item, bool) or not isinstance(item, (int, float)):
                        raise ValueError(f"{name}.{key} must be a finite number")
                    number = float(item)
                    if not math.isfinite(number) or not 0 <= number <= 1:
                        raise ValueError(f"{name}.{key} must be between zero and one")
                else:
                    if type(item) is not int or item < 0:
                        raise ValueError(f"{name}.{key} must be non-negative")
                    number = item
                result.append((key, number))
            return tuple(result)

        weights = pairs(value["motifWeights"], numeric=True, name="motifWeights")
        unsupported = {key for key, _ in weights} - INTERESTING_PLAY_MOTIFS
        if unsupported:
            raise ValueError(f"unsupported interesting-play motifs: {sorted(unsupported)}")
        modes = pairs(value["modeQuotas"], numeric=False, name="modeQuotas")
        unsupported = {key for key, _ in modes} - {"sun", "hokum", "ashkal"}
        if unsupported:
            raise ValueError(f"unsupported interesting-play modes: {sorted(unsupported)}")
        phases = pairs(value["phaseQuotas"], numeric=False, name="phaseQuotas")
        unsupported = {key for key, _ in phases} - {"early", "mid", "endgame"}
        if unsupported:
            raise ValueError(f"unsupported interesting-play phases: {sorted(unsupported)}")
        motifs = pairs(value["motifQuotas"], numeric=False, name="motifQuotas")
        unsupported = {key for key, _ in motifs} - INTERESTING_PLAY_MOTIFS
        if unsupported:
            raise ValueError(f"unsupported interesting-play motif quotas: {sorted(unsupported)}")
        for name in ("highDramaMinimum", "uniquenessBonus"):
            item = value[name]
            if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
                raise ValueError(f"{name} must be a finite number")
        drama = float(value["highDramaMinimum"])
        bonus = float(value["uniquenessBonus"])
        if not 0 <= drama <= 1 or not 0 <= bonus <= 1:
            raise ValueError("interesting-play thresholds must be between zero and one")
        core = {
            "schemaVersion": 1, "id": profile_id, "revision": revision,
            "motifWeights": dict(weights), "modeQuotas": dict(modes),
            "phaseQuotas": dict(phases), "motifQuotas": dict(motifs),
            "highDramaMinimum": drama, "uniquenessBonus": bonus,
        }
        return cls(
            profile_id, revision, weights, modes, phases, motifs, drama, bonus,
            hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        )

    @classmethod
    def defaults(cls) -> "InterestingPlayProfileV1":
        return cls.build({
            "schemaVersion": 1,
            "id": "interesting_saudi_baloot_v1",
            "revision": "1",
            "motifWeights": {
                "ashkal_sun_tension": 1.0,
                "discard_squeeze": 1.0,
                "kaboot_clinch": 1.0,
                "kaboot_save": 1.0,
                "late_trick_tempo": 0.95,
                "partner_finesse": 0.95,
                "project_baloot_timing": 1.0,
                "trump_sacrifice": 1.0,
            },
            "modeQuotas": {"sun": 1, "hokum": 1, "ashkal": 1},
            "phaseQuotas": {"early": 1, "mid": 1, "endgame": 1},
            "motifQuotas": {motif: 1 for motif in sorted(INTERESTING_PLAY_MOTIFS)},
            "highDramaMinimum": 0.65,
            "uniquenessBonus": 0.15,
        })

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": 1, "id": self.profile_id, "revision": self.revision,
            "motifWeights": dict(self.motif_weights), "modeQuotas": dict(self.mode_quotas),
            "phaseQuotas": dict(self.phase_quotas), "motifQuotas": dict(self.motif_quotas),
            "highDramaMinimum": self.high_drama_minimum,
            "uniquenessBonus": self.uniqueness_bonus, "sha256": self.sha256,
        }

    def validate(self) -> None:
        raw = self.to_dict()
        raw.pop("sha256")
        if self != self.build(raw):
            raise ValueError("interesting-play profile content or hash mismatch")


def load_interesting_play_profile(path: str | Path | None = None) -> InterestingPlayProfileV1:
    """Load the governed profile, falling back only when no file is present."""
    if path is None:
        return InterestingPlayProfileV1.defaults()
    candidate = Path(path)
    if candidate.is_dir():
        candidate = candidate / "configs/challenge/interesting_play_v1.yaml"
    if not candidate.is_file():
        raise FileNotFoundError(f"interesting-play profile does not exist: {candidate}")
    raw = yaml.safe_load(candidate.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("interesting-play profile YAML root must be a mapping")
    return InterestingPlayProfileV1.build(raw)
