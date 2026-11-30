"""Strategy discovery shared by production preparation and offline experiments.

``allow_unassigned`` describes an experimental capability. Production asset
preparation still requires a complete partition regardless of this flag.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import anchor_relation_profile, deterministic, orthogonal, topology, macro_anchor


DEFAULT_ALGORITHM_ID = deterministic.ALGORITHM_ID


@dataclass(frozen=True)
class StrategyDescriptor:
    algorithm_id: str
    algorithm_version: str
    strategy: Callable
    resolve_parameters: Callable
    allow_unassigned: bool = False

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.algorithm_id, self.algorithm_version)):
            raise ValueError("Strategy identity and version must be nonempty strings")
        if not callable(self.strategy) or not callable(self.resolve_parameters):
            raise ValueError("A strategy and parameter resolver must be callable")
        if type(self.allow_unassigned) is not bool:
            raise ValueError("allow_unassigned must be a boolean capability")


_strategies: dict[str, StrategyDescriptor] = {}


def register_strategy(descriptor: StrategyDescriptor, *, replace: bool = False) -> None:
    """Register a Python strategy explicitly; duplicate IDs require opt-in replacement."""
    if not isinstance(descriptor, StrategyDescriptor):
        raise TypeError("Expected a StrategyDescriptor")
    if descriptor.algorithm_id in _strategies and not replace:
        raise ValueError(f"Clustering algorithm already registered: {descriptor.algorithm_id}")
    _strategies[descriptor.algorithm_id] = descriptor


def get_registered_strategies() -> dict[str, StrategyDescriptor]:
    """Return an independent registry snapshot for discovery and CLI choices."""
    return dict(_strategies)


def get_strategy(algorithm_id: str | None = None) -> StrategyDescriptor:
    selected = DEFAULT_ALGORITHM_ID if algorithm_id is None else algorithm_id
    if not isinstance(selected, str) or selected not in _strategies:
        raise ValueError(f"Unknown clustering algorithm: {selected!r}")
    return _strategies[selected]


for _module, _strategy, _allow_unassigned in (
    (deterministic, deterministic.deterministic_strategy, False),
    (topology, topology.topology_strategy, False),
    (anchor_relation_profile, anchor_relation_profile.anchor_relation_strategy, True),
    (macro_anchor, macro_anchor.macro_anchor_strategy, True),
):
    register_strategy(StrategyDescriptor(
        _module.ALGORITHM_ID, _module.ALGORITHM_VERSION, _strategy,
        _module.resolve_parameters, allow_unassigned=_allow_unassigned,
    ))

for _id, _strategy in (('anchor_basin', orthogonal.anchor_basin_strategy),
                       ('domain_first', orthogonal.domain_first_strategy)):
    register_strategy(StrategyDescriptor(_id, '1', _strategy, anchor_relation_profile.resolve_parameters, True))

register_strategy(StrategyDescriptor('macro_workload', '1', macro_anchor.macro_workload_strategy,
                                     macro_anchor.resolve_parameters, True))
