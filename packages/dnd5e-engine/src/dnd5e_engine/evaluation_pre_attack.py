"""Bound Sanctuary gate between target admission and an attack roll.

The gate reads a real applied spell effect. Its captured cast DC is part of the
effect, while the saving actor and other modifiers come from the current
snapshot. A caller owns payment, pending choice, and authoritative adoption.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from dnd5e_srd_data.loader import AssetLoader, BundledAssetLoader
from dnd5e_srd_data.schema.common import SaveActivity
from dnd5e_srd_data.schema.spell import Spell

from dnd5e_engine.activities.actor_stats import ability_modifier_of, proficiency_bonus_of
from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.activities.save_primitive import SaveBonusDie
from dnd5e_engine.effect_lifecycle import effect_identity
from dnd5e_engine.evaluation_beacon import is_reviewed_beacon_effect
from dnd5e_engine.evaluation_contracts import SavePayload
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_haste_delta import (
    HASTE_EFFECT_ID,
    application_clock,
    canonical_haste_effect,
    haste_concentration_rounds,
)
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.evaluation_saves import (
    _save_equipment,
    project_save_bonus_dice,
    resolve_snapshot_save,
    save_actor_failure,
)
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot, NonCombatSnapshot
from dnd5e_engine.events import Ability, AdvantageSource, SaveRolled
from dnd5e_engine.types.combat import Combatant

if TYPE_CHECKING:
    from dnd5e_engine.evaluation_preflight import AttackPlan, EmptyAttackPlan

_SANCTUARY_FLAG = "sanctuary_save_dc"


@dataclass(frozen=True)
class PreAttackGate:
    """A checked applied rule and complete current inputs for its nested save."""

    rule: Literal["sanctuary"]
    effect_instance_id: str | None
    effect_id: str
    effect_origin: str
    target_id: str
    saving_actor_id: str
    ability: Ability
    dc: int
    save_actor: CharacterStateV2
    bonus_dice: tuple[SaveBonusDie, ...]
    equipment_bonus: tuple[tuple[str, int], ...]
    advantage: tuple[AdvantageSource, ...]


@dataclass(frozen=True)
class PreAttackResolution:
    """A nested save and the rule's decision before any attack die is drawn."""

    gate: PreAttackGate
    decision: Literal["continue_attack", "choose_or_lose"]
    save: SaveRolled


class MultipleSanctuaryApplicationsError(ValueError):
    """Report every active ward when a target has conflicting applications."""

    def __init__(self, wards: tuple[EffectState, ...]) -> None:
        self.effect_instances = tuple(
            (ward.effect_instance_id, ward.id, ward.origin, ward.target_id) for ward in wards
        )
        super().__init__(f"multiple active Sanctuary applications: {self.effect_instances!r}")


def _canonical_sanctuary(loader: AssetLoader) -> Spell:
    """Require the bound spell to be the reviewed SRD application and save."""
    spell = loader.get_spell("sanctuary")
    original = BundledAssetLoader().get_spell("sanctuary")
    if spell is None or spell != original or len(spell.passive_effects) != 1:
        raise ValueError("Sanctuary differs from its reviewed bound spell")
    saves = [activity for activity in spell.activities if isinstance(activity, SaveActivity)]
    if len(saves) != 1 or saves[0].save.ability != ["wis"]:
        raise ValueError("Sanctuary lacks its reviewed Wisdom save activity")
    return spell


def sanctuary_application(
    caster: Combatant,
    target_id: str,
    spellcasting_ability: Ability,
    loader: AssetLoader,
) -> EffectState:
    """Capture the caster's actual spell DC on the canonical applied effect.

    Cast admission must establish the chosen spellcasting ability and slot.
    The DC is captured at application because later caster changes must not
    silently rewrite this already applied source.
    """
    spell = _canonical_sanctuary(loader)
    dc = 8 + proficiency_bonus_of(caster) + ability_modifier_of(caster, spellcasting_ability)
    return effect_state(
        passive_effect_to_active_effect(
            spell.passive_effects[0],
            target_id=target_id,
            caster_id=caster.entity_id,
            extra_flags={_SANCTUARY_FLAG: dc},
        )
    )


def is_sanctuary_application(effect: EffectState, loader: AssetLoader) -> bool:
    """Check every mechanical field against a bound canonical application."""
    if effect.id != "effect:warded" or effect.disabled:
        return False
    source_id = effect.origin.removeprefix("cast:warded:")
    dc = effect.flags.get(_SANCTUARY_FLAG)
    if (
        not effect.origin.startswith("cast:warded:")
        or not source_id
        or type(dc) is not int
        or not 0 <= dc <= 99
        or set(effect.flags) != {_SANCTUARY_FLAG}
    ):
        return False
    spell = _canonical_sanctuary(loader)
    expected = effect_state(
        passive_effect_to_active_effect(
            spell.passive_effects[0],
            target_id=effect.target_id,
            caster_id=source_id,
            extra_flags={_SANCTUARY_FLAG: dc},
        )
    )
    return effect == expected.model_copy(update={"effect_instance_id": effect.effect_instance_id})


def _save_neutral_haste(
    effect: EffectState, snapshot: CombatSnapshot, loader: AssetLoader, ability: Ability
) -> bool:
    """Recognize one exact current Haste graph only for a save it cannot modify.

    Haste grants advantage on Dexterity saves. Its other benefits do not alter
    the nested Wisdom save, but an unknown or corrupted application must still
    fail the shared save-effect admission before any dice draw.
    """
    app = effect.lifecycle
    if (
        ability == "dex"
        or effect.id != HASTE_EFFECT_ID
        or effect.disabled
        or app is None
        or loader.get_spell("haste") != get_default_ruleset().get_spell("haste")
        or effect
        != canonical_haste_effect(app.source_id, effect.target_id).model_copy(
            update={"effect_instance_id": effect.effect_instance_id}
        )
    ):
        return False
    state = snapshot.combat_state
    identity = effect_identity(effect)
    clocks = [clock for clock in state.effect_lifecycles if clock.identity == identity]
    links = [link for link in state.conditions_by_effect if link.identity == identity]
    if len(clocks) != 1 or len(links) != 1:
        return False
    clock = clocks[0]
    return bool(
        1 <= clock.state.applied_turn_serial <= state.turn_serial
        and 1 <= clock.state.applied_round <= state.round_number
        and clock
        == application_clock(effect, clock.state.applied_turn_serial, clock.state.applied_round)
        and links[0].statuses == []
        and state.concentration_chain.get(app.source_id) == [identity]
        and 1
        <= state.concentration_rounds_remaining.get(app.source_id, 0)
        <= haste_concentration_rounds()
    )


def prepare_pre_attack(
    snapshot: CombatSnapshot, plan: AttackPlan | EmptyAttackPlan, loader: AssetLoader
) -> PreAttackGate | None:
    """Discover an applicable ward and check current save facts without RNG.

    An explicit empty effect list means no gate. An unrecognized effect whose
    identity claims this rule fails closed rather than silently bypassing it.
    An admitted empty aim has no protected creature. Multiple active castings
    conflict and stop before save-fact preparation or any RNG consumption.
    Disabled or already-removed applications do not participate.
    """
    from dnd5e_engine.evaluation_preflight import EmptyAttackPlan

    if isinstance(plan, EmptyAttackPlan):
        return None
    wards = [
        effect
        for effect in snapshot.effect_states
        if effect.target_id == plan.target.entity_id
        and effect.id == "effect:warded"
        and not effect.disabled
    ]
    if not wards:
        return None
    if any(not is_sanctuary_application(ward, loader) for ward in wards):
        raise ValueError("Sanctuary requires valid applied bound effects")
    if len(wards) > 1:
        raise MultipleSanctuaryApplicationsError(tuple(wards))
    ward = wards[0]
    actor = next(
        (item for item in snapshot.character_states if item.entity_id == plan.actor.entity_id),
        None,
    )
    if actor is None:
        raise ValueError("Sanctuary saving actor is absent")
    effects = [
        effect
        for effect in snapshot.effect_states
        if effect.target_id == actor.entity_id and not effect.disabled
    ]
    beacon = tuple(effect for effect in effects if is_reviewed_beacon_effect(effect, loader))
    inert_wards = tuple(effect for effect in effects if is_sanctuary_application(effect, loader))
    neutral_haste = tuple(
        effect for effect in effects if _save_neutral_haste(effect, snapshot, loader, "wis")
    )
    from dnd5e_engine.evaluation_preflight import _partition_world_spell_effects

    save_effects, _ = _partition_world_spell_effects(
        [
            effect
            for effect in effects
            if effect not in beacon and effect not in inert_wards and effect not in neutral_haste
        ],
        loader,
    )
    bonus_dice = project_save_bonus_dice(
        save_effects,
        loader,
    ).get(actor.entity_id, ())
    # The shared equipment reader only uses SnapshotBase inventory/schema fields.
    equipment_bonus, allowed_items = _save_equipment(
        actor, cast(NonCombatSnapshot, snapshot), loader
    )
    failure = save_actor_failure(
        actor,
        loader,
        reviewed_identity=True,
        reviewed_concentration=True,
        reviewed_equipment=True,
        magic_resistance_loader=loader,
        reviewed_save_item_slugs=allowed_items,
    )
    if failure:
        raise ValueError(f"Sanctuary save facts: {failure}")
    return PreAttackGate(
        rule="sanctuary",
        effect_instance_id=ward.effect_instance_id,
        effect_id=ward.id,
        effect_origin=ward.origin,
        target_id=ward.target_id,
        saving_actor_id=actor.entity_id,
        ability="wis",
        dc=ward.flags[_SANCTUARY_FLAG],
        save_actor=actor,
        bonus_dice=bonus_dice,
        equipment_bonus=equipment_bonus,
        advantage=("effect",) if beacon else (),
    )


def resolve_pre_attack(gate: PreAttackGate, rng: random.Random) -> PreAttackResolution:
    """Roll only the nested save; the caller may now continue or ask a choice."""
    payload = SavePayload(
        kind="rules.save",
        target_id=gate.saving_actor_id,
        ability=gate.ability,
        dc=gate.dc,
        advantage=gate.advantage,
        disadvantage=(),
        is_magical=True,
        source_id=gate.effect_origin,
    )
    save = resolve_snapshot_save(
        gate.save_actor,
        payload,
        rng,
        bonus_dice=gate.bonus_dice,
        equipment_bonus=gate.equipment_bonus,
    )
    return PreAttackResolution(
        gate=gate,
        decision="continue_attack" if save.succeeded else "choose_or_lose",
        save=save,
    )


def preview_pre_attack(gate: PreAttackGate) -> tuple[str, str]:
    """Expose only the conditional rule and save ability, without dice or DC."""
    return gate.rule, gate.ability
