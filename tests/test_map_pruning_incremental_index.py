"""Differential invariant and unit tests for the incremental per-start-node
segment index in ``sts2_env.map.path_pruning``.

Verifies:
1. On every pruning iteration across seeds 0..39, acts 0..2 (standard and
   spoils act maps), the incrementally maintained ``_SegmentIndex`` produces
   the exact same bucket list, per-bucket segment order, and ``MapPoint``
   object identities as a fresh ``find_matching_segments`` scan.
2. Incremental invalidation executes strictly fewer start-node DFS traversals
   than full rescanning across pruning iterations.
3. Targeted edge cases: valid-end degree transitions (2 -> 1), valid-start
   degree transitions (2 -> 1), dead-end creation, repair-round point_type
   invalidation, and in-place bucket shuffle isolation.
"""

from __future__ import annotations

import sts2_env.map.path_pruning as path_pruning
from sts2_env.core.enums import MapPointType
from sts2_env.core.rng import Rng
from sts2_env.map.generator import generate_act_map, generate_spoils_act_map
from sts2_env.map.map_point import MapCoord, MapPoint
from sts2_env.map.path_pruning import (
    _SegmentIndex,
    _break_parent_child_relationship_in_segment,
    find_matching_segments,
    remove_point,
    repair_point_type,
)

ACT_SHAPE = ((0, 15), (1, 14), (2, 13))
SEEDS = range(40)


def _assert_exact_segment_lists(
    actual: list[list[tuple[MapPoint, ...]]],
    expected: list[list[tuple[MapPoint, ...]]],
    context: object,
) -> None:
    assert actual == expected, f"Segment list mismatch for {context}"
    for act_bucket, exp_bucket in zip(actual, expected):
        assert len(act_bucket) == len(exp_bucket), f"Bucket length mismatch for {context}"
        for act_seg, exp_seg in zip(act_bucket, exp_bucket):
            assert all(a is b for a, b in zip(act_seg, exp_seg)), (
                f"Object identity mismatch for {context}"
            )


class TestIncrementalDifferentialInvariant:
    def test_standard_act_maps_match_fresh_scan_every_iteration(self, monkeypatch):
        """Assert incremental _SegmentIndex equals a fresh find_matching_segments
        scan on every iteration across seeds 0..39 and acts 0..2."""
        orig_get = _SegmentIndex.get_matching_segments
        checked_iterations = 0
        incremental_refreshes = 0
        in_fresh_check = False

        def _checking_get(self: _SegmentIndex) -> list[list[tuple]]:
            nonlocal checked_iterations, incremental_refreshes, in_fresh_check
            was_initialized = self._initialized
            actual = orig_get(self)
            if not in_fresh_check:
                in_fresh_check = True
                try:
                    expected = find_matching_segments(self.starting_map_point)
                finally:
                    in_fresh_check = False
                _assert_exact_segment_lists(actual, expected, current_case)
                checked_iterations += 1
                if was_initialized:
                    incremental_refreshes += 1
            return actual

        monkeypatch.setattr(_SegmentIndex, "get_matching_segments", _checking_get)

        current_case: tuple[int, int] = (-1, -1)
        for act_index, num_rooms in ACT_SHAPE:
            for seed in SEEDS:
                current_case = (act_index, seed)
                generate_act_map(
                    num_rooms,
                    Rng(seed, f"act_{act_index + 1}_map"),
                    ascension_level=0,
                    act_index=act_index,
                )

        assert checked_iterations > len(ACT_SHAPE) * len(SEEDS)
        assert incremental_refreshes > 0

    def test_spoils_act_maps_match_fresh_scan_every_iteration(self, monkeypatch):
        """Assert incremental _SegmentIndex equals a fresh find_matching_segments
        scan on every iteration for spoils act maps across seeds 0..39, acts 0..2."""
        orig_get = _SegmentIndex.get_matching_segments
        checked_iterations = 0
        incremental_refreshes = 0
        in_fresh_check = False

        def _checking_get(self: _SegmentIndex) -> list[list[tuple]]:
            nonlocal checked_iterations, incremental_refreshes, in_fresh_check
            was_initialized = self._initialized
            actual = orig_get(self)
            if not in_fresh_check:
                in_fresh_check = True
                try:
                    expected = find_matching_segments(self.starting_map_point)
                finally:
                    in_fresh_check = False
                _assert_exact_segment_lists(actual, expected, current_case)
                checked_iterations += 1
                if was_initialized:
                    incremental_refreshes += 1
            return actual

        monkeypatch.setattr(_SegmentIndex, "get_matching_segments", _checking_get)

        current_case: tuple[int, int] = (-1, -1)
        for act_index, num_rooms in ACT_SHAPE:
            for seed in SEEDS:
                current_case = (act_index, seed)
                generate_spoils_act_map(
                    num_rooms,
                    Rng(seed, f"spoils_act_{act_index + 1}_map"),
                    ascension_level=0,
                    act_index=act_index,
                )

        assert checked_iterations > len(ACT_SHAPE) * len(SEEDS)
        assert incremental_refreshes > 0


class TestIncrementalRecomputationReduction:
    def test_fewer_start_node_dfs_than_full_rescan(self, monkeypatch):
        """Verify incremental invalidation executes strictly fewer start-node DFS
        calls than full rescanning on every iteration."""
        orig_get = _SegmentIndex.get_matching_segments
        full_rescan_dfs = 0
        incremental_dfs = 0

        def _counting_get(self: _SegmentIndex) -> list[list[tuple]]:
            nonlocal full_rescan_dfs, incremental_dfs
            before = self.dfs_executions
            result = orig_get(self)
            incremental_dfs += self.dfs_executions - before
            reachable, _, _, reachable_starts = self._collect_graph()
            if reachable:
                full_rescan_dfs += len(reachable_starts)
            return result

        monkeypatch.setattr(_SegmentIndex, "get_matching_segments", _counting_get)

        for seed in range(20):
            generate_act_map(15, Rng(seed), ascension_level=0, act_index=0)

        assert full_rescan_dfs > 0
        assert incremental_dfs < full_rescan_dfs


class TestIncrementalEdgeCases:
    def test_valid_end_degree_transition_from_two_to_one(self):
        """Breaking an edge or removing a point that lowers len(end.parents)
        from 2 to 1 must invalidate ancestors reaching end."""
        start = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
        s1 = MapPoint(MapCoord(2, 1), MapPointType.MONSTER)
        s2 = MapPoint(MapCoord(4, 1), MapPointType.MONSTER)
        end = MapPoint(MapCoord(3, 2), MapPointType.UNKNOWN)
        boss = MapPoint(MapCoord(3, 3), MapPointType.BOSS)

        start.add_child(s1)
        start.add_child(s2)
        s1.add_child(end)
        s2.add_child(end)
        end.add_child(boss)

        index = _SegmentIndex(start)
        initial = index.get_matching_segments()
        assert len(initial) == 1
        assert len(initial[0]) == 2

        grid = {(p.col, p.row): p for p in (s1, s2, end)}
        remove_point(grid, {s1, s2}, s2, _dirty_nodes=index.dirty_nodes)
        assert len(end.parents) == 1

        after = index.get_matching_segments()
        assert after == []
        assert after == find_matching_segments(start)

    def test_valid_start_degree_transition_drops_start_node(self):
        """Breaking an edge so a non-row-0 start node drops from 2 children to 1
        must remove it from the index."""
        root = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
        hub = MapPoint(MapCoord(3, 1), MapPointType.REST_SITE)
        other = MapPoint(MapCoord(1, 1), MapPointType.SHOP)
        a = MapPoint(MapCoord(2, 2), MapPointType.MONSTER)
        b = MapPoint(MapCoord(4, 2), MapPointType.MONSTER)
        merge = MapPoint(MapCoord(3, 3), MapPointType.UNKNOWN)
        boss = MapPoint(MapCoord(3, 4), MapPointType.BOSS)

        root.add_child(hub)
        root.add_child(other)
        hub.add_child(a)
        other.add_child(a)
        hub.add_child(b)
        a.add_child(merge)
        b.add_child(merge)
        merge.add_child(boss)

        index = _SegmentIndex(root)
        initial = index.get_matching_segments()
        assert initial == find_matching_segments(root)
        assert len(initial) == 1  # from hub (root paths overlap at interior node hub)
        assert id(hub) in index._buckets_by_start

        broke = _break_parent_child_relationship_in_segment(
            (hub, a, merge), _dirty_nodes=index.dirty_nodes
        )
        assert broke is True
        assert len(hub.children) == 1

        after = index.get_matching_segments()
        assert after == []
        assert id(hub) not in index._buckets_by_start
        assert after == find_matching_segments(root)

    def test_dead_end_branch_dropped_after_edge_break(self):
        """Breaking the only path from a merge node to BOSS must drop segments
        ending at that now-dead-end merge node."""
        root = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
        left = MapPoint(MapCoord(2, 1), MapPointType.MONSTER)
        right = MapPoint(MapCoord(4, 1), MapPointType.MONSTER)
        merge = MapPoint(MapCoord(3, 2), MapPointType.UNKNOWN)
        boss = MapPoint(MapCoord(3, 3), MapPointType.BOSS)

        root.add_child(left)
        root.add_child(right)
        left.add_child(merge)
        right.add_child(merge)
        merge.add_child(boss)
        left.add_child(boss)

        index = _SegmentIndex(root)
        assert len(index.get_matching_segments()) == 1

        # Disconnect merge -> boss so merge becomes a dead end.
        merge.remove_child(boss)
        index.dirty_nodes.extend((merge, boss))

        after = index.get_matching_segments()
        assert after == []
        assert after == find_matching_segments(root)

    def test_repair_point_type_invalidates_ancestors(self):
        """Mutating point.point_type during repair_point_type must invalidate
        ancestors and surface newly matching duplicate segments."""
        root = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
        left = MapPoint(MapCoord(2, 1), MapPointType.SHOP)
        right = MapPoint(MapCoord(4, 1), MapPointType.MONSTER)
        merge = MapPoint(MapCoord(3, 2), MapPointType.UNKNOWN)
        boss = MapPoint(MapCoord(3, 3), MapPointType.BOSS)

        root.add_child(left)
        root.add_child(right)
        left.add_child(merge)
        right.add_child(merge)
        merge.add_child(boss)

        index = _SegmentIndex(root)
        assert index.get_matching_segments() == []

        grid = {(p.col, p.row): p for p in (left, right, merge)}
        repaired = repair_point_type(
            grid,
            MapPointType.SHOP,
            target_count=2,
            rng=Rng(0),
            is_valid_point_type=lambda _pt, _p: True,
            _dirty_nodes=index.dirty_nodes,
        )
        assert repaired is True
        assert right.point_type == MapPointType.SHOP

        after = index.get_matching_segments()
        expected = find_matching_segments(root)
        assert len(after) == 1
        _assert_exact_segment_lists(after, expected, "repair_point_type")

    def test_shuffling_returned_buckets_does_not_corrupt_index_cache(self):
        """In-place rng.shuffle on returned matching_segments must not mutate
        cached buckets stored inside _SegmentIndex."""
        root = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
        a = MapPoint(MapCoord(2, 1), MapPointType.MONSTER)
        b = MapPoint(MapCoord(4, 1), MapPointType.MONSTER)
        merge = MapPoint(MapCoord(3, 2), MapPointType.UNKNOWN)
        boss = MapPoint(MapCoord(3, 3), MapPointType.BOSS)

        root.add_child(a)
        root.add_child(b)
        a.add_child(merge)
        b.add_child(merge)
        merge.add_child(boss)

        index = _SegmentIndex(root)
        first = index.get_matching_segments()
        original_order = list(first[0])
        # Reverse in place (simulating rng.shuffle in prune_paths).
        first[0].reverse()
        assert first[0] != original_order

        second = index.get_matching_segments()
        assert second[0] == original_order
