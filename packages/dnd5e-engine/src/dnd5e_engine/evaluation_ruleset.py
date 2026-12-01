"""Bind the effective typed corpus, including overlays, before evaluation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime
from enum import Enum
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal

from dnd5e_srd_data.frozen import FrozenAssetLoader
from dnd5e_srd_data.loader import AssetLoader, BundledAssetLoader, Category
from dnd5e_srd_data.schema.item import Armor, Weapon
from pydantic import BaseModel, Field, model_validator

from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.turn_rules import ROUND_DURATION_SECONDS

if TYPE_CHECKING:
    from dnd5e_engine.evaluation_healing_rule import HealingExecutionRule

EVALUATOR_VERSION = "dnd5e-evaluation/79"
RULESET_ID = "dnd-2024-srd-5.2.1"


class FixedSpellDuration(EvaluationModel):
    """Replace a reviewed spell duration with this many complete ruleset rounds."""

    rounds: int = Field(gt=0)


SpellDurationPolicy = Literal["canonical", "until_long_rest"] | FixedSpellDuration
DurationSpell = Literal["aid", "longstrider"]
TurnClockPhase = Literal["turn_start", "turn_end"]


class SpellTurnClock(EvaluationModel):
    """Bind consumption of a reviewed elapsed spell to an actual actor Turn boundary."""

    anchor: Literal["source", "target"]
    phase: TurnClockPhase


class SpellDurationOverlay(EvaluationModel):
    """Set the default for covered reviewed spells, with per-spell precedence."""

    applies_to: tuple[DurationSpell, ...] = Field(min_length=1)
    minimum_seconds: int = Field(default=3600, ge=1)
    default: Literal["canonical", "until_long_rest"]
    overrides: dict[DurationSpell, SpellDurationPolicy] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_scope(self) -> SpellDurationOverlay:
        """Reject ambiguous coverage and overrides outside that coverage."""
        if len(set(self.applies_to)) != len(self.applies_to):
            raise ValueError("spell duration scope contains duplicate spells")
        if not self.overrides.keys() <= set(self.applies_to):
            raise ValueError("spell duration override is outside its declared scope")
        return self


class RulesetOverlay(EvaluationModel):
    """Declare a versioned configuration and the base ruleset it supports."""

    schema_version: Literal["ruleset-overlay/1"]
    overlay_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    base_ruleset_id: Literal["dnd-2024-srd-5.2.1"]
    spell_durations: SpellDurationOverlay
    spell_turn_clocks: dict[DurationSpell, SpellTurnClock] = Field(
        default_factory=dict, exclude_if=lambda clocks: not clocks
    )


class RulesetBinding(EvaluationModel):
    """Pin rules identity, effective content revision and evaluator semantics."""

    ruleset_id: Annotated[str, Field(min_length=1)]
    data_revision: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    evaluator_version: Annotated[str, Field(min_length=1)]


class RulesetBindingError(ValueError):
    """Configuration/input failure outside the four rule statuses."""


def _canonical(value: Any) -> Any:
    """Convert bound rules values to the canonical content representation."""
    if isinstance(value, BaseModel):
        return {key: _canonical(getattr(value, key)) for key in type(value).model_fields}
    if isinstance(value, Mapping):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(item) for item in value), key=_encode)
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, Enum):
        return _canonical(value.value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _encode(value: Any) -> str:
    """Encode canonical rules content deterministically for hashing."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def canonical_bytes(value: Any) -> bytes:
    """Encode typed values for hashing, ordering maps and sets while preserving sequences."""
    return _encode(_canonical(value)).encode("utf-8")


def _compute_binding(
    loader: AssetLoader,
    overlay: RulesetOverlay | None = None,
    healing_execution: HealingExecutionRule | None = None,
) -> RulesetBinding:
    """Hash every effective category/slug and its actual typed content.

    Loaders must enumerate their entire effective corpus, including homebrew and
    overrides. Missing listed assets or duplicate identities are binding errors.
    This uncached compatibility implementation also computes each new snapshot's
    identity once. Mutable sources cannot retain an old valid binding.
    """
    categories: tuple[Category, ...] = (
        "items",
        "monsters",
        "spells",
        "species",
        "classes",
        "subclasses",
        "backgrounds",
        "feats",
        "features",
        "conditions",
        "traits",
    )
    methods = (
        loader.get_item,
        loader.get_monster,
        loader.get_spell,
        loader.get_species,
        loader.get_class,
        loader.get_subclass,
        loader.get_background,
        loader.get_feat,
        loader.get_feature,
        loader.get_condition,
        loader.get_trait,
    )
    corpus = []
    has_cure_wounds = False
    for category, getter in zip(categories, methods, strict=True):
        slugs = loader.list_slugs(category)
        if len(slugs) != len(set(slugs)):
            raise RulesetBindingError("duplicate effective asset identity")
        for slug in sorted(slugs):
            asset = getter(slug)
            if asset is None or asset.slug != slug:
                raise RulesetBindingError("effective loader enumeration is inconsistent")
            if category == "items":
                weapon = loader.get_weapon(slug)
                armor = loader.get_armor(slug)
                if (weapon != asset if isinstance(asset, Weapon) else weapon is not None) or (
                    armor != asset if isinstance(asset, Armor) else armor is not None
                ):
                    raise RulesetBindingError("effective typed item accessors disagree")
            corpus.append([category, slug, _canonical(asset)])
            if category == "spells" and slug == "cure-wounds":
                has_cure_wounds = True
    bound_content: Any = corpus
    if overlay is not None:
        overlay_data = _canonical(overlay)
        if not overlay.spell_turn_clocks:
            del overlay_data["spell_turn_clocks"]
        bound_content = {"assets": corpus, "overlay": overlay_data}
    if has_cure_wounds:
        from dnd5e_engine.evaluation_healing_rule import bundled_healing_execution

        if overlay is None:
            bound_content = {"assets": corpus}
        bound_content["spell_execution"] = _canonical(
            healing_execution if healing_execution is not None else bundled_healing_execution()
        )
    digest = hashlib.sha256(_encode(bound_content).encode("utf-8")).hexdigest()
    return RulesetBinding(
        ruleset_id=RULESET_ID, data_revision=f"sha256:{digest}", evaluator_version=EVALUATOR_VERSION
    )


class FrozenRuleset(FrozenAssetLoader):
    """A detached effective corpus and its locally computed, verified identity."""

    __slots__ = ("__binding", "__healing_execution", "__spell_durations", "__spell_turn_clocks")
    __binding: RulesetBinding
    __spell_durations: Mapping[str, SpellDurationPolicy]
    __spell_turn_clocks: Mapping[str, SpellTurnClock]
    __healing_execution: HealingExecutionRule

    def __init__(
        self,
        source: AssetLoader,
        *,
        overlay: RulesetOverlay | None = None,
        healing_execution: HealingExecutionRule | None = None,
    ) -> None:
        """Capture a detached effective dataset and compute its trusted rules binding.

        Invalid corpus/identity input becomes RulesetBindingError before the binding is
        published. The base loader retains private parsed assets and returns defensive
        copies; freezing does not create a cache of action evaluation results.
        """
        from dnd5e_engine.evaluation_healing_rule import (
            HealingExecutionRule,
            bundled_healing_execution,
        )

        try:
            super().__init__(source)
            if overlay is not None:
                overlay = RulesetOverlay.model_validate(overlay)
            durations = _admit_spell_durations(self, overlay)
            turn_clocks = _admit_spell_turn_clocks(overlay, durations)
            if healing_execution is not None:
                if self.get_spell("cure-wounds") is None:
                    raise RulesetBindingError("healing execution requires the bound Cure Wounds")
                healing_execution = HealingExecutionRule.model_validate(healing_execution)
            else:
                healing_execution = bundled_healing_execution()
            binding = _compute_binding(self, overlay, healing_execution)
        except ValueError as exc:
            raise RulesetBindingError(str(exc)) from exc
        object.__setattr__(self, "_FrozenRuleset__binding", binding)
        object.__setattr__(self, "_FrozenRuleset__spell_durations", durations)
        object.__setattr__(self, "_FrozenRuleset__spell_turn_clocks", turn_clocks)
        object.__setattr__(self, "_FrozenRuleset__healing_execution", healing_execution)

    def healing_execution(self) -> HealingExecutionRule:
        """Return the detached Cure Wounds recipe included in the effective revision."""
        return self.__healing_execution.model_copy(deep=True)

    def spell_duration_policy(self, spell_id: str) -> SpellDurationPolicy:
        """Read a covered spell's effective policy from the detached snapshot."""
        return self.__spell_durations.get(spell_id, "canonical")

    def covers_spell_duration(self, spell_id: str) -> bool:
        """Identify the explicit duration scope even when a spell keeps its base clock."""
        return spell_id in self.__spell_durations

    def spell_turn_clock(self, spell_id: str) -> SpellTurnClock | None:
        """Read the explicit conversion rule, if any, for this elapsed spell."""
        return self.__spell_turn_clocks.get(spell_id)

    @property
    def spell_turn_clock_ids(self) -> frozenset[str]:
        """Identify the reviewed spells for which the host needs elapsed facts."""
        return frozenset(self.__spell_turn_clocks)

    @property
    def binding(self) -> RulesetBinding:
        """Return the fixed dataset's validated three-field rules binding."""
        return self.__binding

    @property
    def round_duration_seconds(self) -> int:
        """Return the D&D combat Round duration in game seconds for this evaluator."""
        return ROUND_DURATION_SECONDS


def _admit_spell_durations(
    loader: AssetLoader, overlay: RulesetOverlay | None
) -> Mapping[str, SpellDurationPolicy]:
    """Validate that every explicitly covered duration has a reviewed base spell."""
    if overlay is None:
        return MappingProxyType({})

    from dnd5e_engine.evaluation_world_effect import reviewed_duration_seconds

    policies: dict[str, SpellDurationPolicy] = {}
    config = overlay.spell_durations
    canonical = BundledAssetLoader()
    for spell_id in config.applies_to:
        spell = loader.get_spell(spell_id)
        if spell is None or spell != canonical.get_spell(spell_id) or spell.concentration:
            raise RulesetBindingError(f"duration overlay requires reviewed {spell_id}")
        seconds = reviewed_duration_seconds(spell)
        default = config.default if seconds >= config.minimum_seconds else "canonical"
        policies[spell_id] = config.overrides.get(spell_id, default)
    return MappingProxyType(policies)


def spell_duration_policy(loader: AssetLoader, spell_id: str) -> SpellDurationPolicy:
    """Read the policy only from a validated effective ruleset."""
    return loader.spell_duration_policy(spell_id) if type(loader) is FrozenRuleset else "canonical"


def _admit_spell_turn_clocks(
    overlay: RulesetOverlay | None, durations: Mapping[str, SpellDurationPolicy]
) -> Mapping[str, SpellTurnClock]:
    """Accept conversion only for reviewed spells with a finite effective elapsed duration."""
    clocks = {} if overlay is None else overlay.spell_turn_clocks
    for spell_id in clocks:
        if spell_id not in durations or durations[spell_id] == "until_long_rest":
            raise RulesetBindingError(f"turn clock requires a covered finite elapsed {spell_id}")
        # COMBAT-CLOCK-T1: the adopted combat boundary currently handles elapsed speed effects.
        if spell_id != "longstrider":
            raise RulesetBindingError(f"turn clock has no combat boundary adapter for {spell_id}")
    return MappingProxyType(dict(clocks.items()))


def freeze_ruleset(
    loader: AssetLoader,
    *,
    overlay: RulesetOverlay | None = None,
    healing_execution: HealingExecutionRule | None = None,
) -> FrozenRuleset:
    """Validate/copy a stable source once; retain and reuse the returned loader.

    Caller owns synchronization of mutable sources during construction. No
    per-source/session global cache is retained. Editing requires a new dataset.
    """
    if type(loader) is FrozenRuleset and overlay is None and healing_execution is None:
        return loader
    return FrozenRuleset(loader, overlay=overlay, healing_execution=healing_execution)


def spell_healing_execution(loader: AssetLoader, spell_id: str) -> HealingExecutionRule | None:
    """Select the healing recipe under the supplied ruleset and exact spell identity."""
    if spell_id != "cure-wounds":
        return None
    if type(loader) is FrozenRuleset:
        return loader.healing_execution()
    from dnd5e_engine.evaluation_healing_rule import bundled_healing_execution

    return bundled_healing_execution()


_DEFAULT_LOCK = Lock()
_DEFAULT_RULESET: FrozenRuleset | None = None


def get_default_ruleset() -> FrozenRuleset:
    """One process-wide bundled snapshot, published only after complete success.

    Failed construction leaves the slot empty and the next caller retries.
    Custom datasets are reference-owned and never occupy this slot.
    """
    global _DEFAULT_RULESET
    with _DEFAULT_LOCK:
        if _DEFAULT_RULESET is None:
            _DEFAULT_RULESET = freeze_ruleset(BundledAssetLoader())
        return _DEFAULT_RULESET


def ruleset_binding(loader: AssetLoader | None = None) -> RulesetBinding:
    """Compare fixed identities cheaply; live/custom loaders are fully rehashed.

    Only this module's exact concrete snapshot type is trusted, never a loader's
    self-declared revision or an object-address cache.
    """
    if loader is None:
        loader = get_default_ruleset()
    if type(loader) is FrozenRuleset:
        return loader.binding
    return _compute_binding(loader)


def verify_ruleset(binding: RulesetBinding, loader: AssetLoader) -> None:
    """Verify all binding fields, using trusted frozen identity or the mutable-loader
    safeguards.
    """
    if binding != ruleset_binding(loader):
        raise RulesetBindingError("request binding does not match the effective rules/evaluator")
