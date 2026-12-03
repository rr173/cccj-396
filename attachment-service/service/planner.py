"""Pure daily itinerary planning engine (no SQLite, no HTTP).

The engine turns one day's planning inputs — interview requests, person shifts
and directional inter-area travel times — into an executable itinerary.

Rules encoded here (mirroring the task statement):

* Interview start times lie on a 15-minute grid and the whole interview must
  fall inside the household's availability window and every attending
  person's shift.
* Every interview needs one interviewer; when the household requires an
  interpreter, one interpreter whose shift serves the requested language
  must be present for the whole interview.  The two roles are never the same
  person.
* Each person's sequence must leave room for the drive from the shift's
  start area to the first visit, between consecutive visits, and from the
  last visit back to the shift's end area.  Travel inside one area is zero;
  a direction without a registered travel time is unusable.
* Optimization is lexicographic: first maximize the number of *confirmed*
  requests kept at their original (locked) start time, then maximize the
  total number of requests staffed.  Among equally good plans the
  deterministic search order picks one — any equally good plan is acceptable
  per the rules.

The search is an exact branch-and-bound DFS with MRV variable ordering and a
dominance memo, capped by a node budget so a request cannot hang forever.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

GRID_MINUTES = 15
DEFAULT_NODE_LIMIT = 300_000


class SchedulingTooComplex(Exception):
    """Raised when the search exceeds its node budget."""


# --------------------------------------------------------------------------- inputs
@dataclass(frozen=True)
class Request:
    id: str
    respondent_id: str
    area: str
    avail_from: int            # minutes since midnight
    avail_to: int
    duration: int              # positive integer minutes
    language: Optional[str]    # None => no interpreter required
    confirmed: bool = False
    locked_start: Optional[int] = None  # present iff confirmed
    order_index: int = 0       # stable registration order for tie-breaks


@dataclass(frozen=True)
class Shift:
    person_id: str
    role: str                  # 'interviewer' | 'interpreter'
    shift_from: int
    shift_to: int
    start_area: str
    end_area: str
    languages: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Assignment:
    request_id: str
    start: int
    end: int
    interviewer_id: str
    interpreter_id: Optional[str]


@dataclass
class Plan:
    assignments: dict[str, Assignment]
    person_orders: dict[str, list[Assignment]]
    unstaffed_confirmed: list[str]
    unscheduled_pending: list[str]
    nodes_explored: int
    confirmed_ids: set[str] = field(default_factory=set)

    def summary(self) -> dict:
        served_confirmed = sum(
            1 for rid in self.assignments if rid in self.confirmed_ids)
        served_pending = len(self.assignments) - served_confirmed
        return {
            "served_confirmed": served_confirmed,
            "served_pending": served_pending,
            "served_total": len(self.assignments),
            "unstaffed_confirmed": len(self.unstaffed_confirmed),
            "unscheduled_pending": len(self.unscheduled_pending),
            "nodes_explored": self.nodes_explored,
        }


class TravelIndex:
    """Directional travel times.  Same-area travel is always zero."""

    def __init__(self, legs: dict[tuple[str, str], int]):
        self._legs = dict(legs)

    def trip(self, from_area: str, to_area: str) -> Optional[int]:
        if from_area == to_area:
            return 0
        return self._legs.get((from_area, to_area))


# --------------------------------------------------------------------------- search
@dataclass
class _PersonState:
    person_id: str
    shift: Shift
    last_area: str
    last_end: int
    events: list[Assignment] = field(default_factory=list)

    def clone(self) -> "_PersonState":
        return _PersonState(self.person_id, self.shift, self.last_area,
                           self.last_end, list(self.events))


@dataclass
class _Option:
    request_id: str
    start: int
    interviewer_id: str
    interpreter_id: Optional[str]


def _grid_starts(r: Request) -> list[int]:
    if r.confirmed:
        if r.locked_start is None or r.locked_start % GRID_MINUTES != 0:
            return []
        return [r.locked_start]
    first = r.avail_from
    if first % GRID_MINUTES != 0:
        first += GRID_MINUTES - (first % GRID_MINUTES)
    return list(range(first, r.avail_to - r.duration + 1, GRID_MINUTES))


def _person_can_attend(state: _PersonState, travel: TravelIndex,
                       r: Request, start: int) -> bool:
    leg = travel.trip(state.last_area, r.area)
    if leg is None:
        return False
    if start < state.last_end + leg:
        return False
    return start + r.duration <= state.shift.shift_to


def _eligible_interpreters(r: Request, shifts: list[Shift]) -> list[Shift]:
    if r.language is None:
        return []
    return [s for s in shifts
            if s.role == "interpreter" and r.language in s.languages]


def _options_for(r: Request, states: dict[str, _PersonState],
                 interviewers: list[Shift], interpreters: list[Shift],
                 travel: TravelIndex) -> list[_Option]:
    """All feasible (start, team) options for one request right now."""
    options: list[_Option] = []
    eligible_ip = _eligible_interpreters(r, interpreters)
    if r.language is not None and not eligible_ip:
        return options
    ip_choices: list[Optional[str]] = [None] if r.language is None else [
        s.person_id for s in eligible_ip]
    for start in _grid_starts(r):
        if start < r.avail_from or start + r.duration > r.avail_to:
            continue
        for iv in interviewers:
            iv_state = states[iv.person_id]
            if not _person_can_attend(iv_state, travel, r, start):
                continue
            for ip_id in ip_choices:
                if ip_id is not None:
                    if ip_id == iv.person_id:
                        continue
                    if not _person_can_attend(states[ip_id], travel, r, start):
                        continue
                options.append(_Option(r.id, start, iv.person_id, ip_id))
    # Deterministic ordering: earliest time, then interviewer, interpreter.
    options.sort(key=lambda o: (o.start, o.interviewer_id,
                                o.interpreter_id or ""))
    return options


def _return_legs_ok(states: dict[str, _PersonState],
                    travel: TravelIndex) -> bool:
    # Sorted iteration: never depend on dict insertion/hash order.
    for person_id in sorted(states):
        state = states[person_id]
        if not state.events:
            continue
        back = travel.trip(state.last_area, state.shift.end_area)
        if back is None:
            return False
        if state.last_end + back > state.shift.shift_to:
            return False
    return True


def plan_day(requests: list[Request], shifts: list[Shift],
             travel: TravelIndex, *,
             node_limit: int = DEFAULT_NODE_LIMIT) -> Plan:
    """Exact lexicographic optimization for one survey/day."""
    # Stable ordering by the caller-supplied registration index (falling back
    # to id) so results never depend on random identifier hashing.
    requests = sorted(requests, key=lambda r: (r.order_index, r.id))
    shifts = sorted(shifts, key=lambda s: s.person_id)
    interviewers = [s for s in shifts if s.role == "interviewer"]
    interpreters = [s for s in shifts if s.role == "interpreter"]

    initial_states = {
        s.person_id: _PersonState(s.person_id, s, s.start_area, s.shift_from)
        for s in shifts
    }
    confirmed_ids = {r.id for r in requests if r.confirmed}
    pending_ids = {r.id for r in requests if not r.confirmed}
    by_id = {r.id: r for r in requests}

    best: dict[str, Assignment] = {}
    # Primary objective: (staffed confirmed, staffed total).  The remaining
    # tuple members are deterministic tie-breakers among equally good plans:
    # minimize the sum of start times (compact, early-finishing days) and then
    # prefer lexicographically smaller team assignments.
    best_key: tuple = (0, 0, 0, "")
    nodes = 0

    def _tie_key(chosen_map: dict[str, Assignment]) -> tuple:
        starts = sum(a.start for a in chosen_map.values())
        teams = "|".join(
            f"{rid}:{a.interviewer_id}:{a.interpreter_id or ''}"
            for rid, a in sorted(chosen_map.items()))
        return (-starts, teams)  # negated: smaller total start wins via ">"

    def dfs(decided: frozenset[str], states: dict[str, _PersonState],
            chosen: dict[str, Assignment]) -> None:
        nonlocal best, best_key, nodes
        nodes += 1
        if nodes > node_limit:
            raise SchedulingTooComplex(
                f"planning search exceeded node budget {node_limit}")

        remaining = [r for r in requests if r.id not in decided]
        if not remaining:
            if not _return_legs_ok(states, travel):
                return
            cur_conf = sum(1 for rid in chosen if rid in confirmed_ids)
            cur_total = len(chosen)
            cur_key = (cur_conf, cur_total, *_tie_key(chosen))
            if cur_key > best_key:
                best_key = cur_key
                best = dict(chosen)
            return

        cur_conf = sum(1 for rid in chosen if rid in confirmed_ids)
        cur_total = len(chosen)
        rem_conf = sum(1 for r in remaining if r.confirmed)
        rem_total = len(remaining)
        # Even serving every remaining request cannot beat the incumbent's
        # primary counts; the count objective dominates the compactness
        # tie-breaks, so this branch is hopeless.
        if (cur_conf + rem_conf, cur_total + rem_total) < best_key[:2]:
            return

        # MRV: branch on the request with the fewest feasible options now;
        # ties prefer confirmed requests, then stable request id order.
        scored: list[tuple[int, int, int, str, list[_Option]]] = []
        for r in remaining:
            opts = _options_for(r, states, interviewers, interpreters, travel)
            scored.append((len(opts), 0 if r.confirmed else 1,
                           r.order_index, r.id, opts))
        scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        _, _, _, rid, options = scored[0]
        r = by_id[rid]

        # Serve branches first (earliest deterministic option first).
        for opt in options:
            new_states = {pid: st.clone() for pid, st in states.items()}
            end = opt.start + r.duration
            assignment = Assignment(rid, opt.start, end,
                                    opt.interviewer_id, opt.interpreter_id)
            iv_st = new_states[opt.interviewer_id]
            iv_st.last_area = r.area
            iv_st.last_end = end
            iv_st.events.append(assignment)
            if opt.interpreter_id is not None:
                ip_st = new_states[opt.interpreter_id]
                ip_st.last_area = r.area
                ip_st.last_end = end
                ip_st.events.append(assignment)
            chosen[rid] = assignment
            dfs(decided | {rid}, new_states, chosen)
            del chosen[rid]

        # Skip branch: confirmed skips become "unstaffed confirmed", pending
        # skips become "unscheduled pending".
        dfs(decided | {rid}, states, chosen)

    dfs(frozenset(), initial_states, {})

    person_orders: dict[str, list[Assignment]] = {
        s.person_id: [] for s in shifts}
    for assignment in best.values():
        person_orders[assignment.interviewer_id].append(assignment)
        if assignment.interpreter_id is not None:
            person_orders[assignment.interpreter_id].append(assignment)
    for events in person_orders.values():
        events.sort(key=lambda a: (a.start, a.request_id))

    order_by_id = {r.id: r.order_index for r in requests}
    unstaffed_confirmed = sorted(confirmed_ids - set(best),
                                 key=lambda rid: (order_by_id[rid], rid))
    unscheduled_pending = sorted(pending_ids - set(best),
                                 key=lambda rid: (order_by_id[rid], rid))
    plan = Plan(best, person_orders, unstaffed_confirmed,
                unscheduled_pending, nodes, set(confirmed_ids))
    return plan


def missing_roles(r: Request, shifts: list[Shift],
                  travel: TravelIndex) -> list[str]:
    """Roles with *no shift at all* that could independently cover this visit.

    Each shift is evaluated on its own (could this person reach this
    household for the whole interview and still get back to their shift end
    area).  An empty list therefore does **not** promise the visit can be
    staffed globally: enough shifts may exist individually but be contested
    by other confirmed visits at the same time.  The scheduling layer
    distinguishes that "resource contention" case from a genuinely missing
    role by comparing this result with the optimized plan.
    """
    if r.locked_start is None:
        return ["interviewer"] + (["interpreter"] if r.language else [])

    def shift_covers(s: Shift) -> bool:
        out = travel.trip(s.start_area, r.area)
        back = travel.trip(r.area, s.end_area)
        if out is None or back is None:
            return False
        start = r.locked_start
        end = start + r.duration  # type: ignore[operator]
        if start < s.shift_from + out:
            return False
        if end > s.shift_to or end + back > s.shift_to:
            return False
        return True

    missing: list[str] = []
    if not any(s.role == "interviewer" and shift_covers(s)
               for s in shifts):
        missing.append("interviewer")
    if r.language is not None and not any(
            s.role == "interpreter" and r.language in s.languages
            and shift_covers(s) for s in shifts):
        missing.append("interpreter")
    return missing


def plan_confirmed_only(requests: list[Request], shifts: list[Shift],
                        travel: TravelIndex, *,
                        node_limit: int = DEFAULT_NODE_LIMIT) -> Plan:
    """Plan only the confirmed requests at their locked times.

    Used to explain *why* a confirmed appointment is unstaffed: run on the
    confirmed pool alone, a request that still cannot be placed is blocked by
    the current shifts/travel themselves; if it is placeable here but missing
    from the full plan, pending requests are not the cause either (confirmed
    take priority), so the cause is contention with other confirmed visits.
    """
    confirmed = [r for r in requests if r.confirmed]
    return plan_day(confirmed, shifts, travel, node_limit=node_limit)
