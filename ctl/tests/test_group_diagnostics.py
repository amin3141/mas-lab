#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""``mas-ctl validate <folder>``: what each group resolves to, and selectors or groups that go nowhere."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from click.testing import CliRunner
from mas.ctl.cli.commands.validate import validate_cmd
from mas.ctl.validate import validate_tree
from mas.ctl.validate.groups import explain_groups, selectors_in

AGENT = (
    "apiVersion: mas/v1\nkind: Agent\nmetadata: {{name: {name}}}\n"
    "spec:\n  description: x\n  models: [{{model: gpt-4o-mini}}]\n"
)


def _mas(**spec: Any) -> dict[str, Any]:
    agency = {
        "agents": [{"id": "boss", "ref": "./boss.yaml"}, {"id": "worker", "ref": "./worker.yaml", "count": 2}],
        **spec.pop("agency", {}),
    }
    return {"apiVersion": "mas/v1", "kind": "MAS", "metadata": {"name": "m"}, "spec": {"agency": agency, **spec}}


def _folder(tmp_path: Path, mas: dict[str, Any], **documents: dict[str, Any]) -> Path:
    for name in ("boss", "worker"):
        (tmp_path / f"{name}.yaml").write_text(AGENT.format(name=name), encoding="utf-8")
    (tmp_path / "mas.yaml").write_text(yaml.safe_dump(mas), encoding="utf-8")
    for name, doc in documents.items():
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return tmp_path


def _control(agents: Any) -> dict[str, Any]:
    return {
        "apiVersion": "mas/v1",
        "kind": "Control",
        "metadata": {"name": "gov"},
        "spec": {"agents": agents, "governance": ["sample_governance"]},
    }


def _warnings(folder: Path) -> list[str]:
    return [i.message for r in validate_tree(folder) if r.kind == "groups" for i in r.issues]


def test_explain_lists_each_group_with_its_origin_and_members() -> None:
    mas = _mas(topology={"kind": "star", "params": {"hub": "boss"}}, agency={"groups": {"crew": ["boss", "worker"]}})
    lines = explain_groups(mas)
    assert "group worker  (count)  ->  worker-1, worker-2" in lines
    assert "group crew  (spec.agency.groups)  ->  boss, worker-1, worker-2" in lines
    assert "group hub  (topology star)  ->  boss" in lines
    assert "group leaves  (topology star)  ->  worker-1, worker-2" in lines


def test_a_selector_naming_nothing_is_a_warning(tmp_path: Path) -> None:
    folder = _folder(
        tmp_path,
        _mas(topology={"kind": "star", "params": {"hub": "boss"}}),
        gov=_control(["ghost", "leaves", "worker-1"]),
    )
    warnings = _warnings(folder)
    assert len(warnings) == 1 and "'ghost' is neither an agent nor a group" in warnings[0] and "gov.yaml" in warnings[0]


def test_aliases_wildcards_and_agent_paths_are_read_correctly(tmp_path: Path) -> None:
    folder = _folder(tmp_path, _mas(topology={"kind": "ring"}), gov=_control([".mas.agent[ghost]"]))
    assert any("'ghost'" in w for w in _warnings(folder))
    ok = tmp_path / "ok"
    ok.mkdir()
    folder = _folder(ok, _mas(topology={"kind": "ring"}), gov=_control(["$entry", ".mas.agent[*]", ".mas.agent[boss]"]))
    assert _warnings(folder) == []


def test_a_group_nothing_refers_to_is_a_warning_but_a_topology_group_is_not(tmp_path: Path) -> None:
    mas = _mas(
        agency={"groups": {"crew": ["boss", "worker"]}},
        workflow={"entry": "boss", "nodes": [{"id": "boss", "delegates_to": ["worker"]}]},
    )
    folder = _folder(tmp_path, mas, gov=_control("boss"))
    warnings = _warnings(folder)
    assert any("group 'crew' is declared but nothing refers to it" in w for w in warnings)
    assert not any("'worker'" in w for w in warnings)  # the workflow names it
    star = tmp_path / "star"
    star.mkdir()
    folder = _folder(star, _mas(topology={"kind": "star", "params": {"hub": "boss"}}), gov=_control("boss"))
    assert _warnings(folder) == []


def test_a_folder_without_a_mas_or_without_selectors_says_nothing(tmp_path: Path) -> None:
    folder = _folder(tmp_path, _mas(topology={"kind": "ring"}))
    assert _warnings(folder) == []


def test_the_selectors_of_a_flavour_and_an_overlay_are_read() -> None:
    flavour = {
        "kind": "Flavour",
        "spec": {"control": [{"ref": "c.yaml", "agents": ["ghost"]}], "bind": {"agents": {"phantom": {}}}},
    }
    overlay = {
        "kind": "Overlay",
        "spec": {
            "target": {"kind": "MAS"},
            "patch": {"agents": {"$op": {"count": {"worker": 3}}, "spectre": {}, "$all": {}}},
        },
    }
    assert [n for _w, n in selectors_in("f.yaml", flavour)] == ["ghost", "phantom"]
    assert [n for _w, n in selectors_in("o.yaml", overlay)] == ["spectre"]


def test_validate_explain_prints_the_groups(tmp_path: Path) -> None:
    folder = _folder(tmp_path, _mas(topology={"kind": "star", "params": {"hub": "boss"}}))
    result = CliRunner().invoke(validate_cmd, [str(folder / "mas.yaml"), "--explain", "--no-resolve-refs"])
    assert "group leaves  (topology star)  ->  worker-1, worker-2" in result.output


def test_a_not_selector_names_what_it_excludes_so_a_ghost_in_it_is_found() -> None:
    from mas.ctl.validate.groups import selectors_in

    control = {"kind": "control", "spec": {"agents": {"not": ["boss", "ghost"]}}}
    assert [n for _w, n in selectors_in("c.yaml", control)] == ["boss", "ghost"]
