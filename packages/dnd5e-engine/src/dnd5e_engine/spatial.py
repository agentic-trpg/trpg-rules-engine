"""Spatial backends for combat resolution.

The engine resolves all positional reasoning through the ``SpatialTopology``
Protocol — a combatant's position is an opaque string handle, and the backend
answers adjacency / distance / range / pathing over it. ``GridTopology`` is
the backend: a ``GridScene`` of ``"col,row"`` cells under Chebyshev distance.
"""

from __future__ import annotations

import heapq
from collections import deque
from collections.abc import Callable, Collection, Iterable
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from dnd5e_engine.activities.passive_stats import CombatantSenses
from dnd5e_engine.specs import GridScene, LightLevel, Obscurement, WallSegment

if TYPE_CHECKING:
    from dnd5e_engine.environment import EnvironmentalSource

CoverDegree = Literal["none", "half", "three_quarters", "total"]
StepCostOracle = Callable[[str, str], int | None]

# Ranking for "does this cell grant MORE cover than the best seen so far" —
# SRD 5.2 §Cover: none < half < three-quarters < total.
_COVER_RANK: dict[str, int] = {"none": 0, "half": 1, "three_quarters": 2, "total": 3}

# SRD 5.2 §Cover: "A target with half cover has a +2 bonus to AC and
# Dexterity saving throws... three-quarters cover has a +5 bonus...". Single
# source of truth for both consumers (``activities/attack.py``'s AC fold and
# ``activities/save_primitive.py``'s Dexterity-save fold) so the two numbers
# never drift. "total" never reaches either comparison in practice
# (``_in_range_with_los`` rejects targeting before an activity resolves) but
# maps to 0 defensively rather than raising.
_COVER_BONUS: dict[str, int] = {"none": 0, "half": 2, "three_quarters": 5, "total": 0}


def cover_bonus(degree: str) -> int:
    """SRD 5.2 §Cover — the flat AC / Dexterity-save bonus a cover degree grants."""
    return _COVER_BONUS.get(degree, 0)


def cell_id(col: int, row: int) -> str:
    """Encode a grid coordinate as the opaque position handle ``"col,row"``."""
    return f"{col},{row}"


def parse_cell(cid: str) -> tuple[int, int]:
    """Decode a ``"col,row"`` handle. Raises ValueError on malformed input."""
    col_s, _, row_s = cid.partition(",")
    if not col_s or not row_s or "," in row_s:
        raise ValueError(f"malformed cell id: {cid!r}")
    return int(col_s), int(row_s)


def canonical_cell_id(cid: str) -> str:
    """Normalize a valid coordinate so equivalent handles share one identity."""
    return cell_id(*parse_cell(cid))


def _orientation(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> int:
    """Sign of the cross product ``(b-a) x (c-b)`` — the turn direction a->b->c.

    Standard building block for a robust segment-segment intersection test
    (CCW / orientation method): 0 collinear, >0 counter-clockwise, <0 clockwise.
    """
    val = (by - ay) * (cx - bx) - (bx - ax) * (cy - by)
    if val > 0:
        return 1
    if val < 0:
        return -1
    return 0


def _on_segment(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> bool:
    """True iff collinear point ``c`` lies within the bounding box of segment a-b."""
    return min(ax, bx) <= cx <= max(ax, bx) and min(ay, by) <= cy <= max(ay, by)


def _segments_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> bool:
    """True iff segment ``p1-p2`` properly or collinearly intersects ``p3-p4``.

    The classic orientation-based test: the two segments intersect iff each
    straddles the other's line (general case), OR an endpoint of one lies on
    the other segment (the collinear/touching edge case).
    """
    ax, ay = p1
    bx, by = p2
    cx, cy = p3
    dx, dy = p4
    o1 = _orientation(ax, ay, bx, by, cx, cy)
    o2 = _orientation(ax, ay, bx, by, dx, dy)
    o3 = _orientation(cx, cy, dx, dy, ax, ay)
    o4 = _orientation(cx, cy, dx, dy, bx, by)
    if o1 != o2 and o3 != o4:
        return True
    if o1 == 0 and _on_segment(ax, ay, bx, by, cx, cy):
        return True
    if o2 == 0 and _on_segment(ax, ay, bx, by, dx, dy):
        return True
    if o3 == 0 and _on_segment(cx, cy, dx, dy, ax, ay):
        return True
    return bool(o4 == 0 and _on_segment(cx, cy, dx, dy, bx, by))


def _bresenham_cells(x0: int, y0: int, x1: int, y1: int) -> list[str]:
    """Cell ids on the Bresenham line from ``(x0,y0)`` to ``(x1,y1)``, inclusive.

    Used for ``cover_between``'s "does an obstruction lie on the straight
    line between these two cells" query — a cell-traversal walk, distinct
    from the continuous-geometry segment test ``has_line_of_sight`` uses for
    wall edges.
    """
    cells = [cell_id(x0, y0)]
    dx = abs(x1 - x0)
    dy = -abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx + dy
    x, y = x0, y0
    while (x, y) != (x1, y1):
        e2 = 2 * err
        if e2 >= dy:
            err += dy
            x += sx
        if e2 <= dx:
            err += dx
            y += sy
        cells.append(cell_id(x, y))
    return cells


def cover_ray_cells(a: str, b: str) -> list[str]:
    """Read cover ray cells in order, excluding the origin and including the target."""
    return _bresenham_cells(*parse_cell(a), *parse_cell(b))[1:]


def strongest_cover(first: CoverDegree, *others: CoverDegree) -> CoverDegree:
    """Combine independent obstructions using the most protective degree."""
    return max((first, *others), key=_COVER_RANK.__getitem__)


@runtime_checkable
class SpatialTopology(Protocol):
    """The positional seam every combat resolves over.

    Position handles are opaque strings; ``GridTopology`` uses ``"col,row"``
    cell ids.
    """

    def is_adjacent(self, a: str, b: str) -> bool:
        """Check adjacency under this topology's distance rules."""
        ...

    def edge_distance(self, a: str, b: str) -> int | None:
        """Compute the topology distance between the selected positions."""
        ...

    def within_range(self, caster: str, target: str, range_ft: int) -> bool:
        """Check whether the topology distance is within the supplied range."""
        ...

    def shortest_path(self, a: str, b: str, *, avoid: Collection[str] = ()) -> list[str]:
        """Find an unweighted legal route under the topology's supplied constraints."""
        ...

    def lowest_cost_path(
        self,
        a: str,
        b: str,
        *,
        avoid: Collection[str] = (),
        step_cost: StepCostOracle | None = None,
        budget_ft: int | None = None,
    ) -> list[str]:
        """Find a legal route minimizing the supplied movement cost."""
        ...

    def reachable_cells(
        self,
        start: str,
        budget_ft: int | None,
        *,
        avoid: Collection[str] = (),
        step_cost: StepCostOracle | None = None,
    ) -> dict[str, tuple[int, str | None]]:
        """Enumerate cells reachable within the supplied movement budget."""
        ...

    def has_line_of_sight(self, a: str, b: str) -> bool:
        """Check visibility geometry between the supplied cells."""
        ...

    def cover_between(self, a: str, b: str, occupied_cells: Iterable[str] = ()) -> CoverDegree:
        """Resolve cover supplied by geometry between origin and target."""
        ...

    def cover_on_cell(self, cell: str) -> CoverDegree:
        """Read the cell's configured cover value."""
        ...

    def obscurement_on_cell(self, cell: str) -> Literal["none", "light", "heavy"]:
        """Read the cell's effective obscurement."""
        ...

    def light_on_cell(self, cell: str) -> LightLevel:
        """Read the cell's effective illumination level."""
        ...

    def can_see(self, a: str, b: str, senses: CombatantSenses | None = None) -> bool:
        """Combine geometry, light, obscurement and explicit senses for visibility."""
        ...

    def distance_ft(self, a: str, b: str) -> int | None:
        """Return topology distance in feet, or None for an invalid/unconnected position."""
        ...


class GridTopology:
    """Chebyshev (8-direction, one cell = ``cell_size_ft``) grid backend.

    Position handles are ``"col,row"`` cell ids. ``blocked_cells`` are
    impassable squares — movement may not enter them and paths route around
    them. ``wall_segments`` block line of sight, ``cover_cells`` grant
    half/three-quarters/total cover, and ``difficult_terrain_cells`` double
    entry cost — see ``docs/dev/spatial-geometry.md`` for the geometry design.
    """

    def __init__(self, scene: GridScene) -> None:
        """Copy scene geometry and environment inputs into this working topology."""
        self._width = scene.width
        self._height = scene.height
        self._cell_size_ft = scene.cell_size_ft
        self._blocked: set[str] = set(scene.blocked_cells)
        self._walls: list[WallSegment] = list(scene.wall_segments)
        self._cover_cells: dict[str, str] = dict(scene.cover_cells)
        self._difficult: set[str] = set(scene.difficult_terrain_cells)
        self._lighting: dict[str, LightLevel] = dict(scene.lighting)
        self._default_lighting: LightLevel = scene.default_lighting
        self._obscurement: dict[str, Obscurement] = dict(scene.obscurement_cells)
        self._sunlight = scene.sunlight
        self._sunlight_overrides = dict(scene.sunlight_overrides)
        self._magical_darkness_cells = frozenset(scene.magical_darkness_cells)
        # Derived from PersistentAreaState, never host-authored scene mutations.
        self.environment_sources: tuple[EnvironmentalSource, ...] = ()

    @property
    def cell_size_ft(self) -> int:
        """Feet per cell — the scale every ``*_ft`` argument is divided by."""
        return self._cell_size_ft

    def is_difficult_terrain(self, cid: str) -> bool:
        """Whether entry into this cell contributes a Difficult Terrain cost."""
        return canonical_cell_id(cid) in self._difficult

    def _in_bounds(self, cid: str) -> bool:
        """Check whether the supplied cell lies within the map dimensions."""
        try:
            col, row = parse_cell(cid)
        except ValueError:
            return False
        return 0 <= col < self._width and 0 <= row < self._height

    def _chebyshev(self, a: str, b: str) -> int | None:
        """Compute the maximum-axis coordinate distance."""
        if not self._in_bounds(a) or not self._in_bounds(b):
            return None
        ac, ar = parse_cell(a)
        bc, br = parse_cell(b)
        return max(abs(ac - bc), abs(ar - br))

    def is_adjacent(self, a: str, b: str) -> bool:
        """Check adjacency under this topology's distance rules."""
        if a == b or b in self._blocked:
            return False
        dist = self._chebyshev(a, b)
        return dist == 1

    def _step_is_legal(self, a: str, b: str) -> bool:
        """SRD 5.2 §Playing on a Grid, "Corners" — a single step ``a -> b``
        (already Chebyshev-adjacent, ``b`` not blocked) is legal unless the
        centre-to-centre segment crosses or touches a wall, or the step is a
        diagonal whose orthogonal corner cells include a blocked cell."""
        ac, ar = parse_cell(a)
        bc, br = parse_cell(b)
        dc, dr = bc - ac, br - ar
        if (
            dc != 0
            and dr != 0
            and (cell_id(ac + dc, ar) in self._blocked or cell_id(ac, ar + dr) in self._blocked)
        ):
            return False
        if self._walls:
            p1 = (ac + 0.5, ar + 0.5)
            p2 = (bc + 0.5, br + 0.5)
            for wall in self._walls:
                if _segments_intersect(p1, p2, (wall.x1, wall.y1), (wall.x2, wall.y2)):
                    return False
        return True

    def edge_distance(self, a: str, b: str) -> int | None:
        """One step's movement cost, in feet, entering ``b`` from adjacent ``a``;
        ``None`` when the step is illegal (not adjacent, ``b`` blocked, a wall
        crosses the step, or a diagonal cuts a blocked corner — SRD 5.2
        §Playing on a Grid "Corners"). SRD 5.2 §Difficult Terrain: entering a
        difficult-terrain cell costs double (keyed on the cell ENTERED)."""
        if not self.is_adjacent(a, b) or not self._step_is_legal(a, b):
            return None
        cost = self._cell_size_ft
        if b in self._difficult:
            cost *= 2
        return cost

    def within_range(self, caster: str, target: str, range_ft: int) -> bool:
        """Check whether the topology distance is within the supplied range."""
        dist = self._chebyshev(caster, target)
        if dist is None:
            return False
        return dist * self._cell_size_ft <= range_ft

    def distance_ft(self, a: str, b: str) -> int | None:
        """Straight-line Chebyshev distance in feet (``None`` when either cell is
        out of bounds). SRD 5.2 grid rule: a diagonal step is one square."""
        dist = self._chebyshev(a, b)
        return None if dist is None else dist * self._cell_size_ft

    def has_line_of_sight(self, a: str, b: str) -> bool:
        """SRD 5.2 §Point of Origin — "To block a line, an obstruction must
        provide Total Cover." Two obstruction sources share one walk:

        * ``wall_segments`` — the straight segment between the two cells'
          CENTER points is tested against every wall edge (grid-corner
          endpoints); any intersection blocks.
        * ``blocked_cells`` — a terrain feature that fills its space is Total
          Cover: any cell strictly between ``a`` and ``b`` on the Bresenham
          line that is blocked blocks sight. Endpoints never count.

        No walls and no blocked cells ⇒ always True (unchanged behaviour).
        """
        if not self._in_bounds(a) or not self._in_bounds(b):
            return False
        ac, ar = parse_cell(a)
        bc, br = parse_cell(b)
        if self._blocked:
            for cid in _bresenham_cells(ac, ar, bc, br):
                if cid != a and cid != b and cid in self._blocked:
                    return False
        if not self._walls:
            return True
        p1 = (ac + 0.5, ar + 0.5)
        p2 = (bc + 0.5, br + 0.5)
        for wall in self._walls:
            if _segments_intersect(p1, p2, (wall.x1, wall.y1), (wall.x2, wall.y2)):
                return False
        return True

    def cover_between(self, a: str, b: str, occupied_cells: Iterable[str] = ()) -> CoverDegree:
        """SRD 5.2 §Cover — the highest cover degree an obstruction on the
        straight line between ``a`` and ``b`` grants (``none < half <
        three_quarters < total``). Three sources, one Bresenham walk over the
        cells strictly between the endpoints:

        * ``cover_cells`` — host-authored degree per cell. The TARGET's own
          cell counts (an object in its space covers it); the ORIGIN cell
          never does. Ruling shared with C22 Task 6 — keep at merge;
        * ``blocked_cells`` — "an object that covers the whole target" ⇒ ``total``;
        * ``occupied_cells`` — "another creature … that covers at least half
          of the target" ⇒ ``half``. The caller passes the cells of every
          OTHER live combatant (never the attacker's or the target's own cell —
          those are skipped here defensively as well). Ally or enemy makes no
          difference (rule card: creature cover ignores alignment).

        Empty geometry and no occupants ⇒ ``"none"`` (unchanged behaviour).
        """
        if not self._in_bounds(a) or not self._in_bounds(b):
            return "none"
        occupied = set(occupied_cells)
        if not self._cover_cells and not self._blocked and not occupied:
            return "none"
        best: CoverDegree = "none"
        for cid in cover_ray_cells(a, b):
            degree: CoverDegree | None = None
            if cid in self._blocked and cid != b:
                degree = "total"
            else:
                tagged = self._cover_cells.get(cid)
                if tagged is not None:
                    degree = tagged  # type: ignore[assignment]
                # Creature cover: the target's own cell is occupied by the
                # target itself and never grants it cover.
                if (
                    cid != b
                    and cid in occupied
                    and (degree is None or _COVER_RANK[degree] < _COVER_RANK["half"])
                ):
                    degree = "half"
            if degree is not None and _COVER_RANK[degree] > _COVER_RANK[best]:
                best = degree
        return best

    def cover_on_cell(self, cell: str) -> CoverDegree:
        """SRD 5.2 §Cover — the ``cover_cells`` degree tagged directly on
        ``cell`` itself, with NO line walk to another point.

        ``cover_between`` always excludes its own ``a`` endpoint (an
        obstacle in the point of origin's own space never shields anyone
        else from that origin), so when an area of effect's point of origin
        happens to coincide with the one creature it affects (a small
        sphere centred on a lone target), the ordinary ``cover_between(a,
        b)`` walk degenerates to a single excluded point and can never see a
        tag on that shared cell. But §Cover ("an object that covers at
        least half of the target") still shields a creature standing in or
        behind an obstruction in its OWN space — this reads that tag
        directly, independent of any origin/endpoint exclusion rule. A
        blocked (impassable) cell counts as ``"total"``, matching
        ``cover_between``'s treatment of ``blocked_cells``.
        """
        if not self._in_bounds(cell):
            return "none"
        if cell in self._blocked:
            return "total"
        return self._cover_cells.get(cell, "none")  # type: ignore[return-value]

    def obscurement_on_cell(self, cell: str) -> Literal["none", "light", "heavy"]:
        """SRD 5.2 §Vision and Light — the ``obscurement_cells`` degree tagged
        directly on ``cell`` itself, with NO line walk to another point.

        Mirrors ``cover_on_cell`` exactly (same "read the tag on this one
        cell" shape); introduced for the Hide action's gate (SRD 5.2 Hide:
        "while you're Heavily Obscured or behind Three-Quarters Cover or
        Total Cover"). Out-of-bounds cells carry no obscurement tag.
        """
        if not self._in_bounds(cell):
            return "none"
        physical = self._physical_obscurement(cell)
        light = self.light_on_cell(cell)
        if physical == "heavy" or light == "dark":
            return "heavy"
        return "light" if physical == "light" or light == "dim" else "none"

    def _physical_obscurement(self, cell: str) -> Literal["none", "light", "heavy"]:
        """Read physical obscurement independently of magical darkness."""
        if any(s.spec.obscurement == "heavy" and cell in s.cells for s in self.environment_sources):
            return "heavy"
        return self._obscurement.get(cell) or "none"

    def magical_darkness_on_cell(self, cell: str) -> bool:
        """Distinguish fixed or live spell darkness from ordinary darkness."""
        return self.light_on_cell(cell) == "dark" and (
            cell in self._magical_darkness_cells
            or any(
                s.spec.kind == "magical_darkness" and cell in s.cells
                for s in self.environment_sources
            )
        )

    def sunlight_on_cell(self, cell: str) -> bool:
        """Read fixed or live sunlight while respecting surviving magical darkness."""
        if self.magical_darkness_on_cell(cell):
            return False
        return self._sunlight_overrides.get(cell, self._sunlight) or any(
            s.spec.sunlight
            and (cell in s.cells or (s.spec.sunlight_in_dim and cell in s.dim_cells))
            for s in self.environment_sources
        )

    def light_on_cell(self, cell: str) -> LightLevel:
        """SRD 5.2 §Vision and Light — the light level tagged on ``cell``.

        "An area of Darkness is Heavily Obscured." Out-of-bounds cells carry
        no tag and fall back to the scene's ``default_lighting``, same as an
        untagged in-bounds cell.
        """
        if not self._in_bounds(cell):
            return self._default_lighting
        magical: list[LightLevel] = []
        dark = False
        for source in self.environment_sources:
            if cell in source.cells:
                if source.spec.kind == "magical_darkness":
                    dark = True
                elif source.spec.light is not None:
                    magical.append(source.spec.light)
            elif cell in source.dim_cells:
                magical.append("dim")
        # Darkness excludes nonmagical illumination, not surviving magical light.
        levels = magical + ([] if dark else [self._lighting.get(cell, self._default_lighting)])
        return max(levels, key={"dark": 0, "dim": 1, "bright": 2}.__getitem__) if levels else "dark"

    def can_see(self, a: str, b: str, senses: CombatantSenses | None = None) -> bool:
        """SRD 5.2 §Vision and Light — can a viewer in ``a`` with ``senses`` see
        a creature standing in ``b``?

        1. Line of sight (walls / blocked cells) is required for every sense —
           Blindsight: "you can see anything that isn't behind Total Cover".
        2. Blindsight sees through fog and Darkness. Truesight sees through
           Darkness (including magical Darkness), but does not pierce fog.
        3. A Heavily Obscured cell (``obscurement_cells == "heavy"``) is
           opaque to sight; Darkvision does not help (it only re-grades light).
        4. Bright or Dim Light in ``b`` is visible ("in a Lightly Obscured area
           ... you have Disadvantage on Wisdom (Perception) checks" — attacks
           are unaffected).
        5. Darkness in ``b`` needs Darkvision reaching ``b`` ("in Darkness
           within that range as if it were Dim Light").

        Tremorsense is deliberately not consulted — "it doesn't count as a
        form of sight" (SRD 5.2 glossary, Tremorsense). Conditions (Blinded)
        are the caller's concern (``rules/conditions.py``).
        """
        if not self.has_line_of_sight(a, b) or self.cover_between(a, b) == "total":
            return False
        distance = self._chebyshev(a, b)
        if distance is None:
            return False
        distance_ft = distance * self._cell_size_ft

        def reaches(range_ft: int | None) -> bool:
            """Check whether the supplied sense range reaches the target distance."""
            return range_ft is not None and range_ft >= distance_ft

        if senses is not None and reaches(senses.blindsight):
            return True
        ray = _bresenham_cells(*parse_cell(a), *parse_cell(b))
        # Opaque physical fog/foliage intercepts the rasterized sight ray.
        # Geometric LoS / line of effect above remains purely Total Cover.
        if any(self._physical_obscurement(cell) == "heavy" for cell in ray):
            return False
        if senses is not None and reaches(senses.truesight):
            return True
        if any(self.magical_darkness_on_cell(cell) for cell in ray):
            return False
        if self.light_on_cell(b) != "dark":
            return True
        return senses is not None and reaches(senses.darkvision)

    def is_valid_cell(self, cid: str) -> bool:
        """True iff ``cid`` is in bounds and not impassable — a legal occupancy."""
        return self._in_bounds(cid) and cid not in self._blocked

    def cells_in_template(
        self,
        origin: str,
        shape: Literal["sphere", "cone", "line", "cube", "cylinder", "square"],
        size_ft: int,
        *,
        direction: tuple[int, int] | None = None,
        width_ft: int | None = None,
    ) -> list[str]:
        """SRD 5.2 §Areas of Effect — the in-bounds cell set for a template.

        Chebyshev metric throughout (maintainer decision, catalog —
        settled, not relitigated): ``radius_cells = size_ft // cell_size_ft``.

        * ``"sphere"``: every cell with ``max(|dx|, |dy|) <= radius_cells``
          from ``origin`` (origin included — SRD: "a Sphere's point of origin
          is included in the Sphere's area of effect").
        * ``"cylinder"``: the same cell set as ``"sphere"`` — SRD: "a
          Cylinder's point of origin is included in the area of effect"; the
          height dimension has no 2-D meaning on a grid template.
        * ``"line"``: requires ``direction`` (a nonzero grid-offset vector,
          normalized to one of the 8 unit grid directions); the
          ``radius_cells + 1`` cells stepping from the origin along that
          direction, origin included. NOTE: SRD 5.2 says a Line's (and a
          Cone's) point of origin "isn't included in the area of effect
          unless its creator decides otherwise", so this primitive is
          deliberately INCLUSIVE and the caller drops the origin. The only
          in-engine caller, ``areas.area_cells``, does exactly that via the
          typed ``AreaTemplate.includes_origin``, so no
          shipped behaviour is off-SRD; a host calling this directly must
          discard ``origin`` itself. Behaviour is pinned by tests.
        * ``"cone"``: requires ``direction``; a cell at offset ``(dx, dy)``
          from the origin is included iff its projection onto the direction
          (``forward``) is in ``[0, radius_cells]`` and its perpendicular
          offset (``lateral``) does not exceed ``forward`` — a widening 45°
          triangle from the origin, origin included (same SRD caveat as
          ``"line"`` above: the caller excludes it). See ``docs/dev/spatial-geometry.md`` for
          the full rationale (an engine convention, not literal SRD prose
          geometry — squares have no single canonical cone rasterization).
        * ``"cube"``: requires ``direction``; a face-anchored ``n x n`` block
          (``n = radius_cells``) whose near face touches the origin cell —
          SRD: "A Cube's point of origin isn't included in the area of
          effect unless its creator decides otherwise" (origin excluded).
          See ``docs/dev/spatial-geometry.md`` for the placement convention.
        * ``"square"``: point-based ``n x n`` block, origin included at its
          minimum-column/minimum-row corner; no direction required.

        See ``docs/dev/spatial-geometry.md``. Not part of the
        ``SpatialTopology`` Protocol.
        """
        if not self._in_bounds(origin):
            return []
        radius_cells = size_ft // self._cell_size_ft
        oc, orow = parse_cell(origin)

        if shape in ("sphere", "cylinder"):
            cells: list[str] = []
            for dc in range(-radius_cells, radius_cells + 1):
                for dr in range(-radius_cells, radius_cells + 1):
                    if max(abs(dc), abs(dr)) <= radius_cells:
                        cid = cell_id(oc + dc, orow + dr)
                        if self._in_bounds(cid):
                            cells.append(cid)
            return cells

        if shape == "square":
            # Point-based square: origin is its minimum-column/minimum-row
            # corner cell, included. Unlike a face-anchored Cube, no aim is needed.
            return [
                cell_id(oc + dc, orow + dr)
                for dc in range(radius_cells)
                for dr in range(radius_cells)
                if self._in_bounds(cell_id(oc + dc, orow + dr))
            ]

        if direction is None:
            raise ValueError(f"shape={shape!r} requires a direction vector")
        ddc, ddr = direction
        if ddc == 0 and ddr == 0:
            raise ValueError("direction must be a nonzero vector")
        sdc = (ddc > 0) - (ddc < 0)
        sdr = (ddr > 0) - (ddr < 0)

        if shape == "line":
            line_cells: list[str] = [origin]
            lanes = max(1, (width_ft or self._cell_size_ft) // self._cell_size_ft)
            offsets = range(-((lanes - 1) // 2), lanes // 2 + 1)
            for step in range(1, radius_cells + 1):
                for offset in offsets:
                    cid = cell_id(oc + sdc * step - sdr * offset, orow + sdr * step + sdc * offset)
                    if self._in_bounds(cid):
                        line_cells.append(cid)
            return line_cells

        if shape == "cube":
            # radius_cells = size_ft // cell_size_ft is already the cube's
            # side length in cells (not a radius here) — see docstring.
            return self._cube_cells(oc, orow, sdc, sdr, radius_cells)

        if shape == "cone":
            cone_cells: list[str] = []
            for dc in range(-radius_cells, radius_cells + 1):
                for dr in range(-radius_cells, radius_cells + 1):
                    if max(abs(dc), abs(dr)) > radius_cells:
                        continue
                    forward = dc * sdc + dr * sdr
                    lateral = abs(dc * sdr - dr * sdc)
                    if 0 <= forward <= radius_cells and lateral <= forward:
                        cid = cell_id(oc + dc, orow + dr)
                        if self._in_bounds(cid):
                            cone_cells.append(cid)
            return cone_cells

        raise ValueError(f"unknown template shape: {shape!r}")

    def push_path(
        self,
        origin: str,
        target: str,
        distance_ft: int,
        *,
        occupied_cells: Collection[str] = (),
        toward: bool = False,
    ) -> list[str]:
        """Forced movement "straight away from" ``origin``: the cells a creature
        at ``target`` crosses when pushed ``distance_ft`` (SRD 5.2 Thunderwave
        "pushed 10 feet away from you", Push mastery "straight away from
        yourself"). Direction is the sign of ``target - origin`` per axis (one
        of the 8 grid directions). The walk stops early at the grid edge, a
        blocked cell, a wall, a corner cut (``edge_distance`` is ``None``) or an
        occupied cell — the creature is moved as far as it can go. Grid-only;
        not part of ``SpatialTopology``."""
        if not self._in_bounds(origin) or not self._in_bounds(target) or origin == target:
            return []
        oc, orow = parse_cell(origin)
        tc, tr = parse_cell(target)
        sdc = (tc > oc) - (tc < oc)
        sdr = (tr > orow) - (tr < orow)
        if toward:
            sdc, sdr = -sdc, -sdr
        occupied = set(occupied_cells)
        out: list[str] = []
        current = target
        for _ in range(distance_ft // self._cell_size_ft):
            cc, cr = parse_cell(current)
            nxt = cell_id(cc + sdc, cr + sdr)
            if (
                not self._in_bounds(nxt)
                or nxt in occupied
                or self.edge_distance(current, nxt) is None
            ):
                break
            out.append(nxt)
            current = nxt
        return out

    def _cube_cells(self, oc: int, orow: int, sdc: int, sdr: int, side: int) -> list[str]:
        """The face-anchored ``side x side`` block for ``"cube"`` — see the
        placement convention in ``cells_in_template``'s docstring and
        ``docs/dev/spatial-geometry.md``."""
        if sdc != 0 and sdr != 0:
            cols = [oc + sdc * k for k in range(1, side + 1)]
            rows = [orow + sdr * k for k in range(1, side + 1)]
        elif sdc != 0:
            cols = [oc + sdc * k for k in range(1, side + 1)]
            rows = [orow - side // 2 + k for k in range(side)]
        else:
            cols = [oc - side // 2 + k for k in range(side)]
            rows = [orow + sdr * k for k in range(1, side + 1)]
        cube_cells: list[str] = []
        for c in cols:
            for r in rows:
                cid = cell_id(c, r)
                if self._in_bounds(cid):
                    cube_cells.append(cid)
        return cube_cells

    def _neighbors(self, cid: str) -> list[str]:
        """Enumerate valid adjacent topology cells."""
        col, row = parse_cell(cid)
        out: list[str] = []
        for dc in (-1, 0, 1):
            for dr in (-1, 0, 1):
                if dc == 0 and dr == 0:
                    continue
                nid = cell_id(col + dc, row + dr)
                if self._in_bounds(nid) and self.edge_distance(cid, nid) is not None:
                    out.append(nid)
        return out

    def shortest_path(self, a: str, b: str, *, avoid: Collection[str] = ()) -> list[str]:
        """Fewest-cells path from ``a`` to ``b`` over LEGAL steps (BFS, 8
        neighbours in fixed order — the tie-break is part of the seeded
        contract). ``avoid`` cells are never entered (occupied-by-enemy cells,
        SRD 5.2 §Moving Around Other Creatures); ``b`` in ``avoid`` ⇒ ``[]``.
        Route cost is NOT minimised — callers charge each leg's
        ``edge_distance`` against the budget."""
        if not self._in_bounds(a) or not self._in_bounds(b):
            return []
        if a == b:
            return [a]
        avoid_set = set(avoid)
        if b in avoid_set:
            return []
        # BFS over 8-neighbours (uniform 1-step cost ⇒ fewest cells). Illegal
        # or avoided cells are never enqueued, so paths route around them.
        prev: dict[str, str] = {}
        seen: set[str] = {a}
        queue: deque[str] = deque([a])
        while queue:
            node = queue.popleft()
            if node == b:
                path = [b]
                while path[-1] != a:
                    path.append(prev[path[-1]])
                path.reverse()
                return path
            for nb in self._neighbors(node):
                if nb not in seen and nb not in avoid_set:
                    seen.add(nb)
                    prev[nb] = node
                    queue.append(nb)
        return []

    def _weighted_reachable(
        self,
        start: str,
        *,
        budget_ft: int | None,
        avoid: Collection[str],
        step_cost: StepCostOracle | None,
        goal: str | None = None,
    ) -> dict[str, tuple[int, str | None]]:
        """Shared deterministic Dijkstra, ordered by cost, steps, then cell."""
        if not self._in_bounds(start) or (budget_ft is not None and budget_ft < 0):
            return {}
        start = canonical_cell_id(start)
        avoid_set = {canonical_cell_id(cid) for cid in avoid}
        reached: dict[str, tuple[int, str | None]] = {start: (0, None)}
        best: dict[str, tuple[int, int]] = {start: (0, 0)}
        col, row = parse_cell(start)
        frontier: list[tuple[int, int, int, int, str]] = [(0, 0, col, row, start)]
        oracle = step_cost or self.edge_distance
        while frontier:
            cost, steps, _, _, cid = heapq.heappop(frontier)
            if (cost, steps) != best[cid]:
                continue
            if cid == goal:
                break
            for nb in self._neighbors(cid):
                if nb in avoid_set:
                    continue
                step = oracle(cid, nb)
                if step is None:
                    continue
                if step < 0:
                    raise ValueError("movement step costs must be nonnegative")
                candidate = (cost + step, steps + 1)
                if budget_ft is not None and candidate[0] > budget_ft:
                    continue
                if nb not in best or candidate < best[nb]:
                    best[nb] = candidate
                    reached[nb] = (candidate[0], cid)
                    nb_col, nb_row = parse_cell(nb)
                    heapq.heappush(frontier, (*candidate, nb_col, nb_row, nb))
        return reached

    def lowest_cost_path(
        self,
        a: str,
        b: str,
        *,
        avoid: Collection[str] = (),
        step_cost: StepCostOracle | None = None,
        budget_ft: int | None = None,
    ) -> list[str]:
        """Minimum-cost legal path, including both endpoints.

        The oracle replaces terrain pricing while grid geometry still gates
        every step. None rejects a step. Equal costs prefer fewer steps, then
        deterministic cell/neighbor order. No affordable route returns [].
        """
        if not self._in_bounds(a) or not self._in_bounds(b):
            return []
        a, b = canonical_cell_id(a), canonical_cell_id(b)
        reached = self._weighted_reachable(
            a, budget_ft=budget_ft, avoid=avoid, step_cost=step_cost, goal=b
        )
        if b not in reached:
            return []
        path = [b]
        while path[-1] != a:
            previous = reached[path[-1]][1]
            assert previous is not None
            path.append(previous)
        path.reverse()
        return path

    def reachable_cells(
        self,
        start: str,
        budget_ft: int | None,
        *,
        avoid: Collection[str] = (),
        step_cost: StepCostOracle | None = None,
    ) -> dict[str, tuple[int, str | None]]:
        """Affordable cells mapped to (minimum cost, predecessor).

        Uses exactly the same geometry, oracle and deterministic tie-breaking
        as lowest_cost_path. None searches the entire connected component.
        The start has cost zero and no predecessor.
        """
        return self._weighted_reachable(
            start, budget_ft=budget_ft, avoid=avoid, step_cost=step_cost
        )


__all__ = [
    "GridTopology",
    "SpatialTopology",
    "StepCostOracle",
    "canonical_cell_id",
    "cell_id",
    "parse_cell",
]
