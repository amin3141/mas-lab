#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""Built-in topologies: pairs, full mesh, star, ring, tree, shared channel, pipeline, partitioned, small world, custom.

Agents are taken in roster order. A shape that needs a named agent (``hub``) reads it from ``params``; without
one it uses the first agent, so the same manifest works at any roster size.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from mas.library.standard.lib.net import NetReading
from mas.library.standard.lib.topology import GROUP, LINK, Channel, Delta, Topology, TopologyError


def _flag(params: Mapping[str, Any], key: str, default: bool) -> bool:
    value = params.get(key, default)
    return value if isinstance(value, bool) else bool(default)


def _hub(agents: Sequence[str], params: Mapping[str, Any]) -> str:
    return str(params.get("hub") or agents[0])


def _int(params: Mapping[str, Any], key: str) -> int | None:
    value = params.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _pairs(params: Mapping[str, Any], key: str) -> list[tuple[str, str]] | None:
    raw = params.get(key)
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(p, list) and len(p) == 2 for p in raw):
        raise TopologyError(f"{key!r} must be a list of [from, to] pairs")
    return [(str(a), str(b)) for a, b in raw]


class P2pPairs(Topology):
    """Agents paired in roster order: (1,2), (3,4), ... Each pair talks both ways and nobody else."""

    kind: ClassVar[str] = "p2p_pairs"
    net: ClassVar[NetReading | None] = NetReading(colour=("sender",))

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        return [f"p2p_pairs needs an even number of agents, got {len(agents)}"] if len(agents) % 2 else []

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        return [Channel((agents[i], agents[i + 1])) for i in range(0, len(agents) - 1, 2)]

    def groups(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
        return {f"pair-{i // 2 + 1}": list(agents[i : i + 2]) for i in range(0, len(agents) - 1, 2)}

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"max_degree": 1, "channel_count": len(agents) // 2}


class FullMesh(Topology):
    """Every agent reaches every other, one channel per pair (n agents: n(n-1)/2 channels)."""

    kind: ClassVar[str] = "full_mesh"
    net: ClassVar[NetReading | None] = NetReading(colour=("sender",))

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        return [Channel((a, b)) for i, a in enumerate(agents) for b in agents[i + 1 :]]

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        n = len(agents)
        return {"connected": True, "max_degree": n - 1, "channel_count": n * (n - 1) // 2, "diameter": min(n - 1, 1)}


class Star(Topology):
    """One hub and the other agents as leaves. The hub reaches the leaves; ``directed: false`` lets leaves answer."""

    kind: ClassVar[str] = "star"
    net: ClassVar[NetReading | None] = NetReading(
        colour=("sender",), choice=("the hub picks the leaf a send reaches (delivery)",)
    )
    allowed: ClassVar[frozenset[str]] = frozenset({"hub", "directed"})

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        hub = params.get("hub")
        return [f"hub {hub!r} is not in the roster"] if hub and hub not in agents else []

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        hub = _hub(agents, params)
        directed = _flag(params, "directed", True)
        return [Channel((hub, a), directed=directed) for a in agents if a != hub]

    def groups(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
        hub = _hub(agents, params or {})
        leaves = [a for a in agents if a != hub]
        return {"hub": [hub], **({"leaves": leaves} if leaves else {})}

    def entry(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> str | None:
        return _hub(agents, params or {})

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        n = len(agents)
        return {
            "connected": True,
            "acyclic": True,
            "channel_count": n - 1,
            "diameter": 0 if n == 1 else min(2, n - 1) if n > 2 else 1,
        }

    def reconfigure(
        self,
        agents: Sequence[str],
        params: Mapping[str, Any],
        current: Sequence[Channel],
        event: Mapping[str, Any],
    ) -> list[Delta]:
        """A leader election moves the hub: the old star goes, the star around the new leader comes."""
        if event.get("type") != "leader_elected":
            return super().reconfigure(agents, params, current, event)
        leader = str(event.get("agent") or "")
        alive = [a for a in agents if a == leader or any(a in c.members for c in current)]
        if leader not in alive:
            return []
        directed = _flag(params, "directed", True)
        new = [Channel((leader, a), directed=directed) for a in alive if a != leader]
        return [Delta("remove", c) for c in current if c not in new] + [
            Delta("add", c) for c in new if c not in current
        ]


class Ring(Topology):
    """Each agent joined to the next, the last to the first.

    A ring is symmetric by default: every agent reaches both neighbours. ``directed: true`` makes it a one-way
    loop: each agent reaches only the next. Two agents make one channel (two one-way channels when directed),
    one agent none.
    """

    kind: ClassVar[str] = "ring"
    net: ClassVar[NetReading | None] = NetReading(
        colour=("sender",), arcs=("inhibitor: a failed member's channels are removed",)
    )
    allowed: ClassVar[frozenset[str]] = frozenset({"directed"})

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        n = len(agents)
        if n < 2:
            return []
        directed = _flag(params, "directed", False)
        if directed:
            return [Channel((agents[i], agents[(i + 1) % n]), directed=True) for i in range(n)]
        if n == 2:
            return [Channel((agents[0], agents[1]))]
        return [Channel((agents[i], agents[(i + 1) % n])) for i in range(n)]

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        n = len(agents)
        if _flag(params or {}, "directed", False):
            return {"connected": True, "channel_count": n if n > 1 else 0}
        return {"connected": True, "max_degree": min(2, max(n - 1, 0)), "diameter": n // 2}

    def reconfigure(
        self,
        agents: Sequence[str],
        params: Mapping[str, Any],
        current: Sequence[Channel],
        event: Mapping[str, Any],
    ) -> list[Delta]:
        """A failed member is cut out and its neighbours are joined, so the ring closes again."""
        if event.get("type") != "member_failed":
            return []
        gone = str(event.get("agent") or "")
        touching = [c for c in current if gone in c.members]
        deltas = [Delta("remove", c) for c in touching]
        if _flag(params, "directed", False):
            before = [c.members[0] for c in touching if c.members[1] == gone]
            after = [c.members[1] for c in touching if c.members[0] == gone]
            heal = Channel((before[0], after[0]), directed=True) if before and after and before[0] != after[0] else None
        else:
            around = [next(m for m in c.members if m != gone) for c in touching]
            heal = Channel((around[0], around[1])) if len(around) == 2 and around[0] != around[1] else None
            if heal is not None and (heal in current or Channel((around[1], around[0])) in current):
                heal = None
        if heal is not None and heal not in current:
            deltas.append(Delta("add", heal))
        return deltas


class Tree(Topology):
    """A complete tree filled level by level: ``fanout`` children each, the first agent at the root.

    ``levels`` is optional; when given, the roster must be exactly as large as a full tree of that depth.
    Parents reach children; ``directed: false`` lets children answer.
    """

    kind: ClassVar[str] = "tree"
    net: ClassVar[NetReading | None] = NetReading(
        colour=("sender",), choice=("a parent picks the child a send reaches (delivery)",)
    )
    allowed: ClassVar[frozenset[str]] = frozenset({"fanout", "levels", "directed"})

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        fanout, levels = _int(params, "fanout"), _int(params, "levels")
        if fanout is None or fanout < 1:
            return ["tree needs fanout, an integer of at least 1"]
        if levels is not None:
            size = levels if fanout == 1 else (fanout**levels - 1) // (fanout - 1)
            if levels < 1 or size != len(agents):
                return [f"{levels} levels of fanout {fanout} hold {size} agents, the roster has {len(agents)}"]
        return []

    def _level(self, index: int, fanout: int) -> int:
        level = 0
        while index > 0:
            index = (index - 1) // fanout
            level += 1
        return level

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        fanout = int(params["fanout"])
        directed = _flag(params, "directed", True)
        return [Channel((agents[(i - 1) // fanout], agents[i]), directed=directed) for i in range(1, len(agents))]

    def groups(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
        fanout = int((params or {}).get("fanout") or 1)
        out: dict[str, list[str]] = {"root": [agents[0]]}
        levels: dict[int, list[str]] = {}
        for i, agent in enumerate(agents):
            levels.setdefault(self._level(i, fanout), []).append(agent)
        out.update({f"level-{n}": members for n, members in levels.items()})
        parents = {(i - 1) // fanout for i in range(1, len(agents))}
        leaves = [a for i, a in enumerate(agents) if i not in parents]
        if leaves and len(agents) > 1:
            out["leaves"] = leaves
        return out

    def entry(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> str | None:
        return agents[0]

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        fanout = int((params or {}).get("fanout") or 1)
        return {"connected": True, "acyclic": True, "channel_count": len(agents) - 1, "max_degree_at_most": fanout + 1}


class SharedChannel(Topology):
    """One channel all the agents share: whoever speaks, everyone else hears."""

    kind: ClassVar[str] = "shared_channel"
    net: ClassVar[NetReading | None] = NetReading(colour=("sender",), arcs=("read: every member reads each message",))

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        return [Channel(tuple(agents), GROUP)] if len(agents) > 1 else []

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        n = len(agents)
        return {"connected": True, "channel_count": 1 if n > 1 else 0, "diameter": min(1, n - 1)}


class Pipeline(Topology):
    """A path: each agent hands over to the next, in roster order or in ``order``."""

    kind: ClassVar[str] = "pipeline"
    net: ClassVar[NetReading | None] = NetReading(colour=("sender",))
    allowed: ClassVar[frozenset[str]] = frozenset({"order", "directed"})

    def _order(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        order = params.get("order")
        return [str(a) for a in order] if isinstance(order, list) else list(agents)

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        order = params.get("order")
        if order is not None and (not isinstance(order, list) or sorted(map(str, order)) != sorted(agents)):
            return ["order must list every agent of the roster exactly once"]
        return []

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        order = self._order(agents, params)
        directed = _flag(params, "directed", True)
        return [Channel((order[i], order[i + 1]), directed=directed) for i in range(len(order) - 1)]

    def groups(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
        order = self._order(agents, params or {})
        return {"first": [order[0]], "last": [order[-1]]} if len(order) > 1 else {}

    def entry(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> str | None:
        return self._order(agents, params or {})[0]

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        n = len(agents)
        return {
            "connected": True,
            "acyclic": True,
            "channel_count": max(n - 1, 0),
            "max_degree": min(2, max(n - 1, 0)),
            "diameter": n - 1,
        }


class Partitioned(Topology):
    """Disjoint parts, each a full mesh inside and closed to the others. ``parts`` lists the agents of each."""

    kind: ClassVar[str] = "partitioned"
    net: ClassVar[NetReading | None] = NetReading(colour=("sender",), arcs=("inhibitor: no channel across parts",))
    allowed: ClassVar[frozenset[str]] = frozenset({"parts"})

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        parts = params.get("parts")
        if not isinstance(parts, list) or not parts or not all(isinstance(p, list) and p for p in parts):
            return ["partitioned needs parts, a list of non-empty lists of agents"]
        flat = [str(a) for part in parts for a in part]
        if sorted(flat) != sorted(agents):
            return ["parts must name every agent of the roster exactly once"]
        return []

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        out: list[Channel] = []
        for part in params["parts"]:
            members = [str(a) for a in part]
            out.extend(Channel((a, b)) for i, a in enumerate(members) for b in members[i + 1 :])
        return out

    def groups(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
        return {f"part-{i + 1}": [str(a) for a in part] for i, part in enumerate((params or {}).get("parts") or [])}

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        parts = (params or {}).get("parts") or []
        return {"connected": len(parts) == 1}


class SmallWorld(Topology):
    """A ring lattice where each agent knows its ``k`` nearest, each link rewired with probability ``p``.

    ``seed`` makes the draw repeatable: the same roster, ``k``, ``p`` and ``seed`` always give the same channels.
    ``p: 0`` is the plain lattice and is connected; with ``p > 0`` connectedness is not promised.
    """

    kind: ClassVar[str] = "small_world"
    net: ClassVar[NetReading | None] = NetReading(
        colour=("sender",), choice=("nondeterministic rewiring: a seeded draw at run time",)
    )
    allowed: ClassVar[frozenset[str]] = frozenset({"k", "p", "seed"})

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        k, p, seed = params.get("k"), params.get("p", 0), params.get("seed", 0)
        errors: list[str] = []
        if not isinstance(k, int) or isinstance(k, bool) or k < 2 or k % 2:
            errors.append("small_world needs k, an even integer of at least 2")
        elif k >= len(agents):
            errors.append(f"k ({k}) must be smaller than the number of agents ({len(agents)})")
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 <= p <= 1:
            errors.append("p must be a number between 0 and 1")
        if isinstance(seed, bool) or not isinstance(seed, int):
            errors.append("seed must be an integer")
        return errors

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        n, k, p = len(agents), int(params["k"]), float(params.get("p", 0))
        rng = random.Random(int(params.get("seed", 0)))
        edges: list[tuple[int, int]] = [(i, (i + d) % n) for d in range(1, k // 2 + 1) for i in range(n)]
        present = {frozenset(e) for e in edges}
        out: list[tuple[int, int]] = []
        for a, b in edges:
            if rng.random() < p:
                choices = [c for c in range(n) if c != a and frozenset((a, c)) not in present]
                if choices:
                    c = rng.choice(choices)
                    present.discard(frozenset((a, b)))
                    present.add(frozenset((a, c)))
                    b = c
            out.append((a, b))
        return [Channel((agents[a], agents[b])) for a, b in out]

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        k = int(params.get("k") or 0)
        declared: dict[str, Any] = {"channel_count": len(agents) * k // 2}
        if float(params.get("p", 0)) == 0:
            declared["connected"] = True
        return declared


class Custom(Topology):
    """The channels written out: ``links`` is a list of ``[a, b]`` pairs, ``directed`` says whether they are one-way."""

    kind: ClassVar[str] = "custom"
    net: ClassVar[NetReading | None] = NetReading(colour=("sender",))
    allowed: ClassVar[frozenset[str]] = frozenset({"links", "directed"})

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        try:
            links = _pairs(params, "links")
        except TopologyError as exc:
            return [str(exc)]
        if not links:
            return ["custom needs links, a list of [from, to] pairs"]
        known = set(agents)
        errors = [
            f"link {list(pair)} names an agent that is not in the roster" for pair in links if not set(pair) <= known
        ]
        errors += [f"link {list(pair)} joins an agent to itself" for pair in links if pair[0] == pair[1]]
        return errors

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        directed = _flag(params, "directed", False)
        seen: list[Channel] = []
        for pair in _pairs(params, "links") or []:
            channel = Channel(pair, LINK, directed)
            if channel not in seen and (directed or Channel(pair[::-1], LINK, False) not in seen):
                seen.append(channel)
        return seen
