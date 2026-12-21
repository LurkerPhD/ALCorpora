"""Canonical unique CTest ID assignment shared between flat_cmake and suite discovery.

A project that builds multiple sub-projects into one protocol can legitimately
register two distinct test commands under the same raw ``name`` (for example,
028-tblite declares ``multicharge-tester model`` and ``dftd4-tester model``
both named ``model``).  ``CTest`` refuses duplicate names inside one
``CTestTestfile.cmake``, so silently skipping the second entry drops real test
coverage while discovery still counts it.

Assigning IDs deterministically here ensures ``flat_cmake`` and
``verify.suite._discover_registered`` agree 1-to-1 on every registered test.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def assign_registered_test_ids(tests: Sequence[dict[str, Any]]) -> list[str]:
    """Return one unique CTest ID per entry in *tests* (order-preserving)."""
    raw_names = {
        str(t.get('name') or '')
        for t in tests
        if str(t.get('name') or '')
    }
    assigned_set: set[str] = set()
    ids: list[str] = []
    for i, t in enumerate(tests):
        raw = str(t.get('name') or '') or f'case{i}'
        if raw not in assigned_set:
            cid = raw
        else:
            k = 2
            while True:
                cand = f'{raw}__dup{k}'
                if cand not in assigned_set and cand not in raw_names:
                    cid = cand
                    break
                k += 1
        assigned_set.add(cid)
        ids.append(cid)
    return ids
