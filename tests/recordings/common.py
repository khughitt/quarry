"""Shared recording controls for repository search and literature lookup."""
from datetime import date

from quarry.query import Query

CORE_MYELOMA = Query(phrases=("multiple myeloma",), since=date(2026, 9, 1), until=date(2026, 10, 10))


def doi_search(adapter, client, local, expected):
    coverage, rows = adapter.search(client, Query(doi=local))
    assert coverage.complete == "total"
    assert [row.id for row in rows] == expected
    return coverage, rows
