#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""``spec.topology``: a shape expands into peers, the entry agent and groups; conflicts and typos are errors."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from mas.ctl.compile import CompileError, compile_manifest
from mas.ctl.infra.identities import workflow_peers
from mas.ctl.manifest.agency_groups import AgencyGroupError, expand_agency_groups, group_members
from mas.ctl.manifest.topology import invariant_findings, topology_links, topology_plan
from mas.ctl.session.topology_control import apply_topology_deltas, reconfigure_plan
from mas.ctl.validate import validate_data
from mas.library.standard.lib.topology import Channel, Delta

AGENT = """apiVersion: mas/v1
kind: Agent
metadata:
  name: {name}
spec:
  description: {name} agent
  models:
    - model: gpt-4o-mini
"""


def _mas(
    topology: dict[str, Any] | list[dict[str, Any]] | None, *, workers: int = 3, workflow: dict | None = None
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "agency": {
            "agents": [
                {"id": "boss", "ref": "./agents/boss.yaml"},
                {"id": "worker", "ref": "./agents/worker.yaml", "count": workers},
            ]
        }
    }
    if topology is not None:
        spec["topology"] = topology
    if workflow is not None:
        spec["workflow"] = workflow
    return {"apiVersion": "mas/v1", "kind": "MAS", "metadata": {"name": "shaped"}, "spec": spec}


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "agents").mkdir()
    for name in ("boss", "worker"):
        (tmp_path / "agents" / f"{name}.yaml").write_text(AGENT.format(name=name), encoding="utf-8")
    return tmp_path


def _write(folder: Path, name: str, doc: dict[str, Any]) -> Path:
    path = folder / name
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def test_a_star_gives_the_hub_its_peers_an_entry_and_two_groups() -> None:
    out = expand_agency_groups(_mas({"kind": "star", "params": {"hub": "boss"}}))
    workers = ["worker-1", "worker-2", "worker-3"]
    assert workflow_peers(out, "boss") == workers
    assert workflow_peers(out, "worker-1") == []
    assert out["spec"]["workflow"]["entry"] == "boss"
    groups = group_members(out)
    assert groups["hub"] == ["boss"] and groups["leaves"] == workers and groups["worker"] == workers


def test_a_manifest_entry_wins_over_the_shapes_default() -> None:
    out = expand_agency_groups(_mas({"kind": "star", "params": {"hub": "boss"}}, workflow={"entry": "worker-1"}))
    assert out["spec"]["workflow"]["entry"] == "worker-1"


def test_a_tree_publishes_its_levels() -> None:
    out = expand_agency_groups(_mas({"kind": "tree", "params": {"fanout": 2, "levels": 2}}, workers=2))
    groups = group_members(out)
    assert (
        groups["root"] == ["boss"]
        and groups["level-1"] == ["worker-1", "worker-2"]
        and groups["leaves"] == groups["level-1"]
    )
    assert workflow_peers(out, "boss") == ["worker-1", "worker-2"]


def test_a_shared_channel_lets_everyone_reach_everyone() -> None:
    out = expand_agency_groups(_mas({"kind": "shared_channel"}, workers=2))
    assert workflow_peers(out, "worker-1") == ["boss", "worker-2"]


def test_expanding_twice_gives_the_same_document() -> None:
    once = expand_agency_groups(_mas({"kind": "ring"}, workers=3))
    assert expand_agency_groups(once) == once


def test_a_document_without_a_topology_is_unchanged() -> None:
    doc = _mas(None)
    assert "workflow" not in expand_agency_groups(doc)["spec"]


@pytest.mark.parametrize(
    ("topology", "needle"),
    [
        ({"kind": "moebius"}, "not an installed topology plugin"),
        ({"kind": "star", "params": {"hub": "ghost"}}, "hub 'ghost' is not in the roster"),
        ({"kind": "star", "params": {"hubb": "boss"}}, "unknown parameter"),
        ({"kind": "tree"}, "fanout"),
        ({"params": {}}, "must be an object with a kind"),
        ({"kind": "star", "params": ["boss"]}, "params must be an object"),
    ],
)
def test_a_shape_that_does_not_fit_is_an_error_that_says_why(topology: dict, needle: str) -> None:
    with pytest.raises(AgencyGroupError, match=needle):
        expand_agency_groups(_mas(topology))


def test_an_odd_roster_cannot_be_paired() -> None:
    with pytest.raises(AgencyGroupError, match="even number"):
        expand_agency_groups(_mas({"kind": "p2p_pairs"}, workers=2))


def _peers(doc: dict[str, Any]) -> dict[str, list[str]]:
    nodes = expand_agency_groups(doc)["spec"]["workflow"]["nodes"]
    return {n["id"]: [*n.get("delegates_to", []), *n.get("peers", [])] for n in nodes}


def _delegates(doc: dict[str, Any]) -> dict[str, list[str]]:
    nodes = expand_agency_groups(doc)["spec"]["workflow"]["nodes"]
    return {n["id"]: n.get("delegates_to", []) for n in nodes}


def test_a_hand_written_delegates_to_adds_to_the_shape() -> None:
    workflow = {"nodes": [{"id": "worker-1", "delegates_to": ["worker-2", "boss"]}]}
    got = _peers(_mas({"kind": "star", "params": {"hub": "boss"}}, workflow=workflow))
    assert got["boss"] == ["worker-1", "worker-2", "worker-3"]
    assert got["worker-1"] == ["worker-2", "boss"]  # written, shape had nothing for a leaf
    both = _mas({"kind": "star", "params": {"hub": "boss", "directed": False}}, workflow=workflow)
    assert _peers(both)["worker-1"] == ["worker-2", "boss"]  # written delegations first, no duplicate


def test_a_hand_written_delegates_to_may_name_a_group_the_shape_publishes() -> None:
    workflow = {"nodes": [{"id": "worker-1", "delegates_to": ["leaves"]}]}
    got = _peers(_mas({"kind": "star", "params": {"hub": "boss"}}, workflow=workflow))
    assert got["worker-1"] == ["worker-2", "worker-3"]  # its own id is dropped from the group


def test_a_hand_written_delegates_to_that_names_nobody_is_an_error() -> None:
    workflow = {"nodes": [{"id": "worker-1", "delegates_to": ["ghost"]}]}
    with pytest.raises(AgencyGroupError, match="worker-1.*ghost.*neither an agent nor a group"):
        expand_agency_groups(_mas({"kind": "star", "params": {"hub": "boss"}}, workflow=workflow))


def test_links_say_whether_the_shape_or_the_manifest_gave_them() -> None:
    workflow = {"nodes": [{"id": "worker-1", "delegates_to": ["worker-2"]}]}
    expanded = expand_agency_groups(_mas({"kind": "star", "params": {"hub": "boss"}}, workflow=workflow))
    links = {(a, b): source for a, b, source in topology_links(expanded)}
    assert links[("boss", "worker-2")] == "topology star"
    assert links[("worker-1", "worker-2")] == "written"


def test_a_written_link_that_breaks_a_declared_guarantee_is_a_warning() -> None:
    tree = {"kind": "tree", "params": {"fanout": 2}}
    flat = expand_agency_groups(_mas(tree, workers=4))
    assert invariant_findings(flat) == []
    workflow = {"nodes": [{"id": "worker-3", "delegates_to": ["worker-4"]}]}
    cyc = expand_agency_groups(_mas(tree, workers=4, workflow=workflow))
    (message,) = invariant_findings(cyc)
    assert "acyclic" in message and "worker-3->worker-4" in message


def layers() -> list[dict[str, Any]]:
    return [
        {"name": "spine", "kind": "ring", "agents": ["boss", "worker-1", "worker-2"]},
        {"name": "crowd", "kind": "full_mesh", "agents": ["worker"]},
        {
            "name": "extra",
            "kind": "custom",
            "agents": ["boss", "worker-3"],
            "params": {"links": [["boss", "worker-3"]]},
        },
    ]


def test_layers_add_up_and_publish_a_group_each() -> None:
    doc = _mas(layers(), workers=3)
    got = _peers(doc)
    # layers are laid in the order of their names: crowd, extra, spine
    assert got["boss"] == ["worker-3", "worker-1", "worker-2"]
    assert got["worker-3"] == ["worker-1", "worker-2", "boss"]
    groups = expand_agency_groups(doc)["spec"]["agency"]["groups"]
    assert groups["spine"] == ["boss", "worker-1", "worker-2"] and groups["crowd"] == [
        "worker-1",
        "worker-2",
        "worker-3",
    ]
    assert groups["extra"] == ["boss", "worker-3"]


def test_the_order_of_the_layers_does_not_change_the_result() -> None:
    one = expand_agency_groups(_mas(layers()))
    other = expand_agency_groups(_mas(list(reversed(layers()))))
    assert one["spec"]["workflow"] == other["spec"]["workflow"]
    assert one["spec"]["agency"]["groups"] == other["spec"]["agency"]["groups"]


def test_a_layer_may_cover_a_group_an_earlier_layer_published_in_any_order() -> None:
    spec = [
        {"name": "inner", "kind": "shared_channel", "agents": ["tier.leaves"]},
        {"name": "tier", "kind": "star", "params": {"hub": "boss"}},
    ]
    doc = expand_agency_groups(_mas(spec))
    assert doc["spec"]["agency"]["groups"]["tier.hub"] == ["boss"]
    assert doc["spec"]["agency"]["groups"]["inner"] == ["worker-1", "worker-2", "worker-3"]
    assert _peers(_mas(spec))["worker-1"] == ["worker-2", "worker-3"]


@pytest.mark.parametrize(
    ("layered", "needle"),
    [
        ([{"name": "a", "kind": "ring", "agents": ["a.hub"]}], "covers itself"),
        ([{"name": "a", "kind": "ring", "agents": ["ghost"]}], "neither an agent nor a group"),
        (
            [
                {"name": "a", "kind": "ring", "agents": ["b"]},
                {"name": "b", "kind": "ring", "agents": ["a"]},
            ],
            "in a cycle",
        ),
        ([{"name": "a", "kind": "ring"}, {"name": "a", "kind": "ring"}], "names layers twice"),
        ([{"kind": "ring"}], "non-empty name"),
        ([], "empty list"),
    ],
)
def test_a_bad_layer_is_an_error_that_says_why(layered: list[dict[str, Any]], needle: str) -> None:
    with pytest.raises(AgencyGroupError, match=needle):
        expand_agency_groups(_mas(layered))


def test_a_layer_group_cannot_take_an_agent_id() -> None:
    doc = _mas([{"name": "boss", "kind": "ring"}])
    with pytest.raises(AgencyGroupError, match="also agent ids"):
        expand_agency_groups(doc)


def test_a_shape_guarantee_is_judged_on_its_own_layer() -> None:
    star = {"name": "s", "kind": "star", "params": {"hub": "boss"}}
    ring = {"name": "r", "kind": "ring", "agents": ["worker"]}
    assert invariant_findings(expand_agency_groups(_mas([star, ring]))) == []  # a ring beside a star is no cycle in s


def test_a_failure_is_answered_per_layer_and_a_pair_another_layer_gives_stays() -> None:
    plan = topology_plan(expand_agency_groups(_mas(layers())))
    deltas, keep = reconfigure_plan(plan, {"type": "member_failed", "agent": "worker-1"})
    assert deltas and ("worker-2", "worker-3") in keep and ("boss", "worker-1") not in keep
    calls: list[tuple[str, str]] = []

    class Control:
        def disable_peer(self, session_id: str, *, name: str, reason: str, by: str = "") -> int:
            calls.append((session_id, name))
            return 1

        def enable_peer(self, session_id: str, *, name: str, reason: str, by: str = "") -> int:
            return 1

    sessions = {a: a for a in ("boss", "worker-1", "worker-2", "worker-3")}
    apply_topology_deltas(Control(), sessions, deltas, reason="failed", keep=keep)
    assert ("worker-2", "worker-3") not in calls and ("boss", "worker-1") in calls


def test_a_published_group_cannot_take_an_agent_id() -> None:
    doc = _mas({"kind": "star", "params": {"hub": "boss"}})
    doc["spec"]["agency"]["agents"].append({"id": "leaves", "ref": "./agents/worker.yaml"})
    with pytest.raises(AgencyGroupError, match="also agent ids"):
        expand_agency_groups(doc)


def test_a_published_group_cannot_shadow_an_authored_one() -> None:
    doc = _mas({"kind": "star", "params": {"hub": "boss"}})
    doc["spec"]["agency"]["groups"] = {"leaves": ["worker-1"]}
    with pytest.raises(AgencyGroupError, match="also declares"):
        expand_agency_groups(doc)


def test_validate_reports_a_bad_topology_and_accepts_a_good_one(folder: Path) -> None:
    good = validate_data(_mas({"kind": "ring"}), source="m", kind="mas", base_dir=folder)
    assert good.ok, good.issues
    bad = validate_data(_mas({"kind": "star", "params": {"hub": "ghost"}}), source="m", kind="mas", base_dir=folder)
    assert not bad.ok and any("hub 'ghost'" in i.message for i in bad.issues)
    typo = validate_data(_mas({"kind": "star", "extra": 1}), source="m", kind="mas", base_dir=folder)
    assert not typo.ok


def test_compile_runs_the_expansion_and_peers_reach_each_agent(folder: Path) -> None:
    path = _write(folder, "mas.yaml", _mas({"kind": "pipeline"}, workers=2))
    compiled = compile_manifest(path, fill_defaults=False)
    assert compiled.agent_ids == ["boss", "worker-1", "worker-2"]
    assert workflow_peers(compiled.mas, "boss") == ["worker-1"]
    assert workflow_peers(compiled.mas, "worker-1") == ["worker-2"]
    assert compiled.mas["spec"]["workflow"]["entry"] == "boss"


def test_an_overlay_swaps_the_shape_without_touching_the_roster(folder: Path) -> None:
    path = _write(folder, "mas.yaml", _mas({"kind": "star", "params": {"hub": "boss"}}, workers=2))
    overlay = _write(
        folder,
        "mesh.yaml",
        {
            "apiVersion": "mas/v1",
            "kind": "Overlay",
            "metadata": {"name": "mesh"},
            "spec": {"target": {"kind": "MAS"}, "patch": {"topology": {"kind": "full_mesh"}}},
        },
    )
    star = compile_manifest(path, fill_defaults=False)
    mesh = compile_manifest(path, [overlay], fill_defaults=False)
    assert workflow_peers(star.mas, "worker-1") == []
    assert workflow_peers(mesh.mas, "worker-1") == ["boss", "worker-2"]
    assert mesh.agent_ids == star.agent_ids
    assert "params" not in mesh.mas["spec"]["topology"]  # replaced whole: star's hub does not leak into the mesh


def test_an_overlay_can_target_a_published_group(folder: Path) -> None:
    path = _write(folder, "mas.yaml", _mas({"kind": "star", "params": {"hub": "boss"}}, workers=2))
    overlay = _write(
        folder,
        "skills.yaml",
        {
            "apiVersion": "mas/v1",
            "kind": "Overlay",
            "metadata": {"name": "skills"},
            "spec": {
                "target": {"kind": "MAS"},
                "patch": {"agents": {"leaves": {"skills": {"$op": {"add": ["peer-note"]}}}}},
            },
        },
    )
    try:
        compiled = compile_manifest(path, [overlay], fill_defaults=False)
    except CompileError as exc:  # pragma: no cover - shows the message on failure
        pytest.fail(str(exc))
    assert compiled.agent_ids == ["boss", "worker-1", "worker-2"]


class _Control:
    """A stand-in for the session control: records the peer switches, refuses a peer that was never declared."""

    def __init__(self, declared: dict[str, set[str]]) -> None:
        self.declared, self.calls = declared, []

    def _check(self, session: str, name: str) -> None:
        if name not in self.declared.get(session, set()):
            raise ValueError(f"peer {name!r} is not declared in spec.communication.peers")

    def disable_peer(self, session_id: str, *, name: str, reason: str, by: str = "") -> int:
        self._check(session_id, name)
        self.calls.append(("disable", session_id, name, by))
        return len(self.calls)

    def enable_peer(self, session_id: str, *, name: str, reason: str, by: str = "") -> int:
        self._check(session_id, name)
        self.calls.append(("enable", session_id, name, by))
        return len(self.calls)


def test_a_removed_channel_switches_off_both_directions_through_the_facade() -> None:
    control = _Control({"s-a": {"b"}, "s-b": {"a"}})
    applied = apply_topology_deltas(
        control, {"a": "s-a", "b": "s-b"}, [Delta("remove", Channel(("a", "b")))], reason="a failed"
    )
    assert applied.disabled == [("a", "b"), ("b", "a")] and not applied.unapplied
    assert control.calls == [("disable", "s-a", "b", "topology"), ("disable", "s-b", "a", "topology")]


def test_a_channel_nobody_declared_is_reported_not_worked_around() -> None:
    control = _Control({"s-a": {"b"}})
    applied = apply_topology_deltas(
        control, {"a": "s-a", "c": "s-c"}, [Delta("add", Channel(("a", "c"), directed=True))], reason="heal"
    )
    assert applied.enabled == []
    assert applied.unapplied == [("a", "c", "the running spec has no delta that adds a peer the agent never declared")]


def test_a_sender_without_a_session_is_reported() -> None:
    applied = apply_topology_deltas(_Control({}), {}, [Delta("remove", Channel(("a", "b"), directed=True))], reason="x")
    assert applied.unapplied == [("a", "b", "agent 'a' has no running session")]


ROSTER = ["boss", "worker-1", "worker-2", "worker-3"]
ROWS = [
    (
        {"kind": "p2p_pairs"},
        {"boss": ["worker-1"], "worker-1": ["boss"], "worker-2": ["worker-3"], "worker-3": ["worker-2"]},
    ),
    ({"kind": "full_mesh"}, {a: [b for b in ROSTER if b != a] for a in ROSTER}),
    ({"kind": "star", "params": {"hub": "boss"}}, {"boss": ["worker-1", "worker-2", "worker-3"]}),
    (
        {"kind": "star", "params": {"hub": "boss", "directed": False}},
        {
            "boss": ["worker-1", "worker-2", "worker-3"],
            "worker-1": ["boss"],
            "worker-2": ["boss"],
            "worker-3": ["boss"],
        },
    ),
    (
        {"kind": "ring"},
        {
            "boss": ["worker-1", "worker-3"],
            "worker-1": ["boss", "worker-2"],
            "worker-2": ["worker-1", "worker-3"],
            "worker-3": ["worker-2", "boss"],
        },
    ),
    (
        {"kind": "ring", "params": {"directed": True}},
        {"boss": ["worker-1"], "worker-1": ["worker-2"], "worker-2": ["worker-3"], "worker-3": ["boss"]},
    ),
    ({"kind": "tree", "params": {"fanout": 2}}, {"boss": ["worker-1", "worker-2"], "worker-1": ["worker-3"]}),
    ({"kind": "shared_channel"}, {a: [b for b in ROSTER if b != a] for a in ROSTER}),
    ({"kind": "pipeline"}, {"boss": ["worker-1"], "worker-1": ["worker-2"], "worker-2": ["worker-3"]}),
    (
        {"kind": "partitioned", "params": {"parts": [["boss", "worker-1"], ["worker-2", "worker-3"]]}},
        {"boss": ["worker-1"], "worker-1": ["boss"], "worker-2": ["worker-3"], "worker-3": ["worker-2"]},
    ),
    ({"kind": "custom", "params": {"links": [["boss", "worker-2"]], "directed": True}}, {"boss": ["worker-2"]}),
]


@pytest.mark.parametrize(("topology", "expected"), ROWS, ids=[f"{r[0]['kind']}-{i}" for i, r in enumerate(ROWS)])
def test_every_shape_gives_the_reach_its_documentation_row_says(topology: dict, expected: dict) -> None:
    got = {k: v for k, v in _peers(_mas(topology)).items() if v}
    assert {k: sorted(v) for k, v in got.items()} == {k: sorted(v) for k, v in expected.items()}


def test_validate_accepts_written_links_to_roster_agents_and_published_groups(folder: Path) -> None:
    workflow = {"nodes": [{"id": "worker-1", "delegates_to": ["boss", "leaves"]}]}
    mas = _write(folder, "mas.yaml", _mas({"kind": "star", "params": {"hub": "boss"}}, workflow=workflow))
    result = validate_data(yaml.safe_load(mas.read_text()), source=str(mas), base_dir=folder)
    assert not [i for i in result.issues if i.level == "error"], result.issues


def test_groups_say_which_layer_published_them() -> None:
    from mas.ctl.validate.groups import group_origins

    origins = group_origins(_mas(layers(), workers=3))
    assert origins["spine"][0] == "topology layer spine (ring)"
    assert origins["crowd"][0] == "topology layer crowd (full_mesh)"
    assert origins["extra"][0] == "topology layer extra (custom)"


def test_a_shape_without_parameters_is_one_line() -> None:
    assert _peers(_mas("ring")) == _peers(_mas({"kind": "ring"}))
    with pytest.raises(AgencyGroupError, match="fanout"):
        expand_agency_groups(_mas("tree"))


def _agent_peers(folder: Path, topology: Any, agent: str, workflow: dict | None = None) -> list[dict[str, Any]]:
    from mas.ctl.manifest.mas_agent_merge import compile_agent_spec

    compiled = compile_manifest(_write(folder, "mas.yaml", _mas(topology, workflow=workflow)), fill_defaults=False)
    manifest: dict[str, Any] = {"metadata": {"name": agent}, "spec": {}}
    compile_agent_spec(manifest, compiled.mas["spec"]["workflow"], agent_id=agent)
    return manifest["spec"]["communication"]["peers"]


def test_what_a_shape_gives_is_a_peer_and_only_delegates_to_is_a_delegation(folder: Path) -> None:
    star = {"kind": "star", "params": {"hub": "boss"}}
    assert _agent_peers(folder, star, "boss") == [{"id": f"worker-{i}", "delegate": False} for i in (1, 2, 3)]
    written = {"nodes": [{"id": "boss", "delegates_to": ["worker-1"]}]}
    peers = _agent_peers(folder, star, "boss", written)
    assert peers[0] == {"id": "worker-1"} and {"id": "worker-2", "delegate": False} in peers


def test_a_link_with_no_name_in_peers_or_delegates_to_is_still_a_declared_unknown_node(folder: Path) -> None:
    doc = _mas({"kind": "star", "params": {"hub": "boss"}}, workflow={"nodes": [{"id": "boss", "peers": ["ghost"]}]})
    with pytest.raises(AgencyGroupError, match="peers names 'ghost'"):
        expand_agency_groups(doc)


def test_the_compiled_agent_is_offered_delegate_tools_only_for_delegations_and_still_reaches_its_peers(
    folder: Path,
) -> None:
    from mas.ctl.manifest.mas_agent_merge import enrich_entry_agent_for_delegation
    from mas.runtime.boundary.delegation import delegation_targets, openai_delegation_tools

    workflow = {"nodes": [{"id": "boss", "delegates_to": ["worker-1"]}]}
    path = _write(folder, "mas.yaml", _mas({"kind": "star", "params": {"hub": "boss"}}, workflow=workflow))
    compiled = compile_manifest(path, fill_defaults=False)
    boss = {"metadata": {"name": "boss"}, "spec": {"behavior": {"delegation_style": "typed"}}}
    manifest = enrich_entry_agent_for_delegation(boss, compiled.mas, agent_id="boss")
    tools = [t["function"]["name"] for t in openai_delegation_tools(manifest, agent_id="boss")]
    assert tools == ["delegate_to_worker-1"]  # the written delegation; the other two leaves are only reachable
    assert delegation_targets(manifest, agent_id="boss") == ["worker-1", "worker-2", "worker-3"]  # send and governance


def test_the_view_for_collaboration_plugins_is_built_from_the_expanded_topology() -> None:
    from mas.ctl.manifest.topology import topology_view

    view = topology_view(expand_agency_groups(_mas({"kind": "star", "params": {"hub": "boss"}})))
    assert view.hub() == "boss" and view.members("leaves") == ("worker-1", "worker-2", "worker-3")
    assert view.members("worker") == ("worker-1", "worker-2", "worker-3")  # a count group is in it too
    assert view.reaches("boss", "worker-2") and not view.reaches("worker-1", "worker-2")
    assert topology_view(expand_agency_groups(_mas(None))).channels == ()
