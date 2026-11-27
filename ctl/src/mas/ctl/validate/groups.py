#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""Group diagnostics for a folder of manifests: what each group resolves to, and selectors or groups that go nowhere.

A selector (a Control or Flavour ``agents:`` value, a Flavour ``bind.agents`` key, an Overlay ``patch.agents`` key)
that names neither an agent nor a group matches nobody, and a governance Control that matches nobody fails open
without a message. A group that nothing refers to is dead weight. Neither can be seen in one file: the MAS, the
Control, the Flavour and the overlays have to be read together, so this runs over a folder.

Groups a topology publishes (``hub``, ``leaves``) are not reported as unused: the shape names them, the author did
not.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from mas.ctl.manifest.agency_groups import AgencyGroupError, declared_group_ids, expand_agency_groups
from mas.ctl.session.flavour_control.selectors import looks_like_agent_path, parse_selector_path

Document = tuple[str, dict[str, Any]]

_ALIASES = frozenset({"$all", "$entry"})


def _agent_ids(mas: dict[str, Any]) -> list[str]:
    from mas.ctl.infra.identities import agency_row_id

    agency = (mas.get("spec") or {}).get("agency")
    rows = agency.get("agents") if isinstance(agency, dict) else None
    return [agency_row_id(r) for r in rows or [] if isinstance(r, dict) and agency_row_id(r)]


def group_origins(mas: dict[str, Any]) -> dict[str, tuple[str, list[str]]]:
    """Each group of a MAS as ``{id: (where it comes from, members)}``. Empty when the MAS cannot be expanded."""
    from mas.ctl.manifest.topology import topology_plan

    spec = mas.get("spec") if isinstance(mas.get("spec"), dict) else {}
    authored = declared_group_ids(spec)
    try:
        expanded = expand_agency_groups(mas)
        plan = topology_plan(expanded)
    except (AgencyGroupError, ValueError):
        return {}
    members = ((expanded.get("spec") or {}).get("agency") or {}).get("groups") or {}
    published = {name: lp.layer.label for lp in plan.layers for name in lp.groups} if plan is not None else {}
    out: dict[str, tuple[str, list[str]]] = {}
    for gid, listed in members.items():
        if gid in published and gid not in authored:
            out[gid] = (f"topology {published[gid]}", list(listed))
        else:
            row = next(
                (
                    r
                    for r in (spec.get("agency") or {}).get("agents", [])
                    if isinstance(r, dict) and r.get("count") and (r.get("id") == gid)
                ),
                None,
            )
            out[gid] = ("count" if row is not None else "spec.agency.groups", list(listed))
    return out


def explain_groups(mas: dict[str, Any]) -> list[str]:
    """One line per group: its id, where it comes from, and the agents it resolves to."""
    return [
        f"group {gid}  ({origin})  ->  {', '.join(members)}" for gid, (origin, members) in group_origins(mas).items()
    ]


def _selector_names(value: Any) -> list[str]:
    """The ids a selector value names: aliases, ``*`` and agent paths with a wildcard name nothing."""
    names: list[str] = []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict) and set(item) == {"not"}:
            names += _selector_names(item["not"])  # {not: leaves} names leaves
            continue
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or text in _ALIASES or text == "*":
            continue
        if looks_like_agent_path(text):
            try:
                wildcard, name = parse_selector_path(text)
            except ValueError:
                continue
            if not wildcard and name:
                names.append(name)
        elif not text.startswith("$"):
            names.append(text)
    return names


def selectors_in(path: str, doc: dict[str, Any]) -> list[tuple[str, str]]:
    """``(where, name)`` for every agent or group a Control, Flavour or Overlay document names."""
    spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
    kind = str(doc.get("kind") or "").lower()
    found: list[tuple[str, str]] = []
    if kind == "control":
        found += [(f"{path} spec.agents", n) for n in _selector_names(spec.get("agents"))]
    elif kind == "flavour":
        for i, row in enumerate(spec.get("control") or []):
            if isinstance(row, dict):
                found += [(f"{path} spec.control[{i}].agents", n) for n in _selector_names(row.get("agents"))]
        bind = spec.get("bind") if isinstance(spec.get("bind"), dict) else {}
        agents = bind.get("agents") if isinstance(bind.get("agents"), dict) else {}
        found += [(f"{path} spec.bind.agents", n) for n in _selector_names(list(agents))]
    elif kind == "overlay":
        target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
        patch = spec.get("patch") if isinstance(spec.get("patch"), dict) else {}
        if str(target.get("kind") or "").lower() == "agent" and isinstance(target.get("name"), str):
            found += [(f"{path} spec.target.name", n) for n in _selector_names(target["name"])]
        agents = patch.get("agents") if isinstance(patch.get("agents"), dict) else {}
        found += [(f"{path} spec.patch.agents", n) for n in _selector_names([k for k in agents if k != "$op"])]
    return found


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _mas_references(mas: dict[str, Any]) -> set[str]:
    """Names the MAS itself uses outside the agency list: the workflow and the entry agent."""
    spec = mas.get("spec") if isinstance(mas.get("spec"), dict) else {}
    return (
        set(_strings(spec.get("workflow")))
        | set(_strings(spec.get("entry_agent")))
        | set(_strings(spec.get("topology")))
    )


def tree_group_findings(documents: list[Document]) -> list[str]:
    """Warnings for a folder: selectors that name no agent or group, and groups nothing refers to."""
    by_kind: dict[str, list[Document]] = {}
    for path, doc in documents:
        by_kind.setdefault(str(doc.get("kind") or "").lower(), []).append((path, doc))
    masses = by_kind.get("mas", [])
    if not masses or not any(by_kind.get(k) for k in ("control", "flavour", "overlay")):
        return []
    known: set[str] = set()
    for _path, mas in masses:
        known |= set(_agent_ids(mas)) | set(group_origins(mas))
        known |= {a for a in _agent_ids(expand_safe(mas))}
    named = [
        item
        for kind in ("control", "flavour", "overlay")
        for path, doc in by_kind.get(kind, [])
        for item in selectors_in(path, doc)
    ]
    warnings = [
        f"{where}: {name!r} is neither an agent nor a group of the MAS here, so it matches nobody"
        for where, name in named
        if name not in known
    ]
    referenced = {name for _where, name in named}
    for path, mas in masses:
        referenced_here = referenced | _mas_references(mas)
        spec = mas.get("spec") if isinstance(mas.get("spec"), dict) else {}
        authored = (
            set((spec.get("agency") or {}).get("groups") or {}) if isinstance(spec.get("agency"), dict) else set()
        )
        # with a topology the whole roster is wired by it, so a count group needs no other mention
        checked = authored if spec.get("topology") else declared_group_ids(spec)
        for gid in sorted(checked):
            if gid not in referenced_here:
                warnings.append(f"{path}: group {gid!r} is declared but nothing refers to it")
    return warnings


def expand_safe(mas: dict[str, Any]) -> dict[str, Any]:
    try:
        return expand_agency_groups(mas)
    except (AgencyGroupError, ValueError):
        return mas
