"""Tests for the STS2 Gymnasium environment.

Covers observation shape, action masking, step/reset contracts,
invalid action handling, and multi-episode stability.
"""

import pytest
import numpy as np

import gymnasium

from sts2_env.gym_env.combat_env import STS2CombatEnv
from sts2_env.gym_env.observation import (
    ENEMY_FEATURES,
    INTENT_TYPES,
    MAX_INTENTS_PER_MOVE,
    NUM_INTENT_TYPES,
    OBS_SIZE,
    _ENEMY_INTENT_SLOT_OFFSETS,
    encode_observation,
)
from sts2_env.core.constants import ACTION_SPACE_SIZE, MAX_ENEMIES
from sts2_env.core.combat import CombatState
from sts2_env.core.creature import Creature
from sts2_env.core.enums import CombatSide, IntentType
from sts2_env.core.rng import Rng
from sts2_env.cards.ironclad_basic import create_ironclad_starter_deck
from sts2_env.monsters.act4 import (
    WATERFALL_GIANT_MONSTER_ID,
    WATERFALL_GIANT_STOMP_MOVE,
    create_waterfall_giant,
)
from sts2_env.monsters.intents import Intent, attack_intent, buff_intent, debuff_intent, defend_intent
from sts2_env.monsters.state_machine import MonsterAI, MoveState


@pytest.fixture
def env():
    """Create a fresh environment for each test."""
    return STS2CombatEnv()


@pytest.fixture
def seeded_env(env):
    """Return an environment that has been reset with a fixed seed."""
    env.reset(seed=42)
    return env


class TestReset:
    """Test reset() returns valid observation shape and info dict."""

    def test_reset_returns_tuple_of_two(self, env):
        result = env.reset(seed=42)
        assert isinstance(result, tuple)
        assert len(result) == 2

    def test_reset_obs_shape(self, env):
        obs, info = env.reset(seed=42)
        assert isinstance(obs, np.ndarray)
        assert obs.shape == (OBS_SIZE,)
        assert obs.shape == (217,)

    def test_reset_obs_dtype(self, env):
        obs, info = env.reset(seed=42)
        assert obs.dtype == np.float32

    def test_reset_info_contains_action_mask(self, env):
        obs, info = env.reset(seed=42)
        assert isinstance(info, dict)
        assert "action_mask" in info

    def test_reset_info_action_mask_shape(self, env):
        obs, info = env.reset(seed=42)
        mask = info["action_mask"]
        assert mask.shape == (ACTION_SPACE_SIZE,)

    def test_reset_deterministic_with_same_seed(self, env):
        obs1, _ = env.reset(seed=123)
        obs2, _ = env.reset(seed=123)
        np.testing.assert_array_equal(obs1, obs2)


class TestStep:
    """Test step() with EndTurn action returns valid obs/reward/done."""

    def test_step_end_turn_returns_five_values(self, seeded_env):
        result = seeded_env.step(0)
        assert isinstance(result, tuple)
        assert len(result) == 5

    def test_step_end_turn_obs_shape(self, seeded_env):
        obs, reward, terminated, truncated, info = seeded_env.step(0)
        assert isinstance(obs, np.ndarray)
        assert obs.shape == (217,)
        assert obs.dtype == np.float32

    def test_step_end_turn_reward_is_float(self, seeded_env):
        obs, reward, terminated, truncated, info = seeded_env.step(0)
        assert isinstance(reward, float)

    def test_step_end_turn_terminated_is_bool(self, seeded_env):
        obs, reward, terminated, truncated, info = seeded_env.step(0)
        assert isinstance(terminated, bool)

    def test_step_end_turn_truncated_is_bool(self, seeded_env):
        obs, reward, terminated, truncated, info = seeded_env.step(0)
        assert isinstance(truncated, bool)

    def test_step_end_turn_info_has_action_mask(self, seeded_env):
        obs, reward, terminated, truncated, info = seeded_env.step(0)
        assert "action_mask" in info

    def test_step_reward_zero_when_not_over(self, seeded_env):
        """Mid-combat steps should have reward 0."""
        obs, reward, terminated, truncated, info = seeded_env.step(0)
        if not terminated:
            assert reward == 0.0

    def test_step_play_card_action(self, seeded_env):
        """Playing a valid card should return valid results."""
        mask = seeded_env.action_masks()
        valid_actions = np.where(mask == 1)[0]
        # There should be at least EndTurn + one card
        assert len(valid_actions) > 1
        action = int(valid_actions[1])
        obs, reward, terminated, truncated, info = seeded_env.step(action)
        assert isinstance(obs, np.ndarray)
        assert obs.shape == (217,)


class TestActionMasks:
    """Test action_masks() returns a binary vector sized to ACTION_SPACE_SIZE."""

    def test_action_mask_shape(self, seeded_env):
        mask = seeded_env.action_masks()
        assert mask.shape == (ACTION_SPACE_SIZE,)

    def test_action_mask_dtype(self, seeded_env):
        mask = seeded_env.action_masks()
        assert mask.dtype == np.int8

    def test_end_turn_always_valid(self, seeded_env):
        """action_masks()[0] is always True (EndTurn always valid)."""
        mask = seeded_env.action_masks()
        assert mask[0] == 1

    def test_end_turn_valid_after_playing_cards(self, seeded_env):
        """EndTurn should remain valid even after playing cards."""
        mask = seeded_env.action_masks()
        valid = np.where(mask == 1)[0]
        # Play a card if possible
        for action in valid:
            if action != 0:
                seeded_env.step(int(action))
                break
        mask_after = seeded_env.action_masks()
        assert mask_after[0] == 1

    def test_end_turn_valid_when_no_combat(self):
        """Before reset, EndTurn should be valid (fallback mask)."""
        env = STS2CombatEnv()
        mask = env.action_masks()
        assert mask[0] == 1

    def test_at_least_one_action_valid(self, seeded_env):
        """There should always be at least one valid action (EndTurn)."""
        mask = seeded_env.action_masks()
        assert np.sum(mask) >= 1

    def test_mask_values_are_binary(self, seeded_env):
        """All mask values should be 0 or 1."""
        mask = seeded_env.action_masks()
        assert np.all((mask == 0) | (mask == 1))

    def test_mask_matches_info_mask(self, env):
        """action_masks() should match the mask returned in info."""
        obs, info = env.reset(seed=42)
        mask_method = env.action_masks()
        mask_info = info["action_mask"]
        np.testing.assert_array_equal(mask_method, mask_info)


class TestInvalidActionMasking:
    """Test that invalid actions are masked (card with cost > energy)."""

    def test_expensive_card_masked_with_zero_energy(self, seeded_env):
        """Cards that cost more energy than available should be masked."""
        # Drain all energy by ending turns or setting directly
        seeded_env.combat.energy = 0
        mask = seeded_env.action_masks()
        # With 0 energy, no card actions should be valid (only EndTurn)
        # All cards in the starter deck cost >= 1
        assert mask[0] == 1  # EndTurn valid
        # No card actions should be valid
        assert np.sum(mask[1:]) == 0

    def test_card_masked_when_cost_exceeds_energy(self, seeded_env):
        """Verify each hand card's mask status respects cost vs energy."""
        combat = seeded_env.combat
        mask = seeded_env.action_masks()
        for i, card in enumerate(combat.hand):
            if card.cost > combat.energy:
                # This card should NOT be valid in any action slot
                # Self-target slot
                assert mask[1 + i] == 0, (
                    f"Card {card.card_id} at index {i} costs {card.cost} "
                    f"but energy is {combat.energy}, should be masked"
                )

    def test_energy_decreases_after_playing_card(self, seeded_env):
        """Playing a card should reduce energy, possibly masking other cards."""
        combat = seeded_env.combat
        initial_energy = combat.energy
        mask = seeded_env.action_masks()
        valid = np.where(mask == 1)[0]
        # Play a non-EndTurn action
        card_action = None
        for a in valid:
            if a != 0:
                card_action = int(a)
                break
        if card_action is not None:
            seeded_env.step(card_action)
            assert combat.energy <= initial_energy


class TestFullEpisode:
    """Test full episode: random valid actions until done, verify terminated=True."""

    def test_episode_completes(self, env):
        """A full episode with random valid actions should terminate."""
        obs, info = env.reset(seed=42)
        done = False
        steps = 0
        max_steps = 500
        while not done and steps < max_steps:
            mask = info["action_mask"]
            valid = np.where(mask == 1)[0]
            action = int(np.random.choice(valid))
            obs, reward, terminated, truncated, info = env.step(action)
            done = terminated or truncated
            steps += 1
        assert done, f"Episode did not complete within {max_steps} steps"

    def test_terminal_reward_nonzero(self, env):
        """At termination, reward should be +1 (win) or -1 (loss)."""
        obs, info = env.reset(seed=42)
        done = False
        steps = 0
        final_reward = 0.0
        while not done and steps < 500:
            mask = info["action_mask"]
            valid = np.where(mask == 1)[0]
            action = int(np.random.choice(valid))
            obs, reward, terminated, truncated, info = env.step(action)
            done = terminated or truncated
            final_reward = reward
            steps += 1
        if done:
            assert final_reward == 1.0 or final_reward == -1.0

    def test_multiple_seeds_terminate(self, env):
        """Episodes with different seeds should all terminate."""
        for seed in range(10):
            obs, info = env.reset(seed=seed)
            done = False
            steps = 0
            while not done and steps < 500:
                mask = info["action_mask"]
                valid = np.where(mask == 1)[0]
                action = int(np.random.choice(valid))
                obs, reward, terminated, truncated, info = env.step(action)
                done = terminated or truncated
                steps += 1
            assert done, f"Episode with seed={seed} did not terminate"

    def test_terminated_flag_set(self, env):
        """At least some episodes should end with terminated=True (not truncated)."""
        natural_terminations = 0
        for seed in range(20):
            obs, info = env.reset(seed=seed)
            done = False
            steps = 0
            while not done and steps < 500:
                mask = info["action_mask"]
                valid = np.where(mask == 1)[0]
                action = int(np.random.choice(valid))
                obs, reward, terminated, truncated, info = env.step(action)
                done = terminated or truncated
                steps += 1
                if terminated:
                    natural_terminations += 1
        assert natural_terminations > 0, "No episodes ended with terminated=True"


class TestStressEpisodes:
    """Test 100 random episodes complete without errors."""

    def test_100_random_episodes(self, env):
        """Run 100 episodes with random valid actions -- none should crash."""
        completed = 0
        rng = np.random.RandomState(0)
        for seed in range(100):
            obs, info = env.reset(seed=seed)
            done = False
            steps = 0
            while not done and steps < 500:
                mask = info["action_mask"]
                valid = np.where(mask == 1)[0]
                assert len(valid) > 0, (
                    f"No valid actions at seed={seed}, step={steps}"
                )
                action = int(rng.choice(valid))
                obs, reward, terminated, truncated, info = env.step(action)
                # Verify step outputs are well-formed at every step
                assert obs.shape == (217,)
                assert obs.dtype == np.float32
                assert isinstance(reward, float)
                assert isinstance(terminated, bool)
                assert isinstance(truncated, bool)
                assert "action_mask" in info
                done = terminated or truncated
                steps += 1
            completed += 1
        assert completed == 100


class TestObservationRanges:
    """Test observation values are in reasonable ranges."""

    def test_obs_values_finite(self, seeded_env):
        """All observation values should be finite (no NaN or inf)."""
        obs = seeded_env.combat
        obs_vec, _ = seeded_env.reset(seed=42)
        assert np.all(np.isfinite(obs_vec)), "Observation contains NaN or inf"

    def test_obs_initial_in_range(self, env):
        """Initial observation values should be within observation space bounds."""
        obs, _ = env.reset(seed=42)
        low = env.observation_space.low
        high = env.observation_space.high
        violations = np.where((obs < low) | (obs > high))[0]
        assert len(violations) == 0, (
            f"Obs values out of range at indices {violations}: "
            f"values={obs[violations]}, low={low[violations]}, high={high[violations]}"
        )

    def test_obs_after_step_in_range(self, env):
        """Observation after a step should remain within observation space bounds."""
        obs, info = env.reset(seed=42)
        obs, reward, terminated, truncated, info = env.step(0)
        if not terminated:
            low = env.observation_space.low
            high = env.observation_space.high
            violations = np.where((obs < low) | (obs > high))[0]
            assert len(violations) == 0, (
                f"Post-step obs values out of range at indices {violations}: "
                f"values={obs[violations]}"
            )

    def test_obs_hp_ratio_between_0_and_1(self, env):
        """Player HP ratio (obs[0]) should be in [0, 1]."""
        obs, _ = env.reset(seed=42)
        assert 0.0 <= obs[0] <= 1.0, f"HP ratio = {obs[0]}"

    def test_obs_energy_nonnegative(self, env):
        """Energy (obs[2]) should be non-negative."""
        obs, _ = env.reset(seed=42)
        assert obs[2] >= 0.0, f"Energy obs = {obs[2]}"

    def test_obs_throughout_episode(self, env):
        """Observations should stay in valid range throughout an entire episode."""
        obs, info = env.reset(seed=42)
        low = env.observation_space.low
        high = env.observation_space.high
        steps = 0
        done = False
        while not done and steps < 300:
            assert np.all(np.isfinite(obs)), f"NaN/inf at step {steps}"
            violations = np.where((obs < low) | (obs > high))[0]
            assert len(violations) == 0, (
                f"Obs out of range at step {steps}, indices {violations}"
            )
            mask = info["action_mask"]
            valid = np.where(mask == 1)[0]
            action = int(np.random.choice(valid))
            obs, reward, terminated, truncated, info = env.step(action)
            done = terminated or truncated
            steps += 1

    def test_obs_across_multiple_seeds(self, env):
        """Observations across 20 seeds should all be finite and in range."""
        low = env.observation_space.low
        high = env.observation_space.high
        for seed in range(20):
            obs, _ = env.reset(seed=seed)
            assert np.all(np.isfinite(obs)), f"NaN/inf at seed {seed}"
            violations = np.where((obs < low) | (obs > high))[0]
            assert len(violations) == 0, (
                f"Obs out of range at seed {seed}, indices {violations}"
            )


# ---------------------------------------------------------------------------
# Multi-intent move encoding
# ---------------------------------------------------------------------------

# Offset of enemy slot 0 inside the flat observation.
_ENEMY_BLOCK_START = OBS_SIZE - MAX_ENEMIES * ENEMY_FEATURES


def _intent_slot_vec(obs: np.ndarray, slot: int) -> np.ndarray:
    """Slice of the first enemy's intent *slot* (onehot + damage + hits)."""
    base = _ENEMY_BLOCK_START + _ENEMY_INTENT_SLOT_OFFSETS[slot]
    return obs[base:base + NUM_INTENT_TYPES + 2]


class TestMultiIntentEncoding:
    """Enemy blocks must encode every intent of a multi-intent move.

    C# ``MoveState`` takes ``params AbstractIntent[] intents``; the decompiled
    game attaches up to 3 intents to one move (e.g. WaterfallGiant.cs:195
    STOMP: SingleAttackIntent + DebuffIntent + BuffIntent).
    """

    def test_waterfall_giant_stomp_encodes_all_three_slots(self):
        """WaterfallGiant STOMP (3 intents) fills all 3 intent slots."""
        _, factory_ai = create_waterfall_giant(Rng(42))
        deck = create_ironclad_starter_deck()
        combat = CombatState(player_hp=80, player_max_hp=80, deck=deck, rng_seed=42)
        creature = Creature(
            max_hp=300, current_hp=300, side=CombatSide.ENEMY,
            monster_id=WATERFALL_GIANT_MONSTER_ID,
        )
        ai = MonsterAI(factory_ai.states, WATERFALL_GIANT_STOMP_MOVE)
        combat.add_enemy(creature, ai)
        combat.start_combat()

        assert ai.current_move.state_id == WATERFALL_GIANT_STOMP_MOVE
        assert len(ai.current_move.intents) == MAX_INTENTS_PER_MOVE

        obs = encode_observation(combat)
        assert obs.shape == (OBS_SIZE,)

        # C# WaterfallGiant.cs:195: SingleAttackIntent(15) + Debuff + Buff
        expected = [
            (IntentType.ATTACK, 15),
            (IntentType.DEBUFF, 0),
            (IntentType.BUFF, 0),
        ]
        for slot, (intent_type, damage) in enumerate(expected):
            vec = _intent_slot_vec(obs, slot)
            expected_onehot = [1.0 if t == intent_type else 0.0 for t in INTENT_TYPES]
            assert list(vec[:NUM_INTENT_TYPES]) == expected_onehot, (
                f"slot {slot}: expected {intent_type} one-hot, got {vec[:NUM_INTENT_TYPES]}"
            )
            assert vec[NUM_INTENT_TYPES] == pytest.approx(damage / 30.0)
            assert vec[NUM_INTENT_TYPES + 1] == pytest.approx(1 / 5.0)

        # Enemy block head stays alive/hp/block, powers sit between slots.
        assert obs[_ENEMY_BLOCK_START] == 1.0

    def test_single_intent_move_leaves_overflow_slots_zero(self):
        """A 1-intent move fills slot 0 only; slots 1-2 stay zero."""
        move = MoveState(
            "SOLO_MOVE", lambda combat: None, [attack_intent(6)],
        )
        combat, _, _ = self._combat_with_move(move)
        obs = encode_observation(combat)

        slot0 = _intent_slot_vec(obs, 0)
        assert slot0[INTENT_TYPES.index(IntentType.ATTACK)] == 1.0
        assert slot0[NUM_INTENT_TYPES] == pytest.approx(6 / 30.0)
        for slot in range(1, MAX_INTENTS_PER_MOVE):
            assert not _intent_slot_vec(obs, slot).any(), (
                f"overflow slot {slot} should be all zeros"
            )

    def test_intents_beyond_max_slots_are_truncated(self):
        """Intents past MAX_INTENTS_PER_MOVE are dropped without error.

        Note: the decompiled C# never exceeds 3 intents per move, so in
        practice this only guards against future Python monster definitions
        drifting past the cap.
        """
        move = MoveState(
            "OVERFLOW_MOVE",
            lambda combat: None,
            [attack_intent(9), defend_intent(), buff_intent(), debuff_intent()],
        )
        combat, _, ai = self._combat_with_move(move)
        obs = encode_observation(combat)

        # The move itself keeps all 4 intents; the encoding keeps the first 3.
        assert len(ai.current_move.intents) == 4
        assert _intent_slot_vec(obs, 0)[INTENT_TYPES.index(IntentType.ATTACK)] == 1.0
        assert _intent_slot_vec(obs, 1)[INTENT_TYPES.index(IntentType.DEFEND)] == 1.0
        assert _intent_slot_vec(obs, 2)[INTENT_TYPES.index(IntentType.BUFF)] == 1.0
        for slot in range(MAX_INTENTS_PER_MOVE):
            assert _intent_slot_vec(obs, slot)[INTENT_TYPES.index(IntentType.DEBUFF)] == 0.0

    @staticmethod
    def _combat_with_move(move: MoveState):
        """Single-enemy combat whose AI starts at *move*."""
        deck = create_ironclad_starter_deck()
        combat = CombatState(player_hp=80, player_max_hp=80, deck=deck, rng_seed=42)
        creature = Creature(
            max_hp=50, current_hp=50, side=CombatSide.ENEMY, monster_id="TEST_ENEMY",
        )
        ai = MonsterAI({move.state_id: move}, move.state_id)
        combat.add_enemy(creature, ai)
        combat.start_combat()
        return combat, creature, ai


class TestEpisodeEndContract:
    """Gymnasium termination convention: an episode is frozen once step()
    reports terminated=True or truncated=True -- the internal combat stops
    advancing and any further step() raises
    gymnasium.error.ClosedEnvironmentError until reset() is called.
    """

    def test_truncation_reports_truncated_and_freezes_env(self):
        """Gymnasium TimeLimit convention: hitting max_turns ends the episode
        through truncated=True (terminated stays False -- the two signals stay
        separate) and the internal combat no longer advances afterwards."""
        env = STS2CombatEnv(max_turns=1)
        env.reset(seed=0)
        obs, reward, terminated, truncated, info = env.step(0)
        assert terminated is False
        assert truncated is True

        frozen_turn_count = env.combat.turn_count
        with pytest.raises(gymnasium.error.ClosedEnvironmentError):
            env.step(0)
        assert env.combat.turn_count == frozen_turn_count

    def test_action_masks_after_truncation_returns_fallback(self):
        """action_masks() after the episode ended must not crash (training
        scaffolds may query it after the final step)."""
        env = STS2CombatEnv(max_turns=1)
        env.reset(seed=0)
        env.step(0)
        mask = env.action_masks()
        assert mask.shape == (ACTION_SPACE_SIZE,)
        assert mask.sum() >= 1

    def test_step_after_termination_raises_closed_env_error(self):
        """Once combat.is_over fires, the episode is over: a further step()
        raises ClosedEnvironmentError (Gymnasium step-after-done guard)."""
        env = STS2CombatEnv()
        obs, info = env.reset(seed=3)
        rng = np.random.RandomState(0)
        terminated = truncated = False
        action = 0
        for _ in range(1000):
            action = int(rng.choice(np.where(info["action_mask"] == 1)[0]))
            obs, reward, terminated, truncated, info = env.step(action)
            if terminated or truncated:
                break
        assert terminated or truncated
        with pytest.raises(gymnasium.error.ClosedEnvironmentError):
            env.step(action)

    def test_reset_clears_ended_state(self):
        """reset() starts a fresh episode and clears the end-of-episode
        guard, so stepping after reset is legal again (with max_turns=1 the
        new episode truncates on its own schedule instead of raising)."""
        env = STS2CombatEnv(max_turns=1)
        env.reset(seed=0)
        env.step(0)  # truncated
        with pytest.raises(gymnasium.error.ClosedEnvironmentError):
            env.step(0)
        env.reset(seed=1)
        obs, reward, terminated, truncated, info = env.step(0)
        assert isinstance(truncated, bool)  # stepped again without raising
        assert env.combat.turn_count == 2


class TestObservationOptimizationParity:
    """Equivalence and regression tests for hoisted observation encoding,
    in-place ``out=`` buffers, and ``max_energy`` fast-pathing.
    """

    @staticmethod
    def _reference_encode_observation(combat: CombatState) -> np.ndarray:
        """Unoptimized reference encoder matching the pre-optimization layout."""
        from sts2_env.core.constants import MAX_HAND_SIZE
        from sts2_env.core.enums import PowerId
        from sts2_env.gym_env.observation import (
            CARD_FEATURES,
            NUM_CARD_IDS,
            PILE_FEATURES,
            PLAYER_POWERS,
            _CARD_ID_TO_IDX,
            _ENEMY_POWERS_OFFSET,
        )

        obs = np.zeros(OBS_SIZE, dtype=np.float32)
        idx = 0

        obs[idx] = combat.player.current_hp / combat.player.max_hp if combat.player.max_hp > 0 else 0.0
        obs[idx + 1] = combat.player.block / 50.0
        obs[idx + 2] = combat.energy / 10.0
        obs[idx + 3] = combat.max_energy / 10.0
        obs[idx + 4] = combat.stars / 5.0
        idx += 5

        for pid in PLAYER_POWERS:
            obs[idx] = combat.player.get_power_amount(pid) / 20.0
            idx += 1

        for i in range(MAX_HAND_SIZE):
            if i < len(combat.hand):
                card = combat.hand[i]
                obs[idx] = (_CARD_ID_TO_IDX.get(card.card_id, 0) + 1) / (NUM_CARD_IDS + 1)
                obs[idx + 1] = max(0, card.cost) / 5.0
                obs[idx + 2] = (card.base_damage or 0) / 50.0
                obs[idx + 3] = (card.base_block or 0) / 50.0
                obs[idx + 4] = 1.0 if card.is_attack else 0.0
            idx += CARD_FEATURES

        obs[idx] = len(combat.draw_pile) / 20.0
        obs[idx + 1] = len(combat.discard_pile) / 20.0
        obs[idx + 2] = len(combat.exhaust_pile) / 20.0
        idx += PILE_FEATURES

        for i in range(MAX_ENEMIES):
            if i < len(combat.enemies):
                enemy = combat.enemies[i]
                obs[idx] = 1.0 if enemy.is_alive else 0.0
                obs[idx + 1] = enemy.current_hp / enemy.max_hp if enemy.max_hp > 0 else 0.0
                obs[idx + 2] = enemy.block / 50.0

                ai = combat.enemy_ais.get(enemy.combat_id)
                if ai is not None and enemy.is_alive:
                    move = ai.current_move
                    for k, intent in enumerate(move.intents[:MAX_INTENTS_PER_MOVE]):
                        base = idx + _ENEMY_INTENT_SLOT_OFFSETS[k]
                        for j, it in enumerate(INTENT_TYPES):
                            if intent.intent_type == it:
                                obs[base + j] = 1.0
                        obs[base + NUM_INTENT_TYPES] = intent.damage / 30.0
                        obs[base + NUM_INTENT_TYPES + 1] = intent.hits / 5.0

                obs[idx + _ENEMY_POWERS_OFFSET] = enemy.get_power_amount(PowerId.VULNERABLE) / 10.0
                obs[idx + _ENEMY_POWERS_OFFSET + 1] = enemy.get_power_amount(PowerId.WEAK) / 10.0
                obs[idx + _ENEMY_POWERS_OFFSET + 2] = enemy.get_power_amount(PowerId.STRENGTH) / 10.0
            idx += ENEMY_FEATURES

        return obs

    def test_out_buffer_parity_and_dirty_reuse(self):
        """encode_observation(..., out=buf) matches default allocation bit-for-bit
        even when reusing a dirty non-zero buffer or writing into a larger array."""
        env = STS2CombatEnv()
        env.reset(seed=42)
        combat = env.combat
        assert combat is not None

        default_obs = encode_observation(combat)
        ref_obs = self._reference_encode_observation(combat)
        assert np.array_equal(default_obs, ref_obs)

        # Dirty exact-size buffer
        dirty = np.full(OBS_SIZE, 99.5, dtype=np.float32)
        returned = encode_observation(combat, out=dirty)
        assert returned is dirty
        assert np.array_equal(dirty, default_obs)

        # Larger buffer: prefix updated, sentinel suffix preserved
        larger = np.full(OBS_SIZE + 16, -7.25, dtype=np.float32)
        returned_large = encode_observation(combat, out=larger)
        assert returned_large is larger
        assert np.array_equal(larger[:OBS_SIZE], default_obs)
        assert np.all(larger[OBS_SIZE:] == np.float32(-7.25))

    def test_edge_cases_match_reference_exact_float32(self):
        """Unknown card_id, zero max_hp, dead enemy, missing AI, >3 intents,
        and active powers all match reference float32 output bit-for-bit."""
        from sts2_env.core.enums import PowerId

        deck = create_ironclad_starter_deck()
        combat = CombatState(player_hp=0, player_max_hp=0, deck=deck, rng_seed=7)

        # Enemy 0: alive with >3 intents and powers
        move = MoveState(
            "MULTI",
            lambda c: None,
            [attack_intent(11), defend_intent(), buff_intent(), debuff_intent()],
        )
        e0 = Creature(max_hp=50, current_hp=25, side=CombatSide.ENEMY, monster_id="E0")
        combat.add_enemy(e0, MonsterAI({move.state_id: move}, move.state_id))

        # Enemy 1: dead with max_hp == 0 and powers
        e1 = Creature(max_hp=0, current_hp=0, side=CombatSide.ENEMY, monster_id="E1")
        combat.add_enemy(e1, MonsterAI({move.state_id: move}, move.state_id))

        # Enemy 2: alive with no AI entry
        e2 = Creature(max_hp=30, current_hp=30, side=CombatSide.ENEMY, monster_id="E2")
        combat.add_enemy(e2, MonsterAI({move.state_id: move}, move.state_id))
        combat.start_combat()
        combat.enemy_ais.pop(e2.combat_id, None)

        # Apply player and enemy powers
        combat.player.apply_power(PowerId.STRENGTH, 3)
        combat.player.apply_power(PowerId.ARTIFACT, 1)
        e0.apply_power(PowerId.VULNERABLE, 2)
        e0.apply_power(PowerId.WEAK, 1)
        e1.apply_power(PowerId.STRENGTH, 4)

        # Force an unknown card_id and negative cost in hand
        if combat.hand:
            combat.hand[0].card_id = "UNKNOWN_CUSTOM_CARD"
            combat.hand[0].cost = -1

        expected = self._reference_encode_observation(combat)
        actual = encode_observation(combat)
        assert np.array_equal(actual, expected)

        dirty = np.full(OBS_SIZE, 123.0, dtype=np.float32)
        encode_observation(combat, out=dirty)
        assert np.array_equal(dirty, expected)

    def test_max_energy_with_active_powers_relics_and_multiplayer_view(self, monkeypatch):
        """Fast-path and scoped modify_max_energy handle active/disabled relics,
        mid-turn power changes, base-method skipping, and acting_player_view."""
        from sts2_env.core.enums import PowerId
        from sts2_env.powers.base import PowerInstance
        from sts2_env.relics.base import RelicId, RelicInstance

        class _PlusOneEnergyPower(PowerInstance):
            def __init__(self):
                super().__init__(PowerId.BURROWED, 1)

            def modify_max_energy(self, owner, energy):
                return energy + 1

        class _PlusTwoEnergyRelic(RelicInstance):
            def __init__(self):
                super().__init__(RelicId.BURNING_BLOOD)

            def modify_max_energy(self, owner, energy):
                return energy + 2

        class _NoOpRelic(RelicInstance):
            def __init__(self):
                super().__init__(RelicId.ANCHOR)

        deck = create_ironclad_starter_deck()
        combat = CombatState(player_hp=80, player_max_hp=80, deck=deck, rng_seed=42)
        ally = combat.add_ally_player(Creature(max_hp=60, side=CombatSide.PLAYER, is_player=True))

        # Track calls to base no-op methods: they must never be invoked
        base_power_calls = 0
        base_relic_calls = 0
        orig_power_fn = PowerInstance.modify_max_energy
        orig_relic_fn = RelicInstance.modify_max_energy

        def _counting_power(self, owner, energy):
            nonlocal base_power_calls
            base_power_calls += 1
            return orig_power_fn(self, owner, energy)

        def _counting_relic(self, owner, energy):
            nonlocal base_relic_calls
            base_relic_calls += 1
            return orig_relic_fn(self, owner, energy)

        # Fast-path: no powers, no relics
        assert combat.max_energy == 3
        obs_base = encode_observation(combat)
        assert obs_base[3] == np.float32(3 / 10.0)

        # Add non-overriding power & relic — should skip base methods
        combat.player.apply_power(PowerId.STRENGTH, 2)
        noop_relic = _NoOpRelic()
        combat.current_player_state.relics.append(noop_relic)
        monkeypatch.setattr(PowerInstance, "modify_max_energy", _counting_power)
        monkeypatch.setattr(RelicInstance, "modify_max_energy", _counting_relic)
        assert combat.max_energy == 3
        assert base_power_calls == 0
        assert base_relic_calls == 0

        # Add overriding relic (+2) and power (+1) mid-turn
        energy_relic = _PlusTwoEnergyRelic()
        combat.current_player_state.relics.append(energy_relic)
        assert combat.max_energy == 5
        assert encode_observation(combat)[3] == np.float32(5 / 10.0)

        combat.player.powers[PowerId.BURROWED] = _PlusOneEnergyPower()
        assert combat.max_energy == 6
        assert encode_observation(combat)[3] == np.float32(6 / 10.0)

        # Disabling the relic immediately drops its bonus
        energy_relic.enabled = False
        assert combat.max_energy == 4

        # Switching acting_player_view isolates ally's max_energy
        with combat.acting_player_view(ally):
            assert combat.max_energy == 3
            ally.powers[PowerId.BURROWED] = _PlusOneEnergyPower()
            assert combat.max_energy == 4
            assert encode_observation(combat)[3] == np.float32(4 / 10.0)

        # Back to primary player
        assert combat.max_energy == 4

    def test_run_env_encode_obs_matches_direct_combat_encoding(self):
        """STS2RunEnv._encode_obs writes the combat slice in place with exact
        float32 parity against encode_observation(combat)."""
        from sts2_env.gym_env.run_env import (
            OBS_VALUE_HIGH,
            OBS_VALUE_LOW,
            STS2RunEnv,
        )

        env = STS2RunEnv(character_id="Ironclad")
        obs, info = env.reset(seed=42)
        # Step to enter first combat room
        for _ in range(5):
            if env._mgr.get_combat_state() is not None:
                break
            mask = info["action_mask"]
            valid = np.where(mask == 1)[0]
            obs, _, terminated, truncated, info = env.step(int(valid[0]))
            if terminated or truncated:
                break

        combat = env._mgr.get_combat_state()
        assert combat is not None, "Expected to enter combat within 5 steps"

        direct = encode_observation(combat)
        expected_slice = np.clip(direct, OBS_VALUE_LOW, OBS_VALUE_HIGH)
        run_obs = env._encode_obs()
        assert np.array_equal(run_obs[:OBS_SIZE], expected_slice)

