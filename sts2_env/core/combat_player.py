"""Combat-scoped player state.

This mirrors the original separation between persistent player state and
combat-only state without forcing the simulator to thread a full multiplayer
entity graph through every call site at once.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sts2_env.core.constants import BASE_ENERGY
from sts2_env.relics.registry import create_relic_by_name

if TYPE_CHECKING:
    from sts2_env.cards.base import CardInstance
    from sts2_env.core.creature import Creature
    from sts2_env.potions.base import PotionInstance
    from sts2_env.relics.base import RelicInstance
    from sts2_env.run.run_state import PlayerState


class _TrackedRelicList(list):
    """List subclass for CombatPlayerState.relics that invalidates hook caches."""

    __slots__ = ("_combat",)

    def __init__(self, iterable=(), *, combat: object | None = None):
        super().__init__(iterable)
        self._combat = combat
        if combat is not None:
            for relic in self:
                self._bind(relic)

    def _bind(self, relic: object) -> None:
        if self._combat is not None:
            try:
                setattr(relic, "_combat_state", self._combat)
            except AttributeError:
                pass

    def _notify(self) -> None:
        combat = self._combat
        if combat is not None:
            invalidate = getattr(combat, "_invalidate_hook_listeners", None)
            if invalidate is not None:
                invalidate()

    def __setitem__(self, index, value) -> None:
        super().__setitem__(index, value)
        if isinstance(index, slice):
            for item in value:
                self._bind(item)
        else:
            self._bind(value)
        self._notify()

    def __delitem__(self, index) -> None:
        super().__delitem__(index)
        self._notify()

    def append(self, item) -> None:
        super().append(item)
        self._bind(item)
        self._notify()

    def extend(self, iterable) -> None:
        items = list(iterable)
        super().extend(items)
        for item in items:
            self._bind(item)
        self._notify()

    def insert(self, index, item) -> None:
        super().insert(index, item)
        self._bind(item)
        self._notify()

    def pop(self, index: int = -1):
        result = super().pop(index)
        self._notify()
        return result

    def remove(self, item) -> None:
        super().remove(item)
        self._notify()

    def clear(self) -> None:
        if self:
            super().clear()
            self._notify()

    def reverse(self) -> None:
        if len(self) > 1:
            super().reverse()
            self._notify()

    def sort(self, *args, **kwargs) -> None:
        if len(self) > 1:
            super().sort(*args, **kwargs)
            self._notify()

    def __iadd__(self, other):
        items = list(other)
        result = super().__iadd__(items)
        for item in items:
            self._bind(item)
        self._notify()
        return result

    def __imul__(self, value):
        result = super().__imul__(value)
        self._notify()
        return result


@dataclass
class CombatPlayerState:
    """Combat-local state for a player creature."""

    player_state: PlayerState
    creature: Creature
    starting_deck: list[CardInstance] = field(default_factory=list)
    hand: list[CardInstance] = field(default_factory=list)
    draw: list[CardInstance] = field(default_factory=list)
    discard: list[CardInstance] = field(default_factory=list)
    exhaust: list[CardInstance] = field(default_factory=list)
    play: list[CardInstance] = field(default_factory=list)
    relics: list[RelicInstance] = field(default_factory=list)
    potions: list[PotionInstance | None] = field(default_factory=list)
    max_potion_slots: int = 3
    energy: int = 0
    stars: int = 0
    base_max_energy: int = BASE_ENERGY
    orb_queue: object | None = None

    def _resolve_combat_state(self) -> object | None:
        player_state = self.__dict__.get("player_state")
        combat = getattr(player_state, "combat_state", None) if player_state is not None else None
        if combat is not None:
            return combat
        creature = self.__dict__.get("creature")
        return getattr(creature, "combat_state", None) if creature is not None else None

    def __setattr__(self, name: str, value: object) -> None:
        if name == "relics":
            combat = self._resolve_combat_state()
            if not isinstance(value, _TrackedRelicList) or value._combat is not combat:
                value = _TrackedRelicList(value, combat=combat)
            super().__setattr__(name, value)
            if combat is not None:
                invalidate = getattr(combat, "_invalidate_hook_listeners", None)
                if invalidate is not None:
                    invalidate()
            return
        super().__setattr__(name, value)

    def __post_init__(self) -> None:
        if not self.relics:
            get_relic_objects = getattr(self.player_state, "get_relic_objects", None)
            if callable(get_relic_objects):
                self.relics = get_relic_objects()
            else:
                self.relics = [create_relic_by_name(relic_id) for relic_id in self.player_state.relics]
        if not self.potions:
            self.potions = list(self.player_state.potions)
        for potion in self.potions:
            if potion is not None:
                try:
                    potion.owner = self.creature
                except AttributeError:
                    pass
        if not self.starting_deck:
            self.starting_deck = list(self.player_state.deck)
        if self.max_potion_slots <= 0:
            self.max_potion_slots = self.player_state.max_potion_slots
        if self.base_max_energy <= 0:
            self.base_max_energy = self.player_state.max_energy

        self.zone_map: dict[str, list[CardInstance]] = {
            "hand": self.hand,
            "draw": self.draw,
            "discard": self.discard,
            "exhaust": self.exhaust,
        }

    @property
    def character_id(self) -> str:
        return self.player_state.character_id

    @property
    def all_piles(self) -> tuple[list[CardInstance], ...]:
        return (self.hand, self.draw, self.discard, self.exhaust, self.play)

    def sync_back_to_player_state(self) -> None:
        self.player_state.current_hp = self.creature.current_hp
        self.player_state.max_hp = self.creature.max_hp
        self.player_state.potions = list(self.potions)
        self.player_state.max_potion_slots = self.max_potion_slots
        self.player_state.max_energy = self.base_max_energy
