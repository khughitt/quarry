"""ENA portal API, result=study; --organism searches the taxon's subtree (tax_tree), a name resolved to its id through ENA's taxonomy first. Phrases compile to exact-equality clauses: a
wildcard cannot contain '-', '.' or a space and matches substrings. Every search asks the
count endpoint too, and a listing shorter than the count fails; so does a filereport listing
fewer run rows than the read_run count names."""
from __future__ import annotations

import json
import re
from urllib.parse import quote

from quarry.adapters.base import NO_TIME, Prepared
from quarry.catalog import Resource, Route
from quarry.errors import QuarryError
from quarry.files import File
from quarry.http import Client, UpstreamError
from quarry.ids import Curie
from quarry.query import Query
from quarry.results import Coverage, Result, completeness

FIELDS = ("study_accession,secondary_study_accession,study_alias,study_title,study_description,"
          "tax_id,scientific_name,first_public")
GSE = re.compile(r"^GSE[1-9][0-9]*$")
TAXON = re.compile(r"^ncbitaxon:(\d+)$", re.IGNORECASE)
SHOW_FIELD = {"bioproject": "study_accession", "insdc.sra": "secondary_study_accession"}


def _quote(text: str) -> str:
    """Shared phrases are literal. ENA reads `*` as a wildcard and cannot carry a double quote,
    and documents no escape for either, so both are refused; --native sends ENA syntax as is."""
    for char, what in (('"', "a double quote"), ("*", "`*`, ENA's wildcard")):
        if char in text:
            raise QuarryError("unsupported_filter", f"an ENA phrase cannot contain {what}: {text!r}; use --native")
    return f'"{text}"'


def compile_query(query: Query, taxon: str | None = None) -> str:
    """`taxon` is the id an organism name resolved to (resolve_taxon); a CURIE carries its own.
    tax_tree reaches the taxon and every taxon below it."""
    if query.native is not None:
        return query.native
    terms = " OR ".join(f"study_title={q} OR study_description={q}" for q in map(_quote, query.phrases))
    clauses = [f"({terms})"]
    organism = query.filters.get("organism")
    if organism:
        curie = TAXON.match(organism)
        if curie is None and taxon is None:
            raise ValueError(f"the organism name {organism!r} compiles only after resolve_taxon")
        clauses.append(f"tax_tree({curie.group(1) if curie else taxon})")
    if query.since:
        clauses.append(f"first_public>={query.since.isoformat()}")
    if query.until:
        clauses.append(f"first_public<={query.until.isoformat()}")
    return " AND ".join(clauses)


def _deferred_name(query: Query) -> str | None:
    """The organism name execute resolves before compiling, or None for a CURIE or no organism.
    compile_query then runs only after a request, so every refusal it would make is made here
    first: each phrase and the name pass _quote (static refusals precede requests)."""
    organism = query.filters.get("organism")
    if not organism or TAXON.match(organism):
        return None
    for text in (*query.phrases, organism):
        _quote(text)
    return organism


def _resolve_taxon_record(client: Client, route: Route, name: str) -> dict:
    """The one taxon record ENA's taxonomy gives a scientific or common name, case-insensitively:
    not_found for none (an empty list or a 404), ambiguous_id naming each candidate for several."""
    response = client.request(route, "GET", f"any-name/{quote(name, safe='')}", accept=frozenset({404}))
    if response.status_code == 404:
        raise QuarryError("not_found", f"ENA's taxonomy has no taxon named {name!r}")
    try:
        taxa = json.loads(response.text)
    except ValueError:
        raise UpstreamError("ena taxonomy: not JSON") from None
    if type(taxa) is not list or any(
            type(t) is not dict or type(t.get("taxId")) is not str or not re.fullmatch(r"[0-9]+", t["taxId"])
            or type(t.get("scientificName")) is not str or not t["scientificName"]
            or type(t.get("rank", "")) is not str for t in taxa):
        raise UpstreamError("ena taxonomy: expected a list of taxa with a numeric taxId and a scientificName")
    if not taxa:
        raise QuarryError("not_found", f"ENA's taxonomy has no taxon named {name!r}")
    distinct: dict[str, dict] = {}
    for t in taxa:
        distinct.setdefault(t["taxId"], t)                 # the same taxon can repeat under several names
    if len(distinct) > 1:
        named = ", ".join(f"ncbitaxon:{t['taxId']} ({t['scientificName']}, {t.get('rank') or 'no rank'})"
                          for t in distinct.values())
        raise QuarryError("ambiguous_id", f"{name!r} names {len(distinct)} taxa: {named}; pass one as --organism")
    return next(iter(distinct.values()))


def resolve_taxon(client: Client, route: Route, name: str) -> str:
    """The one taxon id ENA's taxonomy gives a scientific or common name, case-insensitively:
    not_found for none (an empty list or a 404), ambiguous_id naming each candidate for several."""
    return _resolve_taxon_record(client, route, name)["taxId"]


def resolve_scientific_name(client: Client, route: Route, name: str) -> str:
    """The one scientific name ENA's taxonomy gives a scientific or common name, case-insensitively:
    not_found for none (an empty list or a 404), ambiguous_id naming each candidate for several."""
    return _resolve_taxon_record(client, route, name)["scientificName"]


OPTIONAL_TEXT = ("secondary_study_accession", "study_alias", "study_title", "study_description",
                 "tax_id", "scientific_name", "first_public")


def _valid(d: dict) -> dict:
    """The fields _row reads, checked: a malformed value is the upstream's fault, never a crash."""
    if type(d.get("study_accession")) is not str or not d["study_accession"].startswith("PRJ"):
        raise UpstreamError("ena search: study_accession must be text starting with PRJ")
    for name in OPTIONAL_TEXT:
        if d.get(name) is not None and type(d[name]) is not str:
            raise UpstreamError(f"ena search: {name} is not text")
    if d.get("tax_id") and not re.fullmatch(r"[0-9]+", d["tax_id"]):
        raise UpstreamError("ena search: tax_id is not a number")
    return d


def _row(d: dict) -> Result:
    d = _valid(d)
    xrefs = [f"insdc.sra:{s}" for s in (d.get("secondary_study_accession") or "").split(";") if s]
    if GSE.fullmatch(d.get("study_alias") or ""):
        xrefs.append(f"geo:{d['study_alias']}")
    biology = {}
    if d.get("scientific_name"):
        biology["organism"] = d["scientific_name"]
    if d.get("tax_id"):
        biology["taxon"] = f"ncbitaxon:{d['tax_id']}"
    return Result(id=f"bioproject:{d['study_accession']}", resource="ena", kind="dataset",
                  title=d.get("study_title") or "", date=d.get("first_public") or None,
                  summary=d.get("study_description") or None, xrefs=tuple(xrefs),
                  domain_fields={"biology": biology} if biology else {})


def _count(text: str) -> int:
    """The count endpoint answers `count\\n<n>`."""
    words = text.split()
    if len(words) != 2 or words[0] != "count" or not re.fullmatch(r"[0-9]+", words[1]):
        raise UpstreamError("ena count: expected 'count <n>'")
    try:
        return int(words[1])
    except ValueError:
        raise UpstreamError("ena count: count is too large") from None


def _rows(text: str) -> list[dict]:
    if not text.strip():
        return []                                      # no matches: ENA answers an empty body
    try:
        data = json.loads(text)
    except ValueError:
        raise UpstreamError("ena search: not JSON") from None
    if type(data) is not list or any(type(d) is not dict for d in data):
        raise UpstreamError("ena search: expected a list of studies")
    return data


FILE_FIELDS = ("run_accession,fastq_ftp,fastq_md5,fastq_bytes,submitted_ftp,submitted_md5,submitted_bytes,"
               "sra_ftp,sra_md5,sra_bytes")
FTP_HOST = "ftp.sra.ebi.ac.uk/"
RUN = re.compile(r"^[SED]RR\d+$")


def _split(d: dict, key: str) -> list[str]:
    value = d.get(key)
    if value is None or value == "":
        return []
    if type(value) is not str:
        raise UpstreamError(f"ena filereport: {key} is not text")
    return value.split(";")


def _files(rows: list[dict]) -> list[File]:
    """One File per path in the run's fastq, submitted and sra columns, named <run>/<basename>; md5 and
    bytes align by index."""
    files = []
    for d in rows:
        if type(d.get("run_accession")) is not str or not RUN.match(d["run_accession"]):
            raise UpstreamError("ena filereport: run_accession is not a run accession")
        for kind in ("fastq", "submitted", "sra"):
            paths, md5s, sizes = (_split(d, f"{kind}_{suffix}") for suffix in ("ftp", "md5", "bytes"))
            if not paths:
                continue
            if len(md5s) not in (0, len(paths)) or len(sizes) not in (0, len(paths)):
                raise UpstreamError(f"ena filereport: {kind} paths, md5s and sizes disagree for {d['run_accession']}")
            for i, path in enumerate(paths):
                if not path.startswith(FTP_HOST):
                    raise UpstreamError("ena filereport: a file is not under ftp.sra.ebi.ac.uk")
                if sizes and not re.fullmatch(r"[0-9]+", sizes[i]):
                    raise UpstreamError("ena filereport: a size is not a number")
                # under the run: submitted basenames repeat across runs, and a request needs unique names
                files.append(File(name=f"{d['run_accession']}/{path.rsplit('/', 1)[-1]}", urls=(f"https://{path}", f"ftp://{path}"),
                                  size=int(sizes[i]) if sizes else None, checksums={"md5": md5s[i]} if md5s else {}))
    return files


class Ena:
    match = "exact"
    filters = frozenset({"organism"})
    phrases = "required"
    time_relations = NO_TIME

    def __init__(self, resource: Resource):
        self.resource = resource
        self.route, self.taxonomy = resource.routes[0], resource.routes[1]

    def search(self, client: Client, query: Query) -> tuple[Coverage, list[Result]]:
        return self.prepare(query).execute(client)

    def unexpressed(self, query: Query) -> str | None:
        return None

    def prepare(self, query: Query) -> Prepared:
        name = _deferred_name(query)
        compiled = None if name else compile_query(query)

        def execute(client: Client) -> tuple[Coverage, list[Result]]:
            q = compiled if compiled is not None else compile_query(query, resolve_taxon(client, self.taxonomy, name))
            total = _count(client.request(self.route, "GET", "count", params={"result": "study", "query": q}).text)
            listing = client.request(self.route, "GET", "search", params={
                "result": "study", "query": q, "fields": FIELDS, "format": "json", "limit": query.limit or 0}).text
            rows = [_row(d) for d in _rows(listing)]
            complete = completeness(total=total, returned=len(rows), limit=query.limit, short_page=False)
            match = "native" if query.native is not None else self.match
            return Coverage(self.resource.id, q, match, total, len(rows), complete), rows

        return Prepared(compiled, execute)

    def show(self, client: Client, curie: Curie) -> Result:
        field = SHOW_FIELD[curie.prefix]
        listing = client.request(self.route, "GET", "search", params={
            "result": "study", "query": f'{field}="{curie.local}"', "fields": FIELDS, "format": "json", "limit": 2}).text
        rows = _rows(listing)
        if not rows:
            raise QuarryError("not_found", f"{curie} is not in ENA")
        return _row(rows[0])

    def files(self, client: Client, curie: Curie) -> tuple[Result, list[File]]:
        record = self.show(client, curie)             # not_found before the file report
        # the filereport can come back short during an outage, and a short list taken for the
        # study's whole set of files is a partial dataset acquired as the record: the portal's
        # count of the study's read runs (result=read_run) names the rows a full listing holds.
        total = _count(client.request(self.route, "GET", "count", params={
            "result": "read_run", "query": f'{SHOW_FIELD[curie.prefix]}="{curie.local}"'}).text)
        listing = client.request(self.route, "GET", "filereport", params={
            "accession": curie.local, "result": "read_run", "fields": FILE_FIELDS, "format": "json", "limit": 0}).text
        rows = _rows(listing)
        if len(rows) != total:
            raise QuarryError("incomplete_listing", f"{curie}: ENA's filereport listed {len(rows)} of {total} runs")
        return record, _files(rows)


def make(resource: Resource) -> Ena:
    if len(resource.routes) < 2:
        raise QuarryError("catalog_invalid", f"the {resource.id} resource has no taxonomy route: "
                                             "the adapter resolves an --organism name to a taxon id through it")
    return Ena(resource)
