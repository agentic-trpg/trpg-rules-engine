"""Live effect lifecycle adapters, independent of spell and feature identities."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Literal, cast, get_args

from dnd5e_engine.activities.build_context import build_activity_context
from dnd5e_engine.activities.save_primitive import SaveRoll, roll_save
from dnd5e_engine.effect_identity import effect_identity
from dnd5e_engine.effect_lifecycle import (
    EffectIdentity,
    OngoingEffectLifecycle,
    concentration_chain_after_expiry,
)
from dnd5e_engine.events import (
    CombatEvent,
    EffectExpired,
    EffectModifiersConsumed,
    LegendaryResistanceUsed,
    SaveRolled,
)

if TYPE_CHECKING:
    from dnd5e_engine.activities.context import DamageInstanceContext
    from dnd5e_engine.events import EffectExpiryReason
    from dnd5e_engine.orchestrator import _LiveCombat
    from dnd5e_engine.types.combat import Combatant
    from dnd5e_engine.types.effects import ActiveEffect


def register_effect(live: _LiveCombat, effect: ActiveEffect) -> None:
    """Register explicit metadata only after actual attachment, without RNG."""
    app = effect.lifecycle
    identity = effect_identity(effect)
    if app is None or effect.disabled or effect.target_id in live.dead_ids:
        return
    if (
        effect.statuses
        and not live.conditions_by_effect.get(identity)
        and not (effect.changes or effect.action_policy or effect.end_effects)
    ):
        return
    live.effect_lifecycles[identity] = OngoingEffectLifecycle.from_application(
        identity, app, live.turn_serial, live.round_number
    )


def replace_stacking_effects(live: _LiveCombat, effect: ActiveEffect) -> None:
    """A reviewed latest-only group replaces earlier full identities on one target."""
    application = effect.lifecycle
    if application is None or effect.disabled or application.spec.stacking != "latest_only":
        return
    from dnd5e_engine import orchestrator as orch

    for previous in list(live.active_effects.get(effect.target_id, [])):
        if (
            not previous.disabled
            and previous.lifecycle is not None
            and previous.lifecycle.spec.stacking_group == application.spec.stacking_group
        ):
            orch._emit(
                live,
                EffectExpired(
                    target_id=effect.target_id,
                    effect_id=previous.id,
                    origin=previous.origin,
                    effect_instance_id=previous.effect_instance_id,
                    reason="remove_ieffect",
                ),
            )


def forget_effect(live: _LiveCombat, identity: EffectIdentity, ended: ActiveEffect | None) -> bool:
    """Forget the exact clock and clear a legacy concentration link when it loses its owner."""
    managed = live.effect_lifecycles.pop(identity, None) is not None
    target_id, effect_id, origin = identity[:3]
    link = (target_id, effect_id, origin)
    if len(identity) == 4 and (ended is None or not ended.flags.get("concentration")):
        return managed
    if any(
        effect.id == effect_id and effect.origin == origin and effect.flags.get("concentration")
        for effect in live.active_effects.get(target_id, ())
    ):
        return managed
    for source_id, chain in list(live.concentration_chain.items()):
        if link not in chain:
            continue
        remaining = list(concentration_chain_after_expiry(chain, link))
        if remaining:
            live.concentration_chain[source_id] = remaining
        else:
            live.concentration_chain.pop(source_id, None)
            live.concentration_rounds_remaining.pop(source_id, None)
            from dnd5e_engine import orchestrator as orch

            orch._update_combatant(live, source_id, concentration_effect_id=None)
    return managed


def produce_end_effects(live: _LiveCombat, effect: ActiveEffect) -> None:
    """Called once after actual full-identity removal, inside the caller's transaction.

    Attachment, condition immunity/lineage, concentration cascades and movement
    use the same event folds as ordinary activity effects. Suppression is not
    ending; an already absent source produces nothing.
    """
    from dnd5e_engine import orchestrator as orch
    from dnd5e_engine.activities.effects import applicable_effect_statuses
    from dnd5e_engine.events import ConditionApplied, ConditionType, EffectApplied

    if effect.disabled or effect.target_id in live.dead_ids:
        return
    for child in effect.end_effects:
        orch._emit(live, EffectApplied(effect=child.model_copy(deep=True)))
        target = orch._find_combatant(live, child.target_id)
        for status in applicable_effect_statuses(target, child.statuses):
            if status in get_args(ConditionType):
                orch._emit(
                    live,
                    ConditionApplied(
                        target_id=child.target_id, condition=cast("ConditionType", status)
                    ),
                )


def observe_modifier_consumption(live: _LiveCombat, event: CombatEvent) -> None:
    """Record consumed one-use modifiers in the matching effect lifecycle."""
    if not isinstance(event, EffectModifiersConsumed):
        return
    identity = event.identity
    state = live.effect_lifecycles.get(identity)
    if state is not None:
        consumed = set()
        if "flags.save.next_disadvantage" in event.keys:
            consumed.add("next_save_disadvantage")
        if "attack.next_bonus" in event.keys:
            consumed.add("next_attack_bonus_other_creature")
        live.effect_lifecycles[identity] = replace(
            state,
            remaining_one_use_modifiers=tuple(
                modifier
                for modifier in state.remaining_one_use_modifiers
                if modifier not in consumed
            ),
        )


def expire_effect(live: _LiveCombat, identity: EffectIdentity, reason: EffectExpiryReason) -> None:
    """End a registered effect via its exact typed expiry event."""
    if identity in live.effect_lifecycles:
        emit_expiry(live, identity, reason)


def emit_expiry(live: _LiveCombat, identity: EffectIdentity, reason: EffectExpiryReason) -> None:
    """Emit a working effect removal with all recorded identity fields."""
    from dnd5e_engine import orchestrator as orch

    orch._emit(
        live,
        EffectExpired(
            target_id=identity[0],
            effect_id=identity[1],
            origin=identity[2],
            effect_instance_id=identity[3] if len(identity) == 4 else None,
            reason=reason,
        ),
    )


def roll_live_save(
    live: _LiveCombat, target: Combatant, ability: str, dc: int, *, is_magical: bool = False
) -> SaveRoll:
    """Fresh target defenses, shared activity primitive, captured source magic."""
    from dnd5e_engine import orchestrator as orch
    from dnd5e_engine.live_reactions import attach_reaction_hooks

    payload = orch._build_hydration_payload(live, caster=target)
    # AC and source spell DC bonuses are unrelated to this target's save and
    # may contain dice; do not eagerly evaluate them or shift the draw stream.
    saves = {
        key: {k: v for k, v in values.items() if k != "passive_ac_bonus"}
        for key, values in payload.get("save_modifiers", {}).items()
    }
    damage = {
        key: {k: v for k, v in values.items() if k != "passive_spell_dc_bonus"}
        for key, values in payload.get("passive_damage_modifiers", {}).items()
    }
    ctx = build_activity_context(
        target,
        [target],
        rng=live.rng,
        event_emitter=lambda event: orch._emit(live, event),
        slot_level=None,
        base_spell_level=None,
        spellcasting_ability=None,
        concentration=False,
        source_passive_effects=[],
        spell_book={},
        save_modifiers=saves,
        passive_damage_modifiers=damage,
        d20_test_penalty=payload["d20_test_penalty"],
        legendary_resistance_armed=payload["legendary_resistance_armed"],
        legendary_resistances_remaining_by_entity=payload[
            "legendary_resistances_remaining_by_entity"
        ],
    )
    ctx = attach_reaction_hooks(live, replace(ctx, save_is_magical=is_magical))
    result = roll_save(ctx, target, ability, dc, ignore_cover=True)
    return result


def run_repeats(live: _LiveCombat, actor_id: str) -> None:
    """Resolve due captured repeat saves and update effect lifecycle state."""
    from dnd5e_engine import orchestrator as orch

    target = orch._find_combatant(live, actor_id)
    if target is None or actor_id in live.dead_ids:
        return
    for identity in list(live.effect_lifecycles):
        state = live.effect_lifecycles.get(identity)
        if state is None or not state.repeats_at(actor_id, live.turn_serial):
            continue
        app = state.application
        assert app.save_ability is not None
        assert app.save_dc is not None
        live.effect_lifecycles[identity] = state.repeated(live.turn_serial)
        result = roll_live_save(
            live, target, app.save_ability, app.save_dc, is_magical=app.is_magical
        )
        orch._emit(
            live,
            SaveRolled(
                target_id=actor_id,
                ability=app.save_ability,
                dc=app.save_dc,
                roll_total=result.total,
                succeeded=result.succeeded,
                advantage=result.mode,
                natural=result.natural,
                modifier=result.modifier,
                advantage_sources=list(result.advantage_sources),
                disadvantage_sources=list(result.disadvantage_sources),
            ),
        )
        if result.legendary_resistance_remaining is not None:
            orch._emit(
                live,
                LegendaryResistanceUsed(
                    actor_id=actor_id, uses_remaining=result.legendary_resistance_remaining
                ),
            )
            orch._sync_legendary_resistance(live, len(live.event_log) - 1)
        if result.succeeded:
            expire_effect(live, identity, "save_succeeded")
        target = orch._find_combatant(live, actor_id) or target


def expire_at_boundary(
    live: _LiveCombat, actor_id: str | None, phase: Literal["start", "end"]
) -> None:
    """Expire effect clocks due at the selected actor turn boundary."""
    if actor_id is None:
        return
    for identity, state in list(live.effect_lifecycles.items()):
        if state.expires_at(actor_id, phase, live.turn_serial, live.round_number):
            expire_effect(live, identity, "duration")


def record_damage(live: _LiveCombat, target_id: str, instance_id: str | None, amount: int) -> None:
    """Record effective post-absorption damage, not raw damage-type events."""
    if instance_id is None:
        if amount > 0:
            expire_damaged(live, target_id)
    else:
        key = (target_id, instance_id)
        live.lifecycle_damage[key] = live.lifecycle_damage.get(key, 0) + max(0, amount)


def damage_instance_completed(live: _LiveCombat, damage: DamageInstanceContext) -> None:
    """Resolve concentration and zero-HP consequences after one completed damage instance."""
    from dnd5e_engine import orchestrator as orch

    orch._resolve_damage_concentration(live, damage.target_id, damage.amount)
    target = orch._find_combatant(live, damage.target_id)
    if (
        target is not None
        and target.hp_current <= 0
        and damage.target_id not in live.party_ids
        and damage.target_id not in live.dead_ids
    ):
        from dnd5e_engine.events import Death

        death = Death(target_id=damage.target_id, reason="damage")
        orch._record_death(live, death, killer_id=damage.source_actor_id)
        live.event_log.append(death)
        live.event_queue.put_nowait(death)
    amount = live.lifecycle_damage.pop((damage.target_id, damage.damage_instance_id), 0)
    orch._complete_character_damage_instance(
        live, damage.target_id, damage.damage_instance_id, amount
    )
    if amount > 0:
        expire_damaged(live, damage.target_id)


def expire_damaged(live: _LiveCombat, target_id: str) -> None:
    """Expire target effects configured to end on positive damage."""
    for identity, state in list(live.effect_lifecycles.items()):
        if identity[0] == target_id and state.application.spec.expire_on_positive_damage:
            expire_effect(live, identity, "damaged")


def actor_departed(live: _LiveCombat, actor_id: str) -> None:
    """Targets end; only an explicitly source-bound timer follows its source."""
    for identity, state in list(live.effect_lifecycles.items()):
        source_boundary = state.application.spec.expiry_boundary
        if identity[0] == actor_id or (
            state.application.source_id == actor_id
            and source_boundary is not None
            and source_boundary.startswith("source_")
        ):
            expire_effect(live, identity, "remove_ieffect")
    for key in [key for key in live.lifecycle_damage if key[0] == actor_id]:
        live.lifecycle_damage.pop(key, None)
    for key in [key for key in live.character_damage_instances if key[0] == actor_id]:
        live.character_damage_instances.pop(key, None)
