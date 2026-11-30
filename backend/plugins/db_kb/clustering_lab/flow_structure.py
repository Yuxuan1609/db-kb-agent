"""Structural tests shared by evaluation and clustering on their own ID spaces."""
from itertools import combinations


def dispersed_consumers(table, reader_families, writes_by_family, core_tables):
    """Independent downstream jobs must have disjoint observed core outputs.

    Repeated readers that all prepare the same main table count as one flow.
    This family-level signal does not assert any new table-level lineage.
    """
    outputs = [(writes_by_family.get(f, set()) & core_tables) - {table} for f in reader_families]
    return any(a.isdisjoint(b) for a, b in combinations((s for s in outputs if s), 2))
