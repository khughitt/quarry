"""Resolve DOI registration metadata through Crossref and DataCite CSL JSON."""
from datetime import date
from threading import Lock
from urllib.parse import quote

import httpx

from quarry.adapters.base import NO_TIME, Prepared
from quarry.catalog import Resource
from quarry.errors import QuarryError
from quarry.files import File
from quarry.http import Client, UpstreamError
from quarry.ids import Curie
from quarry.query import Query
from quarry.results import Coverage, Result

__all__ = ["make"]

_CSL_JSON = "application/vnd.citationstyles.csl+json"
_AGENCY_HOSTS = frozenset({"api.crossref.org", "data.crosscite.org"})
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_LOOKUP = Lock()
_SEARCH_REFUSAL = "doi has no search; use quarry show doi:<doi>"
# Crossref's transform can retain its own type names alongside CSL names.
_PUBLICATION_TYPES = frozenset({
    "article", "article-journal", "article-magazine", "article-newspaper", "book", "book-chapter",
    "book-part", "book-section", "book-series", "book-set", "chapter", "dissertation", "edited-book",
    "entry-dictionary", "entry-encyclopedia", "journal", "journal-article", "journal-issue",
    "journal-volume", "monograph", "pamphlet", "paper-conference", "peer-review", "periodical",
    "posted-content", "proceedings", "proceedings-article", "proceedings-series", "reference-book",
    "reference-entry", "report", "report-component", "report-series", "review", "review-book",
    "standard", "thesis",
})


def _check_redirect(target: httpx.URL) -> None:
    if target.scheme != "https" or target.host not in _AGENCY_HOSTS or target.port is not None or target.userinfo:
        raise QuarryError("metadata_unavailable", "DOI resolver did not direct to a supported HTTPS metadata service")


def _text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _kind(value: object) -> str:
    work_type = _text(value)
    if work_type == "dataset":
        return "dataset"
    return "publication" if work_type in _PUBLICATION_TYPES else "record"


def _issued(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    parts = value.get("date-parts")
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], list):
        return None
    first = parts[0]
    if not 1 <= len(first) <= 3 or any(type(part) is not int for part in first):
        return None
    try:
        year, month, day = (first + [1, 1])[:3]
        parsed = date(year, month, day)
    except (ValueError, OverflowError):
        return None
    # Date ranges use the start, with the precision provided by the agency.
    return parsed.isoformat()[:{1: 4, 2: 7, 3: 10}[len(first)]]


class _DoiAdapter:
    match = "exact"
    phrases = "optional"
    filters = frozenset()
    time_relations = NO_TIME

    def __init__(self, resource: Resource):
        self.resource = resource
        self.route, = resource.routes

    def unexpressed(self, query: Query) -> str:
        return _SEARCH_REFUSAL

    def prepare(self, query: Query) -> Prepared:
        raise QuarryError("unsupported_filter", _SEARCH_REFUSAL)

    def search(self, client: Client, query: Query) -> tuple[Coverage, list[Result]]:
        return self.prepare(query).execute(client)

    def show(self, client: Client, curie: Curie) -> Result:
        prefix, suffix = curie.local.split("/", 1)
        # The first slash separates prefix and suffix. Slashes in the suffix are DOI data.
        path = f"{quote(prefix, safe='')}/{quote(suffix, safe='')}"
        if suffix in (".", ".."):
            path = f"{prefix}/{suffix.replace('.', '%2E')}"
        try:
            with _LOOKUP:
                response = client.request(self.route, "GET", path, headers={"Accept": _CSL_JSON},
                                          accept=frozenset({404, 406}), check_redirect=_check_redirect)
        except UpstreamError as error:
            if error.status_code == 429:
                raise QuarryError("rate_limited", error.detail) from None
            raise
        if response.status_code == 404 and response.url.host == "doi.org":
            raise QuarryError("not_found", f"{curie} is not registered at doi.org")
        media = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if response.status_code != 200 or media != _CSL_JSON:
            raise QuarryError("metadata_unavailable", f"{curie}: no CSL JSON metadata (HTTP {response.status_code})")
        try:
            body = response.json()
        except ValueError:
            raise UpstreamError(f"{curie}: DOI service returned malformed CSL JSON") from None
        returned = body.get("DOI") if isinstance(body, dict) else None
        requested = curie.local.translate(_ASCII_LOWER)
        if not isinstance(returned, str) or returned.translate(_ASCII_LOWER) != requested:
            raise UpstreamError(f"{curie}: CSL JSON did not identify the requested DOI")

        publisher = _text(body.get("publisher"))
        return Result(
            id=f"doi:{requested}", resource=self.resource.id,
            kind=_kind(body.get("type")),
            title=_text(body.get("title")) or "",
            date=_issued(body.get("issued")), summary=_text(body.get("container-title")),
            domain_fields={"core": {"publisher": publisher}} if publisher else {},
        )

    def files(self, client: Client, curie: Curie) -> tuple[Result, list[File]]:
        return self.show(client, curie), []


def make(resource: Resource) -> _DoiAdapter:
    return _DoiAdapter(resource)
