"""Select equivalent elapsed field sources while retaining their independent clocks."""

from collections.abc import Sequence

from dnd5e_engine.evaluation_effects import EffectState
from dnd5e_engine.rules.effects import effective_effects


def selected_field_effects(effects: Sequence[EffectState]) -> tuple[EffectState, ...]:
    """Use the latest equal same-class elapsed cast without merging its identity.

    Aid has its own slot-potency selection. Unequal generic cast changes have no
    bound strength comparison here and are refused rather than summed or ranked.
    """
    ordered = effective_effects(effects)
    latest: dict[tuple[str, str], int] = {}
    eligible: set[int] = set()
    identities: set[tuple[str, str, str, str]] = set()
    for ordinal, effect in enumerate(ordered):
        if (
            effect.disabled
            or effect.id == "effect:aid"
            or not effect.id.startswith("effect:")
            or not effect.origin.startswith("cast:")
            or effect.lifecycle is not None
            or effect.duration.seconds is None
            or effect.flags
            or effect.statuses
            or effect.action_policy is not None
            or effect.end_effects
        ):
            continue
        key = effect.target_id, effect.id
        identity = (*key, effect.origin, effect.effect_instance_id or "")
        if identity in identities:
            raise ValueError("elapsed spells have overlapping combat modifiers on one target")
        identities.add(identity)
        eligible.add(ordinal)
        if key in latest:
            previous = ordered[latest[key]]
            if (
                effect.changes != previous.changes
                or effect.statuses != previous.statuses
                or effect.action_policy != previous.action_policy
                or effect.end_effects != previous.end_effects
            ):
                raise ValueError("same-class elapsed field potency is not bound")
        latest[key] = ordinal
    return tuple(
        effect
        for ordinal, effect in enumerate(ordered)
        if ordinal not in eligible or latest[(effect.target_id, effect.id)] == ordinal
    )
