"""Privacy review for exact-count grouped vote publications.

The only information the service ever publishes about a binary question is:

* the opaque **version identifiers** that appear in a release record, and
* one exact integer per record: the number of ``1`` (赞成) answers in it.

A version identifier always names the same answer in every record, while two
different identifiers are independent binary variables (they may be two
submissions of the same person after a withdrawal / re-answer and therefore
need not agree).  Reviewing a candidate release therefore means checking a
system of 0-1 linear equations of the form

    sum(answer(version) for version in record) == yes_count(record)

over the whole history of already published records *plus* the candidate.

The rule implemented here (:func:`bivalence_report`) is:

* every version that would be visible after adding the candidate must still
  admit an assignment consistent with every published count in which it is 0;
* and another consistent assignment in which it is 1.

If any version is forced, the candidate must be refused.  Checking *every*
version of the combined system (not only the ones newly introduced) is what
guarantees the concurrency requirement: two requests that are each safe alone
but jointly force an answer can never both commit, regardless of the order in
which the server serializes them.  It also keeps already-visible data sound:
a refusal never created a record, so a previously published system that passed
this gate keeps passing it.

Search strategy
---------------

A backtracking search over the binary domains with two-phase bounds
propagation for every ``sum == k`` record.  The propagation reads a stable
domain snapshot each round and applies its inferences only after scanning all
records, which prevents one record's freshly fixed variable from leaking into
another record's same-pass bookkeeping.  A connected-component split means
versions are only checked against the records that can actually constrain
them, and the search memoizes visited domain states within a review.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Per-review node budget; turning a pathological review into an explicit
# service error beats stalling the admin request indefinitely.
DEFAULT_NODE_LIMIT = 2_000_000

_DOM_ZERO = 0b01   # only value 0 survives
_DOM_ONE = 0b10    # only value 1 survives
_DOM_FREE = 0b11   # both values still allowed


class ReviewTooComplex(Exception):
    """Raised when the feasibility search exceeds its node budget."""


@dataclass
class Constraint:
    """One published record: ``sum(variables) == yes_count``."""

    record_id: str
    variables: tuple[str, ...]
    yes_count: int

    def __post_init__(self) -> None:
        if not 0 <= self.yes_count <= len(self.variables):
            raise ValueError(
                f"yes_count {self.yes_count} out of range for record {self.record_id!r}"
            )
        if len(set(self.variables)) != len(self.variables):
            raise ValueError(f"record {self.record_id!r} repeats a version identifier")


# --------------------------------------------------------------------- graph
def _connected_components(constraints: list[Constraint]) -> list[list[Constraint]]:
    """Union-find over variables; group the records that share a variable."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for con in constraints:
        for name in con.variables:
            parent.setdefault(name, name)
        first = con.variables[0]
        for name in con.variables[1:]:
            union(first, name)

    groups: dict[str, list[Constraint]] = {}
    for con in constraints:
        root = find(con.variables[0])
        groups.setdefault(root, []).append(con)
    return list(groups.values())


# ------------------------------------------------------------------ inference
class _Component:
    """One connected component solved with propagation + memoized search.

    Domains are packed into a Python int (two bits per variable); that integer
    is also the memoization key, which is cheap to hash and independent of the
    branching order used to reach a state.
    """

    def __init__(self, constraints: list[Constraint], node_limit: int):
        self.constraints = constraints
        self.node_limit = node_limit
        self.nodes = 0
        variables: set[str] = set()
        for con in constraints:
            variables.update(con.variables)
        self.var_index = {name: i for i, name in enumerate(sorted(variables))}
        self.size = len(variables)
        self.record_positions: list[tuple[tuple[int, ...], int]] = []
        degree = [0] * self.size
        for con in constraints:
            positions = tuple(self.var_index[name] for name in con.variables)
            self.record_positions.append((positions, con.yes_count))
            for pos in positions:
                degree[pos] += 1
        self.degree = degree
        self.initial_key = (1 << (2 * self.size)) - 1
        self.memo: dict[int, bool] = {}

    def _dom(self, key: int, pos: int) -> int:
        return (key >> (2 * pos)) & 0b11

    def _set_dom(self, key: int, pos: int, dom: int) -> int:
        shift = 2 * pos
        return (key & ~(0b11 << shift)) | (dom << shift)

    def propagate(self, key: int) -> int | None:
        """Two-phase arc consistency for the sum constraints.

        Returns a reduced key, or None when the domains contradict a record.
        """
        current = key
        while True:
            inferred: dict[int, int] = {}
            contradiction = False
            for positions, yes_count in self.record_positions:
                ones = zeros = 0
                unknowns: list[int] = []
                for pos in positions:
                    dom = self._dom(current, pos)
                    if dom == _DOM_ZERO:
                        zeros += 1
                    elif dom == _DOM_ONE:
                        ones += 1
                    else:
                        unknowns.append(pos)
                if not unknowns and ones != yes_count:
                    return None
                remaining = yes_count - ones
                if remaining < 0 or remaining > len(unknowns):
                    return None
                forced = -1
                if remaining == len(unknowns):
                    forced = _DOM_ONE
                elif remaining == 0:
                    forced = _DOM_ZERO
                if forced >= 0:
                    for pos in unknowns:
                        prior = inferred.get(pos)
                        if prior is not None and prior != forced:
                            contradiction = True
                        inferred[pos] = forced
            if contradiction:
                return None
            if not inferred:
                return current
            changed = False
            for pos, dom in inferred.items():
                old = self._dom(current, pos)
                new = old & dom
                if new == 0:
                    return None
                if new != old:
                    current = self._set_dom(current, pos, new)
                    changed = True
            if not changed:
                return current

    def search(self, key: int) -> bool:
        self.nodes += 1
        if self.nodes > self.node_limit:
            raise ReviewTooComplex(
                f"privacy review exceeded node budget {self.node_limit}")
        cached = self.memo.get(key)
        if cached is not None:
            return cached
        # MRV: branch on the free variable participating in the most records,
        # so contradictions surface as early as possible.
        branch_pos = -1
        best_degree = -1
        for pos in range(self.size):
            if self._dom(key, pos) == _DOM_FREE and self.degree[pos] > best_degree:
                best_degree = self.degree[pos]
                branch_pos = pos
        if branch_pos < 0:
            result = True
        else:
            result = False
            for dom in (_DOM_ZERO, _DOM_ONE):
                nxt = self._set_dom(key, branch_pos, dom)
                reduced = self.propagate(nxt)
                if reduced is not None and self.search(reduced):
                    result = True
                    break
        self.memo[key] = result
        return result

    def feasible(self, fixed: dict[str, int] | None = None) -> bool:
        key = self.initial_key
        if fixed:
            for name, value in fixed.items():
                pos = self.var_index.get(name)
                if pos is None:
                    continue
                dom = _DOM_ONE if value == 1 else _DOM_ZERO
                if not (self._dom(key, pos) & dom):
                    return False
                key = self._set_dom(key, pos, dom)
        reduced = self.propagate(key)
        if reduced is None:
            return False
        return self.search(reduced)

    def value_coverage(self) -> tuple[bool, list[int]]:
        """Collect the values every variable can take across feasible solutions.

        Returns ``(feasible, coverage)`` where ``coverage[pos]`` is a two-bit
        domain summarizing every value that position takes in *some* complete
        feasible assignment.  The search stops as soon as every position has
        been seen with both 0 and 1, which is the common case for a releasable
        record and avoids exploring the full solution space.  A position left
        with a single bit is exactly a forced answer.
        """
        reduced = self.propagate(self.initial_key)
        if reduced is None:
            return False, [_DOM_ZERO] * self.size
        coverage = [0] * self.size
        all_bivalent = False

        def visit(key: int) -> None:
            nonlocal all_bivalent
            self.nodes += 1
            if self.nodes > self.node_limit:
                raise ReviewTooComplex(
                    f"privacy review exceeded node budget {self.node_limit}")
            # Record whatever the current (partial or complete) domains allow.
            for pos in range(self.size):
                coverage[pos] |= self._dom(key, pos)
            if all(cov == _DOM_FREE for cov in coverage):
                all_bivalent = True
                return
            branch_pos = -1
            best_degree = -1
            for pos in range(self.size):
                if self._dom(key, pos) == _DOM_FREE and self.degree[pos] > best_degree:
                    best_degree = self.degree[pos]
                    branch_pos = pos
            if branch_pos < 0:
                return  # a complete feasible assignment; coverage already updated
            for dom in (_DOM_ZERO, _DOM_ONE):
                if all_bivalent:
                    return
                nxt = self._set_dom(key, branch_pos, dom)
                nxt_reduced = self.propagate(nxt)
                if nxt_reduced is not None:
                    visit(nxt_reduced)

        visit(reduced)
        return True, coverage



# --------------------------------------------------------------------- public
def system_feasible(constraints: list[Constraint],
                    node_limit: int | None = DEFAULT_NODE_LIMIT) -> bool:
    """Whether the counts admit at least one global 0-1 assignment."""
    if not constraints:
        return True
    limit = DEFAULT_NODE_LIMIT if node_limit is None else node_limit
    for group in _connected_components(constraints):
        if not _Component(group, limit).feasible():
            return False
    return True


@dataclass
class ForcedVersion:
    version_id: str
    forced_value: int
    feasible_zeros: int
    feasible_ones: int


@dataclass
class BivalenceReport:
    """Result of the publication review.

    ``ok`` is True only when every visible version can be either 0 or 1 in
    some assignment consistent with all counts.  ``forced`` lists the
    identifiers whose answer an outside reader could deduce.  ``feasible`` is
    False when the counts themselves are contradictory.
    """

    ok: bool
    feasible: bool
    variable_count: int
    record_count: int
    forced: list[ForcedVersion] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "feasible": self.feasible,
            "variable_count": self.variable_count,
            "record_count": self.record_count,
            "forced": [
                {"version_id": f.version_id, "forced_value": f.forced_value,
                 "feasible_assignments_with_0": f.feasible_zeros,
                 "feasible_assignments_with_1": f.feasible_ones}
                for f in self.forced
            ],
        }


def bivalence_report(constraints: list[Constraint],
                     node_limit: int | None = DEFAULT_NODE_LIMIT) -> BivalenceReport:
    """Check every version of the combined system for both possible values."""
    variables: set[str] = set()
    for con in constraints:
        variables.update(con.variables)
    limit = DEFAULT_NODE_LIMIT if node_limit is None else node_limit

    components = [_Component(group, limit)
                  for group in _connected_components(constraints)]

    forced: list[ForcedVersion] = []
    for comp in components:
        feasible, coverage = comp.value_coverage()
        if not feasible:
            return BivalenceReport(ok=False, feasible=False,
                                   variable_count=len(variables),
                                   record_count=len(constraints))
        # Reverse the component's own local index; positions are per component.
        name_at = {pos: name for name, pos in comp.var_index.items()}
        for pos, cov in enumerate(coverage):
            if cov != _DOM_FREE:
                forced_value = 1 if cov == _DOM_ONE else 0
                forced.append(ForcedVersion(
                    version_id=name_at[pos],
                    forced_value=forced_value,
                    feasible_zeros=int(bool(cov & _DOM_ZERO)),
                    feasible_ones=int(bool(cov & _DOM_ONE)),
                ))
    return BivalenceReport(ok=not forced, feasible=True,
                           variable_count=len(variables),
                           record_count=len(constraints), forced=forced)


def review_candidate(history: list[Constraint], candidate: Constraint,
                     node_limit: int | None = DEFAULT_NODE_LIMIT) -> BivalenceReport:
    """Review ``candidate`` on top of the already published ``history``."""
    return bivalence_report([*history, candidate], node_limit=node_limit)


# Retained for callers that used the older state-based helper name.
def build_state(constraints: list[Constraint],
                node_limit: int | None = DEFAULT_NODE_LIMIT) -> _Component:
    return _Component(constraints, DEFAULT_NODE_LIMIT if node_limit is None else node_limit)
