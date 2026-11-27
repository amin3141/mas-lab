#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""Conformance of every installed ``topology`` plugin: determinism, validity, declared guarantees, pure reconfigure."""

from __future__ import annotations

from collections import deque
from itertools import combinations
from typing import Any

import pytest
from mas.library.standard.lib.topology import (
    GROUP,
    Channel,
    Delta,
    Topology,
    TopologyError,
    apply_deltas,
    peers_of,
    properties_of,
)
from mas.runtime.registry import get_registry


def roster(n: int) -> list[str]:
    return [f"a{i}" for i in range(1, n + 1)]


#: One or more (roster, params) cases per installed kind. A new topology plugin must add its own here.
CASES: dict[str, list[tuple[list[str], dict[str, Any]]]] = {
    "p2p_pairs": [(roster(2), {}), (roster(6), {})],
    "full_mesh": [(roster(1), {}), (roster(2), {}), (roster(5), {})],
    "star": [(roster(1), {}), (roster(4), {}), (roster(5), {"hub": "a3", "directed": False})],
    "ring": [
        (roster(1), {}),
        (roster(2), {}),
        (roster(3), {}),
        (roster(6), {}),
        (roster(2), {"directed": True}),
        (roster(5), {"directed": True}),
    ],
    "tree": [
        (roster(1), {"fanout": 2}),
        (roster(7), {"fanout": 2, "levels": 3}),
        (roster(5), {"fanout": 3}),
        (roster(4), {"fanout": 1, "levels": 4, "directed": False}),
    ],
    "shared_channel": [(roster(1), {}), (roster(4), {})],
    "pipeline": [(roster(1), {}), (roster(4), {}), (roster(4), {"order": ["a3", "a1", "a4", "a2"]})],
    "partitioned": [(roster(5), {"parts": [["a1", "a2"], ["a3", "a4", "a5"]]}), (roster(3), {"parts": [roster(3)]})],
    "small_world": [(roster(8), {"k": 4, "p": 0}), (roster(10), {"k": 2, "p": 0.4, "seed": 7})],
    "custom": [
        (roster(4), {"links": [["a1", "a2"], ["a2", "a3"], ["a3", "a4"]]}),
        (roster(3), {"links": [["a1", "a2"]], "directed": True}),
    ],
}

#: A parameter set each kind must refuse.
BAD: dict[str, tuple[list[str], dict[str, Any]]] = {
    "p2p_pairs": (roster(3), {}),
    "full_mesh": (roster(3), {"nonsense": 1}),
    "star": (roster(3), {"hub": "nobody"}),
    "ring": (roster(3), {"hub": "a1"}),
    "tree": (roster(7), {"fanout": 2, "levels": 4}),
    "shared_channel": (roster(3), {"nonsense": 1}),
    "pipeline": (roster(3), {"order": ["a1", "a2"]}),
    "partitioned": (roster(3), {"parts": [["a1"], ["a2"]]}),
    "small_world": (roster(4), {"k": 3}),
    "custom": (roster(3), {"links": [["a1", "ghost"]]}),
}


def shape_of(kind: str) -> Topology:
    info = get_registry().resolve_by_type("topology", kind)
    assert info is not None, f"topology {kind!r} is not registered"
    return info.load_class()()


def all_cases() -> list[Any]:
    return [
        pytest.param(kind, agents, params, id=f"{kind}-{len(agents)}-{i}")
        for kind, cases in CASES.items()
        for i, (agents, params) in enumerate(cases)
    ]


def test_every_installed_topology_has_cases() -> None:
    installed = {entry.urn.rsplit(".", 1)[-1] for entry in get_registry().get_by_category("topology")}
    assert installed == set(CASES) == set(BAD)


@pytest.mark.parametrize(("kind", "agents", "params"), all_cases())
def test_expansion_is_valid_bounded_and_deterministic(kind: str, agents: list[str], params: dict[str, Any]) -> None:
    shape = shape_of(kind)
    assert shape.validate(agents, params) == []
    first = shape.expand(agents, params)
    assert first == shape.expand(list(agents), dict(reversed(list(params.items()))))
    known = set(agents)
    for channel in first:
        assert set(channel.members) <= known and len(channel.members) >= 2
        assert channel.kind == GROUP or len(channel.members) == 2
    assert len(set(first)) == len(first)
    assert all(a != b for ch in first for a, b in ch.reaches())


@pytest.mark.parametrize(("kind", "agents", "params"), all_cases())
def test_declared_guarantees_hold(kind: str, agents: list[str], params: dict[str, Any]) -> None:
    shape = shape_of(kind)
    props = shape.properties(agents, params)
    for key, value in shape.invariants(agents, params).items():
        if key == "max_degree_at_most":
            assert props["max_degree"] <= value
        else:
            assert props[key] == value, f"{kind}: declared {key}={value}, got {props[key]}"


def reference_properties(agents: list[str], channels: list[Channel]) -> dict[str, Any]:
    """The same numbers computed a second, plainer way: all-pairs BFS and removal by recount."""
    edges = {frozenset(pair) for ch in channels for pair in ch.reaches()}

    def adjacent(skip: str | None = None) -> dict[str, set[str]]:
        nodes = [a for a in agents if a != skip]
        graph = {a: set() for a in nodes}
        for edge in edges:
            a, b = tuple(edge)
            if a in graph and b in graph:
                graph[a].add(b)
                graph[b].add(a)
        return graph

    def distances(graph: dict[str, set[str]], start: str) -> dict[str, int]:
        dist, queue = {start: 0}, deque([start])
        while queue:
            node = queue.popleft()
            for nxt in graph[node]:
                if nxt not in dist:
                    dist[nxt] = dist[node] + 1
                    queue.append(nxt)
        return dist

    def pieces(graph: dict[str, set[str]]) -> int:
        left, count = set(graph), 0
        while left:
            count += 1
            left -= set(distances(graph, next(iter(left))))
        return count

    graph = adjacent()
    connected = pieces(graph) <= 1
    diameter = max((max(distances(graph, a).values()) for a in agents), default=0) if connected else None
    base = pieces(graph)
    cut = sum(1 for a in agents if len(agents) > 2 and pieces(adjacent(a)) > base)
    return {
        "connected": connected,
        "acyclic": len(edges) == len(agents) - base,
        "diameter": diameter,
        "max_degree": max((len(n) for n in graph.values()), default=0),
        "channel_count": len(channels),
        "cut_agents": cut,
    }


@pytest.mark.parametrize(("kind", "agents", "params"), all_cases())
def test_properties_match_an_independent_computation(kind: str, agents: list[str], params: dict[str, Any]) -> None:
    channels = shape_of(kind).expand(agents, params)
    assert properties_of(agents, channels) == reference_properties(agents, channels)


@pytest.mark.parametrize(("kind", "agents", "params"), all_cases())
def test_published_groups_are_made_of_agents_and_never_named_like_one(
    kind: str, agents: list[str], params: dict[str, Any]
) -> None:
    groups = shape_of(kind).groups(agents, params)
    for name, members in groups.items():
        assert members and set(members) <= set(agents)
        assert name not in agents


@pytest.mark.parametrize("kind", sorted(BAD))
def test_a_parameter_set_that_does_not_fit_is_refused_with_a_reason(kind: str) -> None:
    agents, params = BAD[kind]
    shape = shape_of(kind)
    assert shape.validate(agents, params)
    with pytest.raises(TopologyError):
        shape.expand(agents, params)


@pytest.mark.parametrize(("kind", "agents", "params"), all_cases())
def test_reconfigure_is_pure_and_a_failed_member_loses_every_channel(
    kind: str, agents: list[str], params: dict[str, Any]
) -> None:
    shape = shape_of(kind)
    current = shape.expand(agents, params)
    gone = agents[-1]
    event = {"type": "member_failed", "agent": gone}
    deltas = shape.reconfigure(agents, params, current, event)
    assert deltas == shape.reconfigure(agents, params, list(current), dict(event))
    after = apply_deltas(current, deltas)
    assert not any(gone in ch.members for ch in after)
    assert shape.reconfigure(agents, params, current, {"type": "unknown_event"}) == []
    assert shape.reconfigure(agents, params, current, {"type": "member_failed", "agent": "nobody"}) == []


def test_small_world_is_repeatable_under_a_seed_and_differs_across_seeds() -> None:
    shape = shape_of("small_world")
    agents = roster(12)
    base = {"k": 4, "p": 0.5}
    assert shape.expand(agents, {**base, "seed": 3}) == shape.expand(agents, {**base, "seed": 3})
    assert shape.expand(agents, {**base, "seed": 3}) != shape.expand(agents, {**base, "seed": 4})
    assert len(shape.expand(agents, {**base, "seed": 3})) == 12 * 4 // 2


def test_a_ring_closes_around_a_failed_member_and_a_star_moves_its_hub() -> None:
    ring, agents = shape_of("ring"), roster(5)
    channels = ring.expand(agents, {})
    healed = apply_deltas(channels, ring.reconfigure(agents, {}, channels, {"type": "member_failed", "agent": "a3"}))
    assert Channel(("a2", "a4")) in healed and properties_of([a for a in agents if a != "a3"], healed)["connected"]

    star = shape_of("star")
    channels = star.expand(agents, {"hub": "a1"})
    moved = apply_deltas(
        channels, star.reconfigure(agents, {"hub": "a1"}, channels, {"type": "leader_elected", "agent": "a4"})
    )
    assert sorted(moved, key=lambda c: c.members) == sorted(star.expand(agents, {"hub": "a4"}), key=lambda c: c.members)


def test_a_group_channel_loses_only_the_failed_member() -> None:
    shape, agents = shape_of("shared_channel"), roster(4)
    channels = shape.expand(agents, {})
    after = apply_deltas(channels, shape.reconfigure(agents, {}, channels, {"type": "member_failed", "agent": "a2"}))
    assert after == [Channel(("a1", "a3", "a4"), GROUP)]


def test_removing_a_channel_that_is_not_there_is_an_error() -> None:
    with pytest.raises(TopologyError):
        apply_deltas([], [Delta("remove", Channel(("a", "b")))])


def test_peers_follow_the_direction_of_a_channel() -> None:
    one_way = [Channel(("hub", "x"), directed=True), Channel(("hub", "y"), directed=True)]
    assert peers_of(one_way) == {"hub": ["x", "y"]}
    assert peers_of([Channel(("p", "q"))]) == {"p": ["q"], "q": ["p"]}
    assert peers_of([Channel(("m", "n", "o"), GROUP)]) == {"m": ["n", "o"], "n": ["m", "o"], "o": ["m", "n"]}


def test_a_channel_is_bounded_and_well_formed() -> None:
    for bad in (("a",), ("a", "a")):
        with pytest.raises(TopologyError):
            Channel(bad)
    with pytest.raises(TopologyError):
        Channel(("a", "b"), GROUP, directed=True)
    assert {frozenset(pair) for pair in combinations(roster(3), 2)} == {
        frozenset(c.members) for c in shape_of("full_mesh").expand(roster(3), {})
    }


def test_a_ring_is_symmetric_unless_directed_and_a_directed_ring_closes_around_a_failure() -> None:
    ring, agents = shape_of("ring"), roster(4)
    both = peers_of(ring.expand(agents, {}))
    assert both["a1"] == ["a2", "a4"] and both["a2"] == ["a1", "a3"]
    loop = ring.expand(agents, {"directed": True})
    assert peers_of(loop) == {"a1": ["a2"], "a2": ["a3"], "a3": ["a4"], "a4": ["a1"]}
    healed = apply_deltas(
        loop, ring.reconfigure(agents, {"directed": True}, loop, {"type": "member_failed", "agent": "a3"})
    )
    assert peers_of(healed) == {"a1": ["a2"], "a2": ["a4"], "a4": ["a1"]}


def test_a_cycle_breaks_the_acyclic_guarantee_of_a_tree() -> None:
    tree, agents = shape_of("tree"), roster(5)
    channels = tree.expand(agents, {"fanout": 2})
    assert properties_of(agents, channels)["acyclic"] is True
    assert properties_of(agents, [*channels, Channel(("a4", "a5"), directed=True)])["acyclic"] is False


def test_a_net_reading_is_optional_and_checked_only_for_shape() -> None:
    from mas.library.standard.lib.net import NetReading, describe, problems

    assert problems(None) == [] and describe(None) == "undeclared"
    assert problems(NetReading(colour=("sender",))) == []
    assert problems(NetReading(colour=("",))) and problems("sender")  # an empty word and a wrong type are named
    assert describe(NetReading(time=("timeout",), arcs=("inhibitor: partition",))) == {
        "time": ["timeout"],
        "arcs": ["inhibitor: partition"],
    }


@pytest.mark.parametrize("kind", sorted(CASES))
def test_our_shapes_declare_a_well_formed_net_reading(kind: str) -> None:
    from mas.library.standard.lib.net import problems

    net = shape_of(kind).net
    assert net is not None and net.used(), f"{kind}: our own shapes declare how they read as a net"
    assert problems(net) == []


def test_a_shape_that_declares_no_net_reading_still_expands() -> None:
    class Quiet(Topology):
        kind = "quiet"

        def channels(self, agents, params):  # type: ignore[no-untyped-def]
            return [Channel((agents[0], agents[1]))]

    assert Quiet.net is None
    assert len(Quiet().expand(["a", "b"], {})) == 1


def test_the_view_hands_collaboration_plugins_a_read_only_picture() -> None:
    from mas.library.standard.lib.topology.view import TopologyView

    star, agents = shape_of("star"), roster(4)
    view = TopologyView(
        tuple(agents), tuple(star.expand(agents, {})), {g: tuple(m) for g, m in star.groups(agents, {}).items()}
    )
    assert view.hub() == "a1" and view.members("leaves") == ("a2", "a3", "a4")
    assert view.reaches("a1", "a3") and not view.reaches("a2", "a3")
    assert view.neighbours("a1") == ["a2", "a3", "a4"] and view.hops_from("a1") == {"a2": 1, "a3": 1, "a4": 1}
    assert view.properties(["a2", "a3"])["channel_count"] == 0  # no channel among the leaves
    assert view.members("ghost") == () and view.levels() == []
    with pytest.raises(AttributeError):
        view.agents = ()  # type: ignore[misc]
