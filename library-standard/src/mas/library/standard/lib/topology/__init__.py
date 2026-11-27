#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""A topology: which agents may reach which, as an object with a small API.

A manifest names a shape (``spec.topology: {kind: star, params: {hub: boss}}``) instead of listing every
channel. A ``topology`` plugin expands the shape into a list of channels, checks its own parameters, says
what it guarantees, and, optionally, rewrites the channels when the run changes (a member failed, a leader
was elected). Every method is a pure function of its arguments: no I/O, no clock, no global state. A random
shape takes its seed as a parameter.

Two kinds of channel exist. A ``link`` joins two agents, one way (``directed``) or both ways. A ``group`` is one
channel shared by its members: any member reaches every other. Every channel is bounded: it names its members.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from mas.library.standard.lib.net import NetReading

TOPOLOGY_TYPE = "topology"

LINK = "link"
GROUP = "group"


class TopologyError(ValueError):
    """The parameters of a topology do not fit its roster."""


@dataclass(frozen=True)
class Channel:
    """A set of agents that can reach each other.

    ``link``: ``members`` is ``(a, b)``; ``directed`` means a reaches b only. ``group``: ``members`` are all the
    agents on the shared channel, any to any.
    """

    members: tuple[str, ...]
    kind: str = LINK
    directed: bool = False

    def __post_init__(self) -> None:
        if self.kind == LINK and len(self.members) != 2:
            raise TopologyError(f"a link joins two agents, got {list(self.members)}")
        if self.kind == GROUP and len(self.members) < 2:
            raise TopologyError("a group channel needs at least two members")
        if self.kind not in (LINK, GROUP):
            raise TopologyError(f"unknown channel kind {self.kind!r}")
        if len(set(self.members)) != len(self.members):
            raise TopologyError(f"a channel names an agent twice: {list(self.members)}")
        if self.kind == GROUP and self.directed:
            raise TopologyError("a group channel is not directed")

    @property
    def id(self) -> str:
        arrow = "->" if self.directed else "<->" if self.kind == LINK else "~"
        return arrow.join(self.members) if self.kind == LINK else f"{arrow}{'+'.join(self.members)}"

    def reaches(self) -> list[tuple[str, str]]:
        """The ordered pairs ``(from, to)`` this channel lets through, in a fixed order."""
        if self.kind == GROUP:
            return [(a, b) for a in self.members for b in self.members if a != b]
        a, b = self.members
        return [(a, b)] if self.directed else [(a, b), (b, a)]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "members": list(self.members)}
        if self.directed:
            out["directed"] = True
        return out


@dataclass(frozen=True)
class Delta:
    """One change to the channel list: ``add`` or ``remove`` a channel."""

    op: str
    channel: Channel

    def __post_init__(self) -> None:
        if self.op not in ("add", "remove"):
            raise TopologyError(f"unknown delta op {self.op!r}")


def peers_of(channels: Sequence[Channel]) -> dict[str, list[str]]:
    """For each agent that can send, the agents it reaches, in first-seen order."""
    out: dict[str, list[str]] = {}
    for channel in channels:
        for a, b in channel.reaches():
            targets = out.setdefault(a, [])
            if b not in targets:
                targets.append(b)
    return out


def _neighbours(agents: Sequence[str], channels: Sequence[Channel]) -> dict[str, set[str]]:
    """The undirected graph under the channels (a one-way link counts as an edge)."""
    graph: dict[str, set[str]] = {a: set() for a in agents}
    for channel in channels:
        for a, b in channel.reaches():
            graph[a].add(b)
            graph[b].add(a)
    return graph


def _components(graph: Mapping[str, set[str]], skip: str | None = None) -> int:
    seen: set[str] = set()
    count = 0
    for start in graph:
        if start == skip or start in seen:
            continue
        count += 1
        queue = deque([start])
        seen.add(start)
        while queue:
            for nxt in graph[queue.popleft()]:
                if nxt != skip and nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
    return count


def _eccentricity(graph: Mapping[str, set[str]], start: str) -> int:
    dist = {start: 0}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for nxt in graph[node]:
            if nxt not in dist:
                dist[nxt] = dist[node] + 1
                queue.append(nxt)
    return max(dist.values())


def properties_of(agents: Sequence[str], channels: Sequence[Channel]) -> dict[str, Any]:
    """What a set of channels guarantees, read off the graph under it.

    ``connected``: one piece, one-way links counted as edges. ``diameter``: the longest shortest path, ``None``
    when not connected. ``max_degree``: the most neighbours any agent has. ``channel_count``: the channels
    listed (a shared channel counts once). ``cut_agents``: how many agents, removed alone, split the rest in
    two (0 means no single failure partitions the group). ``acyclic``: no cycle in the graph under the channels,
    one-way links counted as edges (a shared channel of three or more agents is a cycle).
    """
    graph = _neighbours(agents, channels)
    connected = _components(graph) <= 1
    cut = 0
    if len(agents) > 2:
        base = _components(graph)
        cut = sum(1 for a in agents if _components(graph, skip=a) > base)
    edges = sum(len(n) for n in graph.values()) // 2
    return {
        "connected": connected,
        "acyclic": edges == len(agents) - _components(graph),
        "diameter": max((_eccentricity(graph, a) for a in agents), default=0) if connected else None,
        "max_degree": max((len(n) for n in graph.values()), default=0),
        "channel_count": len(channels),
        "cut_agents": cut,
    }


def apply_deltas(channels: Sequence[Channel], deltas: Sequence[Delta]) -> list[Channel]:
    """The channel list after ``deltas``. Removing a channel that is not there is an error."""
    out = list(channels)
    for delta in deltas:
        if delta.op == "add":
            if delta.channel not in out:
                out.append(delta.channel)
        elif delta.channel in out:
            out.remove(delta.channel)
        else:
            raise TopologyError(f"cannot remove {delta.channel.id}: no such channel")
    return out


@dataclass
class Topology:
    """The contract a ``topology`` plugin implements. Subclass, set ``kind`` and override ``channels``.

    ``expand``, ``validate``, ``groups``, ``entry``, ``properties`` and ``reconfigure`` are pure. ``params`` is
    the ``params`` mapping of the manifest; an unknown key is an error, so a typo cannot pass silently.
    """

    kind: ClassVar[str] = ""
    #: The parameter names the shape reads.
    allowed: ClassVar[frozenset[str]] = frozenset()
    #: Optional: how the shape reads as a net (see ``mas.library.standard.lib.net``). Ours declare it, yours may.
    net: ClassVar[NetReading | None] = None

    def channels(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[Channel]:
        raise NotImplementedError

    # -- contract ---------------------------------------------------------------------------------------------

    def check(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        """Errors specific to this shape. Override; the base class checks the roster and the key names."""
        return []

    def validate(self, agents: Sequence[str], params: Mapping[str, Any]) -> list[str]:
        """Every error that stops ``expand`` from producing a valid list. Empty when the parameters fit."""
        errors: list[str] = []
        if len(set(agents)) != len(agents):
            errors.append("the roster names an agent twice")
        unknown = sorted(set(params) - self.allowed)
        if unknown:
            errors.append(
                f"unknown parameter(s) {unknown} for topology {self.kind!r} (allowed: {sorted(self.allowed)})"
            )
        return errors or self.check(agents, params)

    def expand(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> list[Channel]:
        """The channels of this shape over ``agents``, in a fixed order."""
        params = params or {}
        errors = self.validate(agents, params)
        if errors:
            raise TopologyError("; ".join(errors))
        return self.channels(list(agents), params)

    def groups(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
        """Named groups the shape publishes (``hub``, ``leaves``, ``level-2``). Default: none."""
        return {}

    def entry(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> str | None:
        """The agent that should receive the user request when the manifest names none. Default: no opinion."""
        return None

    def properties(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return properties_of(agents, self.expand(agents, params))

    def invariants(self, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """The guarantees this shape declares for these parameters; the conformance suite checks each.

        Keys are property names (``connected``, ``acyclic``, ``max_degree``, ``cut_agents``, ``channel_count``,
        ``diameter``)
        with the value ``properties`` must show, plus ``max_degree_at_most``: a bound. Default: none.
        """
        return {}

    def reconfigure(
        self,
        agents: Sequence[str],
        params: Mapping[str, Any],
        current: Sequence[Channel],
        event: Mapping[str, Any],
    ) -> list[Delta]:
        """Changes to ``current`` for ``event``, or none. Events: ``{"type": "member_failed", "agent": id}``.

        Default: a failed member loses every channel that touches it (a group channel loses the member and is
        replaced by the group without it). A shape with a better answer overrides this.
        """
        if event.get("type") != "member_failed":
            return []
        gone = str(event.get("agent") or "")
        deltas: list[Delta] = []
        for channel in current:
            if gone not in channel.members:
                continue
            deltas.append(Delta("remove", channel))
            rest = tuple(m for m in channel.members if m != gone)
            if channel.kind == GROUP and len(rest) >= 2:
                deltas.append(Delta("add", Channel(rest, GROUP)))
        return deltas


@dataclass
class Plan:
    """What ``mas-ctl`` takes from a topology: channels, groups, the peers each agent gets, a default entry."""

    channels: list[Channel] = field(default_factory=list)
    groups: dict[str, list[str]] = field(default_factory=dict)
    peers: dict[str, list[str]] = field(default_factory=dict)
    entry: str | None = None


def plan_for(shape: Topology, agents: Sequence[str], params: Mapping[str, Any] | None = None) -> Plan:
    channels = shape.expand(agents, params)
    return Plan(
        channels=channels,
        groups=shape.groups(agents, params),
        peers=peers_of(channels),
        entry=shape.entry(agents, params),
    )
