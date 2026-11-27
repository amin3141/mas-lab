#  Copyright (c) 2026 Cisco Systems, Inc. and its affiliates
#  SPDX-License-Identifier: Apache-2.0
"""An optional net reading: how a plugin reads as a Petri net, as four lists of plain words.

A topology, a bundle or any plugin that wants to be verified later may declare the features of the net it stands
for. The four features are the ones a plain place/transition net lacks:

* ``colour``: what tells tokens (messages) apart: ``sender``, ``topic``, ``correlation id``, ``intent``.
* ``time``: what waits or expires: ``timeout``, ``silence``, ``callback``, ``decay``, ``round limit``.
* ``choice``: where one of several things happens: ``one of N``, ``nearest``, ``steer``, ``conflict``,
  ``nondeterministic`` (explored by a verifier, a seeded draw at run time).
* ``arcs``: inhibitor arcs (``partition``, ``deferral``) and read or consume arcs (``shared state``).

The reading is recommended, never required: a plugin without it still works, ``mas-ctl compile --explain`` shows it as
undeclared and ``compile --net`` marks it unknown. Ours declare it. A declared reading is only checked for shape.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

FEATURES = ("colour", "time", "choice", "arcs")


@dataclass(frozen=True)
class NetReading:
    colour: tuple[str, ...] = ()
    time: tuple[str, ...] = ()
    choice: tuple[str, ...] = ()
    arcs: tuple[str, ...] = ()

    def used(self) -> list[str]:
        """The features this reading uses."""
        return [f for f in FEATURES if getattr(self, f)]

    def to_dict(self) -> dict[str, list[str]]:
        return {f: list(getattr(self, f)) for f in self.used()}


def problems(reading: Any) -> list[str]:
    """What is wrong with a declared reading: nothing when it is absent (``None``) or well formed."""
    if reading is None:
        return []
    if not isinstance(reading, NetReading):
        return [f"a net reading is a NetReading, got {type(reading).__name__}"]
    out: list[str] = []
    for feature in FEATURES:
        value = getattr(reading, feature)
        if not isinstance(value, tuple) or not all(isinstance(w, str) and w.strip() for w in value):
            out.append(f"{feature} must be a tuple of non-empty words")
    return out


def describe(reading: Any) -> dict[str, list[str]] | str:
    """The reading as data, or ``"undeclared"``."""
    return reading.to_dict() if isinstance(reading, NetReading) and not problems(reading) else "undeclared"
