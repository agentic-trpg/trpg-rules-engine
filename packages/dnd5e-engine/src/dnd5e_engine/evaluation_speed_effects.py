"""Admit and settle native and converted speed effects in fixed combat input."""

import random
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Literal

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.common import AppliedEffectRef, AttackActivity, PassiveEffect
from dnd5e_srd_data.schema.lifecycle import EffectLifecycleSpec
from dnd5e_srd_data.schema.spell import Spell

from dnd5e_engine.activities.effects import bind_effect_lifecycle, passive_effect_to_active_effect
from dnd5e_engine.effect_identity import (
    EffectIdentity,
    allocate_effect_instance_id,
    effect_identity,
)
from dnd5e_engine.evaluation_burning import BurningApplication
from dnd5e_engine.evaluation_computation import CombatComputation
from dnd5e_engine.evaluation_delta import (
    CombatDurationClockUpdate,
    CombatEffectCreate,
    EffectLifecycleUpdate,
    StateDelta,
)
from dnd5e_engine.evaluation_duration_clock import convert_elapsed_duration
from dnd5e_engine.evaluation_effects import EffectState, effect_state
from dnd5e_engine.evaluation_haste_delta import application_clock
from dnd5e_engine.evaluation_projection import EvaluationInvariantError, attack_delta
from dnd5e_engine.evaluation_ruleset import FrozenRuleset, TurnClockPhase, get_default_ruleset
from dnd5e_engine.evaluation_state import CharacterStateV2, CombatSnapshot, ConditionLink
from dnd5e_engine.events import (
    AttackRolled,
    CombatEvent,
    DamageApplied,
    EffectApplied,
    EffectExpired,
    TurnEnded,
    TurnPhase,
)
from dnd5e_engine.movement import MovementMode, SpeedModifier, project_speeds, speed_for_mode
from dnd5e_engine.rules.conditions import active_condition_names, exhaustion_level_of
from dnd5e_engine.types.combat import Combatant

if TYPE_CHECKING:
    from dnd5e_engine.evaluation_contracts import RuleEvaluationRequest


_LIFECYCLE = EffectLifecycleSpec(expiry_boundary="source_next_turn_start")


def attack_speed_effect_template(spell: Spell, activity: AttackActivity) -> PassiveEffect | None:
    """Select the single unconditional, flat speed reduction from an attack definition."""
    if len(activity.effects) != 1 or len(spell.passive_effects) != 1:
        return None
    (template,) = spell.passive_effects
    if (
        not template.id
        or not template.name
        or activity.effects[0] != AppliedEffectRef(_id=template.id, lifecycle=_LIFECYCLE)
        or template.duration
        or template.action_policy is not None
        or template.disabled
        or template.transfer
        or template.statuses
        or len(template.changes) != 1
    ):
        return None
    (change,) = template.changes
    if (
        change.key != "speed.reduction"
        or change.mode != 2
        or not change.value.isascii()
        or not change.value.isdecimal()
        or len(change.value) > 3
        or not int(change.value)
    ):
        return None
    return template


def spell_attack_has_speed_effect(loader: AssetLoader, spell_id: str) -> bool:
    """Identify a bound canonical spell attack with the reviewed hit rider."""
    return _spell_speed_definition(loader, spell_id) is not None


def _spell_speed_definition(
    loader: AssetLoader, spell_id: str
) -> tuple[Spell, AttackActivity, PassiveEffect] | None:
    """Resolve one canonical spell and its exact supported effect declaration."""
    from dnd5e_engine.evaluation_spells import _ordinary_spell_profile

    spell = get_default_ruleset().get_spell(spell_id)
    if spell is None or spell != loader.get_spell(spell_id):
        return None
    if _ordinary_spell_profile(spell) != "attack_damage":
        return None
    (activity,) = spell.activities
    assert isinstance(activity, AttackActivity)
    template = attack_speed_effect_template(spell, activity)
    return (spell, activity, template) if template is not None else None


def _bound_effect(
    definition: tuple[Spell, AttackActivity, PassiveEffect], source_id: str, target_id: str
) -> EffectState:
    """Project the canonical activity effect as emitted by the shared hit resolver."""
    spell, activity, template = definition
    return effect_state(
        bind_effect_lifecycle(
            passive_effect_to_active_effect(template, target_id=target_id, caster_id=source_id),
            _LIFECYCLE,
            source_id=source_id,
            source_kind="spell",
            source_slug=spell.slug,
            activity_id=activity.id,
            is_magical=True,
        )
    )


def has_speed_effects(snapshot: CombatSnapshot) -> bool:
    """Route an input carrying the flat speed lifecycle to its admission checks."""
    return any(
        effect.lifecycle is not None
        and effect.lifecycle.source_kind == "spell"
        and any(change.key == "speed.reduction" for change in effect.changes)
        for effect in snapshot.effect_states
    )


def is_bound_attack_speed_effect(effect: EffectState, loader: AssetLoader) -> bool:
    """Check an effect against its exact canonical spell rider and application identity."""
    app = effect.lifecycle
    definition = _spell_speed_definition(loader, app.source_slug) if app is not None else None
    return (
        app is not None
        and definition is not None
        and effect
        == _bound_effect(definition, app.source_id, effect.target_id).model_copy(
            update={"effect_instance_id": effect.effect_instance_id}
        )
    )


def world_walk_bonus(effect: EffectState) -> int:
    """Read an admitted elapsed passive effect's flat walking-speed change."""
    from dnd5e_engine.evaluation_world_spell_modifiers import world_walk_bonus as project_bonus

    return project_bonus(effect)


def _speed_world_effect_failure(
    effects: Sequence[EffectState], target_id: str, mode: MovementMode
) -> str | None:
    """Admit one effective elapsed walking bonus on the attack rider target."""
    from dnd5e_engine.evaluation_timed_spells import is_reviewed_longstrider_application
    from dnd5e_engine.evaluation_world_spell_modifiers import world_spell_combat_modifiers

    if not effects:
        return None
    if any(effect.target_id != target_id for effect in effects) or (
        len(effects) > 1
        and not all(is_reviewed_longstrider_application(effect) for effect in effects)
    ):
        return "speed rider admits one elapsed walk modifier on its target"
    if mode != "walk":
        return "elapsed walk modifier and speed rider require a walking ledger"
    try:
        world_spell_combat_modifiers(effects, walking_only=True)
    except ValueError as error:
        return str(error)
    return None


def speed_cast_support_failure(snapshot: CombatSnapshot, target_id: str) -> str | None:
    """Admit a fresh speed rider with optional same-target elapsed walking support."""
    state = snapshot.combat_state
    if (
        state.effect_lifecycles
        or state.conditions_by_effect
        or state.concentration_chain
        or state.concentration_rounds_remaining
    ):
        return "initial speed rider requires an empty turn effect graph"
    if not snapshot.effect_states:
        return None
    ledger = state.movement_ledgers.get(target_id)
    if ledger is None:
        return "elapsed walk modifier requires a target movement ledger"
    return _speed_world_effect_failure(snapshot.effect_states, target_id, ledger.active_mode)


def speed_with_effects(
    actor: CharacterStateV2 | Combatant,
    effects: Sequence[EffectState],
    mode: MovementMode = "walk",
) -> int:
    """Project speed with one effective elapsed walking bonus and attack reduction."""
    from dnd5e_engine.evaluation_world_spell_modifiers import world_spell_combat_modifiers

    bonus = 0
    if mode == "walk":
        elapsed = (
            effect
            for effect in effects
            if effect.target_id == actor.entity_id and effect.lifecycle is None
        )
        bonus, _ = world_spell_combat_modifiers(elapsed, walking_only=True).get(
            actor.entity_id, (0, None)
        )
    return _speed_with_reductions(actor, effects, mode, bonus)


def _speed_with_reductions(
    actor: CharacterStateV2 | Combatant,
    effects: Iterable[EffectState],
    mode: MovementMode,
    walk_bonus: int,
) -> int:
    """Apply reductions to the current speed with any already-interpreted walk bonus."""
    return speed_for_mode(
        project_speeds(
            actor.base_speed + (walk_bonus if mode == "walk" else 0),
            actor.movement_modes,
            condition_names=active_condition_names(actor.conditions),
            exhaustion_level=exhaustion_level_of(actor.conditions),
            modifiers=speed_reductions(effects, actor.entity_id),
        ),
        mode,
    )


def speed_reductions(effects: Iterable[EffectState], target_id: str) -> list[SpeedModifier]:
    """Read active attack speed reductions for the exact target."""
    return [
        SpeedModifier("reduce", int(change.value))
        for effect in effects
        if effect.target_id == target_id
        if not effect.disabled
        for change in effect.changes
        if change.key == "speed.reduction"
        and change.mode == "add"
        and isinstance(change.value, (str, int))
    ]


def speed_effect_support_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Admit the native attack rider and any independently bound elapsed speed clock."""
    state = snapshot.combat_state
    has_native = has_speed_effects(snapshot)
    expected_native_count = int(has_native)
    if (
        snapshot.snapshot_schema_version != "engine-snapshot/20"
        or len(state.effect_lifecycles) != expected_native_count
        or len(state.conditions_by_effect) != expected_native_count
        or state.concentration_chain
        or state.concentration_rounds_remaining
        or state.pending_reactions
        or state.active_reaction_responses
        or state.reaction_effects_pending_expiry
    ):
        return "reviewed speed effects require a plain /20 combat graph"
    combat_effects = tuple(effect for effect in snapshot.effect_states if effect.lifecycle)
    if len(combat_effects) != expected_native_count:
        return "speed effects admit at most one reviewed attack rider"
    if snapshot.duration_clocks and (failure := _converted_speed_failure(snapshot, loader)):
        return failure
    if not has_native:
        return None
    (effect,) = combat_effects
    app = effect.lifecycle
    if app is None or not is_bound_attack_speed_effect(effect, loader):
        return "speed effect differs from the bound canonical attack rider"
    if not (
        (app.source_id in state.party_ids and effect.target_id in state.encounter_ids)
        or (app.source_id in state.encounter_ids and effect.target_id in state.party_ids)
    ):
        return "speed effect requires present opposing source and target"
    if app.source_id in state.dead_ids:
        return "speed effect source has no future initiative turn"
    identity = effect_identity(effect)
    (record,) = state.effect_lifecycles
    (lineage,) = state.conditions_by_effect
    clock = record.state
    serial, round_number = clock.applied_turn_serial, clock.applied_round
    if (
        not 0 <= serial <= state.turn_serial
        or not 1 <= round_number <= state.round_number
        or record != application_clock(effect, serial, round_number)
        or lineage != ConditionLink(identity=identity, statuses=[])
    ):
        return "speed effect has a contradictory application clock or lineage"
    source_index = state.initiative_ids.index(app.source_id)
    current_index = state.current_turn_index
    if (
        (serial == state.turn_serial)
        != (round_number == state.round_number and current_index == source_index)
        or (round_number == state.round_number and current_index < source_index)
        or (round_number == state.round_number - 1 and current_index >= source_index)
        or round_number < state.round_number - 1
    ):
        return "speed effect is outside its source-turn application interval"
    initiative = state.initiative_ids
    traversed = (current_index - source_index) % len(initiative)
    # Every still-live slot on this arc must have started a turn. A currently
    # dead actor may have acted before dying, so that slot only raises the upper bound.
    minimum_starts = sum(
        initiative[(source_index + offset) % len(initiative)] not in state.dead_ids
        for offset in range(1, traversed + 1)
    )
    if not minimum_starts <= state.turn_serial - serial <= traversed:
        return "speed effect serial contradicts the reachable initiative slots"
    target = next(a for a in snapshot.character_states if a.entity_id == effect.target_id)
    ledger = state.movement_ledgers[effect.target_id]
    if not snapshot.duration_clocks and (
        failure := _speed_world_effect_failure(
            tuple(other for other in snapshot.effect_states if other.lifecycle is None),
            effect.target_id,
            ledger.active_mode,
        )
    ):
        return failure
    if target.movement_remaining != ledger.remaining(
        speed_with_effects(target, snapshot.effect_states, ledger.active_mode)
    ):
        return "speed effect disagrees with the target movement budget"
    return None


def _converted_speed_failure(snapshot: CombatSnapshot, loader: AssetLoader) -> str | None:
    """Check each supplied clock against its exact elapsed Longstrider and bound boundary."""
    from dnd5e_engine.evaluation_timed_spells import is_reviewed_longstrider_application
    from dnd5e_engine.evaluation_world_effect import verify_bound_world_spell_duration
    from dnd5e_engine.evaluation_world_spell_modifiers import world_spell_combat_modifiers

    if type(loader) is not FrozenRuleset:
        return "converted speed requires the exact frozen ruleset"
    state = snapshot.combat_state
    elapsed = tuple(effect for effect in snapshot.effect_states if effect.lifecycle is None)
    elapsed_by_identity = {effect_identity(effect): effect for effect in elapsed}
    affected = {effect.target_id for effect in elapsed}
    if not affected <= state.movement_ledgers.keys():
        return "elapsed walk modifiers require target movement ledgers"
    try:
        modifiers = world_spell_combat_modifiers(elapsed, walking_only=True)
        native = tuple(effect for effect in snapshot.effect_states if effect.lifecycle is not None)
        for clock in snapshot.duration_clocks:
            effect = elapsed_by_identity.get(clock.identity)
            if effect is None or not is_reviewed_longstrider_application(effect):
                return "converted speed requires an exact reviewed Longstrider application"
            spell_id = "longstrider"
            verify_bound_world_spell_duration(effect, loader.get_spell(spell_id), loader)
            maximum_seconds = effect.duration.seconds
            if maximum_seconds is None:
                return "converted speed requires finite elapsed seconds"
            expected = convert_elapsed_duration(
                loader,
                spell_id=spell_id,
                identity=clock.identity,
                source_actor_id=effect.origin.removeprefix("cast:longstrider:"),
                remaining_seconds=maximum_seconds,
            )
            if (
                expected is None
                or clock.anchor_actor_id != expected.anchor_actor_id
                or clock.phase != expected.phase
                or clock.remaining_rounds > expected.remaining_rounds
                or (
                    clock.last_consumed_turn_serial is not None
                    and clock.last_consumed_turn_serial > state.turn_serial
                )
            ):
                return "converted speed disagrees with the bound elapsed duration or boundary"
        for actor in snapshot.character_states:
            if actor.entity_id in affected:
                ledger = state.movement_ledgers[actor.entity_id]
                walk, _ = modifiers.get(actor.entity_id, (0, None))
                speed = _speed_with_reductions(actor, native, ledger.active_mode, walk)
                if actor.movement_remaining != ledger.remaining(speed):
                    return "converted speed disagrees with the target movement budget"
    except ValueError as error:
        return str(error)
    return None


def without_speed_effect(snapshot: CombatSnapshot) -> CombatSnapshot:
    """Expose ordinary dependencies after independently admitting the speed modifiers."""
    return snapshot.model_copy(
        update={
            "effect_states": (),
            "duration_clocks": (),
            "combat_state": snapshot.combat_state.model_copy(
                update={"effect_lifecycles": (), "conditions_by_effect": ()}
            ),
        }
    )


class SpeedEffectComputation(CombatComputation):
    """Keep active speed effects in authority order across one combat evaluation."""

    def __init__(
        self,
        snapshot: CombatSnapshot,
        rng: random.Random,
        *,
        creation_id: str | None = None,
        boundary_effect_order: tuple[EffectIdentity | BurningApplication, ...] | None = None,
    ) -> None:
        """Keep the active effect and any admitted creation ID local to this evaluation."""
        super().__init__(snapshot, rng)
        self.creation_id = creation_id
        self.boundary_effect_order = boundary_effect_order
        self.effects = {effect_identity(effect): effect for effect in snapshot.effect_states}
        self.duration_clocks = {clock.identity: clock for clock in snapshot.duration_clocks}
        from dnd5e_engine.evaluation_world_spell_modifiers import world_spell_combat_modifiers

        elapsed = tuple(effect for effect in self.effects.values() if effect.lifecycle is None)
        self.walk_bonuses = {
            target: walk
            for target, (walk, _) in world_spell_combat_modifiers(
                elapsed, walking_only=True
            ).items()
        }
        self.longstrider_counts = Counter(
            effect.target_id for effect in elapsed if effect.id == "effect:longstrider"
        )

    def emit(self, event: CombatEvent) -> None:
        """Capture native applications and settle eligible effects at actual TurnEnd."""
        if isinstance(event, EffectApplied) and self.creation_id is not None:
            application = event.effect.model_copy(update={"effect_instance_id": self.creation_id})
            event = event.model_copy(update={"effect": application})
        super().emit(event)
        if isinstance(event, TurnPhase) and event.phase == "turn_end":
            assert event.actor_id is not None
            self._settle_speed_boundary(event.actor_id, "turn_end")
        elif isinstance(event, EffectApplied):
            if self.state.effect_lifecycles:
                raise EvaluationInvariantError("speed computation cannot create a second effect")
            effect = effect_state(event.effect)
            record = application_clock(effect, self.state.turn_serial, self.state.round_number)
            self.effects[record.identity] = effect
            self.state = self.state.model_copy(
                update={
                    "effect_lifecycles": (record,),
                    "conditions_by_effect": (ConditionLink(identity=record.identity, statuses=[]),),
                }
            )
            self.refresh_movement_remaining(effect.target_id)

    def speed(self, actor: Combatant, mode: MovementMode = "walk") -> int:
        """Project speed against the currently active candidate effects."""
        return _speed_with_reductions(
            actor,
            (self.effects[record.identity] for record in self.state.effect_lifecycles),
            mode,
            self.walk_bonuses.get(actor.entity_id, 0),
        )

    def on_turn_start(self, actor_id: str) -> EffectExpired | None:
        """Settle start effects after entry life facts, before fresh budgets."""
        self._settle_speed_boundary(actor_id, "turn_start")
        return None

    def resolve_turn_start_effects(
        self,
        actor_id: str,
        start_effect: Callable[[CombatComputation, str], None] | None,
    ) -> None:
        """Visit exact active instances in order, including selected Burning."""
        if start_effect is None or self.boundary_effect_order is None:
            super().resolve_turn_start_effects(actor_id, start_effect)
            return
        for entry in self.boundary_effect_order:
            if isinstance(entry, BurningApplication):
                if entry.effect.target_id == actor_id:
                    start_effect(self, actor_id)
            elif entry in self.effects:
                self._settle_speed_boundary(actor_id, "turn_start", only=entry)

    def _settle_speed_boundary(
        self, actor_id: str, phase: TurnClockPhase, *, only: EffectIdentity | None = None
    ) -> None:
        """Visit active passives in list order, settling each against the current candidate."""
        if phase == "turn_end" and not self.duration_clocks:
            return
        native = {record.identity: record for record in self.state.effect_lifecycles}
        for identity in (only,) if only is not None else tuple(self.effects):
            if identity not in self.effects:
                continue
            clock = self.duration_clocks.get(identity)
            if clock is not None:
                remaining = clock.consume(
                    actor_id=actor_id, phase=phase, turn_serial=self.state.turn_serial
                )
                if remaining is None:
                    del self.duration_clocks[identity]
                    self._expire_speed_effect(identity)
                elif remaining is not clock:
                    self.duration_clocks[identity] = remaining
            elif (
                phase == "turn_start"
                and (record := native.get(identity)) is not None
                and record.state.expires_at(
                    actor_id, "start", self.state.turn_serial, self.state.round_number
                )
            ):
                self.state = self.state.model_copy(
                    update={"effect_lifecycles": (), "conditions_by_effect": ()}
                )
                self._expire_speed_effect(identity)

    def end_death_anchored_effects(self, actor_id: str) -> None:
        """Expire speed effects whose native or converted Turn anchor just died."""
        native = {
            record.identity
            for record in self.state.effect_lifecycles
            if record.state.expires_at_anchor_death(actor_id)
        }
        for identity in tuple(self.effects):
            clock = self.duration_clocks.get(identity)
            if clock is not None and clock.anchor_actor_id == actor_id:
                del self.duration_clocks[identity]
            elif identity in native:
                self.state = self.state.model_copy(
                    update={"effect_lifecycles": (), "conditions_by_effect": ()}
                )
            else:
                continue
            self._expire_speed_effect(identity, reason="source_dead")

    def _expire_speed_effect(
        self, identity: EffectIdentity, *, reason: Literal["duration", "source_dead"] = "duration"
    ) -> None:
        """Remove an exact application and refresh movement before later consequences."""
        effect = self.effects.pop(identity)
        target_id, effect_id, origin = identity[:3]
        if effect_id == "effect:longstrider":
            self.longstrider_counts[target_id] -= 1
            if self.longstrider_counts[target_id] == 0:
                self.walk_bonuses.pop(target_id, None)
        self.refresh_movement_remaining(target_id)
        self.emit(
            EffectExpired(
                target_id=target_id,
                effect_id=effect_id,
                origin=origin,
                reason=reason,
                effect_instance_id=effect.effect_instance_id,
            )
        )

    def _handoff_progress(self) -> tuple[object, ...]:
        """Count duration changes only for still reachable Turn anchors."""
        return (
            *super()._handoff_progress(),
            tuple(
                (clock.identity, clock.remaining_rounds)
                for clock in self.duration_clocks.values()
                if clock.anchor_actor_id in self.actors
                and clock.anchor_actor_id not in self.state.dead_ids
            ),
        )

    def candidate_state(self) -> CombatSnapshot:
        """Include the working effect graph in the candidate used by Delta projection."""
        return (
            super()
            .candidate_state()
            .model_copy(
                update={
                    "effect_states": tuple(self.effects.values()),
                    "duration_clocks": tuple(self.duration_clocks.values()),
                }
            )
        )


def speed_effect_delta(before: CombatSnapshot, after: CombatSnapshot) -> StateDelta:
    """Project guarded updates from the initial to the final speed-effect candidate."""
    mechanical = attack_delta(without_speed_effect(before), without_speed_effect(after))
    before_clocks = {clock.identity: clock for clock in before.duration_clocks}
    after_clocks = {clock.identity: clock for clock in after.duration_clocks}
    expired = before_clocks.keys() - after_clocks.keys()
    remaining_elapsed = tuple(
        effect
        for effect in before.effect_states
        if effect.lifecycle is None and effect_identity(effect) not in expired
    )
    if after_clocks.keys() - before_clocks.keys() or remaining_elapsed != tuple(
        effect for effect in after.effect_states if effect.lifecycle is None
    ):
        raise EvaluationInvariantError("combat speed transition changed an elapsed world effect")
    native = _native_speed_effect_update(before, after)
    updates: dict[
        EffectIdentity, CombatDurationClockUpdate | CombatEffectCreate | EffectLifecycleUpdate
    ] = {}
    for effect in before.effect_states:
        identity = effect_identity(effect)
        previous, current = before_clocks.get(identity), after_clocks.get(identity)
        if previous is not None and previous != current:
            updates[identity] = CombatDurationClockUpdate(
                kind="combat.duration_clock_update",
                combat_id=before.combat_state.combat_id,
                expected=previous,
                value=current,
            )
        # Use effect order for both kinds of removal when their boundaries coincide.
        elif native is not None and native.identity == identity:
            updates[identity] = native
    if native is not None and native.identity not in updates:
        updates[native.identity] = native
    return mechanical.model_copy(update={"operations": (*mechanical.operations, *updates.values())})


def _native_speed_effect_update(
    before: CombatSnapshot, after: CombatSnapshot
) -> CombatEffectCreate | EffectLifecycleUpdate | None:
    """Project the original guarded native effect creation or expiration."""
    old = (
        tuple(e for e in before.effect_states if e.lifecycle is not None),
        before.combat_state.effect_lifecycles,
        before.combat_state.conditions_by_effect,
    )
    new = (
        tuple(e for e in after.effect_states if e.lifecycle is not None),
        after.combat_state.effect_lifecycles,
        after.combat_state.conditions_by_effect,
    )
    if old == new:
        return None
    if old == ((), (), ()) and len(new[0]) == len(new[1]) == len(new[2]) == 1:
        return CombatEffectCreate(
            kind="combat.effect_create",
            combat_id=before.combat_state.combat_id,
            identity=new[1][0].identity,
            expected_absent=True,
            effect=new[0][0],
            lifecycle=new[1][0],
            lineage=new[2][0],
        )
    if new == ((), (), ()) and len(old[0]) == len(old[1]) == len(old[2]) == 1:
        return EffectLifecycleUpdate(
            kind="combat.effect_lifecycle_update",
            combat_id=before.combat_state.combat_id,
            identity=old[1][0].identity,
            expected_effect=old[0][0],
            expected_lifecycle=old[1][0],
            expected_lineage=old[2][0],
            effect=None,
            lifecycle=None,
            lineage=None,
        )
    raise EvaluationInvariantError("unrepresented speed effect transition")


def verify_speed_effect_creation(
    operation: CombatEffectCreate,
    request: "RuleEvaluationRequest",
    proposed_events: Sequence[CombatEvent],
) -> None:
    """Bind a creation to its hit, damage and effect evidence and the applying turn."""
    from dnd5e_engine.evaluation_contracts import CombatIntentPayload

    snapshot, intent = request.state_snapshot, request.payload
    if (
        request.schema_version != "engine-evaluation/30"
        or not isinstance(snapshot, CombatSnapshot)
        or not isinstance(intent, CombatIntentPayload)
        or intent.intent_type != "cast_spell"
        or not intent.spell_id
        or not intent.target_id
        or speed_cast_support_failure(snapshot, intent.target_id) is not None
    ):
        raise ValueError("combat effect creation requires a current initial spell attack")
    canonical = get_default_ruleset()
    definition = _spell_speed_definition(canonical, intent.spell_id)
    state = snapshot.combat_state
    if (
        definition is None
        or operation.combat_id != state.combat_id
        or request.actor_id != state.initiative_ids[state.current_turn_index]
        or operation.expected_absent is not True
        or operation.identity != effect_identity(operation.effect)
        or operation.effect.target_id != intent.target_id
        or operation.lineage != ConditionLink(identity=operation.identity, statuses=[])
        or operation.effect
        != _bound_effect(definition, request.actor_id, intent.target_id).model_copy(
            update={
                "effect_instance_id": allocate_effect_instance_id(
                    request.session_id, request.command_id
                )
            }
        )
        or operation.lifecycle
        != application_clock(operation.effect, state.turn_serial, state.round_number)
    ):
        raise ValueError("combat effect creation differs from the requested rider, combat or clock")
    rolls = [
        (i, event) for i, event in enumerate(proposed_events) if isinstance(event, AttackRolled)
    ]
    damages = [
        (i, event) for i, event in enumerate(proposed_events) if isinstance(event, DamageApplied)
    ]
    effects = [
        (i, event) for i, event in enumerate(proposed_events) if isinstance(event, EffectApplied)
    ]
    ended = [i for i, event in enumerate(proposed_events) if isinstance(event, TurnEnded)]
    spell, activity, _ = definition
    if (
        len(rolls) != 1
        or len(damages) != 1
        or len(effects) != 1
        or not rolls[0][0]
        < damages[0][0]
        < effects[0][0]
        < min(ended, default=len(proposed_events))
        or not rolls[0][1].is_hit
        or rolls[0][1].is_opportunity_attack
        or rolls[0][1].attacker_id != request.actor_id
        or rolls[0][1].target_id != intent.target_id
        or damages[0][1].source_actor_id != request.actor_id
        or damages[0][1].target_id != intent.target_id
        or damages[0][1].source_id != f"spell:{spell.slug}:{activity.id}"
        or damages[0][1].damage_type != activity.damage.parts[0].types[0]
        or damages[0][1].amount < 0
        or effect_state(effects[0][1].effect) != operation.effect
    ):
        raise ValueError(
            "combat effect creation requires its matching attack hit, damage and effect"
        )
