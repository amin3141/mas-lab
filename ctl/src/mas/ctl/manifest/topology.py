#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""``spec.topology``: shapes expanded into the peers each agent gets, plus the groups the shapes name.

``spec.topology: {kind: star, params: {hub: boss}}`` is shorthand. A ``topology`` plugin (see
``mas.library.standard.lib.topology``) turns it into channels over the agents of the agency. This module writes
what the rest of mas-ctl already reads: each agent's next hops (a ``workflow.nodes[]`` entry with ``delegates_to``),
the entry agent when the manifest names none, and the groups the shapes publish (``hub``, ``leaves``, ``level-1``)
as explicit ``spec.agency.groups``. The runtime never sees the topology, only the agents and their peers.

A topology says who can reach whom and in which direction: communication only. It says nothing about who owns
a task, who decides or when to stop; those are collaboration, set elsewhere.

``spec.topology`` is one shape (``topology: ring``, or ``{kind: star, params: {hub: boss}}``), or a list of named
layers laid over each other::

    topology:
      - {name: spine,  kind: ring,      agents: [lead, a, b]}
      - {name: crowd,  kind: full_mesh, agents: [workers]}       # an agency group
      - {name: extra,  kind: custom,    params: {links: [[lead, w1]]}}

A layer covers ``agents`` (agent ids and groups, an earlier layer's included; default: everyone). The channels
are the union of the layers': reaching the same agent through two layers is still reaching it, so layers never
conflict and their order never changes the result. A hand-written ``delegates_to`` is laid on top the same way.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from mas.ctl.infra.identities import agency_row_id
from mas.library.standard.lib.topology import (
    TOPOLOGY_TYPE,
    Channel,
    Topology,
    TopologyError,
    peers_of,
    properties_of,
)


class TopologySpecError(ValueError):
    """``spec.topology`` is not valid: unknown kind, parameters that do not fit, an unknown agent or a clash."""


@dataclass(frozen=True)
class Layer:
    name: str  # "" for the single-shape form
    kind: str
    refs: tuple[str, ...]  # agent ids and group names; empty means every agent
    params: dict[str, Any]

    @property
    def label(self) -> str:
        return f"layer {self.name} ({self.kind})" if self.name else self.kind


@dataclass
class LayerPlan:
    layer: Layer
    agents: list[str]
    shape: Topology
    channels: list[Channel]
    groups: dict[str, list[str]]  # as published: prefixed with the layer name when there are several layers
    entry: str | None
    invariants: dict[str, Any]


@dataclass
class TopologyPlan:
    layers: list[LayerPlan] = field(default_factory=list)

    @property
    def channels(self) -> list[Channel]:
        return [c for lp in self.layers for c in lp.channels]

    @property
    def peers(self) -> dict[str, list[str]]:
        return peers_of(self.channels)

    @property
    def groups(self) -> dict[str, list[str]]:
        return {name: members for lp in self.layers for name, members in lp.groups.items()}

    @property
    def entry(self) -> str | None:
        """The entry of the one layer that has an opinion; with several, the manifest has to name it."""
        entries = {lp.entry for lp in self.layers if lp.entry}
        return next(iter(entries)) if len(entries) == 1 else None

    @property
    def kind(self) -> str:
        return "+".join(lp.layer.kind for lp in self.layers)


def _agent_ids(spec: dict[str, Any]) -> list[str]:
    agency = spec.get("agency")
    rows = agency.get("agents") if isinstance(agency, dict) else None
    return [agency_row_id(row) for row in rows or [] if isinstance(row, dict) and agency_row_id(row)]


def _shape(kind: str) -> Topology:
    from mas.runtime.registry import PluginUnavailable, get_registry

    registry = get_registry()
    info = registry.resolve_by_type(TOPOLOGY_TYPE, kind)
    if info is None:
        raise TopologySpecError(
            f"spec.topology.kind {kind!r} is not an installed topology plugin "
            f"(known: {registry.list_names(TOPOLOGY_TYPE)})"
        )
    try:
        return info.load_class()()
    except PluginUnavailable as exc:
        raise TopologySpecError(f"topology {kind!r} is not available: {exc}") from exc


def _layer(raw: Any, where: str, *, named: bool) -> Layer:
    if not isinstance(raw, dict) or not isinstance(raw.get("kind"), str) or not raw["kind"].strip():
        raise TopologySpecError(f"{where} must be an object with a kind, e.g. {{kind: star, params: {{hub: boss}}}}")
    params = raw.get("params") or {}
    if not isinstance(params, dict):
        raise TopologySpecError(f"{where}.params must be an object")
    name = ""
    refs: tuple[str, ...] = ()
    if named:
        name = str(raw.get("name") or "").strip()
        if not name or "." in name:
            raise TopologySpecError(f"{where}.name must be a non-empty name without a dot")
        agents = raw.get("agents")
        if agents is not None:
            items = [agents] if isinstance(agents, str) else agents
            if not isinstance(items, list) or not all(isinstance(a, str) and a.strip() for a in items):
                raise TopologySpecError(f"{where}.agents must be a list of agent ids and group names")
            refs = tuple(a.strip() for a in items)
    return Layer(name, raw["kind"].strip(), refs, dict(params))


def _declared(spec: dict[str, Any]) -> list[Layer] | None:
    raw = spec.get("topology")
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return [Layer("", raw.strip(), (), {})]  # the one-line form: `topology: ring`
    if isinstance(raw, list):
        if not raw:
            raise TopologySpecError("spec.topology is an empty list of layers")
        layers = [_layer(item, f"spec.topology[{i}]", named=True) for i, item in enumerate(raw)]
        names = [layer.name for layer in layers]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise TopologySpecError(f"spec.topology names layers twice: {dup}")
        return layers
    return [_layer(raw, "spec.topology", named=False)]


def _members(refs: tuple[str, ...], roster: list[str], known: dict[str, list[str]]) -> list[str] | None:
    """The agents ``refs`` name, in roster order, or ``None`` when a name is not known yet."""
    if not refs:
        return list(roster)
    found: set[str] = set()
    for ref in refs:
        if ref in roster:
            found.add(ref)
        elif ref in known:
            found.update(known[ref])
        else:
            return None
    return [a for a in roster if a in found]


def topology_plan(mas: dict[str, Any]) -> TopologyPlan | None:
    """The plan ``spec.topology`` expands to for the agents of the agency, or ``None`` when the MAS names none."""
    spec = mas.get("spec")
    if not isinstance(spec, dict):
        return None
    layers = _declared(spec)
    if layers is None:
        return None
    roster = _agent_ids(spec)
    if not roster:
        raise TopologySpecError("spec.topology needs the agents of spec.agency.agents")
    agency = spec.get("agency")
    authored = agency.get("groups") if isinstance(agency, dict) and isinstance(agency.get("groups"), dict) else {}
    known: dict[str, list[str]] = {str(k): [str(m) for m in v] for k, v in authored.items()}
    layered = bool(layers[0].name)
    pending = {layer.name: layer for layer in layers}
    done: dict[str, LayerPlan] = {}
    while pending:
        ready: list[tuple[Layer, list[str]]] = []
        for name in sorted(pending):
            layer = pending[name]
            if name and any(r == name or r.startswith(name + ".") for r in layer.refs):
                raise TopologySpecError(f"spec.topology layer {name!r} covers itself")
            members = _members(layer.refs, roster, known)
            if members is None:
                waiting = [
                    r
                    for r in layer.refs
                    if r not in roster
                    and r not in known
                    and any(r == p or r.startswith(p + ".") for p in pending if p != name)
                ]
                unknown = [r for r in layer.refs if r not in roster and r not in known and r not in waiting]
                if unknown:
                    raise TopologySpecError(f"spec.topology layer {name!r}: {unknown} is neither an agent nor a group")
                continue
            ready.append((layer, members))
        if not ready:
            raise TopologySpecError(f"spec.topology layers cover each other in a cycle: {sorted(pending)}")
        for layer, members in ready:
            shape = _shape(layer.kind)
            try:
                channels = shape.expand(members, layer.params)
                own = shape.groups(members, layer.params)
                entry = shape.entry(members, layer.params)
                invariants = shape.invariants(members, layer.params)
            except TopologyError as exc:
                raise TopologySpecError(f"spec.topology {layer.label}: {exc}") from exc
            published = {f"{layer.name}.{g}": m for g, m in own.items()} if layered else dict(own)
            if layered:
                published[layer.name] = list(members)
            known.update(published)
            done[layer.name] = LayerPlan(layer, members, shape, channels, published, entry, invariants)
            del pending[layer.name]
    return TopologyPlan([done[name] for name in sorted(done)])


def _targets(node: dict[str, Any], key: str, agents: list[str], groups: dict[str, list[str]]) -> list[str]:
    """What a node's hand-written ``key`` list reaches, group names (a shape's included) opened up."""
    out: list[str] = []
    for target in node.get(key) or []:
        name = str(target or "").strip()
        if name in agents:
            members = [name]
        elif name in groups:
            members = groups[name]
        else:
            raise TopologySpecError(
                f"workflow node {node.get('id')!r}: {key} names {name!r}, which is neither an agent nor a group"
            )
        out += [m for m in members if m not in out]
    return out


def expand_topology(mas: dict[str, Any]) -> dict[str, Any]:
    """Return *mas* with ``spec.topology`` expanded; a document without one comes back unchanged.

    What the channels give an agent is reachability: it goes to the node's ``peers`` (the agent can send to them,
    no delegation tool is offered). ``delegates_to`` stays what the manifest wrote, and a delegate is reachable
    too. A name in ``delegates_to`` or ``peers`` may be an agent or a group. Expanding the result again changes
    nothing.
    """
    plan = topology_plan(mas)
    if plan is None:
        return mas
    spec = mas["spec"]
    agents = _agent_ids(spec)
    groups = plan.groups
    clash = sorted(set(groups) & set(agents))
    if clash:
        raise TopologySpecError(f"spec.topology names groups that are also agent ids: {clash}")

    out = copy.deepcopy(mas)
    out_spec = out["spec"]
    workflow = out_spec.setdefault("workflow", {})
    nodes = [n for n in workflow.get("nodes") or [] if isinstance(n, dict)]
    by_id = {str(n.get("id")): n for n in nodes}
    reach = plan.peers
    for agent in agents:
        node = by_id.get(agent)
        if node is None:
            node = {"id": agent}
            nodes.append(node)
            by_id[agent] = node
        delegates = [t for t in dict.fromkeys(_targets(node, "delegates_to", agents, groups)) if t != agent]
        written_peers = _targets(node, "peers", agents, groups)
        wanted = dict.fromkeys([*reach.get(agent, []), *written_peers])
        reachable = [t for t in wanted if t != agent and t not in delegates]
        if delegates:
            node["delegates_to"] = delegates
        if reachable:
            node["peers"] = reachable
        else:
            node.pop("peers", None)
    workflow["nodes"] = nodes
    entry = workflow.get("entry") or out_spec.get("entry_agent")
    if not entry and plan.entry:
        workflow["entry"] = plan.entry
    if groups:
        agency = out_spec["agency"]
        existing = agency.get("groups") if isinstance(agency.get("groups"), dict) else {}
        taken = sorted(name for name in groups if name in existing and existing[name] != groups[name])
        if taken:
            raise TopologySpecError(f"spec.topology names groups that spec.agency.groups also declares: {taken}")
        agency["groups"] = {**existing, **groups}
    return out


def topology_links(mas: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Every link of an expanded MAS as ``(from, to, source)``: the layer(s) that give it, or ``written``.

    A link the manifest also names in ``delegates_to`` ends with ``; delegation``: it is a delegation, not only a peer.
    """
    plan = topology_plan(mas)
    if plan is None:
        return []
    given: dict[tuple[str, str], list[str]] = {}
    for lp in plan.layers:
        for channel in lp.channels:
            for pair in channel.reaches():
                labels = given.setdefault(pair, [])
                if lp.layer.label not in labels:
                    labels.append(lp.layer.label)
    workflow = (mas.get("spec") or {}).get("workflow") or {}
    links: list[tuple[str, str, str]] = []
    for node in workflow.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        src = str(node.get("id"))
        delegates = [str(d) for d in node.get("delegates_to") or []]
        for dst in [*delegates, *(str(p) for p in node.get("peers") or [])]:
            labels = given.get((src, dst))
            how = "topology " + " + ".join(labels) if labels else "written"
            links.append((src, dst, how + ("; delegation" if dst in delegates and labels else "")))
    return links


_BOUNDS = ("acyclic", "max_degree", "max_degree_at_most")


def invariant_findings(mas: dict[str, Any]) -> list[str]:
    """Warnings for each shape guarantee that a hand-written link breaks, judged on the layer's own channels."""
    plan = topology_plan(mas)
    if plan is None:
        return []
    written = [(a, b) for a, b, source in topology_links(mas) if source == "written"]
    found: list[str] = []
    for lp in plan.layers:
        inside = [(a, b) for a, b in written if a in lp.agents and b in lp.agents]
        if not inside:
            continue
        props = properties_of(lp.agents, [*lp.channels, *(Channel(pair, directed=True) for pair in inside)])
        links = ", ".join(f"{a}->{b}" for a, b in inside)
        for key in _BOUNDS:
            if key not in lp.invariants:
                continue
            wanted = lp.invariants[key]
            broken = (
                props["max_degree"] > wanted
                if key == "max_degree_at_most"
                else props["max_degree"] != wanted
                if key == "max_degree"
                else (wanted and not props["acyclic"])
            )
            if broken:
                found.append(
                    f"topology {lp.layer.label} guarantees {key}={wanted}, but the hand-written delegates_to "
                    f"{links} breaks it"
                )
    return found


def topology_view(mas: dict[str, Any]) -> Any:
    """A read-only :class:`TopologyView` of an expanded MAS for collaboration plugins; empty without a topology."""
    from mas.library.standard.lib.topology.view import TopologyView

    spec = mas.get("spec") if isinstance(mas.get("spec"), dict) else {}
    agency = spec.get("agency") if isinstance(spec.get("agency"), dict) else {}
    groups = {str(g): tuple(str(m) for m in members) for g, members in (agency.get("groups") or {}).items()}
    try:
        plan = topology_plan(mas)
    except ValueError:
        plan = None
    channels = tuple(plan.channels) if plan is not None else ()
    return TopologyView(tuple(_agent_ids(spec)), channels, groups)
