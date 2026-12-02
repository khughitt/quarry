"""Recording controls for DOI registration metadata and index lookups."""
from quarry.errors import QuarryError
from quarry.ids import Curie
from quarry.query import Query

CROSSREF = Curie("doi", "10.1002/rmv.2424")
DATACITE = Curie("doi", "10.5281/zenodo.21628233")
UNREGISTERED = Curie("doi", "10.1002/quarry-1fe475-unregistered-control")


def doi_search(adapter, client, local, expected):
    coverage, rows = adapter.search(client, Query(doi=local))
    assert coverage.complete == "total"
    assert [row.id for row in rows] == expected
    return coverage, rows


def show_crossref(adapter, client):
    record = adapter.show(client, CROSSREF)
    assert record.id == str(CROSSREF) and record.date == "2023-01-27"
    assert record.kind == "publication"
    assert record.title and record.summary and record.domain_fields["core"]["publisher"]
    return record


def show_datacite(adapter, client):
    record = adapter.show(client, DATACITE)
    assert record.id == "doi:10.5281/ZENODO.21628233" and record.date == "2026-07-27"
    assert record.kind == "dataset"
    assert record.title and record.domain_fields["core"]["publisher"]
    return record


def show_unregistered(adapter, client):
    try:
        adapter.show(client, UNREGISTERED)
    except QuarryError as error:
        if error.kind == "not_found":
            return
        raise
    raise ValueError("unregistered DOI control now resolves; select a new unused DOI")


SCENARIOS = {
    "show-crossref": show_crossref,
    "show-datacite": show_datacite,
    "show-unregistered": show_unregistered,
}
