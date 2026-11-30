"""Resolve an existing SRD Burning application at its target's TurnStart."""

from dataclasses import dataclass
from functools import partial

from dnd5e_srd_data.loader import AssetLoader

from dnd5e_engine.activities.apply import apply_damage
from dnd5e_engine.activities.context import ActivityResolutionContext
from dnd5e_engine.activities.effects import passive_effect_to_active_effect
from dnd5e_engine.attack_rules import static_damage_modifiers
from dnd5e_engine.effect_identity import effect_identity
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_ruleset import get_default_ruleset
from dnd5e_engine.evaluation_state import CombatSnapshot
from dnd5e_engine.lib_loader import scoped_lib_loader

BURNING_ITEM = "alchemists-fire"
BURNING_EFFECT_ID = "effect:burning."
BURNING_DAMAGE_SOURCE = f"item:{BURNING_ITEM}"
_ORIGIN_PREFIX = f"{BURNING_DAMAGE_SOURCE}:"


@dataclass(frozen=True)
class BurningApplication:
    """One validated persistent Burning instance and its exact item source actor."""

    effect: EffectState
    source_id: str


def burning_turn_input(
    snapshot: CombatSnapshot, loader: AssetLoader
) -> tuple[CombatSnapshot, dict[str, BurningApplication]]:
    """Validate every Burning instance and select the newest one per target.

    Remove Burning from other dependency profiles while retaining every instance in
    the original candidate. Equal-strength applications on one target deal damage
    once, from the last applicable entry in the authoritative effect list.
    """
    burning = tuple(
        e
        for e in snapshot.effect_states
        if e.id == BURNING_EFFECT_ID or e.origin.startswith(_ORIGIN_PREFIX)
    )
    if not burning:
        return snapshot, {}
    item = loader.get_item(BURNING_ITEM)
    if (
        item is None
        or len(item.passive_effects) != 1
        or item != get_default_ruleset().get_item(BURNING_ITEM)
    ):
        raise ValueError("Burning requires the reviewed Alchemist's Fire declaration")
    actors = {a.entity_id for a in snapshot.character_states}
    validated: list[BurningApplication] = []
    identities = set()
    instance_ids = set()
    for effect in burning:
        source_id = effect.origin.removeprefix(_ORIGIN_PREFIX)
        if (
            not effect.origin.startswith(_ORIGIN_PREFIX)
            or not {source_id, effect.target_id} <= actors
        ):
            raise ValueError(
                "Burning requires explicit item provenance and combat source and target"
            )
        active = passive_effect_to_active_effect(
            item.passive_effects[0], target_id=effect.target_id, caster_id=source_id
        )
        expected = effect_state(active.model_copy(update={"origin": effect.origin}))
        if effect != expected.model_copy(update={"effect_instance_id": effect.effect_instance_id}):
            raise ValueError("Burning application differs from its bound item effect")
        identity = effect_identity(effect)
        if identity in identities or (
            effect.effect_instance_id is not None and effect.effect_instance_id in instance_ids
        ):
            raise ValueError("Burning applications require distinct instance identities")
        identities.add(identity)
        if effect.effect_instance_id is not None:
            instance_ids.add(effect.effect_instance_id)
        validated.append(BurningApplication(effect=effect, source_id=source_id))
    selected = {application.effect.target_id: application for application in validated}
    remaining = tuple(
        effect for effect in snapshot.effect_states if effect_identity(effect) not in identities
    )
    return snapshot.model_copy(update={"effect_states": remaining}), selected


def apply_burning_turn_start(
    sources: dict[str, BurningApplication],
    loader: AssetLoader,
    computation: CombatComputation,
    actor_id: str,
) -> None:
    """Apply SRD 5.2.1 p. 178 Burning through the shared candidate damage path."""
    application = sources.get(actor_id)
    if application is None or actor_id in computation.state.dead_ids:
        return
    source_id = application.source_id
    target = computation.actors[actor_id]
    with scoped_lib_loader(loader):
        context = ActivityResolutionContext(
            rng=computation.rng,
            caster=computation.actors[source_id],
            targets=[target],
            event_emitter=computation.emit,
            caster_abilities={},
            passive_damage_modifiers={actor_id: static_damage_modifiers(target)},
            damage_instance_id_provider=partial(computation.next_damage_id, actor_id=source_id),
            damage_instance_resolved=computation.damage_completed,
            activity_source_id=BURNING_DAMAGE_SOURCE,
        )
        apply_damage(target, {"fire": computation.rng.randint(1, 4)}, context)
