#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""A read-only view of a MAS's topology, handed to collaboration plugins.

A collaboration plugin (a bundle) may need to know who can reach whom before it decides what it needs: the members of
a group, whether one agent reaches another, the hop distance, the hub or the levels the shapes publish, the numbers
``properties`` reports. It reads them here and changes nothing: the view is immutable data built by ``mas-ctl`` from
the expanded topology.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from mas.library.standard.lib.topology import Channel, properties_of


@dataclass(frozen=True)
class TopologyView:
    agents: tuple[str, ...] = ()
    channels: tuple[Channel, ...] = ()
    groups: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def members(self, group: str) -> tuple[str, ...]:
        """The agents of ``group`` (an agency group or one a topology published); empty when unknown."""
        return tuple(self.groups.get(group, ()))

    def reaches(self, src: str, dst: str) -> bool:
        return any((src, dst) in channel.reaches() for channel in self.channels)

    def neighbours(self, agent: str) -> list[str]:
        """The agents ``agent`` reaches in one hop, in channel order."""
        out: list[str] = []
        for channel in self.channels:
            for a, b in channel.reaches():
                if a == agent and b not in out:
                    out.append(b)
        return out

    def hops_from(self, agent: str) -> dict[str, int]:
        """Hops from ``agent`` to every agent it can reach, following the direction of each channel."""
        dist = {agent: 0}
        queue = deque([agent])
        while queue:
            node = queue.popleft()
            for nxt in self.neighbours(node):
                if nxt not in dist:
                    dist[nxt] = dist[node] + 1
                    queue.append(nxt)
        return {a: d for a, d in dist.items() if a != agent}

    def hub(self) -> str | None:
        """The agent of a ``hub`` group a star published, if any."""
        hub = self.groups.get("hub")
        return hub[0] if hub else None

    def levels(self) -> list[tuple[str, ...]]:
        """The ``level-N`` groups a tree published, in order."""
        names = sorted((g for g in self.groups if g.startswith("level-")), key=lambda g: int(g.split("-")[1]))
        return [tuple(self.groups[g]) for g in names if g.split("-")[1].isdigit()]

    def properties(self, members: Sequence[str] | None = None) -> dict[str, Any]:
        """What ``properties_of`` reports, over the channels among ``members`` (default: every agent)."""
        among = list(members) if members is not None else list(self.agents)
        keep = [c for c in self.channels if set(c.members) <= set(among)]
        return properties_of(among, keep)
