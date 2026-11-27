#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""Apply a topology change to running sessions through the governed spec facade.

A topology plugin answers an event (a member failed, a leader was elected) with channel deltas. The running spec
of an agent can already take a declared peer out (``disable_peer``) and put it back (``enable_peer``); both are
recorded, replay-safe and subject to the spec machine's rules. This module turns channel deltas into those two
calls, one per ``(from, to)`` pair, on the session of the sender.

What it cannot do is reported, not worked around: the running spec has no delta that adds a peer an agent never
declared, so a channel that connects agents which were not connected at the start is returned in ``unapplied``.
Declare the pair at the start (a ``custom`` topology lists it, or ``directed: false``) and the facade can
switch it on and off.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from mas.ctl.manifest.topology import TopologyPlan
from mas.library.standard.lib.topology import Delta, apply_deltas


class PeerControl(Protocol):
    def disable_peer(self, session_id: str, *, name: str, reason: str, by: str = "") -> int: ...

    def enable_peer(self, session_id: str, *, name: str, reason: str, by: str = "") -> int: ...


@dataclass
class Applied:
    """What a change did: the ``(from, to)`` pairs switched off and on, and the ones the facade cannot do."""

    disabled: list[tuple[str, str]] = field(default_factory=list)
    enabled: list[tuple[str, str]] = field(default_factory=list)
    unapplied: list[tuple[str, str, str]] = field(default_factory=list)  # (from, to, why)


def apply_topology_deltas(
    control: PeerControl,
    sessions: Mapping[str, str],
    deltas: Sequence[Delta],
    *,
    reason: str,
    by: str = "topology",
    keep: Collection[tuple[str, str]] = frozenset(),
) -> Applied:
    """Switch peers off and on for ``deltas``; ``sessions`` maps an agent id to its session id.

    A pair in ``keep`` is never switched off: another layer of the topology still gives it.
    """
    out = Applied()
    for delta in deltas:
        for src, dst in delta.channel.reaches():
            if delta.op == "remove" and (src, dst) in keep:
                continue
            session = sessions.get(src)
            if session is None:
                out.unapplied.append((src, dst, f"agent {src!r} has no running session"))
                continue
            try:
                if delta.op == "remove":
                    control.disable_peer(session, name=dst, reason=reason, by=by)
                    out.disabled.append((src, dst))
                else:
                    control.enable_peer(session, name=dst, reason=reason, by=by)
                    out.enabled.append((src, dst))
            except ValueError as exc:
                out.unapplied.append((src, dst, _why(exc)))
    return out


def reconfigure_plan(plan: TopologyPlan, event: Mapping[str, object]) -> tuple[list[Delta], set[tuple[str, str]]]:
    """What each layer of ``plan`` does about ``event``, and the pairs that stay reachable through the layers.

    Every layer answers for its own channels. A pair one layer drops and another layer still gives is returned in
    the second value, so :func:`apply_topology_deltas` leaves it on. A link the manifest wrote itself in
    ``delegates_to`` is not known here and is switched off with the rest.
    """
    deltas: list[Delta] = []
    after: list[tuple[str, str]] = []
    for lp in plan.layers:
        own = lp.shape.reconfigure(lp.agents, lp.layer.params, lp.channels, event)
        deltas += own
        after += [pair for channel in apply_deltas(lp.channels, own) for pair in channel.reaches()]
    return deltas, set(after)


def _why(exc: Exception) -> str:
    text = str(exc)
    if "not declared" in text:
        return "the running spec has no delta that adds a peer the agent never declared"
    return text
