"""Parity and regression tests for direct per-start-node DFS path pruning.

Verifies:
1. Bit-for-bit parity of generate_act_map and generate_spoils_act_map against
   the unmodified baseline snapshot across seeds 0..39, acts 0..2, ascensions 0..1.
2. Exact equality of find_matching_segments output against the reference
   find_all_paths + _add_segments_to_dictionary algorithm on unpruned maps and
   synthetic graphs (dead ends, boss-only, unreachable boss, overlaps).
3. Regression guards verifying find_matching_segments does not call
   find_all_paths and visits each unique (start, end) path at most once.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import sts2_env.map.path_pruning as path_pruning
from sts2_env.core.enums import MapPointType
from sts2_env.core.rng import Rng
from sts2_env.map.generator import (
    ActMap,
    MAP_ITERATIONS,
    MAP_WIDTH,
    _assign_room_types,
    _map_point_type_counts,
    _path_generate,
    generate_act_map,
    generate_spoils_act_map,
)
from sts2_env.map.map_point import MapCoord, MapPoint
from sts2_env.map.path_pruning import (
    _add_segments_to_dictionary,
    find_all_paths,
    find_matching_segments,
)

ACT_SHAPE = ((0, 15), (1, 14), (2, 13))
SEEDS = range(40)
SNAPSHOT_PATH = Path(__file__).parent / "fixtures" / "map_pruning_reference_snapshot.json"


def _reference_find_matching_segments(starting_map_point: MapPoint) -> list[list[tuple]]:
    """Original find_all_paths-based reference implementation."""
    segments: dict[str, list[tuple]] = {}
    for path in find_all_paths(starting_map_point):
        _add_segments_to_dictionary(path, segments)
    return [
        segments[key]
        for key in sorted(segments.keys())
        if len(segments[key]) > 1
    ]


def _fingerprint_map(act_map: ActMap, rng_counter: int) -> str:
    """Canonical SHA-256 digest of grid coords, room types, edges, and RNG counter."""
    nodes = []
    for (col, row), point in sorted(act_map._grid.items()):
        nodes.append([
            col,
            row,
            point.point_type.value,
            point.can_be_modified,
            [[c.coord.col, c.coord.row] for c in point.children],
        ])
    payload = json.dumps({"nodes": nodes, "rng_counter": rng_counter}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_unpruned_standard_map(
    num_rooms: int,
    seed: int,
    ascension_level: int,
    act_index: int,
) -> ActMap:
    """Build a standard act map up to room type assignment (before pruning)."""
    rng = Rng(seed, f"act_{act_index + 1}_map")
    act_map = ActMap(num_rooms)
    act_map.start_point = act_map.get_or_create(3, 0)
    act_map.boss_point = act_map.get_or_create(3, act_map.map_length)
    num_elites, num_shops, num_unknowns, num_rests = _map_point_type_counts(
        rng, ascension_level=ascension_level, act_index=act_index
    )
    start_points: list[MapPoint] = []
    for i in range(MAP_ITERATIONS):
        start_col = rng.next_int(0, MAP_WIDTH - 1)
        start = act_map.get_or_create(start_col, 1)
        if i == 1:
            attempts = 0
            while start in start_points and attempts < 100:
                start_col = rng.next_int(0, MAP_WIDTH - 1)
                start = act_map.get_or_create(start_col, 1)
                attempts += 1
        start_points.append(start)
        _path_generate(act_map, start, rng)
    for point in act_map.get_row(act_map.map_length - 1):
        point.add_child(act_map.boss_point)
    for point in act_map.get_row(1):
        act_map.start_point.add_child(point)
    _assign_room_types(
        act_map,
        rng,
        num_elites=num_elites,
        num_shops=num_shops,
        num_unknowns=num_unknowns,
        num_rests=num_rests,
    )
    return act_map


class TestExactSnapshotParity:
    def test_standard_act_maps_match_reference_snapshot(self):
        snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
        for ascension in (0, 1):
            for act_index, num_rooms in ACT_SHAPE:
                for seed in SEEDS:
                    rng = Rng(seed, f"act_{act_index + 1}_map")
                    act_map = generate_act_map(
                        num_rooms,
                        rng,
                        ascension_level=ascension,
                        act_index=act_index,
                    )
                    key = f"standard:a{ascension}:act{act_index}:s{seed}"
                    assert _fingerprint_map(act_map, rng.counter) == snapshot[key], (
                        f"Mismatch for {key}"
                    )

    def test_spoils_act_maps_match_reference_snapshot(self):
        snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
        for ascension in (0, 1):
            for act_index, num_rooms in ACT_SHAPE:
                for seed in SEEDS:
                    rng = Rng(seed, f"spoils_act_{act_index + 1}_map")
                    act_map = generate_spoils_act_map(
                        num_rooms,
                        rng,
                        ascension_level=ascension,
                        act_index=act_index,
                    )
                    key = f"spoils:a{ascension}:act{act_index}:s{seed}"
                    assert _fingerprint_map(act_map, rng.counter) == snapshot[key], (
                        f"Mismatch for {key}"
                    )


class TestFindMatchingSegmentsParity:
    def test_unpruned_maps_exact_match_with_reference(self):
        """Compare find_matching_segments directly against find_all_paths reference
        on unpruned maps where duplicate segments actually exist."""
        found_non_empty = 0
        for ascension in (0, 1):
            for act_index, num_rooms in ACT_SHAPE:
                for seed in range(5):
                    act_map = _build_unpruned_standard_map(
                        num_rooms, seed, ascension, act_index
                    )
                    expected = _reference_find_matching_segments(act_map.start_point)
                    actual = find_matching_segments(act_map.start_point)
                    assert actual == expected, (ascension, act_index, seed)
                    for exp_bucket, act_bucket in zip(expected, actual):
                        for exp_seg, act_seg in zip(exp_bucket, act_bucket):
                            assert all(a is b for a, b in zip(exp_seg, act_seg))
                    if actual:
                        found_non_empty += 1
        assert found_non_empty > 0

    def test_dead_end_branches_ignored(self):
        """Dead-end branches that cannot reach BOSS must not produce segments."""
        start = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
        left = MapPoint(MapCoord(2, 1), MapPointType.MONSTER)
        right = MapPoint(MapCoord(4, 1), MapPointType.MONSTER)
        dead_merge = MapPoint(MapCoord(3, 2), MapPointType.UNKNOWN)
        boss = MapPoint(MapCoord(3, 3), MapPointType.BOSS)

        start.add_child(left)
        start.add_child(right)
        # Both branches reach dead_merge, which does NOT reach BOSS.
        left.add_child(dead_merge)
        right.add_child(dead_merge)
        # Only left reaches BOSS directly.
        left.add_child(boss)

        expected = _reference_find_matching_segments(start)
        actual = find_matching_segments(start)
        assert expected == []
        assert actual == []

    def test_unreachable_boss_and_boss_start(self):
        start = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
        child = MapPoint(MapCoord(3, 1), MapPointType.MONSTER)
        start.add_child(child)
        assert find_matching_segments(start) == []

        boss = MapPoint(MapCoord(3, 0), MapPointType.BOSS)
        assert find_matching_segments(boss) == []


class TestRegressionGuards:
    def test_does_not_call_find_all_paths(self, monkeypatch):
        def _fail(*args, **kwargs):
            raise AssertionError("find_matching_segments must not call find_all_paths")

        monkeypatch.setattr(path_pruning, "find_all_paths", _fail)
        act_map = _build_unpruned_standard_map(15, seed=0, ascension_level=0, act_index=0)
        result = find_matching_segments(act_map.start_point)
        assert isinstance(result, list)

    def test_visits_each_unique_start_end_path_at_most_once(self, monkeypatch):
        """Adding branching suffixes after a diamond must not cause the diamond's
        segments to be re-visited for each boss suffix."""

        def _build_diamond_with_suffix_chains(num_suffix_diamonds: int) -> MapPoint:
            start = MapPoint(MapCoord(3, 0), MapPointType.ANCIENT)
            a1 = MapPoint(MapCoord(2, 1), MapPointType.MONSTER)
            a2 = MapPoint(MapCoord(4, 1), MapPointType.MONSTER)
            merge = MapPoint(MapCoord(3, 2), MapPointType.UNKNOWN)
            start.add_child(a1)
            start.add_child(a2)
            a1.add_child(merge)
            a2.add_child(merge)

            cur = merge
            row = 3
            for i in range(num_suffix_diamonds):
                # Distinct types so suffix diamonds don't create extra duplicates with start
                b1 = MapPoint(MapCoord(2, row), MapPointType.SHOP)
                b2 = MapPoint(MapCoord(4, row), MapPointType.ELITE)
                nxt = MapPoint(MapCoord(3, row + 1), MapPointType.REST_SITE)
                cur.add_child(b1)
                cur.add_child(b2)
                b1.add_child(nxt)
                b2.add_child(nxt)
                cur = nxt
                row += 2

            boss = MapPoint(MapCoord(3, row), MapPointType.BOSS)
            cur.add_child(boss)
            return start

        # Track every call to _any_overlapping_segments on the (start, ..., merge) bucket.
        seen_for_merge: list[tuple[MapPoint, ...]] = []
        orig_any_overlap = path_pruning._any_overlapping_segments

        def _counting_overlap(existing, segment):
            if segment[0].coord == MapCoord(3, 0) and segment[-1].coord == MapCoord(3, 2):
                seen_for_merge.append(segment)
            return orig_any_overlap(existing, segment)

        monkeypatch.setattr(path_pruning, "_any_overlapping_segments", _counting_overlap)

        # With 4 suffix diamonds, there are 2^4 = 16 distinct paths from merge to BOSS.
        # Direct DFS visits (start -> a1 -> merge) once (creates bucket) and
        # (start -> a2 -> merge) once (checks overlap once), regardless of the 16 suffixes.
        root = _build_diamond_with_suffix_chains(num_suffix_diamonds=4)
        result = find_matching_segments(root)

        assert len(seen_for_merge) == 1
        assert len(result) == 1
        assert len(result[0]) == 2
        assert result == _reference_find_matching_segments(root)
