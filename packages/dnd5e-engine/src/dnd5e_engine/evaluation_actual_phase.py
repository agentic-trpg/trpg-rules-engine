"""Fold one host-selected Turn Start or Turn End into a detached candidate."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from random import Random
from typing import cast

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.common import SaveActivity, _ActivityBaseWithEffects
from dnd5e_srd_data.schema.condition import ConditionEffectKind
from dnd5e_srd_data.schema.item import Item
from dnd5e_srd_data.schema.lifecycle import EffectLifecycleSpec
from dnd5e_srd_data.schema.spell import Spell

from dnd5e_engine.activities.context import DamageInstanceContext
from dnd5e_engine.activities.effects import (
    applicable_effect_statuses,
    bind_effect_lifecycle,
    capture_end_effects,
    passive_effect_to_active_effect,
)
from dnd5e_engine.concentration_rules import concentration_anchor, concentration_max_rounds
from dnd5e_engine.damage_rules import concentration_dc
from dnd5e_engine.effect_lifecycle import (
    EffectIdentity,
    concentration_rounds_after_turn_end,
    conditions_after_effect_application,
    effect_identity,
)
from dnd5e_engine.evaluation_actor import actor_state
from dnd5e_engine.evaluation_burning import (
    BURNING_EFFECT_ID,
    BurningApplication,
    apply_burning_turn_start,
    burning_turn_input,
)
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_concentration import hold_person_member_failure
from dnd5e_engine.evaluation_contracts import SavePayload
from dnd5e_engine.evaluation_death import death_consistency, turn_life_consistency
from dnd5e_engine.evaluation_delta import (
    CombatDurationClockUpdate,
    ConcentrationUpdate,
    EffectLifecycleUpdate,
    StateDelta,
)
from dnd5e_engine.evaluation_duration_clock import CombatDurationClock, convert_elapsed_duration
from dnd5e_engine.evaluation_effect_turn import EffectTurnComputation, _definition_failure
from dnd5e_engine.evaluation_effects import EffectState, effect_state, explicit_effect_fields
from dnd5e_engine.evaluation_field_movement import current_speeds
from dnd5e_engine.evaluation_field_selection import selected_field_effects
from dnd5e_engine.evaluation_haste_delta import (
    HASTE_EFFECT_ID,
    LETHARGY_EFFECT_ID,
    EffectFollowUpCreate,
    application_clock,
    canonical_haste_effect,
    haste_concentration_rounds,
)
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_roll_bonus import is_bound_roll_bonus_effect, project_save_bonus_dice
from dnd5e_engine.evaluation_ruleset import FrozenRuleset, TurnClockPhase, get_default_ruleset
from dnd5e_engine.evaluation_saves import _save_equipment, resolve_snapshot_save, save_actor_failure
from dnd5e_engine.evaluation_shield import shield_source_id
from dnd5e_engine.evaluation_shield_delta import (
    ShieldGraphValue,
    ShieldStateTransition,
    response_state,
)
from dnd5e_engine.evaluation_speed_effects import is_bound_attack_speed_effect, speed_reductions
from dnd5e_engine.evaluation_state import CombatSnapshot, ConditionLink
from dnd5e_engine.evaluation_world_effect import verify_bound_world_spell_duration
from dnd5e_engine.events import (
    Ability,
    CombatEvent,
    ConcentrationCheck,
    ConcentrationDropped,
    ConditionApplied,
    ConditionType,
    EffectApplied,
    EffectExpired,
    EffectExpiryReason,
    SaveRolled,
)
from dnd5e_engine.live_movement import project_effect_speed
from dnd5e_engine.movement import MovementMode, speed_for_mode
from dnd5e_engine.rules.conditions import (
    active_condition_names,
    conditions_break_concentration,
    exhaustion_level_of,
)
from dnd5e_engine.types.combat import Combatant
from dnd5e_engine.types.effects import ActiveEffect

_SHIELD_ID = "effect:imperceptible_barrier"
_BURNING_ORIGIN = "item:alchemists-fire:"


def actual_phase_life_failure(
    snapshot: CombatSnapshot, actor_id: str, loader: AssetLoader
) -> str | None:
    """Check life and death ledgers independently of which effects are in force."""
    if failure := death_consistency(snapshot, allow_dying=True) or turn_life_consistency(snapshot):
        return failure
    actor = next(actor for actor in snapshot.character_states if actor.entity_id == actor_id)
    exhaustion = [c.exhaustion_level for c in actor.conditions if c.condition == "exhaustion"]
    if exhaustion and actor.is_alive:
        definition = loader.get_condition("exhaustion")
        thresholds = (
            [
                c.value
                for c in definition.effects
                if c.kind is ConditionEffectKind.DEATH_AT_LEVEL and c.value is not None
            ]
            if definition is not None
            else []
        )
        if len(thresholds) != 1 or any(not 1 <= level < thresholds[0] for level in exhaustion):
            return "Exhaustion level contradicts the bound living/dead state"
    if any(
        c.source_entity_id == "implied:effect" and c.source_effect_id is None
        for c in actor.conditions
    ):
        return "condition lacks its exact active effect lineage"
    return None


def _matches_bound_activity(effect: EffectState, loader: AssetLoader) -> bool:
    """Match an ordinary due application to the bound activity and exact passive template."""
    application = effect.lifecycle
    assert application is not None
    asset: Spell | Item | None
    if application.source_kind == "spell":
        asset = loader.get_spell(application.source_slug)
    elif application.source_kind == "item":
        asset = loader.get_item(application.source_slug)
    else:
        return False
    if asset is None:
        return False
    activities = [
        activity
        for activity in asset.activities
        if isinstance(activity, _ActivityBaseWithEffects) and activity.id == application.activity_id
    ]
    if len(activities) != 1:
        return False
    (activity,) = activities
    if application.spec.repeat_save is not None and (
        not isinstance(activity, SaveActivity)
        or application.save_ability not in activity.save.ability
        or (application.source_kind == "spell" and not application.is_magical)
    ):
        return False
    passive = {definition.id: definition for definition in asset.passive_effects}
    spec = EffectLifecycleSpec.model_validate(application.spec.model_dump())
    for reference in activity.effects:
        if reference.lifecycle != spec or reference.id not in passive:
            continue
        active = passive_effect_to_active_effect(
            passive[reference.id],
            target_id=effect.target_id,
            caster_id=application.source_id,
        )
        active = bind_effect_lifecycle(
            active,
            spec,
            source_id=application.source_id,
            source_kind=application.source_kind,
            source_slug=application.source_slug,
            activity_id=application.activity_id,
            save_ability=application.save_ability,
            save_dc=application.save_dc,
            is_magical=application.is_magical,
        )
        if any(child.effect_id not in passive for child in application.spec.on_end):
            return False
        active = capture_end_effects(active, passive)
        if effect == effect_state(active).model_copy(
            update={"effect_instance_id": effect.effect_instance_id}
        ):
            return True
    return False


class ActualPhaseComputation(EffectTurnComputation):
    """Resolve the live effect list in authority order for one actual boundary."""

    def __init__(
        self,
        snapshot: CombatSnapshot,
        rng: Random,
        loader: AssetLoader,
        effect_instance_ids: Mapping[EffectIdentity, str] | None,
    ) -> None:
        """Retain exact effect, clock and owner references in an isolated candidate."""
        super().__init__(snapshot, rng)
        self.loader = loader
        self._effects_by_identity = {effect_identity(effect): effect for effect in self.effects}
        self._effect_instance_ids = self._bind_effect_instance_ids(effect_instance_ids)
        self._effects_by_target: dict[str, dict[EffectIdentity, EffectState]] = {}
        for identity, effect in self._effects_by_identity.items():
            self._effects_by_target.setdefault(effect.target_id, {})[identity] = effect
        self._native_by_identity = {r.identity: r for r in self.state.effect_lifecycles}
        self.clocks = {clock.identity: clock for clock in snapshot.duration_clocks}
        self.original_actors = {a.entity_id: a for a in snapshot.character_states}
        self.follow_ups: list[EffectFollowUpCreate] = []
        self.shield_edits: dict[EffectIdentity, ShieldStateTransition] = {}
        self._check_references()

    def _bind_effect_instance_ids(
        self, projected: Mapping[EffectIdentity, str] | None
    ) -> dict[EffectIdentity, str] | None:
        """Verify supplied IDs against the fixed projection and keep them out of mechanics."""
        if projected is None:
            return None
        bindings = dict(projected)
        owners: dict[str, EffectIdentity] = {
            key[3]: key for key in self._effects_by_identity if len(key) == 4
        }
        for key, instance_id in bindings.items():
            if (
                key not in self._effects_by_identity
                or not isinstance(instance_id, str)
                or not instance_id
                or (len(key) == 4 and key[3] != instance_id)
                or owners.get(instance_id, key) != key
            ):
                raise ValueError("Effect instance ID differs from the fixed effect projection")
            owners[instance_id] = key
        return bindings

    def _check_references(self) -> None:
        """Verify scheduling and condition references independently of the due rule."""
        state = self.state
        effects = self._effects_by_identity
        clocks = self._native_by_identity
        lineage = {r.identity: r for r in state.conditions_by_effect}
        concentration = [key for chain in state.concentration_chain.values() for key in chain]
        if (
            len(clocks) != len(state.effect_lifecycles)
            or len(lineage) != len(state.conditions_by_effect)
            or set(clocks)
            != {key for key, effect in effects.items() if effect.lifecycle is not None}
            or not clocks.keys() <= lineage.keys() <= effects.keys()
            or len(concentration) != len(set(concentration))
            or not set(concentration) <= lineage.keys()
            or state.concentration_chain.keys() != state.concentration_rounds_remaining.keys()
            or not state.concentration_chain.keys() <= self.actors.keys()
        ):
            raise ValueError("incomplete, duplicate or unowned effect lifecycle reference")
        for source, chain in state.concentration_chain.items():
            actor = self.actors[source]
            if (
                not chain
                or state.concentration_rounds_remaining[source] <= 0
                or any(key[1] != actor.concentration_effect_id for key in chain)
            ):
                raise ValueError(
                    "concentration source, member or duration disagrees with its owner"
                )
        for key, record in clocks.items():
            effect, clock = effects[key], record.state
            serial, round_number = clock.applied_turn_serial, clock.applied_round
            application_clock_state = application_clock(effect, serial, round_number).state
            declared_modifiers = iter(application_clock_state.remaining_one_use_modifiers)
            if (
                # Consumption may only remove the bound grants, preserving their order.
                not all(
                    modifier in declared_modifiers for modifier in clock.remaining_one_use_modifiers
                )
                or clock
                != replace(
                    application_clock_state,
                    last_repeat_turn_serial=clock.last_repeat_turn_serial,
                    remaining_one_use_modifiers=clock.remaining_one_use_modifiers,
                )
                or not 0 <= serial <= state.turn_serial
                or not 1 <= round_number <= state.round_number
                or (clock.expiry_actor_id is not None and clock.expiry_actor_id not in self.actors)
                or (
                    clock.last_repeat_turn_serial is not None
                    and (
                        clock.application.spec.repeat_save is None
                        or not serial <= clock.last_repeat_turn_serial <= state.turn_serial
                    )
                )
                or lineage[key].statuses
                != applicable_effect_statuses(self.actors[effect.target_id], effect.statuses)
            ):
                raise ValueError(
                    "native effect clock, source or condition lineage contradicts its application"
                )
        self._check_other_clocks(effects)
        effect_conditions = {
            (e.target_id, e.id, status) for e in effects.values() for status in e.statuses
        }
        for actor in self.actors.values():
            for condition in actor.conditions:
                if (
                    condition.source_effect_id is not None
                    or condition.source_entity_id == "implied:effect"
                ) and (
                    actor.entity_id,
                    condition.source_effect_id,
                    condition.condition,
                ) not in effect_conditions:
                    raise ValueError("condition lacks its exact active effect lineage")

    def _check_other_clocks(self, effects: dict[EffectIdentity, EffectState]) -> None:
        """Check reaction references and converted clock owners and serials."""
        state = self.state
        refs = state.reaction_effects_pending_expiry
        shield_ids = {(e.target_id, e.id, e.origin) for e in effects.values() if e.id == _SHIELD_ID}
        if (
            refs != {key[0]: [key] for key in shield_ids}
            or len(refs) != len(shield_ids)
            or len({r.effect_identity for r in state.active_reaction_responses})
            != len(state.active_reaction_responses)
            or any(
                r.effect_identity not in shield_ids or r.owner_id != r.effect_identity[0]
                for r in state.active_reaction_responses
            )
        ):
            raise ValueError("Shield lacks its exact owner, lineage or expiry reference")
        if any(
            clock.anchor_actor_id not in self.actors
            or effects[clock.identity].lifecycle is not None
            or (
                clock.last_consumed_turn_serial is not None
                and clock.last_consumed_turn_serial > state.turn_serial
            )
            for clock in self.clocks.values()
        ):
            raise ValueError(
                "converted clock lacks its actor or contradicts the actual Turn history"
            )

    def _converted_due(
        self,
        effect: EffectState,
        clock: CombatDurationClock,
        actor_id: str,
        phase: TurnClockPhase,
    ) -> bool:
        """Find the actual unconsumed boundary, even when a supplied anchor differs."""
        last = clock.last_consumed_turn_serial
        if last is not None and last >= self.state.turn_serial:
            return False
        return self._converted_boundary(effect, clock) == (actor_id, phase)

    def _converted_boundary(
        self, effect: EffectState, clock: CombatDurationClock
    ) -> tuple[str, TurnClockPhase]:
        """Locate the bound anchor, falling back to a supplied clock that needs validation."""
        origin_kind, _, provenance = effect.origin.partition(":")
        slug, _, source = provenance.partition(":")
        if origin_kind == "cast" and isinstance(self.loader, FrozenRuleset):
            declaration = self.loader.spell_turn_clock(slug)
            if declaration is not None:
                anchor = source if declaration.anchor == "source" else effect.target_id
                return anchor, declaration.phase
        # A due supplied clock without a bound declaration still needs adjudication.
        return clock.anchor_actor_id, clock.phase

    def _validate_converted(self, effect: EffectState, key: EffectIdentity) -> None:
        """Match the due clock to the bound elapsed spell application."""
        clock = self.clocks[key]
        origin_kind, _, provenance = effect.origin.partition(":")
        slug, _, source = provenance.partition(":")
        if (
            origin_kind != "cast"
            or not slug
            or not source
            or not isinstance(self.loader, FrozenRuleset)
            or effect.duration.seconds is None
        ):
            raise ValueError("converted clock lacks a supported bound elapsed application")
        verify_bound_world_spell_duration(effect, self.loader.get_spell(slug), self.loader)
        expected = convert_elapsed_duration(
            self.loader,
            spell_id=slug,
            identity=key,
            source_actor_id=source,
            remaining_seconds=effect.duration.seconds,
        )
        if (
            expected is None
            or clock.anchor_actor_id != expected.anchor_actor_id
            or clock.phase != expected.phase
            or clock.remaining_rounds > expected.remaining_rounds
        ):
            raise ValueError(
                "converted clock disagrees with the bound elapsed duration or boundary"
            )

    def speed(self, actor: Combatant, mode: MovementMode = "walk") -> int:
        """Compose current movement contributions against the existing ledger."""
        effects = selected_field_effects(
            tuple(
                e
                for e in self._effects_by_target.get(actor.entity_id, {}).values()
                if not e.disabled
            )
        )
        additive = tuple(
            effect.model_copy(update={"changes": changes})
            for effect in effects
            if (
                changes := [
                    change
                    for change in effect.changes
                    if change.key.startswith("system.attributes.movement.")
                    and change.mode in ("add", "upgrade")
                ]
            )
        )
        speeds = current_speeds(
            actor.base_speed,
            actor.movement_modes,
            additive,
            actor.entity_id,
            condition_names=active_condition_names(actor.conditions),
            exhaustion_level=exhaustion_level_of(actor.conditions),
            modifiers=speed_reductions(effects, actor.entity_id),
        )
        return project_effect_speed(
            speed_for_mode(speeds, mode),
            mode,
            tuple(
                ActiveEffect.model_validate(explicit_effect_fields(effect)) for effect in effects
            ),
        )

    def resolve_turn_start_effects(
        self, actor_id: str, start_effect: Callable[[CombatComputation, str], None] | None
    ) -> None:
        """Settle Turn Start effects after any entry Death Saving Throw."""
        self._settle_boundary(actor_id, "turn_start")

    def effect_boundary(self, actor_id: str) -> None:
        """Settle Turn End for the Turn selected by the host."""
        self._settle_boundary(actor_id, "turn_end")

    def _settle_boundary(self, actor_id: str, phase: TurnClockPhase) -> None:
        """Settle eligible Turn Start or Turn End effects in their supplied order."""
        if actor_id in self.state.dead_ids:
            return
        burning: dict[str, BurningApplication] = {}
        if phase == "turn_start":
            eligible = tuple(
                e
                for e in self._effects_by_target.get(actor_id, {}).values()
                if e.id == BURNING_EFFECT_ID or e.origin.startswith(_BURNING_ORIGIN)
            )
            _, burning = burning_turn_input(
                self.snapshot.model_copy(update={"effect_states": eligible}), self.loader
            )
        selected = burning.get(actor_id)
        burning_key = effect_identity(selected.effect) if selected is not None else None
        for key, effect in tuple(self._effects_by_identity.items()):
            if actor_id in self.state.dead_ids:
                break
            if self._effects_by_identity.get(key) is not effect:
                continue
            if key == burning_key:
                apply_burning_turn_start(burning, self.loader, self, actor_id)
            elif key in self.clocks:
                clock = self.clocks[key]
                if not self._converted_due(effect, clock, actor_id, phase):
                    continue
                following = clock.consume(
                    actor_id=actor_id, phase=phase, turn_serial=self.state.turn_serial
                )
                if following is None:
                    self._expire(key, "duration")
                else:
                    self._validate_converted(effect, key)
                    self.clocks[key] = following
            elif phase == "turn_start" and key in self.state.reaction_effects_pending_expiry.get(
                actor_id, ()
            ):
                self._expire(key, "duration")
            elif effect.lifecycle is not None:
                self._settle_native(effect, key, actor_id, phase)
        if phase == "turn_end" and actor_id in self.state.concentration_chain:
            self._validate_concentration(actor_id)
            following_rounds = concentration_rounds_after_turn_end(
                self.state.concentration_rounds_remaining[actor_id]
            )
            if following_rounds is None:
                self._drop_concentration(actor_id, "duration")
            else:
                self.state = self.state.model_copy(
                    update={
                        "concentration_rounds_remaining": {
                            **self.state.concentration_rounds_remaining,
                            actor_id: following_rounds,
                        }
                    }
                )

    def _settle_native(
        self, effect: EffectState, key: EffectIdentity, actor_id: str, phase: TurnClockPhase
    ) -> None:
        """Resolve a due Repeated Saving Throw before the effect's duration expiry.

        Attach the Effect Instance ID when supplied and record the Turn serial
        so that the same instance cannot roll twice at this boundary. A success
        expires the instance immediately. A failure can still expire by duration.
        """
        record = self._native_by_identity[key]
        clock = record.state
        serial = self.state.turn_serial
        repeated = phase == "turn_end" and clock.repeats_at(actor_id, serial)
        expires = clock.expires_at(
            actor_id, "start" if phase == "turn_start" else "end", serial, self.state.round_number
        )
        if not (repeated or expires):
            return
        self._validate_native(effect, key)
        if repeated:
            app = clock.application
            assert app.save_ability is not None
            assert app.save_dc is not None
            instance_id = effect.effect_instance_id
            if instance_id is None and self._effect_instance_ids is not None:
                instance_id = self._effect_instance_ids.get(key)
                if instance_id is None:
                    raise ValueError("Repeat save requires its persistent effect instance ID")
            event = self._save(actor_id, app.save_ability, app.save_dc, app.is_magical)
            if instance_id is not None:
                event = event.model_copy(update={"effect_instance_id": instance_id})
            updated = record.model_copy(update={"state": clock.repeated(serial)})
            self._native_by_identity[key] = updated
            self.state = self.state.model_copy(
                update={
                    "effect_lifecycles": tuple(
                        updated if r.identity == key else r for r in self.state.effect_lifecycles
                    )
                }
            )
            self.emit(event)
            if event.succeeded:
                self._expire(key, "save_succeeded")
                return
        if expires:
            self._expire(key, "duration")

    def _validate_native(self, effect: EffectState, key: EffectIdentity) -> None:
        """Check one due application with the rule-specific bound fact validator."""
        clock = self._native_by_identity[key].state
        app = clock.application
        if app.source_slug == "haste":
            expected = canonical_haste_effect(app.source_id, effect.target_id)
            if effect.id == LETHARGY_EFFECT_ID:
                expected = expected.end_effects[0]
            if (
                self.loader.get_spell("haste") != get_default_ruleset().get_spell("haste")
                or effect
                != expected.model_copy(update={"effect_instance_id": effect.effect_instance_id})
                or (
                    effect.id == HASTE_EFFECT_ID
                    and key not in self.state.concentration_chain.get(app.source_id, ())
                )
            ):
                raise ValueError("Haste or Lethargy differs from its bound application")
        elif app.source_slug == "hold-person":
            spell = self.loader.get_spell("hold-person")
            if (
                spell is None
                or spell != get_default_ruleset().get_spell("hold-person")
                or key not in self.state.concentration_chain.get(app.source_id, ())
                or hold_person_member_failure(effect, clock, self.state, app.source_id, spell)
            ):
                raise ValueError("Hold Person member differs from its bound application")
        elif app.source_slug == "cunning-strike":
            if failure := _definition_failure(effect, self.loader):
                raise ValueError(failure)
        elif not (
            is_bound_attack_speed_effect(effect, self.loader)
            or _matches_bound_activity(effect, self.loader)
        ):
            raise ValueError(f"missing bound Turn mechanic for the due effect {effect.id}")

    def _validate_concentration(self, source: str) -> None:
        """Check the source's attached legacy records and bound Turn cap."""
        chain = self.state.concentration_chain[source]
        effects = tuple(self._effects_by_identity[key] for key in chain)
        spell = self.loader.get_spell("hold-person")
        limit: int | None
        if self.actors[source].concentration_effect_id == HASTE_EFFECT_ID:
            limit = haste_concentration_rounds()
        elif spell is not None and spell == get_default_ruleset().get_spell("hold-person"):
            limit = concentration_max_rounds(spell)
        else:
            raise ValueError("concentration requires its bound Turn cap")
        if limit is None or self.state.concentration_rounds_remaining[source] not in range(
            1, limit + 1
        ):
            raise ValueError("concentration rounds disagree with the bound Turn cap")
        for effect in effects:
            if effect.lifecycle is not None:
                self._validate_native(effect, effect_identity(effect))
            elif spell is None or effect != effect_state(concentration_anchor(spell, source)):
                raise ValueError("missing bound concentration member mechanic")

    def emit(self, event: CombatEvent) -> None:
        """Fold conditions and end concentration at the point it ceases."""
        super().emit(event)
        if (
            isinstance(event, ConditionApplied)
            and event.target_id in self.state.concentration_chain
        ):
            actor = self.actors[event.target_id]
            if conditions_break_concentration([c.condition for c in actor.conditions]):
                self._drop_concentration(event.target_id, "concentration_drop")

    def end_death_anchored_effects(self, actor_id: str) -> None:
        """End exact deadlines anchored on the actor at the adopted death event."""
        if actor_id in self.state.concentration_chain:
            self._drop_concentration(actor_id, "concentration_drop")
        anchored = {
            r.identity
            for r in self.state.effect_lifecycles
            if r.state.expires_at_anchor_death(actor_id)
        } | {
            key
            for key, clock in self.clocks.items()
            if self._converted_boundary(self._effects_by_identity[key], clock)[0] == actor_id
        }
        anchored.update(self.state.reaction_effects_pending_expiry.get(actor_id, ()))
        for key in tuple(self._effects_by_identity):
            if key in anchored and key in self._effects_by_identity:
                self._expire(key, "source_dead")
        self.state = self.state.model_copy(
            update={
                "pending_reactions": [
                    p for p in self.state.pending_reactions if p.owner_id != actor_id
                ]
            }
        )

    def _drop_concentration(self, source: str, reason: EffectExpiryReason) -> None:
        """Remove all still-maintained members of the exact source chain."""
        self._validate_concentration(source)
        members = set(self.state.concentration_chain[source])
        for effect in tuple(self.effects):
            key = effect_identity(effect)
            if key in members and key in self.state.concentration_chain.get(source, ()):
                self.events.append(ConcentrationDropped(target_id=source, effect_name=effect.id))
                self._expire(key, reason)

    def _expire(self, key: EffectIdentity, reason: EffectExpiryReason) -> None:
        """End one application, update its owners, then apply bound follow-ups."""
        effect = self._effects_by_identity[key]
        if effect.lifecycle is not None:
            self._validate_native(effect, key)
        if key in self.state.reaction_effects_pending_expiry.get(effect.target_id, ()):
            self._remove_shield(effect, key)
        converted = key in self.clocks
        if converted:
            self._validate_converted(effect, key)
            del self.clocks[key]
        # Shared expiry may emit a condition change and reproject movement immediately.
        del self._effects_by_identity[key]
        del self._effects_by_target[effect.target_id][key]
        self._native_by_identity.pop(key, None)
        if converted:
            self.effects.remove(effect)
            self.events.append(
                EffectExpired(
                    target_id=effect.target_id,
                    effect_id=effect.id,
                    origin=effect.origin,
                    effect_instance_id=effect.effect_instance_id,
                    reason=reason,
                )
            )
        else:
            self.expire_effect(key, reason)
        for source, chain in self.state.concentration_chain.items():
            if key in chain:
                self._unlink_concentration(source, key)
                break
        self.refresh_movement_remaining(effect.target_id)
        if not effect.disabled and effect.target_id not in self.state.dead_ids:
            for child in effect.end_effects:
                self._add_follow_up(key, child)

    def _unlink_concentration(self, source: str, key: EffectIdentity) -> None:
        """Keep the remaining exact members or clear the completed source."""
        chains = self.state.concentration_chain.copy()
        rounds = self.state.concentration_rounds_remaining.copy()
        chain = [identity for identity in chains[source] if identity != key]
        if chain:
            chains[source] = chain
        else:
            chains.pop(source)
            rounds.pop(source)
            self.actors[source] = self.actors[source].model_copy(
                update={"concentration_effect_id": None}
            )
        self.state = self.state.model_copy(
            update={
                "concentration_chain": chains,
                "concentration_rounds_remaining": rounds,
            }
        )

    def _add_follow_up(self, parent: EffectIdentity, effect: EffectState) -> None:
        """Install and record a captured end effect in the latest candidate."""
        key = effect_identity(effect)
        if key in self._effects_by_identity:
            raise ValueError("follow-up effect identity is already active")
        target = self.actors[effect.target_id]
        statuses = applicable_effect_statuses(target, effect.statuses)
        conditions, added = conditions_after_effect_application(
            target.conditions, effect.id, statuses
        )
        self.effects.append(effect)
        self._effects_by_identity[key] = effect
        self._effects_by_target.setdefault(effect.target_id, {})[key] = effect
        self.actors[target.entity_id] = target.model_copy(update={"conditions": conditions})
        clock = application_clock(effect, self.state.turn_serial, self.state.round_number)
        self._native_by_identity[key] = clock
        link = ConditionLink(identity=key, statuses=statuses)
        self.state = self.state.model_copy(
            update={
                "effect_lifecycles": (*self.state.effect_lifecycles, clock),
                "conditions_by_effect": (*self.state.conditions_by_effect, link),
            }
        )
        self.events.append(
            EffectApplied(effect=ActiveEffect.model_validate(explicit_effect_fields(effect)))
        )
        self.follow_ups.append(
            EffectFollowUpCreate(
                kind="combat.effect_follow_up_create",
                combat_id=self.state.combat_id,
                ended_identity=parent,
                effect=effect,
                lifecycle=clock,
                lineage=link,
                expected_effect=None,
                expected_lifecycle=None,
                expected_lineage=None,
            )
        )
        for status in added:
            self.emit(
                ConditionApplied(target_id=target.entity_id, condition=cast(ConditionType, status))
            )
        self.refresh_movement_remaining(target.entity_id)

    def _remove_shield(self, effect: EffectState, key: EffectIdentity) -> None:
        """End the matching Shield using its existing complete graph guard."""
        owner = effect.target_id
        identity = (owner, effect.id, effect.origin)
        source_id = shield_source_id(self.snapshot, owner)
        state = self.state
        lineage = next((r for r in state.conditions_by_effect if r.identity == key), None)
        response = next(
            (r for r in state.active_reaction_responses if r.effect_identity == identity), None
        )
        if (
            source_id is None
            or lineage is None
            or self.loader.get_spell("shield") != get_default_ruleset().get_spell("shield")
        ):
            raise ValueError("Shield lacks the bound casting source or its exact lineage")
        graph = ShieldGraphValue(
            effect=effect,
            lineage=lineage,
            response=response_state(response) if response else None,
            expiry_owner_id=owner,
            expiry_identity=identity,
            expires_at="owner_next_turn_start",
            owner_dead=owner in self.snapshot.combat_state.dead_ids,
        )
        self.shield_edits[key] = ShieldStateTransition(
            kind="combat.shield_state_transition",
            combat_id=state.combat_id,
            owner_id=owner,
            spell_source_id=source_id,
            actor_ids=state.initiative_ids,
            expected=graph,
            value=None,
        )
        self.state = state.model_copy(
            update={
                "active_reaction_responses": [
                    r for r in state.active_reaction_responses if r != response
                ],
                "reaction_effects_pending_expiry": {
                    a: ids for a, ids in state.reaction_effects_pending_expiry.items() if a != owner
                },
            }
        )

    def _save(self, actor_id: str, ability: Ability, dc: int, is_magical: bool) -> SaveRolled:
        """Roll against the candidate's current conditions, equipment and passives."""
        actor = actor_state(self.actors[actor_id], self.original_actors[actor_id])
        effects = tuple(
            e for e in self._effects_by_target.get(actor_id, {}).values() if not e.disabled
        )
        equipment, allowed = _save_equipment(actor, self.snapshot, self.loader)
        if failure := save_actor_failure(
            actor,
            self.loader,
            reviewed_identity=True,
            reviewed_concentration=True,
            reviewed_equipment=True,
            magic_resistance_loader=self.loader,
            reviewed_save_item_slugs=allowed,
        ):
            raise ValueError(failure)
        modifiers = (
            e
            for e in effects
            if is_bound_roll_bonus_effect(e.id)
            or any(c.key == "system.bonuses.abilities.save" for c in e.changes)
        )
        bonus_dice = project_save_bonus_dice(modifiers, self.loader).get(actor_id, ())
        return resolve_snapshot_save(
            actor,
            SavePayload(
                kind="rules.save",
                target_id=actor_id,
                ability=ability,
                dc=dc,
                advantage=(),
                disadvantage=(),
                is_magical=is_magical,
            ),
            self.rng,
            effects=effects,
            equipment_bonus=equipment,
            bonus_dice=bonus_dice,
        )

    def damage_completed(self, damage: DamageInstanceContext) -> None:
        """Resolve a Concentration Saving Throw for damage once automatic endings are settled."""
        super().damage_completed(damage)
        source = damage.target_id
        if damage.amount <= 0 or source not in self.state.concentration_chain:
            return
        result = self._save(source, "con", concentration_dc(damage.amount), False)
        self.events.append(
            ConcentrationCheck(
                target_id=source,
                dc=result.dc,
                roll_total=result.roll_total,
                succeeded=result.succeeded,
                natural=result.natural,
                modifier=result.modifier,
                advantage=result.advantage,
                advantage_sources=result.advantage_sources,
                disadvantage_sources=result.disadvantage_sources,
            )
        )
        if not result.succeeded:
            self._drop_concentration(source, "concentration_drop")

    def candidate_state(self) -> CombatSnapshot:
        """Include ordered remaining converted clocks in the detached effect state."""
        return (
            super()
            .candidate_state()
            .model_copy(update={"duration_clocks": tuple(self.clocks.values())})
        )

    def _handoff_progress(self) -> tuple[object, ...]:
        """Detect mechanical handoff progress across Combat Rounds using more than the serial."""
        return (
            *super()._handoff_progress(),
            tuple((clock.identity, clock.remaining_rounds) for clock in self.clocks.values()),
        )

    def delta(self, after: CombatSnapshot) -> StateDelta:
        """Project before/after owner facts using the existing guarded Delta types."""
        before = self.snapshot
        initial, current = before.combat_state, after.combat_state
        effect_fields = (
            "concentration_chain",
            "concentration_rounds_remaining",
            "effect_lifecycles",
            "conditions_by_effect",
            "active_reaction_responses",
            "reaction_effects_pending_expiry",
        )
        ordinary = after.model_copy(
            update={
                "effect_states": before.effect_states,
                "duration_clocks": before.duration_clocks,
                "character_states": tuple(
                    a.model_copy(
                        update={
                            "concentration_effect_id": self.original_actors[
                                a.entity_id
                            ].concentration_effect_id
                        }
                    )
                    for a in after.character_states
                ),
                "combat_state": current.model_copy(
                    update={field: getattr(initial, field) for field in effect_fields}
                ),
            }
        )
        base = attack_delta(before, ordinary)
        concentration_edits = []
        for source, chain in initial.concentration_chain.items():
            original_id = self.original_actors[source].concentration_effect_id
            assert original_id is not None
            original_rounds = initial.concentration_rounds_remaining[source]
            following = current.concentration_chain.get(source, [])
            rounds = current.concentration_rounds_remaining.get(source)
            effect_id = self.actors[source].concentration_effect_id
            if (following, rounds, effect_id) != (chain, original_rounds, original_id):
                concentration_edits.append(
                    ConcentrationUpdate(
                        kind="combat.concentration_update",
                        combat_id=initial.combat_id,
                        source_id=source,
                        expected_effect_id=original_id,
                        expected_chain=tuple(chain),
                        expected_rounds=original_rounds,
                        effect_id=effect_id,
                        chain=tuple(following),
                        rounds=rounds,
                    )
                )
        return base.model_copy(
            update={
                "operations": (
                    *base.operations,
                    *concentration_edits,
                    *self._effect_delta(after),
                    *self.follow_ups,
                )
            }
        )

    def _effect_delta(
        self, after: CombatSnapshot
    ) -> list[CombatDurationClockUpdate | EffectLifecycleUpdate | ShieldStateTransition]:
        """Preserve exact old values and omit every unchanged application."""
        before = self.snapshot
        old_clocks = {clock.identity: clock for clock in before.duration_clocks}
        old_lifecycles = {r.identity: r for r in before.combat_state.effect_lifecycles}
        old_lineage = {r.identity: r for r in before.combat_state.conditions_by_effect}
        new_effects = {effect_identity(e): e for e in after.effect_states}
        new_lifecycles = {r.identity: r for r in after.combat_state.effect_lifecycles}
        new_lineage = {r.identity: r for r in after.combat_state.conditions_by_effect}
        combat_id = before.combat_state.combat_id
        edits: list[CombatDurationClockUpdate | EffectLifecycleUpdate | ShieldStateTransition] = []
        for effect in before.effect_states:
            key = effect_identity(effect)
            if key in self.shield_edits:
                edits.append(self.shield_edits[key])
            elif key in old_clocks:
                if (clock := self.clocks.get(key)) != old_clocks[key]:
                    edits.append(
                        CombatDurationClockUpdate(
                            kind="combat.duration_clock_update",
                            combat_id=combat_id,
                            expected=old_clocks[key],
                            value=clock,
                        )
                    )
            elif (new_effects.get(key), new_lifecycles.get(key), new_lineage.get(key)) != (
                effect,
                old_lifecycles.get(key),
                old_lineage.get(key),
            ):
                if key not in old_lineage:
                    raise EvaluationInvariantError("changed effect lacks an original owner lineage")
                edits.append(
                    EffectLifecycleUpdate(
                        kind="combat.effect_lifecycle_update",
                        combat_id=combat_id,
                        identity=key,
                        expected_effect=effect,
                        effect=new_effects.get(key),
                        expected_lifecycle=old_lifecycles.get(key),
                        lifecycle=new_lifecycles.get(key),
                        expected_lineage=old_lineage[key],
                        lineage=new_lineage.get(key),
                    )
                )
        return edits
