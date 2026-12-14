"""BioStudies: studies across every collection, ArrayExpress ids under arrayexpress:,
the BioModels and EMPIAR collections under their own archives' prefixes, and the rest under
biostudies:. Phrases are quoted and ORed in `query`, dates go in the query
as release_date, the organism is the facet.organism parameter, and totals count only when
BioStudies says they are exact."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from quarry.adapters.base import NO_TIME, Prepared
from quarry.adapters.ena import resolve_scientific_name
from quarry.catalog import Resource
from quarry.errors import QuarryError
from quarry.files import File
from quarry.http import Client, UpstreamError
from quarry.ids import Curie, Registry
from quarry.query import Query
from quarry.results import Coverage, Result, completeness, distinct

CAP = 100
FILE_LIST_WINDOW = 10_000   # a study with more files than this keeps them in lists of hundreds of MB
ARCHIVE_PREFIXES = ("arrayexpress", "biostudies", "biomodels.db")  # search accession classification order
EMPIAR = re.compile(r"^EMPIAR-(\d+)$")                         # empiar's local id is the digits
EGEOD = re.compile(r"^E-GEOD-([1-9][0-9]*)$")
EPMC = re.compile(r"^S-EPMC(\d+)$")
GEO = re.compile(r"^G(?:SE|PL)[1-9][0-9]*$")
TAXON = re.compile(r"^ncbitaxon:", re.IGNORECASE)
HIT_STRINGS = ("title", "release_date", "content")


def _quote(text: str) -> str:
    if '"' in text:
        raise QuarryError("unsupported_filter", f"a BioStudies phrase cannot contain a double quote: {text!r}; use --native")
    return f'"{text}"'


def unexpressed(query: Query) -> str | None:
    """facet.organism takes a label, so a taxon CURIE cannot be carried: skipped from a default set,
    refused under --in."""
    organism = query.filters.get("organism")
    if organism and TAXON.match(organism):
        return f"biostudies filters organisms by name, not {organism}"
    return None


def compile_query(query: Query, organism: str | None = None) -> tuple[str, dict[str, str]]:
    """(the query string, the other search parameters). `organism` is the scientific name
    an organism filter resolved to (resolve_scientific_name)."""
    reason = unexpressed(query)
    if reason is not None:
        raise QuarryError("unsupported_filter", f"{reason}; give the taxon name")
    if query.filters.get("organism"):
        if organism is None:
            raise ValueError(f"the organism name {query.filters['organism']!r} compiles only after resolve_scientific_name")
        params = {"facet.organism": organism}
    else:
        params = {}
    if query.native is not None:
        return query.native, params
    q = " OR ".join(_quote(p) for p in query.phrases)
    if query.since or query.until:
        q = f"({q}) AND release_date:[{query.since or '1800-01-01'} TO {query.until or '3000-12-31'}]"
    return q, params


def _deferred_organism(query: Query) -> str | None:
    """The organism name execute resolves before compiling, or None when no organism is set.
    Every static refusal compile_query would make happens here before any request."""
    reason = unexpressed(query)
    if reason is not None:
        raise QuarryError("unsupported_filter", f"{reason}; give the taxon name")
    organism = query.filters.get("organism")
    if not organism:
        return None
    if query.native is None:
        for phrase in query.phrases:
            _quote(phrase)
    return organism


def _id(accession: str, registry: Registry | None = None) -> str:
    reg = registry or Registry.default()
    for prefix in ARCHIVE_PREFIXES:
        scheme = reg.scheme(prefix)
        if scheme.pattern is not None and scheme.matches(accession):
            return f"{scheme.prefix}:{accession}"
    if m := EMPIAR.match(accession):
        return f"empiar:{m.group(1)}"
    raise UpstreamError(f"biostudies: accession {accession!r} matches no archive quarry knows "
                        "(biostudies, arrayexpress, biomodels.db, empiar)")


def _row(h: dict, organism: str | None) -> Result:
    if type(h.get("accession")) is not str:
        raise UpstreamError("biostudies search: a hit has no accession")
    for name in HIT_STRINGS:
        if h.get(name) is not None and type(h[name]) is not str:
            raise UpstreamError(f"biostudies search: {name} is not text")
    acc = h["accession"]
    xrefs = [f"geo:GSE{m.group(1)}" for m in [EGEOD.fullmatch(acc)] if m]
    paper = EPMC.match(acc)
    return Result(id=_id(acc), resource="biostudies", kind="dataset", title=h.get("title") or "",
                  date=h.get("release_date") or None, summary=h.get("content") or None, xrefs=tuple(xrefs),
                  publication=f"pmc:PMC{paper.group(1)}" if paper else None,
                  domain_fields={"biology": {"organism": organism}} if organism else {})


def _json(text: str, what: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        raise UpstreamError(f"biostudies {what}: not JSON") from None
    if type(data) is not dict:
        raise UpstreamError(f"biostudies {what}: expected a JSON object")
    return data


def _json_array(text: str, what: str) -> list[dict]:
    try:
        data = json.loads(text)
    except ValueError:
        raise UpstreamError(f"biostudies {what}: not JSON") from None
    if type(data) is not list or any(type(e) is not dict for e in data):
        raise UpstreamError(f"biostudies {what}: expected a JSON array of file entries")
    return data


def _page(text: str) -> dict:
    data = _json(text, "search")
    if (type(data.get("hits")) is not list or any(type(h) is not dict for h in data["hits"])
            or type(data.get("totalHits")) is not int or type(data.get("isTotalHitsExact")) is not bool):
        raise UpstreamError("biostudies search: expected hits, totalHits and isTotalHitsExact")
    return data


def _attributes(items: object) -> dict[str, str]:
    """name -> value over a BioStudies attribute list; later names win."""
    out: dict[str, str] = {}
    for item in items if type(items) is list else []:
        if type(item) is dict and type(item.get("name")) is str and type(item.get("value")) is str:
            out[item["name"]] = item["value"]
    return out


def _collect(node: object, key: str) -> Iterator[dict]:
    """Every dict under `key` anywhere in the document; BioStudies nests them in lists of lists."""
    if type(node) is dict:
        for name, value in node.items():
            if name == key:
                yield from _leaves(value)
            else:
                yield from _collect(value, key)
    elif type(node) is list:
        for item in node:
            yield from _collect(item, key)


def _file_lists(node: object) -> Iterator[str]:
    """Every section's File List attribute value: a JSON array of file entries at <httpLink>/Files/<value>."""
    if type(node) is dict:
        for item in node.get("attributes") if type(node.get("attributes")) is list else []:
            if type(item) is dict and item.get("name") == "File List" and type(item.get("value")) is str:
                yield item["value"]
        for name, value in node.items():
            if name not in ("attributes", "files", "links"):
                yield from _file_lists(value)
    elif type(node) is list:
        for item in node:
            yield from _file_lists(item)


def _entry(entry: dict, what: str) -> tuple[str, int | None, str]:
    if type(entry.get("type")) is not str:
        raise UpstreamError(f"biostudies {what}: a file entry has no type")
    if entry["type"] not in ("file", "directory"):
        raise UpstreamError(f"biostudies {what}: a file entry has type {entry['type']!r}, neither file nor directory")
    if type(entry.get("path")) is not str or not entry["path"]:
        raise UpstreamError(f"biostudies {what}: a file has no path")
    size = entry.get("size")
    if size is not None and (type(size) is not int or size < 0):
        raise UpstreamError(f"biostudies {what}: a file size is not a number")
    return entry["path"], size, entry["type"]


def _leaves(value: object) -> Iterator[dict]:
    if type(value) is dict:
        yield value
    elif type(value) is list:
        for item in value:
            yield from _leaves(item)


class Biostudies:
    match = "expanded"
    filters = frozenset({"organism"})
    phrases = "required"
    time_relations = NO_TIME

    def __init__(self, resource: Resource):
        self.resource = resource
        self.route, self.taxonomy = resource.routes[0], resource.routes[1]

    def search(self, client: Client, query: Query) -> tuple[Coverage, list[Result]]:
        return self.prepare(query).execute(client)

    def unexpressed(self, query: Query) -> str | None:
        return unexpressed(query)

    def prepare(self, query: Query) -> Prepared:
        name = _deferred_organism(query)
        compiled = None if name is not None else compile_query(query)
        prepared_native = None if compiled is None else compiled[0]

        def execute(client: Client) -> tuple[Coverage, list[Result]]:
            if name is not None:
                organism = resolve_scientific_name(client, self.taxonomy, name)
                q, params = compile_query(query, organism)
                native = f"{q} facet.organism={organism}"
            else:
                assert compiled is not None
                q, params = compiled
                organism = None
                native = q
            size = min(CAP, query.limit) if query.limit else CAP
            rows, page, exact_total = [], 1, None
            while True:
                data = _page(client.request(self.route, "GET", "search",
                                            params={"query": q, "pageSize": size, "page": page, **params}).text)
                hits = data["hits"]
                exact_total = data["totalHits"] if data["isTotalHitsExact"] else None
                rows += [_row(h, organism) for h in hits]
                short = len(hits) < size
                if short or (query.limit and len(rows) >= query.limit) or (exact_total is not None and len(rows) >= exact_total):
                    break
                page += 1
            rows = distinct(rows)
            rows = rows[:query.limit] if query.limit else rows
            complete = completeness(total=exact_total, returned=len(rows), limit=query.limit, short_page=short)
            match = "native" if query.native is not None else self.match
            warnings = (
                f"biostudies matches the organism label {organism} only, not its subtaxa or studies with no organism",
            ) if organism else ()
            return Coverage(self.resource.id, native, match, exact_total, len(rows), complete, warnings=warnings), rows

        return Prepared(prepared_native, execute)

    def _study(self, client: Client, curie: Curie) -> tuple[Result, list[tuple[str, int | None, str]], list[str]]:
        """The record, its inline (path, size, type) entries, type being "file" or "directory",
        and the file lists that hold the rest."""
        response = client.request(self.route, "GET", f"studies/{curie.local}", accept=frozenset({404}))
        if response.status_code == 404:
            raise QuarryError("not_found", f"{curie} is not in BioStudies")
        doc = _json(response.text, "study")
        if type(doc.get("accno")) is not str or doc["accno"].upper() != curie.local.upper() or type(doc.get("section")) is not dict:
            raise UpstreamError(f"biostudies study: the document for {curie.local} does not name it (accno) with a section")
        attrs = _attributes(doc.get("attributes")) | _attributes(doc["section"].get("attributes"))
        xrefs = [f"geo:GSE{m.group(1)}" for m in [EGEOD.fullmatch(curie.local)] if m]
        xrefs += [f"geo:{link['url']}" for link in _collect(doc, "links")
                  if _attributes(link.get("attributes")).get("Type") == "GEO" and type(link.get("url")) is str
                  and GEO.fullmatch(link["url"])]
        xrefs = list(dict.fromkeys(xrefs))
        paper = EPMC.match(curie.local)
        organism = attrs.get("Organism")
        record = Result(id=str(curie), resource="biostudies", kind="dataset", title=attrs.get("Title") or "",
                        date=attrs.get("ReleaseDate") or None, summary=attrs.get("Description") or None, xrefs=tuple(xrefs),
                        publication=f"pmc:PMC{paper.group(1)}" if paper else None,
                        domain_fields={"biology": {"organism": organism}} if organism else {})
        entries = [_entry(entry, "study") for entry in _collect(doc, "files")]
        return record, entries, list(_file_lists(doc))

    def show(self, client: Client, curie: Curie) -> Result:
        return self._study(client, curie)[0]

    def files(self, client: Client, curie: Curie) -> tuple[Result, list[File]]:
        record, entries, lists = self._study(client, curie)
        info = _json(client.request(self.route, "GET", f"studies/{curie.local}/info").text, "info")
        base = info.get("httpLink")
        if type(base) is not str or not base.startswith("https://"):
            raise UpstreamError("biostudies info: no https link to the study's files")
        total = info.get("files")
        if type(total) is not int or total < 0:
            raise UpstreamError("biostudies info: no file count")
        urls = [f"{base.rstrip('/')}/Files/{quote(name)}" for name in lists]
        if lists and total > FILE_LIST_WINDOW:
            raise QuarryError("too_many_results", f"{curie} has {total} files, more than the {FILE_LIST_WINDOW} quarry "
                                                  f"reads from BioStudies file lists; the lists are {', '.join(urls)}")
        for url in urls:
            listed = _json_array(client.request(self.route, "GET", url).text, f"file list {url}")
            entries += [_entry(entry, f"file list {url}") for entry in listed]
        if len(entries) != total:
            raise QuarryError("incomplete_listing", f"{curie}: BioStudies listed {len(entries)} of {total} files")
        ftp = [info["ftpLink"]] if type(info.get("ftpLink")) is str and info["ftpLink"].startswith("ftp://") else []
        files = []
        for path, size, kind in entries:
            # <httpLink>/Files/<path> does not serve a directory, so a directory carries its ftp location
            # only; --acquisition then refuses it by name unless --file leaves it out.
            if kind == "directory":
                files.append(File(name=path, urls=tuple(f"{b.rstrip('/')}/Files/{quote(path)}" for b in ftp), size=size,
                                  media_type="inode/directory"))
            else:
                files.append(File(name=path, urls=tuple(f"{b.rstrip('/')}/Files/{quote(path)}" for b in [base] + ftp),
                                  size=size))
        return record, files


def make(resource: Resource) -> Biostudies:
    if len(resource.routes) < 2:
        raise QuarryError("catalog_invalid", f"the {resource.id} resource has no taxonomy route: "
                                             "the adapter normalises an --organism name through it")
    return Biostudies(resource)


__all__ = ["acquisition_seeds", "make", "successors"]

_ARRAYEXPRESS_SEARCH = "/ArrayExpress/search"
_COUNT_BEFORE = "counts/before.json"
_COUNT_AFTER = "counts/after.json"
_ARRAYEXPRESS_ACCESSION = re.compile(r"^[AEP]-[A-Za-z0-9_]{4}-[0-9]+$")
_LISTING_MEMBER = re.compile(r"listings/page-([1-9][0-9]*)\.json")
_DETAIL_MEMBER = re.compile(r"studies/([^/]+)\.json")


def acquisition_seeds(base: str, parameters: dict) -> list[dict]:
    organism = parameters["facet.organism"]
    if organism != "Homo sapiens":
        raise ValueError("BioStudies traversal requires facet.organism=Homo sapiens")
    size = parameters["pageSize"]
    if type(size) is not int or not 1 <= size <= CAP:
        raise ValueError(f"BioStudies traversal requires an integer pageSize from 1 to {CAP}")
    query = urlencode({"facet.organism": organism, "page": 1, "pageSize": 1})
    return [{"url": f"{base}{_ARRAYEXPRESS_SEARCH}?{query}", "member": _COUNT_BEFORE}]


def _listing_request(search_url: str, parameters: dict, ordinal: int, cursor: str | None = None) -> dict:
    query = {"facet.organism": parameters["facet.organism"], "pageSize": parameters["pageSize"],
             "pagination": "cursor"}
    if cursor is not None:
        query["cursor"] = cursor
    return {"url": f"{search_url}?{urlencode(query)}", "member": f"listings/page-{ordinal}.json"}


def _listing_children(plan: dict, request: dict, data: dict, ordinal: int) -> list[dict]:
    hits = data.get("hits")
    if not isinstance(hits, list):
        raise ValueError("BioStudies listing requires a hits list")
    cursor = data.get("nextCursor")
    if "nextCursor" not in data or (cursor is not None and (not isinstance(cursor, str) or not cursor)):
        raise ValueError("BioStudies listing requires nextCursor as null or a nonempty string")

    count_url = plan["seeds"][0]["url"]
    search_url = count_url.split("?", 1)[0]
    base = search_url.removesuffix(_ARRAYEXPRESS_SEARCH)
    children = []
    accessions = set()
    for hit in hits:
        accession = hit.get("accession") if isinstance(hit, dict) else None
        if not isinstance(accession, str) or not _ARRAYEXPRESS_ACCESSION.fullmatch(accession):
            raise ValueError(f"invalid ArrayExpress accession {accession!r}")
        if accession in accessions:
            raise ValueError(f"duplicate ArrayExpress accession {accession!r}")
        accessions.add(accession)
        children.append({"url": f"{base}/studies/{accession}", "member": f"studies/{accession}.json"})

    if cursor is None:
        children.append({"url": count_url, "member": _COUNT_AFTER})
    else:
        if not hits:
            raise ValueError("empty BioStudies listing has a continuation")
        request_cursor = dict(parse_qsl(urlsplit(request["url"]).query)).get("cursor")
        if cursor == request_cursor:
            raise ValueError("BioStudies listing repeats its request cursor")
        children.append(_listing_request(search_url, plan["parameters"], ordinal + 1, cursor))
    return children


def successors(plan: dict, request: dict, path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_bytes())
    except json.JSONDecodeError:
        raise ValueError("BioStudies response is not JSON") from None
    if not isinstance(data, dict):
        raise ValueError("BioStudies response must be a JSON object")

    member = request["member"]
    if member in (_COUNT_BEFORE, _COUNT_AFTER):
        total = data.get("totalHits")
        if (type(total) is not int or total < 0 or data.get("isTotalHitsExact") is not True
                or type(data.get("page")) is not int or data["page"] != 1
                or type(data.get("pageSize")) is not int or data["pageSize"] != 1):
            raise ValueError(f"BioStudies count {member} requires an exact total on page 1 at size 1")
        if member == _COUNT_BEFORE:
            search_url = plan["seeds"][0]["url"].split("?", 1)[0]
            return [_listing_request(search_url, plan["parameters"], 1)]
        return []

    if listing := _LISTING_MEMBER.fullmatch(member):
        return _listing_children(plan, request, data, int(listing[1]))
    if (detail := _DETAIL_MEMBER.fullmatch(member)) and _ARRAYEXPRESS_ACCESSION.fullmatch(detail[1]):
        if data.get("accno") != detail[1] or not isinstance(data.get("section"), dict):
            raise ValueError(f"BioStudies detail {member} requires the requested accno and a section object")
        return []
    raise ValueError(f"unknown BioStudies traversal member {member!r}")
