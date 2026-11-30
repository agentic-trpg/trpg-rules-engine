"""Compile bound effect dice and select from one roller's fixed contributions."""

from collections.abc import Iterable
from functools import lru_cache
from re import fullmatch
from typing import Annotated, Final, Literal, Self

from dnd5e_srd_data.loader import AssetLoader, BundledAssetLoader
from dnd5e_srd_data.schema.spell import Spell
from pydantic import Field, model_validator

from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.activities.save_primitive import SaveBonusDie
from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.events import EffectRollSource

RollBonusUse = Literal["attack", "save"]
_SAVE_KEY = "system.bonuses.abilities.save"
_ATTACK_KEYS = frozenset(
    f"system.bonuses.{mode}.attack" for mode in ("mwak", "msak", "rsak", "rwak")
)
_ROLL_BONUS_SPELLS: Final[dict[str, tuple[str, Literal[-1, 1]]]] = {
    "effect:blessed": ("bless", 1),
    "effect:bane": ("bane", -1),
}
ROLL_BONUS_EFFECT_IDS: Final = tuple(_ROLL_BONUS_SPELLS)


class EffectRollBonus(EvaluationModel):
    """One repeatable, bound effect dice entry with its exact application."""

    holder_id: Annotated[str, Field(min_length=1)]
    source: EffectRollSource
    display_source: Annotated[str, Field(min_length=1)]
    stacking_class: Annotated[str, Field(min_length=1)]
    uses: Annotated[tuple[RollBonusUse, ...], Field(min_length=1)]
    count: Annotated[int, Field(ge=1)]
    sides: Annotated[int, Field(ge=2)]
    sign: Literal[-1, 1]
    strength: Annotated[int, Field(ge=1)]
    abilities: tuple[Literal["str", "dex", "con", "int", "wis", "cha"], ...] = ()


class RollBonusFact(EvaluationModel):
    """A covered holder/use in effect-list order, including a checked empty result."""

    holder_id: Annotated[str, Field(min_length=1)]
    use: RollBonusUse
    entries: tuple[EffectRollBonus, ...]

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        """Reject duplicate source rules and entries outside the covered field."""
        seen: set[tuple[str, str]] = set()
        for entry in self.entries:
            key = (entry.source.effect_instance_id, entry.source.rule_entry_id)
            if entry.holder_id != self.holder_id or self.use not in entry.uses or key in seen:
                raise ValueError("roll bonus entry differs from its covered holder or use")
            seen.add(key)
        return self


def is_bound_roll_bonus_effect(effect_id: str) -> bool:
    """Recognize effect families whose signed dice have an indexed consumer."""
    return effect_id in _ROLL_BONUS_SPELLS


@lru_cache(maxsize=len(_ROLL_BONUS_SPELLS))
def _reviewed_roll_bonus_spell(
    slug: str, sign: Literal[-1, 1]
) -> tuple[Spell, EffectState, str, tuple[RollBonusUse, ...]]:
    """Compile the canonical passive clause and verified attack/save dice contexts."""
    spell = BundledAssetLoader().get_spell(slug)
    if spell is None or len(spell.passive_effects) != 1:
        raise ValueError(f"{slug} has no unique reviewed roll modifier")
    (passive,) = spell.passive_effects
    effect = effect_state(
        passive_effect_to_active_effect(
            passive,
            target_id="reviewed-target",
            caster_id="reviewed-source",
            concentration=True,
        )
    )
    expected = "1d4" if sign == 1 else "-1d4"
    changes = {
        change.key: (change.mode, change.value)
        for change in effect.changes
        if change.key == _SAVE_KEY or change.key in _ATTACK_KEYS
    }
    if changes.get(_SAVE_KEY) != ("add", expected):
        raise ValueError(f"{slug} has no reviewed signed d4 save modifier")
    uses: tuple[RollBonusUse, ...] = (
        ("attack", "save")
        if all(changes.get(key) == ("add", expected) for key in _ATTACK_KEYS)
        else ("save",)
    )
    return spell, effect, passive.id, uses


def _bound_roll_bonus(
    effect: EffectState, loader: AssetLoader, bound_spells: dict[str, Spell | None]
) -> tuple[str, Literal[-1, 1], str, tuple[RollBonusUse, ...]]:
    """Check exact runtime shape against the effective, reviewed bound clause."""
    slug, sign = _ROLL_BONUS_SPELLS[effect.id]
    spell, reviewed, rule_id, uses = _reviewed_roll_bonus_spell(slug, sign)
    if slug not in bound_spells:
        bound_spells[slug] = loader.get_spell(slug)
    prefix = reviewed.origin.removesuffix("reviewed-source")
    if (
        not effect.origin.startswith(prefix)
        or not effect.origin.removeprefix(prefix).strip()
        or bound_spells[slug] != spell
        or effect
        != reviewed.model_copy(
            update={
                "target_id": effect.target_id,
                "origin": effect.origin,
                "effect_instance_id": effect.effect_instance_id,
            }
        )
    ):
        raise ValueError(f"{slug} roll modifier differs from its reviewed application")
    return slug, sign, rule_id, uses


def _dice_clause(value: object, sign: Literal[-1, 1]) -> tuple[int, int]:
    """Read the fixed dice amount of a supported additive bound clause."""
    match = (
        fullmatch(r"([+-]?)([1-9][0-9]*)d([1-9][0-9]*)", value) if isinstance(value, str) else None
    )
    if match is None or (match[1] == "-") != (sign == -1) or int(match[3]) < 2:
        raise ValueError("roll bonus needs a signed fixed dice expression")
    return int(match[2]), int(match[3])


def effect_roll_bonus_entries(
    effect: EffectState, loader: AssetLoader, *, holder_id: str, effect_instance_id: str
) -> tuple[EffectRollBonus, ...]:
    """Derive all supported dice clauses from one verified bound application."""
    if effect.target_id != holder_id or effect.effect_instance_id != effect_instance_id:
        raise ValueError("roll bonus effect differs from its holder or instance")
    if effect.disabled or not is_bound_roll_bonus_effect(effect.id):
        return ()
    slug, sign = _ROLL_BONUS_SPELLS[effect.id]
    spell = loader.get_spell(slug)
    canonical, reviewed, _, _ = _reviewed_roll_bonus_spell(slug, sign)
    if spell is None or len(spell.passive_effects) != 1:
        raise ValueError(f"{slug} has no unique bound roll modifier")
    (passive,) = spell.passive_effects
    bound = effect_state(
        passive_effect_to_active_effect(
            passive, target_id=holder_id, caster_id="reviewed-source", concentration=True
        )
    )
    prefix = reviewed.origin.removesuffix("reviewed-source")
    if (
        passive.id != canonical.passive_effects[0].id
        or bound.id != reviewed.id
        or bound.origin != reviewed.origin
        or not effect.origin.startswith(prefix)
        or not effect.origin.removeprefix(prefix).strip()
        or effect
        != bound.model_copy(
            update={"effect_instance_id": effect_instance_id, "origin": effect.origin}
        )
        or bound.model_dump(exclude={"changes", "target_id"})
        != reviewed.model_dump(exclude={"changes", "target_id"})
    ):
        raise ValueError(f"{slug} roll modifier differs from its bound application")
    changes = {change.key: change for change in bound.changes}
    expected_keys = {_SAVE_KEY, *_ATTACK_KEYS}
    if (
        changes.keys() != expected_keys
        or len(changes) != len(bound.changes)
        or any(change.mode != "add" for change in changes.values())
    ):
        raise ValueError(f"{slug} has unsupported bound dice clauses")
    save_dice = _dice_clause(changes[_SAVE_KEY].value, sign)
    attack_amounts = {_dice_clause(changes[key].value, sign) for key in _ATTACK_KEYS}
    if len(attack_amounts) != 1:
        raise ValueError(f"{slug} has inconsistent bound attack dice clauses")
    (attack_dice,) = attack_amounts
    rules: tuple[tuple[str, tuple[RollBonusUse, ...], tuple[int, int]], ...] = (
        ((passive.id, ("attack", "save"), save_dice),)
        if attack_dice == save_dice
        else (
            (f"{passive.id}:attack", ("attack",), attack_dice),
            (f"{passive.id}:save", ("save",), save_dice),
        )
    )
    return tuple(
        EffectRollBonus(
            holder_id=holder_id,
            source=EffectRollSource(effect_instance_id=effect_instance_id, rule_entry_id=rule_id),
            display_source=f"{effect.id}@{effect.origin}",
            stacking_class=slug,
            uses=uses,
            count=count,
            sides=sides,
            sign=sign,
            strength=count * (sides + 1),
        )
        for rule_id, uses, (count, sides) in rules
    )


def select_save_bonus_dice(fact: RollBonusFact, ability: str) -> tuple[SaveBonusDie, ...]:
    """Roll each eligible class's strongest, latest entry in source order."""
    eligible = tuple(
        entry for entry in fact.entries if not entry.abilities or ability in entry.abilities
    )
    ranks: dict[str, dict[str, tuple[int, int]]] = {}
    for ordinal, entry in enumerate(eligible):
        group = ranks.setdefault(entry.stacking_class, {})
        instance_id = entry.source.effect_instance_id
        strength, first = group.get(instance_id, (0, ordinal))
        group[instance_id] = (max(strength, entry.strength), first)
    winners = {name: max(group, key=group.__getitem__) for name, group in ranks.items()}
    return tuple(
        SaveBonusDie(entry.display_source, entry.sides, entry.sign, entry.source)
        for entry in eligible
        if winners[entry.stacking_class] == entry.source.effect_instance_id
        for _ in range(entry.count)
    )


def project_legacy_save_bonus_dice(
    effects: Iterable[EffectState],
    loader: AssetLoader,
    *,
    allow_lifecycle_marker: bool = False,
) -> dict[str, tuple[SaveBonusDie, ...]]:
    """Keep the reviewed save-effect projection for callers without the owner field."""
    winners: dict[str, dict[str, tuple[int, SaveBonusDie]]] = {}
    bound_spells: dict[str, Spell | None] = {}
    for ordinal, effect in enumerate(effects):
        if effect.disabled:
            continue
        if not is_bound_roll_bonus_effect(effect.id):
            if (
                allow_lifecycle_marker
                and not (
                    effect.changes or effect.statuses or effect.action_policy or effect.end_effects
                )
                and effect.lifecycle is None
                and (not effect.flags or effect.flags == {"concentration": True})
            ):
                continue
            raise ValueError("target has unsupported save effect modifiers")
        slug, sign, _, _ = _bound_roll_bonus(effect, loader, bound_spells)
        winners.setdefault(effect.target_id, {})[slug] = (
            ordinal,
            SaveBonusDie(source=f"{effect.id}@{effect.origin}", sides=4, sign=sign),
        )
    return {
        target_id: tuple(die for _, die in sorted(ranked.values()))
        for target_id, ranked in winners.items()
    }
