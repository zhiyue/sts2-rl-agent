"""Regression tests for reordered playability checks and hoisted card hook registries."""

from __future__ import annotations

import pytest

import sts2_env.core.combat as combat_module
from sts2_env.cards.base import CardInstance
from sts2_env.cards.factory import create_card
from sts2_env.core.combat import CombatState
from sts2_env.core.constants import MAX_ENEMIES, MAX_HAND_SIZE
from sts2_env.core.enums import CardId, CardType, CombatSide, PowerId, TargetType
from sts2_env.core.rng import Rng
from sts2_env.gym_env.action_space import get_action_mask
from sts2_env.monsters.act1_weak import create_shrinker_beetle
from sts2_env.relics.base import RelicId


def _make_combat(
    *,
    relics: list[RelicId] | None = None,
    n_enemies: int = 2,
) -> CombatState:
    deck = [create_card(CardId.STRIKE_IRONCLAD) for _ in range(5)]
    combat = CombatState(
        player_hp=80,
        player_max_hp=80,
        deck=deck,
        rng_seed=42,
        relics=relics or [],
        character_id="Ironclad",
    )
    rng = Rng(42)
    for _ in range(n_enemies):
        enemy, ai = create_shrinker_beetle(rng)
        combat.add_enemy(enemy, ai)
    combat.start_combat()
    combat.hand.clear()
    combat.draw_pile.clear()
    combat.discard_pile.clear()
    combat.energy = 3
    combat.stars = 0
    return combat


def test_enthralled_and_normality_hand_restriction_hooks() -> None:
    combat = _make_combat()
    strike = create_card(CardId.STRIKE_IRONCLAD)
    enthralled = create_card(CardId.ENTHRALLED)
    combat.hand[:] = [strike, enthralled]

    assert combat.can_play_card(strike) is False
    assert combat.can_play_card(enthralled) is True
    # Auto-play is still allowed by Enthralled
    assert combat.can_auto_play_card(strike) is True

    # Normality allows first 3 card plays per turn, then blocks further plays (including auto-play)
    normality = create_card(CardId.NORMALITY)
    combat.hand[:] = [strike, normality]
    assert combat.can_play_card(strike) is True
    assert combat.can_auto_play_card(strike) is True

    for _ in range(3):
        combat.play_card(0, 0)
        combat.hand.insert(0, create_card(CardId.STRIKE_IRONCLAD))
        combat.energy = 3

    assert combat.can_play_card(combat.hand[0]) is False
    assert combat.can_auto_play_card(combat.hand[0]) is False


def test_clash_grand_finale_and_high_five_playability_hooks() -> None:
    combat = _make_combat()

    # CLASH: playable only when all cards in hand are attacks
    clash = create_card(CardId.CLASH)
    strike = create_card(CardId.STRIKE_IRONCLAD)
    defend = create_card(CardId.DEFEND_IRONCLAD)
    combat.hand[:] = [clash, defend]
    assert combat.can_play_card(clash) is False
    combat.hand[:] = [clash, strike]
    assert combat.can_play_card(clash) is True

    # GRAND_FINALE: playable only when draw pile is empty
    grand_finale = create_card(CardId.GRAND_FINALE)
    combat.hand[:] = [grand_finale]
    combat.draw_pile[:] = [create_card(CardId.STRIKE_IRONCLAD)]
    assert combat.can_play_card(grand_finale) is False
    combat.draw_pile.clear()
    assert combat.can_play_card(grand_finale) is True

    # HIGH_FIVE: playable only while Osty is alive
    high_five = create_card(CardId.HIGH_FIVE)
    combat.hand[:] = [high_five]
    assert combat.can_play_card(high_five) is False
    combat.summon_osty(combat.player, 10)
    assert combat.can_play_card(high_five) is True


def test_mad_science_shiv_and_sovereign_blade_target_type_hooks_in_action_mask() -> None:
    combat = _make_combat(n_enemies=2)
    combat.enemies[1].current_hp = 0  # Only enemy 0 is alive

    mad_science_skill = create_card(CardId.MAD_SCIENCE)
    mad_science_skill.card_type = CardType.SKILL
    shiv = create_card(CardId.SHIV)
    blade = create_card(CardId.SOVEREIGN_BLADE)
    combat.hand[:] = [mad_science_skill, shiv, blade]

    mask = get_action_mask(combat)
    # MAD_SCIENCE (non-attack) -> SELF -> untargeted slot 1 + 0
    assert mask[1 + 0] == 1
    assert mask[1 + MAX_HAND_SIZE + 0 * MAX_ENEMIES + 0] == 0
    # SHIV without Fan of Knives -> ANY_ENEMY (alive enemy 0 only)
    assert mask[1 + 1] == 0
    assert mask[1 + MAX_HAND_SIZE + 1 * MAX_ENEMIES + 0] == 1
    assert mask[1 + MAX_HAND_SIZE + 1 * MAX_ENEMIES + 1] == 0
    # SOVEREIGN_BLADE without Seeking Edge -> ANY_ENEMY (alive enemy 0 only)
    assert mask[1 + 2] == 0
    assert mask[1 + MAX_HAND_SIZE + 2 * MAX_ENEMIES + 0] == 1
    assert mask[1 + MAX_HAND_SIZE + 2 * MAX_ENEMIES + 1] == 0

    # Activate Fan of Knives and Seeking Edge -> both switch to ALL_ENEMIES (untargeted)
    combat.apply_power_to(combat.player, PowerId.FAN_OF_KNIVES, 1)
    combat.apply_power_to(combat.player, PowerId.SEEKING_EDGE, 1)
    mask_aoe = get_action_mask(combat)
    assert mask_aoe[1 + 1] == 1
    assert mask_aoe[1 + MAX_HAND_SIZE + 1 * MAX_ENEMIES + 0] == 0
    assert mask_aoe[1 + 2] == 1
    assert mask_aoe[1 + MAX_HAND_SIZE + 2 * MAX_ENEMIES + 0] == 0


def test_void_form_power_and_brilliant_scarf_modify_energy_and_star_costs() -> None:
    # VoidFormPower makes first N cards cost 0 energy and 0 stars
    combat = _make_combat()
    expensive = create_card(CardId.STRIKE_IRONCLAD)
    expensive.cost = 2
    expensive.star_cost = 2
    combat.hand[:] = [expensive]
    combat.energy = 0
    combat.stars = 0

    assert combat.can_play_card(expensive) is False
    combat.apply_power_to(combat.player, PowerId.VOID_FORM, 1)
    assert combat.modified_card_cost(combat.player, expensive) == 0
    assert combat.modified_star_cost(combat.player, expensive) == 0
    assert combat.can_play_card(expensive) is True

    # BrilliantScarf makes the 5th card played in a turn cost 0 energy and 0 stars
    combat_scarf = _make_combat(relics=[RelicId.BRILLIANT_SCARF])
    scarf_relic = combat_scarf.relics[0]
    scarf_card = create_card(CardId.STRIKE_IRONCLAD)
    scarf_card.cost = 3
    scarf_card.star_cost = 2
    combat_scarf.hand[:] = [scarf_card]
    combat_scarf.energy = 0
    combat_scarf.stars = 0

    assert combat_scarf.can_play_card(scarf_card) is False
    scarf_relic._cards_this_turn = 4
    assert combat_scarf.modified_card_cost(combat_scarf.player, scarf_card) == 0
    assert combat_scarf.modified_star_cost(combat_scarf.player, scarf_card) == 0
    assert combat_scarf.can_play_card(scarf_card) is True


def test_unaffordable_card_short_circuits_before_should_play_and_hand_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    combat = _make_combat()
    strike = create_card(CardId.STRIKE_IRONCLAD)
    strike.cost = 2
    enthralled = create_card(CardId.ENTHRALLED)
    combat.hand[:] = [strike, enthralled]
    combat.energy = 1
    combat.stars = 0

    calls: list[str] = []

    def fail_should_play(*args, **kwargs):
        calls.append("should_play")
        return True

    def fail_allows_hand_card_play(*args, **kwargs):
        calls.append("allows_hand_card_play")
        return True

    monkeypatch.setattr(combat_module, "should_play", fail_should_play)
    monkeypatch.setattr(CardInstance, "allows_hand_card_play", fail_allows_hand_card_play)

    # Energy-unaffordable card must short-circuit before should_play and allows_hand_card_play
    assert combat.can_play_card(strike) is False
    assert calls == []

    # Star-unaffordable card must also short-circuit before should_play and allows_hand_card_play
    star_card = create_card(CardId.STRIKE_IRONCLAD)
    star_card.cost = 0
    star_card.star_cost = 2
    combat.hand[:] = [star_card, enthralled]
    assert combat.can_play_card(star_card) is False
    assert calls == []


def test_standard_hand_skips_allows_hand_card_play_and_backfills_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    combat = _make_combat()
    strike = create_card(CardId.STRIKE_IRONCLAD)
    defend = create_card(CardId.DEFEND_IRONCLAD)
    assert getattr(strike, "owner", None) is None
    combat.hand[:] = [strike, defend]

    hand_hook_calls = 0

    def count_allows_hand_card_play(*args, **kwargs):
        nonlocal hand_hook_calls
        hand_hook_calls += 1
        return True

    monkeypatch.setattr(CardInstance, "allows_hand_card_play", count_allows_hand_card_play)

    assert combat.can_play_card(strike) is True
    assert strike.owner is combat.player
    assert hand_hook_calls == 0

    # Verify lazy owner backfill still happens on early return (is_over / unaffordable)
    unowned = create_card(CardId.STRIKE_IRONCLAD)
    unowned.cost = 5
    assert getattr(unowned, "owner", None) is None
    assert combat.can_play_card(unowned) is False
    assert unowned.owner is combat.player

    combat.is_over = True
    unowned_over = create_card(CardId.STRIKE_IRONCLAD)
    assert getattr(unowned_over, "owner", None) is None
    assert combat.can_play_card(unowned_over) is False
    assert unowned_over.owner is combat.player
