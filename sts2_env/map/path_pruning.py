"""Port of MegaCrit.Sts2.Core.Map.MapPathPruning (v0.107.1).

Detects and removes duplicate path segments from act maps, then repairs any
room types that fell below their target count. Both StandardActMap and
SpoilsActMap run ``PruneAndRepair`` after point type assignment
(StandardActMap.cs L102-105, SpoilsActMap.cs ctor).

The grid is a plain ``{(col, row): MapPoint}`` dict holding ONLY room points:
the Ancient start and Boss points are never placed in it, exactly like the
C# ``MapPoint?[7, _mapLength]`` Grid array which never contains them (that is
why ``MapPathPruning.IsInMap`` special-cases the Ancient/Boss types).
"""

from __future__ import annotations

from typing import Any, Callable

from sts2_env.core.enums import MapPointType
from sts2_env.map.map_point import MapPoint

MAX_PRUNE_ITERATIONS = 50  # C# MapPathPruning.PruneDuplicateSegments
MAX_PRUNE_AND_REPAIR_ROUNDS = 3  # C# MapPathPruning.PruneAndRepair


def stable_shuffle_points(rng: Any, points: list[MapPoint]) -> list[MapPoint]:
    """C# ListExtensions.StableShuffle: sort by coord (MapPoint.CompareTo ->
    MapCoord.CompareTo sorts by (col, row)), then Fisher-Yates via the rng
    (UnstableShuffle). ``rng.shuffle`` already implements UnstableShuffle.
    """
    ordered = sorted(points, key=lambda p: (p.coord.col, p.coord.row))
    rng.shuffle(ordered)
    return ordered


def prune_and_repair(
    grid: dict[tuple[int, int], MapPoint],
    start_map_points: set,
    starting_map_point: MapPoint,
    rng: Any,
    *,
    is_valid_point_type: Callable[[MapPointType, MapPoint], bool],
    num_shops: int,
    num_elites: int,
    num_rests: int,
    num_unknowns: int,
) -> None:
    """C# MapPathPruning.PruneAndRepair: loop {prune; if !repair: break}."""
    segment_index = _SegmentIndex(starting_map_point)
    for _ in range(MAX_PRUNE_AND_REPAIR_ROUNDS):
        prune_duplicate_segments(
            grid,
            start_map_points,
            starting_map_point,
            rng,
            _segment_index=segment_index,
        )
        if not repair_pruned_point_types(
            grid,
            rng,
            is_valid_point_type=is_valid_point_type,
            num_shops=num_shops,
            num_elites=num_elites,
            num_rests=num_rests,
            num_unknowns=num_unknowns,
            _dirty_nodes=segment_index.dirty_nodes,
        ):
            break


def repair_pruned_point_types(
    grid: dict[tuple[int, int], MapPoint],
    rng: Any,
    *,
    is_valid_point_type: Callable[[MapPointType, MapPoint], bool],
    num_shops: int,
    num_elites: int,
    num_rests: int,
    num_unknowns: int,
    _dirty_nodes: list[MapPoint] | None = None,
) -> bool:
    """C# MapPathPruning.RepairPrunedPointTypes. Returns True when any repair
    was made (indicating re-pruning may be needed)."""
    repaired = False
    repaired |= repair_point_type(
        grid, MapPointType.SHOP, num_shops, rng, is_valid_point_type, _dirty_nodes=_dirty_nodes
    )
    repaired |= repair_point_type(
        grid, MapPointType.ELITE, num_elites, rng, is_valid_point_type, _dirty_nodes=_dirty_nodes
    )
    repaired |= repair_point_type(
        grid, MapPointType.REST_SITE, num_rests, rng, is_valid_point_type, _dirty_nodes=_dirty_nodes
    )
    repaired |= repair_point_type(
        grid, MapPointType.UNKNOWN, num_unknowns, rng, is_valid_point_type, _dirty_nodes=_dirty_nodes
    )
    return repaired


def repair_point_type(
    grid: dict[tuple[int, int], MapPoint],
    point_type: MapPointType,
    target_count: int,
    rng: Any,
    is_valid_point_type: Callable[[MapPointType, MapPoint], bool],
    _dirty_nodes: list[MapPoint] | None = None,
) -> bool:
    """C# MapPathPruning.RepairPointType: replace Monster (modifiable) points
    with the missing type until the target count is reached."""
    current = sum(1 for p in grid.values() if p.point_type == point_type)
    deficit = target_count - current
    if deficit <= 0:
        return False
    result = False
    candidates = [
        p for p in grid.values()
        if p.point_type == MapPointType.MONSTER and p.can_be_modified
    ]
    candidates = stable_shuffle_points(rng, candidates)
    for point in candidates:
        if deficit == 0:
            break
        if is_valid_point_type(point_type, point):
            point.point_type = point_type
            if _dirty_nodes is not None:
                _dirty_nodes.append(point)
            deficit -= 1
            result = True
    return result


class _SegmentIndex:
    """Incremental per-start-node duplicate segment index across pruning iterations.

    Maintains duplicate buckets per reachable valid start node (keyed by
    ``id(start)``) and labels each duplicate bucket with its exact C# ordinal
    ``_segment_key`` string. When points, edges, or point types are mutated,
    only start nodes in the reverse-``parents`` ancestor closure of the dirty
    nodes (and their former parents/children) are recomputed; removed or
    no-longer-valid start nodes are dropped.
    """

    def __init__(self, starting_map_point: MapPoint) -> None:
        self.starting_map_point = starting_map_point
        self.dirty_nodes: list[MapPoint] = []
        self._initialized = False
        # id(start) -> list of (segment_key, bucket) for start.coord.row != 0
        self._buckets_by_start: dict[int, list[tuple[str, list[tuple[MapPoint, ...]]]]] = {}
        # Shared duplicate buckets for start.coord.row == 0 (normally just starting_map_point)
        self._row0_buckets: list[tuple[str, list[tuple[MapPoint, ...]]]] = []
        self._row0_start_ids: tuple[int, ...] = ()
        # Instrumentation: total start-node DFS executions performed by this index
        self.dfs_executions: int = 0

    def _collect_graph(
        self,
    ) -> tuple[
        bool,
        dict[int, tuple[tuple[MapPoint, int, int, bool, int, int], ...]],
        dict[int, int],
        list[MapPoint],
    ]:
        boss_type = MapPointType.BOSS
        boss_type_value = boss_type.value
        can_reach_boss: dict[int, bool] = {}
        valid_children: dict[int, tuple[tuple[MapPoint, int, int, bool, int, int], ...]] = {}
        type_values: dict[int, int] = {}
        reachable_starts: list[MapPoint] = []

        def _collect(point: MapPoint) -> bool:
            pid = id(point)
            cached = can_reach_boss.get(pid)
            if cached is not None:
                return cached
            if point.point_type == boss_type:
                can_reach_boss[pid] = True
                valid_children[pid] = ()
                type_values[pid] = boss_type_value
                return True
            can_reach_boss[pid] = False
            kept: list[tuple[MapPoint, int, int, bool, int, int]] = []
            for child in point.children:
                if _collect(child):
                    cid = id(child)
                    coord = child.coord
                    kept.append((
                        child,
                        cid,
                        type_values[cid],
                        len(child.parents) >= 2,
                        coord.col,
                        coord.row,
                    ))
            if kept:
                can_reach_boss[pid] = True
                valid_children[pid] = tuple(kept)
                type_values[pid] = point.point_type.value
                if _is_valid_segment_start(point):
                    reachable_starts.append(point)
                return True
            return False

        reachable = _collect(self.starting_map_point)
        return reachable, valid_children, type_values, reachable_starts

    def _run_start_dfs(
        self,
        start: MapPoint,
        valid_children: dict[int, tuple[tuple[MapPoint, int, int, bool, int, int], ...]],
        type_values: dict[int, int],
        start_buckets: dict[tuple[int, ...], list[tuple[MapPoint, ...]]],
    ) -> None:
        self.dfs_executions += 1
        any_overlap = _any_overlapping_segments
        path: list[MapPoint] = [start]
        type_seq: list[int] = [type_values[id(start)]]

        def _dfs(node_id: int, depth: int) -> None:
            next_depth = depth + 1
            for child, cid, ctype, cvalid_end, ccol, crow in valid_children[node_id]:
                path.append(child)
                type_seq.append(ctype)
                if next_depth >= 2 and cvalid_end:
                    key = (ccol, crow, *type_seq)
                    bucket = start_buckets.get(key)
                    if bucket is None:
                        start_buckets[key] = [tuple(path)]
                    else:
                        segment = tuple(path)
                        if not any_overlap(bucket, segment):
                            bucket.append(segment)
                if valid_children[cid]:
                    _dfs(cid, next_depth)
                path.pop()
                type_seq.pop()

        _dfs(id(start), 0)

    @staticmethod
    def _ancestor_closure(dirty_nodes: list[MapPoint]) -> set[int]:
        """Return ``id(node)`` for all nodes in ``dirty_nodes`` and every
        ancestor reachable via reverse ``parents`` traversal."""
        affected: set[int] = set()
        stack: list[MapPoint] = []
        for node in dirty_nodes:
            nid = id(node)
            if nid not in affected:
                affected.add(nid)
                stack.append(node)
        while stack:
            current = stack.pop()
            for parent in current.parents:
                pid = id(parent)
                if pid not in affected:
                    affected.add(pid)
                    stack.append(parent)
        return affected

    def get_matching_segments(self) -> list[list[tuple]]:
        """Refresh invalidated start-node buckets and return ordered duplicate
        segment buckets (shallow-copied so callers such as ``prune_paths`` can
        shuffle them in place without mutating cached index state)."""
        reachable, valid_children, type_values, reachable_starts = self._collect_graph()
        if not reachable:
            self._buckets_by_start.clear()
            self._row0_buckets.clear()
            self._row0_start_ids = ()
            self.dirty_nodes.clear()
            self._initialized = True
            return []

        row0_starts: list[MapPoint] = []
        nonzero_starts: list[MapPoint] = []
        nonzero_ids: set[int] = set()
        for start in reachable_starts:
            if start.coord.row == 0:
                row0_starts.append(start)
            else:
                nonzero_starts.append(start)
                nonzero_ids.add(id(start))

        if not self._initialized:
            self._buckets_by_start.clear()
            for start in nonzero_starts:
                raw: dict[tuple[int, ...], list[tuple[MapPoint, ...]]] = {}
                self._run_start_dfs(start, valid_children, type_values, raw)
                self._buckets_by_start[id(start)] = [
                    (_segment_key(bucket[0]), bucket)
                    for bucket in raw.values()
                    if len(bucket) > 1
                ]

            row0_raw: dict[tuple[int, ...], list[tuple[MapPoint, ...]]] = {}
            for start in row0_starts:
                self._run_start_dfs(start, valid_children, type_values, row0_raw)
            self._row0_buckets = [
                (_segment_key(bucket[0]), bucket)
                for bucket in row0_raw.values()
                if len(bucket) > 1
            ]
            self._row0_start_ids = tuple(id(s) for s in row0_starts)
            self.dirty_nodes.clear()
            self._initialized = True
        else:
            # Drop cached start nodes that were removed, became dead ends,
            # or no longer satisfy _is_valid_segment_start.
            stale_ids = [sid for sid in self._buckets_by_start if sid not in nonzero_ids]
            for sid in stale_ids:
                del self._buckets_by_start[sid]

            affected_ids = self._ancestor_closure(self.dirty_nodes) if self.dirty_nodes else set()
            self.dirty_nodes.clear()

            for start in nonzero_starts:
                sid = id(start)
                if sid in affected_ids or sid not in self._buckets_by_start:
                    raw = {}
                    self._run_start_dfs(start, valid_children, type_values, raw)
                    self._buckets_by_start[sid] = [
                        (_segment_key(bucket[0]), bucket)
                        for bucket in raw.values()
                        if len(bucket) > 1
                    ]

            current_row0_ids = tuple(id(s) for s in row0_starts)
            if current_row0_ids != self._row0_start_ids or any(
                sid in affected_ids for sid in current_row0_ids
            ):
                row0_raw = {}
                for start in row0_starts:
                    self._run_start_dfs(start, valid_children, type_values, row0_raw)
                self._row0_buckets = [
                    (_segment_key(bucket[0]), bucket)
                    for bucket in row0_raw.values()
                    if len(bucket) > 1
                ]
                self._row0_start_ids = current_row0_ids

        duplicate_buckets: list[tuple[str, list[tuple[MapPoint, ...]]]] = []
        for entries in self._buckets_by_start.values():
            duplicate_buckets.extend(entries)
        if self._row0_buckets:
            duplicate_buckets.extend(self._row0_buckets)

        duplicate_buckets.sort(key=lambda item: item[0])
        return [list(bucket) for _, bucket in duplicate_buckets]


def prune_duplicate_segments(
    grid: dict[tuple[int, int], MapPoint],
    start_map_points: set,
    starting_map_point: MapPoint,
    rng: Any,
    *,
    _segment_index: _SegmentIndex | None = None,
) -> None:
    """C# MapPathPruning.PruneDuplicateSegments: prune until stable (<=50)."""
    index = _segment_index if _segment_index is not None else _SegmentIndex(starting_map_point)
    iterations = 0
    matching_segments = index.get_matching_segments()
    while prune_paths(
        grid,
        start_map_points,
        matching_segments,
        rng,
        _dirty_nodes=index.dirty_nodes,
    ):
        iterations += 1
        if iterations > MAX_PRUNE_ITERATIONS:
            raise RuntimeError(
                f"Unable to prune matching segments in {iterations} iterations"
            )
        matching_segments = index.get_matching_segments()


def find_matching_segments(starting_map_point: MapPoint) -> list[list[tuple]]:
    """C# MapPathPruning.FindMatchingSegments: duplicate segment groups in
    SortedDictionary (ordinal key) order. GetDuplicateSegments keeps only
    buckets holding MORE THAN ONE segment."""
    return _SegmentIndex(starting_map_point).get_matching_segments()


def find_all_paths(current_map_point: MapPoint) -> list[list[MapPoint]]:
    """C# MapPathPruning.FindAllPaths: every start->boss path."""
    paths: list[list[MapPoint]] = []
    if current_map_point.point_type == MapPointType.BOSS:
        return [[current_map_point]]
    for child in current_map_point.children:
        for tail in find_all_paths(child):
            paths.append([current_map_point, *tail])
    return paths


def _add_segments_to_dictionary(
    path: list[MapPoint],
    segments: dict[str, list[tuple]],
) -> None:
    """C# MapPathPruning.AddSegmentsToDictionary."""
    for i in range(len(path) - 1):
        if not _is_valid_segment_start(path[i]):
            continue
        for j in range(2, len(path) - i):
            end = path[i + j]
            if _is_valid_segment_end(end):
                segment = tuple(path[i:i + j + 1])
                key = _segment_key(segment)
                bucket = segments.get(key)
                if bucket is None:
                    segments[key] = [segment]
                elif not _any_overlapping_segments(bucket, segment):
                    bucket.append(segment)


def _is_valid_segment_start(start: MapPoint) -> bool:
    """C#: Children.Count > 1 || coord.row == 0."""
    return len(start.children) > 1 or start.coord.row == 0


def _is_valid_segment_end(end: MapPoint) -> bool:
    """C#: parents.Count >= 2."""
    return len(end.parents) >= 2


def _segment_key(segment: tuple[MapPoint, ...]) -> str:
    """C# MapPathPruning.GenerateSegmentKey (exact string format)."""
    first, last = segment[0], segment[-1]
    if first.coord.row == 0:
        prefix = f"{first.coord.row}-{last.coord.col},{last.coord.row}-"
    else:
        prefix = f"{first.coord.col},{first.coord.row}-{last.coord.col},{last.coord.row}-"
    return prefix + ",".join(str(point.point_type.value) for point in segment)


def _any_overlapping_segments(
    existing: list[tuple],
    segment: tuple[MapPoint, ...],
) -> bool:
    return any(_overlapping_segment(seg, segment) for seg in existing)


def _overlapping_segment(a: tuple, b: tuple) -> bool:
    """C# MapPathPruning.OverlappingSegment (reference equality on interior
    nodes; one object per coord so identity == coord equality here)."""
    if len(a) < 3 or len(b) < 3:
        return False
    for i in range(1, len(a) - 1):
        if a[i] is b[i]:
            return True
    return False


def prune_paths(
    grid: dict[tuple[int, int], MapPoint],
    start_map_points: set,
    matching_segments: list[list[tuple]],
    rng: Any,
    *,
    _dirty_nodes: list[MapPoint] | None = None,
) -> bool:
    """C# MapPathPruning.PrunePaths."""
    for matching_segment in matching_segments:
        rng.shuffle(matching_segment)  # C# UnstableShuffle(matchingSegment)
        if (
            prune_all_but_last(
                grid,
                start_map_points,
                matching_segment,
                _dirty_nodes=_dirty_nodes,
            )
            != 0
        ):
            return True
        if _break_parent_child_relationship_in_any_segment(
            matching_segment, _dirty_nodes=_dirty_nodes
        ):
            return True
    return False


def prune_all_but_last(
    grid: dict[tuple[int, int], MapPoint],
    start_map_points: set,
    matches: list[tuple],
    *,
    _dirty_nodes: list[MapPoint] | None = None,
) -> int:
    """C# MapPathPruning.PruneAllButLast."""
    pruned = 0
    for match in matches:
        if pruned == len(matches) - 1:
            return pruned
        if prune_segment(
            grid, start_map_points, match, _dirty_nodes=_dirty_nodes
        ):
            pruned += 1
    return pruned


def prune_segment(
    grid: dict[tuple[int, int], MapPoint],
    start_map_points: set,
    segment: tuple,
    *,
    _dirty_nodes: list[MapPoint] | None = None,
) -> bool:
    """C# MapPathPruning.PruneSegment."""
    result = False
    for i in range(len(segment) - 1):
        point = segment[i]
        if not is_in_map(grid, point):
            return True
        if (
            len(point.children) > 1
            or len(point.parents) > 1
            or any(
                len(parent.children) == 1 and not is_removed(grid, parent)
                for parent in point.parents
            )
        ):
            continue
        source = segment[i:]
        if not any(
            len(n.children) > 1 and len(n.parents) == 1 for n in source
        ):
            if len(segment[-1].parents) == 1:
                return False
            if not any(
                len(child.parents) == 1
                for child in point.children
                if child not in segment
            ):
                remove_point(
                    grid, start_map_points, point, _dirty_nodes=_dirty_nodes
                )
                result = True
    return result


def remove_point(
    grid: dict[tuple[int, int], MapPoint],
    start_map_points: set,
    point: MapPoint,
    *,
    _dirty_nodes: list[MapPoint] | None = None,
) -> None:
    """C# MapPathPruning.RemovePoint."""
    grid.pop((point.coord.col, point.coord.row), None)
    start_map_points.discard(point)
    children = list(point.children)
    parents = list(point.parents)
    if _dirty_nodes is not None:
        _dirty_nodes.append(point)
        _dirty_nodes.extend(parents)
        _dirty_nodes.extend(children)
    for child in children:
        point.remove_child(child)
    for parent in parents:
        parent.remove_child(point)


def is_in_map(grid: dict[tuple[int, int], MapPoint], point: MapPoint) -> bool:
    """C# MapPathPruning.IsInMap."""
    if (point.coord.col, point.coord.row) not in grid and point.point_type != MapPointType.ANCIENT:
        return point.point_type == MapPointType.BOSS
    return True


def is_removed(grid: dict[tuple[int, int], MapPoint], point: MapPoint) -> bool:
    """C# MapPathPruning.IsRemoved."""
    return (point.coord.col, point.coord.row) not in grid


def _break_parent_child_relationship_in_any_segment(
    matches: list[tuple],
    *,
    _dirty_nodes: list[MapPoint] | None = None,
) -> bool:
    return any(
        _break_parent_child_relationship_in_segment(
            match, _dirty_nodes=_dirty_nodes
        )
        for match in matches
    )


def _break_parent_child_relationship_in_segment(
    segment: tuple,
    *,
    _dirty_nodes: list[MapPoint] | None = None,
) -> bool:
    """C# MapPathPruning.BreakAParentChildRelationshipInSegment."""
    result = False
    for i in range(len(segment) - 1):
        point = segment[i]
        if len(point.children) >= 2:
            nxt = segment[i + 1]
            if len(nxt.parents) != 1:
                point.remove_child(nxt)
                if _dirty_nodes is not None:
                    _dirty_nodes.append(point)
                    _dirty_nodes.append(nxt)
                result = True
    return result
