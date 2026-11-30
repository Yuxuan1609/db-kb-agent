from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True)
class Domain:
    """Hierarchical domain identifier. Frozen for use as dict key."""
    path: str
    level: str = "specific"

    @property
    def is_general(self) -> bool:
        return self.level == "general"

    @property
    def parent(self) -> Domain | None:
        parts = self.path.rsplit("/", 1)
        if len(parts) == 1:
            return None
        return Domain(parts[0], "general")
