"""Pure instance allocation and references shared across effect boundaries."""

from json import dumps
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

EffectIdentity = tuple[str, str, str] | tuple[str, str, str, str]


class _EffectReference(Protocol):
    """Facts needed to refer to one effect in a candidate or event."""

    @property
    def target_id(self) -> str: ...

    @property
    def id(self) -> str: ...

    @property
    def origin(self) -> str: ...

    @property
    def effect_instance_id(self) -> str | None: ...


def effect_identity(effect: _EffectReference) -> EffectIdentity:
    """Refer to the instance when active, retaining legacy references for old inputs."""
    return effect_reference(effect.target_id, effect.id, effect.origin, effect.effect_instance_id)


def effect_reference(
    target_id: str, effect_id: str, origin: str, instance_id: str | None
) -> EffectIdentity:
    """Build a reference carrying both instance identity and its expected rule facts."""
    if instance_id is None:
        return (target_id, effect_id, origin)
    return (target_id, effect_id, origin, instance_id)


def allocate_effect_instance_id(session_id: str, command_id: str, ordinal: int = 0) -> str:
    """Allocate a stable opaque creation ID without drawing from gameplay RNG."""
    request = dumps([session_id, command_id, ordinal], ensure_ascii=True, separators=(",", ":"))
    return uuid5(NAMESPACE_URL, "agentic-trpg:effect-instance:" + request).hex
