"""Unit and regression tests for the per-hook active listener index."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import sts2_env.powers  # noqa: F401
from sts2_env.cards.ironclad_basic import make_defend_ironclad, make_strike_ironclad
from sts2_env.core.combat import CombatState
from sts2_env.core.creature import Creature
from sts2_env.core.enums import CombatSide, PowerId, ValueProp
from sts2_env.core.hooks import (
    _iter_hook_listeners,
    fire_after_shuffle,
    fire_after_side_turn_start,
    fire_after_turn_end,
    fire_before_block_gained,
    modify_block,
    modify_damage,
    modify_shuffle_order,
    should_play,
)
from sts2_env.core.rng import Rng
from sts2_env.monsters.act1_weak import create_shrinker_beetle
from sts2_env.powers.base import PowerInstance
from sts2_env.relics.base import RelicId, RelicInstance


def _make_combat(*, relics=None) -> CombatState:
    combat = CombatState(
        player_hp=80,
        player_max_hp=80,
        deck=[make_strike_ironclad(), make_defend_ironclad()],
        rng_seed=42,
        relics=relics or [],
        character_id="Ironclad",
    )
    enemy, ai = create_shrinker_beetle(Rng(42))
    combat.add_enemy(enemy, ai)
    return combat


class TestClassLevelOverrideMetadata:
    def test_power_subclass_records_standard_and_optional_legacy_hooks(self):
        class _ProbePower(PowerInstance):
            def __init__(self):
                super().__init__(PowerId.BURROWED, 1)

            def modify_damage_additive(self, owner, dealer, target, props):
                return 2

            def on_turn_end_enemy_side(self, owner):
                pass

            def on_turn_start_own_side(self, owner, combat):
                pass

            def should_card_be_playable(self, owner, card):
                return True

            def on_shuffle(self, owner, combat):
                pass

            def before_block_gained(self, owner, creature, amount, props, card_source):
                pass

            def modify_shuffle_order(self, owner, cards, is_initial_shuffle):
                pass

        expected = {
            "modify_damage_additive",
            "on_turn_end_enemy_side",
            "on_turn_start_own_side",
            "should_card_be_playable",
            "on_shuffle",
            "before_block_gained",
            "modify_shuffle_order",
        }
        assert expected.issubset(_ProbePower._overridden_hooks)
        assert "modify_damage_cap" not in _ProbePower._overridden_hooks
        assert "modify_block_additive" not in _ProbePower._overridden_hooks

    def test_relic_subclass_records_overrides_and_excludes_non_overrides(self):
        class _ProbeRelic(RelicInstance):
            def __init__(self):
                super().__init__(RelicId.BURNING_BLOOD)

            def modify_block_additive(self, owner, target, props, card_source=None, card_play=None):
                return 1

            def before_block_gained(self, owner, creature, amount, props, card_source):
                pass

            def modify_shuffle_order(self, owner, cards, is_initial_shuffle):
                pass

        assert "modify_block_additive" in _ProbeRelic._overridden_hooks
        assert "before_block_gained" in _ProbeRelic._overridden_hooks
        assert "modify_shuffle_order" in _ProbeRelic._overridden_hooks
        assert "should_play" not in _ProbeRelic._overridden_hooks
        assert "modify_damage_cap" not in _ProbeRelic._overridden_hooks


class TestSparseHookNoOpAvoidance:
    """Regression tests ensuring non-overriding listeners are never invoked."""

    def test_sparse_hooks_skip_non_overriding_listeners(self, monkeypatch):
        """Reverting to unindexed dispatch invokes base-class stubs and fails this test."""
        combat = _make_combat(relics=["BurningBlood"])
        combat.player.apply_power(PowerId.STRENGTH, 3)
        combat.enemies[0].apply_power(PowerId.VULNERABLE, 2)

        should_play_base_calls = 0
        orig_relic_should_play = RelicInstance.should_play

        def _counting_relic_should_play(self, owner, card, combat_state):
            nonlocal should_play_base_calls
            should_play_base_calls += 1
            return orig_relic_should_play(self, owner, card, combat_state)

        cap_power_base_calls = 0
        orig_power_cap = PowerInstance.modify_damage_cap

        def _counting_power_cap(self, owner, dealer, target, damage, props):
            nonlocal cap_power_base_calls
            cap_power_base_calls += 1
            return orig_power_cap(self, owner, dealer, target, damage, props)

        cap_relic_base_calls = 0
        orig_relic_cap = RelicInstance.modify_damage_cap

        def _counting_relic_cap(self, owner, dealer, target, damage, props):
            nonlocal cap_relic_base_calls
            cap_relic_base_calls += 1
            return orig_relic_cap(self, owner, dealer, target, damage, props)

        monkeypatch.setattr(RelicInstance, "should_play", _counting_relic_should_play)
        monkeypatch.setattr(PowerInstance, "modify_damage_cap", _counting_power_cap)
        monkeypatch.setattr(RelicInstance, "modify_damage_cap", _counting_relic_cap)

        card = make_strike_ironclad()
        assert should_play(card, combat) is True
        dmg = modify_damage(6, combat.player, combat.enemies[0], ValueProp.MOVE, combat, card)
        assert dmg == 13  # (6 + 3) * 1.5 = 13.5 -> 13

        assert should_play_base_calls == 0
        assert cap_power_base_calls == 0
        assert cap_relic_base_calls == 0
        assert combat.get_hook_listeners("modify_damage_cap") == ()
        assert combat.get_hook_listeners_for(
            "__should_play",
            ("should_play", "should_card_be_playable"),
            ("should_play",),
        ) == ()

    def test_modify_damage_and_modify_block_run_only_pass_specific_overrides(self):
        calls: list[str] = []

        class _AddDmgPower(PowerInstance):
            def __init__(self):
                super().__init__(PowerId.STRENGTH, 2)

            def modify_damage_additive(self, owner, dealer, target, props):
                calls.append("dmg_add")
                return 2

        class _MultDmgPower(PowerInstance):
            def __init__(self):
                super().__init__(PowerId.VIGOR, 1)

            def modify_damage_multiplicative(self, owner, dealer, target, props):
                calls.append("dmg_mult")
                return 2.0

        class _AddBlockPower(PowerInstance):
            def __init__(self):
                super().__init__(PowerId.DEXTERITY, 3)

            def modify_block_additive(self, owner, target, props, card_source=None, card_play=None):
                calls.append("blk_add")
                return 3

        combat = _make_combat()
        combat.player.powers[PowerId.STRENGTH] = _AddDmgPower()
        combat.player.powers[PowerId.VIGOR] = _MultDmgPower()
        combat.player.powers[PowerId.DEXTERITY] = _AddBlockPower()

        dmg = modify_damage(5, combat.player, combat.enemies[0], ValueProp.MOVE, combat)
        assert dmg == 14
        assert calls == ["dmg_add", "dmg_mult"]

        calls.clear()
        blk = modify_block(5, combat.player, ValueProp.MOVE, combat)
        assert blk == 8
        assert calls == ["blk_add"]
        assert combat.get_hook_listeners("modify_block_multiplicative") == ()
        assert combat.get_hook_listeners("before_block_gained") == ()


class TestInvalidationAndMutationSafety:
    def test_direct_power_relic_and_creature_mutations_invalidate_index(self):
        class _BonusDmgPower(PowerInstance):
            def __init__(self, bonus: int):
                super().__init__(PowerId.BURROWED, bonus)

            def modify_damage_additive(self, owner, dealer, target, props):
                return self.amount

        class _BonusDmgRelic(RelicInstance):
            def __init__(self):
                super().__init__(RelicId.VAJRA)

            def modify_damage_additive(self, owner, dealer, target, props, card=None):
                return 4

        combat = _make_combat()
        enemy = combat.enemies[0]
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 10

        # Direct assignment to Creature.powers
        combat.player.powers[PowerId.BURROWED] = _BonusDmgPower(3)
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 13

        # Direct pop on Creature.powers
        combat.player.powers.pop(PowerId.BURROWED)
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 10

        # Direct set + del on Creature.powers
        combat.player.powers[PowerId.BURROWED] = _BonusDmgPower(5)
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 15
        del combat.player.powers[PowerId.BURROWED]
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 10

        # Relic append + enabled toggle
        relic = _BonusDmgRelic()
        combat.current_player_state.relics.append(relic)
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 14

        relic.enabled = False
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 10

        relic.enabled = True
        assert modify_damage(10, combat.player, enemy, ValueProp.MOVE, combat) == 14

        # transform_relic invalidation
        combat_tr = _make_combat(relics=[RelicId.BURNING_BLOOD])
        assert len(combat_tr.get_hook_listeners("after_combat_victory")) == 1
        assert combat_tr.transform_relic(
            combat_tr.player, combat_tr.relics[0], RelicId.ANCHOR
        )
        assert combat_tr.get_hook_listeners("after_combat_victory") == ()
        assert len(combat_tr.get_hook_listeners("before_combat_start")) == 1

    def test_mid_hook_power_and_relic_mutations_do_not_raise_and_refresh_next_call(self):
        events: list[str] = []

        class _MutatingPower(PowerInstance):
            def __init__(self, target_relic: RelicInstance):
                super().__init__(PowerId.BURROWED, 1)
                self._target_relic = target_relic

            def before_block_gained(self, owner, creature, amount, props, card_source):
                events.append("mutating_power")
                owner.powers.pop(PowerId.BURROWED, None)
                self._target_relic.enabled = False

        class _FollowingRelic(RelicInstance):
            def __init__(self):
                super().__init__(RelicId.BURNING_BLOOD)

            def before_block_gained(self, owner, creature, amount, props, card_source):
                events.append("following_relic")

        relic = _FollowingRelic()
        combat = _make_combat()
        combat.current_player_state.relics.append(relic)
        combat.player.powers[PowerId.BURROWED] = _MutatingPower(relic)

        # First call iterates the snapshot tuple safely without RuntimeError
        fire_before_block_gained(combat.player, 5, combat)
        assert events == ["mutating_power", "following_relic"]

        # Second call sees both mutations reflected in the refreshed index
        events.clear()
        fire_before_block_gained(combat.player, 5, combat)
        assert events == []

    def test_cached_sequences_reuse_tuple_and_refresh_on_membership_change(self):
        combat = _make_combat()
        creatures_1 = combat.all_creatures
        creatures_2 = combat.all_creatures
        assert creatures_1 is creatures_2

        players_1 = combat.combat_player_states
        players_2 = combat.combat_player_states
        assert players_1 is players_2

        enemy2, ai2 = create_shrinker_beetle(Rng(99))
        combat.add_enemy(enemy2, ai2)
        creatures_3 = combat.all_creatures
        assert creatures_3 is not creatures_1
        assert enemy2 in creatures_3

        ally = Creature(max_hp=50, side=CombatSide.PLAYER, is_player=True)
        combat.add_ally_player(ally)
        assert combat.all_creatures is not creatures_3
        assert combat.combat_player_states is not players_1
        assert ally in combat.all_creatures


class TestInterleavedOrderAndMockFallback:
    def test_interleaved_order_with_ally_and_legacy_hooks(self):
        order: list[str] = []

        class _LegacyTurnPower(PowerInstance):
            def __init__(self, tag: str):
                super().__init__(PowerId.BURROWED, 1)
                self.tag = tag

            def on_turn_end_enemy_side(self, owner):
                order.append(f"end:{self.tag}")

            def on_turn_start_own_side(self, owner, combat):
                order.append(f"start:{self.tag}")

            def on_shuffle(self, owner, combat):
                order.append(f"shuffle:{self.tag}")

            def modify_shuffle_order(self, owner, cards, is_initial_shuffle):
                order.append(f"mod_shuffle:{self.tag}")

        class _OrderRelic(RelicInstance):
            def __init__(self, tag: str):
                super().__init__(RelicId.BURNING_BLOOD)
                self.tag = tag

            def after_turn_end(self, owner, side, combat):
                order.append(f"end:{self.tag}")

            def after_side_turn_start(self, owner, side, combat):
                order.append(f"start:{self.tag}")

            def after_shuffle(self, owner, combat):
                order.append(f"shuffle:{self.tag}")

        combat = _make_combat()
        combat.current_player_state.relics.append(_OrderRelic("p1_relic"))
        ally = combat.add_ally_player(Creature(max_hp=50, side=CombatSide.PLAYER, is_player=True))
        combat.combat_player_state_for(ally).relics.append(_OrderRelic("ally_relic"))

        combat.player.powers[PowerId.BURROWED] = _LegacyTurnPower("p1_power")
        ally.powers[PowerId.BURROWED] = _LegacyTurnPower("ally_power")
        combat.enemies[0].powers[PowerId.BURROWED] = _LegacyTurnPower("enemy_power")

        raw_tags = [
            listener.tag for _owner, listener, _is_relic in _iter_hook_listeners(combat)
        ]
        assert raw_tags == ["p1_power", "p1_relic", "ally_power", "ally_relic", "enemy_power"]

        fire_after_turn_end(CombatSide.ENEMY, combat)
        assert order == [
            "end:p1_power",
            "end:p1_relic",
            "end:ally_power",
            "end:ally_relic",
            "end:enemy_power",
        ]

        order.clear()
        fire_after_side_turn_start(CombatSide.PLAYER, combat)
        assert order == [
            "start:p1_power",
            "start:p1_relic",
            "start:ally_power",
            "start:ally_relic",
        ]

        order.clear()
        fire_after_shuffle(combat)
        assert order == [
            "shuffle:p1_power",
            "shuffle:p1_relic",
            "shuffle:ally_power",
            "shuffle:ally_relic",
            "shuffle:enemy_power",
        ]

        order.clear()
        modify_shuffle_order(combat, combat.player, [], is_initial_shuffle=False)
        assert order == [
            "mod_shuffle:p1_power",
            "mod_shuffle:ally_power",
            "mod_shuffle:enemy_power",
        ]

    def test_mock_combat_without_index_falls_back_cleanly(self):
        class _BlockPlayPower(PowerInstance):
            def __init__(self):
                super().__init__(PowerId.BURROWED, 1)

            def should_card_be_playable(self, owner, card):
                return False

        class _PlusTwoRelic(RelicInstance):
            def __init__(self):
                super().__init__(RelicId.VAJRA)

            def modify_damage_additive(self, owner, dealer, target, props, card=None):
                return 2

        player = Creature(max_hp=80, side=CombatSide.PLAYER, is_player=True)
        enemy = Creature(max_hp=40, side=CombatSide.ENEMY)
        player.powers[PowerId.BURROWED] = _BlockPlayPower()

        mock_combat = SimpleNamespace(
            player=player,
            all_creatures=[player, enemy],
            relics=[_PlusTwoRelic()],
        )

        listeners = list(_iter_hook_listeners(mock_combat))
        assert len(listeners) == 2
        assert listeners[0][2] is False
        assert listeners[1][2] is True
        assert should_play(make_strike_ironclad(), mock_combat) is False
        assert modify_damage(6, player, enemy, ValueProp.MOVE, mock_combat) == 8
