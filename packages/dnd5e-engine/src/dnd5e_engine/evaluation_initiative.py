"""Evaluate Initiative for a Combat Encounter from fixed Encounter Membership, rules and RNG."""

from __future__ import annotations

import copy
from collections import defaultdict
from collections.abc import Sequence
from typing import Annotated, Self

from dnd5e_srd_data.loader import AssetLoader
from dnd5e_srd_data.schema.condition import Condition, ConditionEffectKind
from pydantic import Field, model_validator

from dnd5e_engine.activities.d20 import AdvantageSources, resolve_mode, roll_d20_test
from dnd5e_engine.evaluation_base import EvaluationModel
from dnd5e_engine.evaluation_contracts import EvaluationVersion
from dnd5e_engine.evaluation_death import durable_exhaustion_failure
from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.evaluation_rng import RNGContext, RNGTransition
from dnd5e_engine.evaluation_ruleset import RulesetBinding, verify_ruleset
from dnd5e_engine.evaluation_state import CharacterStateV2, NonCombatSnapshot, NPCStatBlockBinding
from dnd5e_engine.events import AdvantageMode, AdvantageSource
from dnd5e_engine.rules.conditions import (
    active_condition_names,
    bound_condition_definitions,
    d20_test_penalty,
)
from dnd5e_engine.rules.dice import ability_modifier
from dnd5e_engine.rules.effects import (
    effective_effects,
    project_condition_effects,
    projected_boolean_flag,
)

Identity = Annotated[str, Field(min_length=1)]
D20Face = Annotated[int, Field(ge=1, le=20)]


class CombatInitiativeRequest(EvaluationModel):
    """Supply fixed Encounter Membership, active mechanics and templates for Initiative.

    The snapshot contains exactly the admitted participants and their applicable
    conditions/effects. The host supplies current Dexterity, and an explicit
    association for each participant using a monster template. The bound template
    owns any listed Initiative modifier. An empty association list means no
    participant uses a template; lookup errors for supplied associations fail closed.
    """

    schema_version: EvaluationVersion
    session_id: Identity
    command_id: Identity
    state_snapshot: NonCombatSnapshot
    npc_stat_blocks: tuple[NPCStatBlockBinding, ...]
    ruleset_binding: RulesetBinding
    rng_context: RNGContext

    @model_validator(mode="after")
    def validate_roster(self) -> Self:
        """Require a participant-only closure without a legacy setup or duplicate bindings."""
        snapshot = self.state_snapshot
        if self.session_id != snapshot.session_id:
            raise ValueError("initiative snapshot does not match its session")
        actors = {actor.entity_id: actor for actor in snapshot.character_states}
        if not actors or snapshot.combat_setup is not None:
            raise ValueError("initiative requires participants without legacy combat setup")
        bound_ids = {binding.actor_id for binding in self.npc_stat_blocks}
        if len(bound_ids) != len(self.npc_stat_blocks) or any(
            key not in actors or actors[key].entity_type not in {"NPC", "Monster"}
            for key in bound_ids
        ):
            raise ValueError(
                "initiative template bindings require unique participating NPCs/monsters"
            )
        return self


class InitiativeRoll(EvaluationModel):
    """Record Roll Evidence and modifier provenance for one participant's Initiative.

    The base modifier comes from Dexterity or a bound monster stat block.
    The separate signed penalty is contributed by the bound Exhaustion condition.
    """

    actor_id: Identity
    modifier: int
    modifier_source: Identity
    exhaustion_penalty: Annotated[int, Field(le=0)] = 0
    total: int
    faces: Annotated[tuple[D20Face, ...], Field(min_length=1, max_length=2)]
    kept_index: Annotated[int, Field(ge=0, le=1)]
    mode: AdvantageMode
    advantage_sources: tuple[AdvantageSource, ...]
    disadvantage_sources: tuple[AdvantageSource, ...]

    @model_validator(mode="after")
    def validate_dice(self) -> Self:
        """Check die count, kept die and total against the recorded sources."""
        mode = resolve_mode(AdvantageSources(self.advantage_sources, self.disadvantage_sources))
        if self.mode != mode or len(self.faces) != (1 if mode == "normal" else 2):
            raise ValueError("initiative dice do not match the recorded mode")
        kept = min(self.faces) if mode == "disadvantage" else max(self.faces)
        if (
            self.kept_index != self.faces.index(kept)
            or self.total != kept + self.modifier + self.exhaustion_penalty
        ):
            raise ValueError("initiative kept die or total differs from its evidence")
        return self


class InitiativeTieGroup(EvaluationModel):
    """Record how an Initiative Tie was resolved by sampling the shrinking group."""

    total: int
    actor_ids: Annotated[tuple[Identity, ...], Field(min_length=2)]
    ordered_ids: Annotated[tuple[Identity, ...], Field(min_length=2)]
    selection_indices: tuple[Annotated[int, Field(ge=0)], ...]

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        """Require the sampled indices to reproduce the complete tied order."""
        remaining = list(self.actor_ids)
        if self.actor_ids != tuple(sorted(set(remaining))) or len(self.selection_indices) != (
            len(remaining) - 1
        ):
            raise ValueError(
                "initiative tie requires a stable unique roster and one draw per choice"
            )
        sampled = []
        for index in self.selection_indices:
            if index >= len(remaining):
                raise ValueError("initiative tie selection exceeds the remaining group")
            sampled.append(remaining.pop(index))
        if self.ordered_ids != (*sampled, *remaining):
            raise ValueError("initiative tie order differs from its selection evidence")
        return self


class CombatInitiativeResult(EvaluationModel):
    """Return the uncommitted Initiative order, Roll Evidence, and RNG transition."""

    schema_version: EvaluationVersion
    session_id: Identity
    command_id: Identity
    world_version: Annotated[int, Field(ge=0)]
    ruleset_binding: RulesetBinding
    initiative_ids: tuple[Identity, ...]
    rolls: Annotated[tuple[InitiativeRoll, ...], Field(min_length=1)]
    tie_groups: tuple[InitiativeTieGroup, ...]
    rng_transition: RNGTransition

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        """Require the complete ranked roster and the evidence for every Initiative Tie."""
        if not self.rng_transition.state_changed:
            raise ValueError("initiative rolls require an advanced RNG state")
        roll_ids = tuple(roll.actor_id for roll in self.rolls)
        if roll_ids != tuple(sorted(set(roll_ids))):
            raise ValueError("initiative rolls require unique actors in stable draw order")
        groups = _by_total(self.rolls)
        tied_totals = tuple(
            total for total in sorted(groups, reverse=True) if len(groups[total]) > 1
        )
        if tuple(tie.total for tie in self.tie_groups) != tied_totals:
            raise ValueError("initiative tie evidence does not match the tied totals")
        for tie in self.tie_groups:
            if tie.actor_ids != tuple(groups[tie.total]):
                raise ValueError("initiative tie evidence does not match the tied actors")
            groups[tie.total] = list(tie.ordered_ids)
        if self.initiative_ids != tuple(
            actor_id for total in sorted(groups, reverse=True) for actor_id in groups[total]
        ):
            raise ValueError("initiative order differs from the recorded rolls and ties")
        return self

    def verify_request(self, request: CombatInitiativeRequest, *, loader: AssetLoader) -> None:
        """Check input identity, RNG lineage and recorded modifier/source facts without rolling."""
        request = CombatInitiativeRequest.model_validate(request)
        self._verify_input(request)
        verify_ruleset(request.ruleset_binding, loader)
        for roll, (actor_id, modifier, source, sources, exhaustion_penalty) in zip(
            self.rolls, _initiative_facts(request, loader), strict=True
        ):
            if (
                roll.actor_id,
                roll.modifier,
                roll.modifier_source,
                roll.advantage_sources,
                roll.disadvantage_sources,
                roll.exhaustion_penalty,
            ) != (
                actor_id,
                modifier,
                source,
                sources.advantage,
                sources.disadvantage,
                exhaustion_penalty,
            ):
                raise ValueError("initiative modifier or sources differ from the fixed request")

    def _verify_input(self, request: CombatInitiativeRequest) -> None:
        """Check the participant and request identity fences before adoption."""
        if (
            self.schema_version,
            self.session_id,
            self.command_id,
            self.world_version,
            self.ruleset_binding,
            set(self.initiative_ids),
        ) != (
            request.schema_version,
            request.session_id,
            request.command_id,
            request.state_snapshot.world_version,
            request.ruleset_binding,
            {actor.entity_id for actor in request.state_snapshot.character_states},
        ):
            raise ValueError("initiative result does not match the fixed request")
        self.rng_transition.verify_input(request.rng_context)


def _by_total(rolls: Sequence[InitiativeRoll]) -> dict[int, list[str]]:
    """Group actors by total while preserving their stable draw order within each group."""
    groups: dict[int, list[str]] = defaultdict(list)
    for roll in rolls:
        groups[roll.total].append(roll.actor_id)
    return groups


def _modifier(
    actor: CharacterStateV2,
    binding: NPCStatBlockBinding | None,
    data_revision: str,
    loader: AssetLoader,
) -> tuple[int, str]:
    """Read the bound template modifier, or calculate one from current Dexterity."""
    if binding is not None:
        if binding.data_revision != data_revision:
            raise ValueError(
                f"initiative template for {actor.entity_id} has a different ruleset revision"
            )
        monster = loader.get_monster(binding.monster_slug)
        if monster is None or monster.slug != binding.monster_slug:
            raise ValueError(f"initiative template {binding.monster_slug} is unavailable")
        if monster.initiative_modifier is not None:
            return monster.initiative_modifier, f"monster:{monster.slug}"
    return ability_modifier(actor.dexterity), "dexterity"


def _sources(
    actor: CharacterStateV2, effects: Sequence[EffectState], loader: AssetLoader
) -> tuple[AdvantageSources, int]:
    """Collect bound Initiative flags and Exhaustion's level-scaled numeric penalty."""
    actor_conditions = tuple(name.lower() for name in active_condition_names(actor.conditions))
    immunities = {name.lower() for name in actor.condition_immunities}
    statuses = tuple(
        name.lower()
        for effect in effects
        for name in sorted(effect.statuses)
        if name.lower() not in immunities
    )
    try:
        definitions = bound_condition_definitions(
            actor_conditions, loader, optional_statuses=statuses
        )
    except ValueError as exc:
        raise ValueError(f"initiative {exc}") from exc

    changes = project_condition_effects(
        effect for definition in definitions.values() for effect in definition.effects
    )
    exhaustion_penalty = _exhaustion_penalty(actor, effects, definitions)

    def flags(key: str) -> tuple[AdvantageSource, ...]:
        """Report each applicable category in stable order for the shared d20 primitive."""
        sources: list[AdvantageSource] = []
        if projected_boolean_flag(changes, key):
            sources.append("condition:attacker")
        if any(projected_boolean_flag(effect.changes, key) for effect in effects):
            sources.append("effect")
        return tuple(sources)

    return (
        AdvantageSources(
            advantage=flags("flags.advantage.initiative"),
            disadvantage=flags("flags.disadvantage.initiative"),
        ),
        exhaustion_penalty,
    )


def _exhaustion_penalty(
    actor: CharacterStateV2, effects: Sequence[EffectState], definitions: dict[str, Condition]
) -> int:
    """Contribute the bound Exhaustion penalty only when its fixed level is known."""
    penalty_kind = ConditionEffectKind.D20_TEST_PENALTY_PER_LEVEL
    if any(
        change.key == "d20_test.penalty_per_level"
        for effect in effects
        for change in effect.changes
    ) or any(
        clause.kind == penalty_kind
        for name, definition in definitions.items()
        if name != "exhaustion"
        for clause in definition.effects
    ):
        raise ValueError("initiative has an unsupported numeric D20 penalty source")
    exhaustion = definitions.get("exhaustion")
    if exhaustion is None:
        return 0
    records = [c for c in actor.conditions if c.condition.lower() == "exhaustion"]
    if not records:
        raise ValueError("initiative Exhaustion requires a fixed positive level")
    if failure := durable_exhaustion_failure(records, exhaustion, is_alive=actor.is_alive):
        raise ValueError(f"initiative {failure}")
    return d20_test_penalty(
        actor.conditions, exhaustion_changes=project_condition_effects(exhaustion.effects)
    )


def _initiative_facts(
    request: CombatInitiativeRequest, loader: AssetLoader
) -> list[tuple[str, int, str, AdvantageSources, int]]:
    """Prepare each participant's complete supported mechanical inputs in draw order."""
    snapshot = request.state_snapshot
    templates = {binding.actor_id: binding for binding in request.npc_stat_blocks}
    effects: dict[str, list[EffectState]] = defaultdict(list)
    for effect in effective_effects(snapshot.effect_states):
        if not effect.disabled:
            effects[effect.target_id].append(effect)
    facts = []
    for actor in sorted(snapshot.character_states, key=lambda actor: actor.entity_id):
        modifier, source = _modifier(
            actor, templates.get(actor.entity_id), request.ruleset_binding.data_revision, loader
        )
        sources, exhaustion_penalty = _sources(actor, effects[actor.entity_id], loader)
        facts.append((actor.entity_id, modifier, source, sources, exhaustion_penalty))
    return facts


def evaluate_combat_initiative(
    request: CombatInitiativeRequest, *, loader: AssetLoader
) -> CombatInitiativeResult:
    """Roll Initiative for the admitted participants and resolve each Initiative Tie.

    Validate fixed inputs and complete the supported modifier/source lookup before
    restoring the RNG. Actor ID order assigns draws to participants. Each tied
    total gets its own permutation using the same isolated stream. Return the
    order, Roll Evidence and RNG transition for host adoption.
    """
    request = CombatInitiativeRequest.model_validate(copy.deepcopy(request))
    verify_ruleset(request.ruleset_binding, loader)
    facts = _initiative_facts(request, loader)
    rng = request.rng_context.state.restore()
    rolls = []
    for actor_id, modifier, source, sources, exhaustion_penalty in facts:
        roll = roll_d20_test(rng, modifier + exhaustion_penalty, sources)
        rolls.append(
            InitiativeRoll(
                actor_id=actor_id,
                modifier=modifier,
                modifier_source=source,
                exhaustion_penalty=exhaustion_penalty,
                total=roll.total,
                faces=roll.faces,
                kept_index=roll.kept_index,
                mode=roll.mode,
                advantage_sources=roll.advantage_sources,
                disadvantage_sources=roll.disadvantage_sources,
            )
        )

    initiative_ids = []
    tie_groups = []
    groups = _by_total(rolls)
    for total in sorted(groups, reverse=True):
        remaining = groups[total]
        if len(remaining) == 1:
            initiative_ids.extend(remaining)
            continue
        actor_ids = tuple(remaining)
        selection_indices = []
        selected = []
        while len(remaining) > 1:
            index = rng.randrange(len(remaining))
            selection_indices.append(index)
            selected.append(remaining.pop(index))
        ordered_ids = (*selected, *remaining)
        tie_groups.append(
            InitiativeTieGroup(
                total=total,
                actor_ids=actor_ids,
                ordered_ids=ordered_ids,
                selection_indices=tuple(selection_indices),
            )
        )
        initiative_ids.extend(ordered_ids)

    result = CombatInitiativeResult(
        schema_version=request.schema_version,
        session_id=request.session_id,
        command_id=request.command_id,
        world_version=request.state_snapshot.world_version,
        ruleset_binding=request.ruleset_binding,
        initiative_ids=tuple(initiative_ids),
        rolls=tuple(rolls),
        tie_groups=tuple(tie_groups),
        rng_transition=RNGTransition.between(request.rng_context, rng),
    )
    result._verify_input(request)
    return result
