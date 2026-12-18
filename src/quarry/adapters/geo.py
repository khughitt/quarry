"""GEO through E-utilities db=gds, the acc.cgi display, and the platform/series FTP mirrors:
phrases become quoted [All Fields] clauses over series (gse[ETYP]); series brief SOFT text,
HEAD-verified series matrices and opt-in suppl/filelist.txt supply series files and relations;
platform quick MINiML XML and HEAD-verified .annot.gz supply platform metadata and probe-annotation locators."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from typing import Literal

from quarry.adapters import eutils
from quarry.adapters.base import NO_TIME, Prepared
from quarry.catalog import Resource
from quarry.errors import QuarryError
from quarry.files import ArchiveInventory, File, InventoryMember
from quarry.http import Client, UpstreamError
from quarry.ids import Curie
from quarry.query import Query
from quarry.results import Coverage, Result, completeness

__all__ = ["Geo", "compile_query", "make"]

TAXON = re.compile(r"^ncbitaxon:(\d+)$", re.IGNORECASE)
GSE = re.compile(r"^GSE([1-9][0-9]*)$")
GPL = re.compile(r"^GPL([1-9][0-9]*)$")
UNSUPPORTED = re.compile(r"^G(?:SM|DS)[0-9]+$")
POS_INT = re.compile(r"^[1-9][0-9]*$")
PRJ = re.compile(r"^PRJ[DEN][A-Z]\d+$")
SRA = re.compile(r"^[SED]R[APRSXZ]\d+$")
FTP = "ftp://ftp.ncbi.nlm.nih.gov/"
SUPPL = re.compile(r"^!Series_supplementary_file = (\S+)$", re.M)
PLATFORM_LINE = re.compile(r"^!Series_platform_id(?![A-Za-z0-9_]).*$", re.M)
PLATFORM_ID = re.compile(r"^!Series_platform_id = (GPL[1-9][0-9]*)$")
RELATION = re.compile(r"^!Series_relation = (?:SuperSeries of|SubSeries of): (GSE[1-9][0-9]*)$", re.M)
TAXID = re.compile(r"^!Series_sample_taxid = ([0-9;]+)$", re.M)
ARCHIVE_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".zip")
FILELIST_HEADER = ["#Archive/File", "Name", "Time", "Size", "Type"]
STRINGS = ("title", "summary", "taxon", "pdat", "bioproject", "ptechtype", "gpl")
GPL_RELATIONS = frozenset({"Alternative to", "Affiliated with"})

_ACCESSION = re.compile(r"GSM[1-9][0-9]*")
_SAMPLE_ATTRIBUTE = re.compile(r"!Sample_([A-Za-z0-9_/]+)[ \t]*=(.*)")
_SAMPLE_FIELDS = frozenset({"title", "platform_id", "type", "data_processing"})
_CHANNEL_FIELD = re.compile(r"(?:characteristics|source_name|molecule|organism)_ch[1-9][0-9]*")
_CHARACTERISTIC_SEPARATOR = re.compile(r":(?:[ \t]+|$)")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def _plain(text: str) -> str:
    return eutils.literal(text, "a GEO organism name")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_geo_curie(curie: Curie) -> tuple[str, str]:
    if UNSUPPORTED.match(curie.local):
        raise QuarryError("unsupported_id", f"{curie}: quarry covers GEO series (GSE) and platforms (GPL) only")
    if match := GSE.match(curie.local):
        return "GSE", match.group(1)
    if match := GPL.match(curie.local):
        return "GPL", match.group(1)
    raise QuarryError("malformed", f"{curie}: GEO series and platform ids must match GSE<n> or GPL<n> without leading zeros")


def compile_query(query: Query) -> str:
    if query.native is not None:
        return query.native
    clauses = [eutils.phrases(query), "gse[ETYP]"]
    organism = query.filters.get("organism")
    if organism:
        taxon = TAXON.match(organism)
        clauses.append(f"txid{taxon.group(1)}[ORGN]" if taxon else f'"{_plain(organism)}"[ORGN]')
    when = eutils.dates(query)
    if when:
        clauses.append(when)
    return " AND ".join(clauses)


def _valid(d: dict) -> dict:
    acc = d.get("accession")
    if type(acc) is str and UNSUPPORTED.match(acc):
        raise QuarryError(
            "unsupported_id",
            f"geo:{acc} is not a series or platform; quarry covers GSE and GPL records only "
            f"(add (gse[ETYP] OR gpl[ETYP]) to a native query)",
        )
    if type(acc) is not str or not (GSE.match(acc) or GPL.match(acc)):
        raise UpstreamError("geo esummary: accession is not a canonical GSE series or GPL platform")
    for name in STRINGS:
        if d.get(name) is not None and type(d[name]) is not str:
            raise UpstreamError(f"geo esummary: {name} is not text")
    papers = d.get("pubmedids")
    if papers is not None and (type(papers) is not list or any(type(p) is not str or not p.isdigit() for p in papers)):
        raise UpstreamError("geo esummary: pubmedids is not a list of ids")
    for key in ("extrelations", "relations"):
        rels = d.get(key)
        if rels is not None and (type(rels) is not list or any(type(e) is not dict for e in rels)):
            raise UpstreamError(f"geo esummary: {key} is not a list of relations")
    if acc.startswith("GSE"):
        raw_gpl = d.get("gpl") or ""
        if raw_gpl:
            tokens = [t for t in raw_gpl.split(";") if t]
            if not tokens or any(not POS_INT.match(t) for t in tokens):
                raise UpstreamError(f"geo esummary: malformed gpl list {raw_gpl!r}")
    else:
        for rel in d.get("relations") or []:
            rtype = rel.get("relationtype")
            if rtype is not None and type(rtype) is not str:
                raise UpstreamError("geo esummary: relationtype is not text")
            if rtype in GPL_RELATIONS:
                target = rel.get("targetobject")
                if type(target) is not str or not GPL.match(target):
                    raise UpstreamError(f"geo esummary: malformed GPL relation target {target!r}")
    return d


def _row(
    d: dict,
    relations: tuple[str, ...] = (),
    taxon: str | None = None,
    manufacturer: str | None = None,
) -> tuple[Result, str | None]:
    """The result and, when the record names several papers, the warning the report carries."""
    d = _valid(d)
    acc = d["accession"]
    is_gpl = acc.startswith("GPL")
    papers = list(d.get("pubmedids") or [])
    xrefs = [f"bioproject:{b}" for b in (d.get("bioproject") or "").split(";") if PRJ.match(b)]
    xrefs += [
        f"insdc.sra:{e['targetobject']}"
        for e in d.get("extrelations") or []
        if e.get("relationtype") == "SRA" and type(e.get("targetobject")) is str and SRA.match(e["targetobject"])
    ]
    xrefs += [f"pubmed:{p}" for p in papers[1:]]
    if is_gpl:
        xrefs += [f"geo:{r['targetobject']}" for r in d.get("relations") or [] if r.get("relationtype") in GPL_RELATIONS]
    else:
        xrefs += [f"geo:GPL{g}" for g in (d.get("gpl") or "").split(";") if g]
    xrefs += list(relations)
    xrefs = list(dict.fromkeys(xrefs))
    biology: dict[str, str] = {}
    if d.get("taxon"):
        biology["organism"] = d["taxon"]
    if taxon:
        biology["taxon"] = f"ncbitaxon:{taxon}"
    if is_gpl and d.get("ptechtype"):
        biology["technology"] = d["ptechtype"]
    if is_gpl and manufacturer:
        biology["manufacturer"] = manufacturer
    result = Result(
        id=f"geo:{acc}",
        resource="geo",
        kind="record" if is_gpl else "dataset",
        title=d.get("title") or "",
        date=eutils.iso_date(d.get("pdat")),
        summary=d.get("summary") or None,
        xrefs=tuple(xrefs),
        publication=f"pubmed:{papers[0]}" if papers else None,
        domain_fields={"biology": biology} if biology else {},
    )
    warning = (
        f"geo:{acc} names {len(papers)} papers; pubmed:{papers[0]} is its publication and the rest are xrefs"
        if len(papers) > 1
        else None
    )
    return result, warning


def _parse_miniml(xml_text: str, expected_acc: str) -> tuple[ET.Element, str | None, str | None]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        raise UpstreamError(f"geo miniml {expected_acc}: response is not valid XML") from None
    if _local(root.tag) != "MINiML":
        raise UpstreamError(f"geo miniml {expected_acc}: root element is not MINiML")
    platforms = [c for c in root if _local(c.tag) == "Platform"]
    if len(platforms) != 1:
        raise UpstreamError(f"geo miniml {expected_acc}: expected one Platform element")
    platform = platforms[0]
    iid = platform.attrib.get("iid")
    if iid is not None and iid != expected_acc:
        raise UpstreamError(f"geo miniml {expected_acc}: Platform iid {iid!r} does not match {expected_acc}")
    acc_els = [c for c in platform if _local(c.tag) == "Accession"]
    acc_text = (acc_els[0].text or "").strip() if len(acc_els) == 1 else None
    if acc_text != expected_acc:
        raise UpstreamError(f"geo miniml {expected_acc}: Platform Accession {acc_text!r} does not match {expected_acc}")
    taxids = [(c.attrib.get("taxid") or "").strip() for c in platform if _local(c.tag) == "Organism"]
    taxon = taxids[0] if len(set(taxids)) == 1 and taxids[0].isascii() and taxids[0].isdigit() else None
    mfg_el = next((c for c in platform if _local(c.tag) == "Manufacturer"), None)
    manufacturer = (" ".join((mfg_el.text or "").split()) or None) if mfg_el is not None else None
    return platform, taxon, manufacturer


def _has_internal_table(platform: ET.Element, expected_acc: str) -> bool:
    current = platform
    for tag in ("Data-Table", "Internal-Data"):
        children = [c for c in current if _local(c.tag) == tag]
        if len(children) == 0:
            return False
        if len(children) > 1:
            raise UpstreamError(f"geo miniml {expected_acc}: multiple {tag} elements")
        current = children[0]
    raw_rows = current.attrib.get("rows")
    if raw_rows is None or not raw_rows.strip().isascii() or not raw_rows.strip().isdigit():
        raise UpstreamError(f"geo miniml {expected_acc}: malformed Internal-Data rows {raw_rows!r}")
    return int(raw_rows.strip()) > 0


def _sample_headers(text: str, series: str) -> Iterator[tuple[str, dict[str, list[str]]]]:
    seen: set[str] = set()
    sample = None
    confirmed = False
    fields: dict[str, list[str]] = defaultdict(list)
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.startswith("^"):
            if sample is not None:
                if not confirmed:
                    raise UpstreamError(f"GEO {series}: {sample} lacks a matching sample accession")
                yield sample, fields
            marker, _, sample = line.partition(" = ")
            if marker != "^SAMPLE" or not _ACCESSION.fullmatch(sample) or sample in seen:
                raise UpstreamError(f"GEO {series}: invalid or duplicate sample header")
            seen.add(sample)
            confirmed = False
            fields = defaultdict(list)
            continue
        if line.lower().startswith(("!sample_table_", "!platform_table_")):
            raise UpstreamError(f"GEO {series}: expected brief metadata without data tables")
        attribute = _SAMPLE_ATTRIBUTE.fullmatch(line)
        if sample is None or attribute is None:
            raise UpstreamError(f"GEO {series}: invalid line in brief sample metadata")
        field, value = attribute.groups()
        value = value.strip()
        if field == "geo_accession":
            if value != sample:
                raise UpstreamError(f"GEO {series}: sample accession does not match {sample}")
            confirmed = True
        elif field == "channel_count":
            if field in fields or not POS_INT.fullmatch(value):
                raise UpstreamError(f"GEO {series}: {sample} needs one positive integer channel_count")
            fields[field].append(value)
        elif value and (field in _SAMPLE_FIELDS or _CHANNEL_FIELD.fullmatch(field)):
            fields[field].append(value)

    if sample is None:
        raise UpstreamError(f"GEO {series}: response contains no brief sample records")
    if not confirmed:
        raise UpstreamError(f"GEO {series}: {sample} lacks a matching sample accession")
    yield sample, fields


def _summary_fields(fields: dict[str, list[str]]) -> dict[tuple[str, str], set[str]]:
    grouped: dict[tuple[str, str], set[str]] = defaultdict(set)
    for field, values in fields.items():
        if field == "title":
            continue
        for value in values:
            key = ""
            if field.startswith("characteristics_"):
                parts = _CHARACTERISTIC_SEPARATOR.split(value, maxsplit=1)
                if len(parts) == 2 and parts[0].strip():
                    key, value = parts[0].strip().casefold(), parts[1].strip()
            if value:
                grouped[field, key].add(value)
    return grouped


def _summarize_samples(headers: Iterable[tuple[str, dict[str, list[str]]]], series: str) -> dict:
    counts: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    present: Counter[tuple[str, str]] = Counter()
    sample_count = 0
    for _, fields in headers:
        sample_count += 1
        for field, values in _summary_fields(fields).items():
            counts[field].update(values)
            present[field] += 1

    fields = []
    for (field, key), values in sorted(counts.items()):
        row = {"field": field, "sample_count": present[field, key], "distinct_count": len(values),
               "value_counts": dict(sorted(values.items()))}
        if key:
            row["key"] = key
            if all(_DECIMAL.fullmatch(value) for value in values):
                ordered = sorted(row["value_counts"], key=Decimal)
                row["numeric_range"] = {"min": ordered[0], "max": ordered[-1]}
        fields.append(row)
    return {"id": series, "resource": "geo", "sample_count": sample_count, "fields": fields}


def _geo_subdir(prefix: str, digits: str) -> str:
    return f"{prefix}nnn" if int(digits) < 1000 else f"{prefix}{digits[:-3]}nnn"


def _parse_content_length(headers: Mapping[str, str], label: str) -> int | None:
    raw_len = headers.get("content-length")
    if raw_len is None:
        return None
    stripped = raw_len.strip()
    if not stripped or not stripped.isascii() or not stripped.isdigit():
        raise UpstreamError(f"geo ftp {label}: malformed Content-Length {raw_len!r}")
    return int(stripped)


def _series_platforms(text: str, series: str) -> list[str]:
    lines = PLATFORM_LINE.findall(text)
    if not lines:
        raise UpstreamError(f"geo brief {series}: missing !Series_platform_id")
    platforms: list[str] = []
    seen: set[str] = set()
    for line in lines:
        match = PLATFORM_ID.fullmatch(line)
        if match is None:
            raise UpstreamError(f"geo brief {series}: malformed !Series_platform_id line")
        gpl = match.group(1)
        if gpl in seen:
            raise UpstreamError(f"geo brief {series}: duplicate !Series_platform_id {gpl}")
        seen.add(gpl)
        platforms.append(gpl)
    return platforms


def _is_archive(name: str) -> bool:
    return name.lower().endswith(ARCHIVE_SUFFIXES)


def _parse_filelist(text: str, series: str, expected_archive: str) -> tuple[int, ArchiveInventory]:
    lines = [line for line in text.replace("\r\n", "\n").split("\n") if line.strip()]
    if not lines or lines[0].split("\t") != FILELIST_HEADER:
        raise UpstreamError(f"geo filelist {series}: invalid or missing header")
    archives: list[tuple[str, int]] = []
    members: list[InventoryMember] = []
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) != 5:
            raise UpstreamError(f"geo filelist {series}: expected 5 tab-separated columns")
        kind, name, _time, raw_size, ftype = (c.strip() for c in cols)
        if kind not in ("Archive", "File") or not name or not ftype:
            raise UpstreamError(f"geo filelist {series}: malformed row {line!r}")
        if not raw_size or not raw_size.isascii() or not raw_size.isdigit():
            raise UpstreamError(f"geo filelist {series}: malformed size {raw_size!r} for {name}")
        size = int(raw_size)
        if kind == "Archive":
            archives.append((name, size))
        else:
            members.append(InventoryMember(name=name, size=size, type=ftype))
    if len(archives) != 1 or archives[0][0] != expected_archive:
        raise UpstreamError(f"geo filelist {series}: expected one Archive row for {expected_archive}")
    if not members:
        raise UpstreamError(f"geo filelist {series}: archive {expected_archive} lists no File members")
    return archives[0][1], ArchiveInventory(source="filelist.txt", members=tuple(members))


class Geo:
    match = "exact"
    filters = frozenset({"organism"})
    phrases = "required"
    time_relations = NO_TIME

    def __init__(self, resource: Resource):
        self.resource = resource
        self.eutils, self.web, self.ftp, self.series_ftp = resource.routes[:4]

    def search(self, client: Client, query: Query) -> tuple[Coverage, list[Result]]:
        return self.prepare(query).execute(client)

    def unexpressed(self, query: Query) -> str | None:
        return None

    def prepare(self, query: Query) -> Prepared:
        q = compile_query(query)

        def execute(client: Client) -> tuple[Coverage, list[Result]]:
            count, ids, notices = eutils.esearch(client, self.eutils, "gds", q, query.limit)
            rows, warnings = [], []
            for d in eutils.esummary(client, self.eutils, "gds", ids):
                result, warning = _row(d)
                rows.append(result)
                if warning:
                    warnings.append(warning)
            complete = completeness(total=count, returned=len(rows), limit=query.limit, short_page=False)
            match = "native" if query.native is not None else self.match
            return Coverage(self.resource.id, q, match, count, len(rows), complete,
                            warnings=tuple(warnings) + notices), rows

        return Prepared(q, execute)

    def _fetch_series(self, client: Client, curie: Curie) -> tuple[dict, str]:
        """The esummary record and the brief SOFT text of one series."""
        # [ACCN] is not one-to-one (related series match too), so take the hits and pick the requested one.
        _, ids, _ = eutils.esearch(client, self.eutils, "gds", f"{curie.local}[ACCN] AND gse[ETYP]", 20)
        summaries = eutils.esummary(client, self.eutils, "gds", ids) if ids else []
        summary = next((d for d in summaries if d.get("accession") == curie.local), None)
        if summary is None:
            raise QuarryError("not_found", f"{curie} is not a GEO series")
        text = client.request(self.web, "GET", "acc.cgi",
                              params={"acc": curie.local, "targ": "self", "form": "text", "view": "brief"}).text
        text = text.replace("\r\n", "\n")           # the line-anchored patterns below must not die quietly on CRLF
        if f"!Series_geo_accession = {curie.local}" not in text:
            raise UpstreamError("geo brief: not the series' SOFT text")
        return summary, text

    def samples(self, client: Client, curie: Curie, *, rows: bool = False) -> dict:
        """Report the series' brief sample headers without requesting its description."""
        kind, _ = _parse_geo_curie(curie)
        if kind != "GSE":
            flag = "--sample-rows" if rows else "--samples"
            raise QuarryError("unsupported_id", f"{curie}: {flag} needs a GEO series (GSE)")
        response = client.request(self.web, "GET", "acc.cgi", params={
            "acc": curie.local, "targ": "gsm", "form": "text", "view": "brief",
        })
        series = str(curie)
        headers = _sample_headers(response.text, series)
        if rows:
            samples = []
            for accession, fields in headers:
                submitted = {
                    field: values for field, values in fields.items()
                    if field in ("title", "channel_count", "data_processing")
                    or field.startswith(("source_name_", "characteristics_"))
                }
                samples.append({"id": f"geo:{accession}", "fields": submitted})
            return {"id": series, "resource": "geo", "sample_count": len(samples), "samples": samples}
        return _summarize_samples(headers, series)

    @staticmethod
    def _series_result(summary: dict, text: str) -> Result:
        relations = tuple(f"geo:{acc}" for acc in RELATION.findall(text))
        taxids = [t for found in TAXID.findall(text) for t in found.split(";") if t]
        taxon = taxids[0] if len(set(taxids)) == 1 and taxids[0].isascii() and taxids[0].isdigit() else None
        return _row(summary, relations, taxon)[0]

    def _fetch_platform(self, client: Client, curie: Curie, digits: str) -> tuple[Result, ET.Element]:
        """The Result and parsed MINiML <Platform> element of one GEO platform."""
        summary = eutils.esummary_one(client, self.eutils, "gds", str(100_000_000 + int(digits)))
        if summary is None:
            raise QuarryError("not_found", f"{curie} is not a GEO platform")
        acc = summary.get("accession")
        if type(acc) is not str or not acc:
            raise UpstreamError("geo esummary: accession is not text")
        if acc != curie.local:
            raise QuarryError("not_found", f"{curie} is not a GEO platform")
        _valid(summary)
        xml_text = client.request(
            self.web,
            "GET",
            "acc.cgi",
            params={"acc": curie.local, "targ": "self", "form": "xml", "view": "quick"},
        ).text
        platform, taxon, manufacturer = _parse_miniml(xml_text, curie.local)
        return _row(summary, taxon=taxon, manufacturer=manufacturer)[0], platform

    def _platform_files(self, client: Client, curie: Curie, digits: str, platform: ET.Element) -> list[File]:
        subdir = _geo_subdir("GPL", digits)
        rel_annot = f"{subdir}/{curie.local}/annot/{curie.local}.annot.gz"
        head = client.request(self.ftp, "HEAD", rel_annot, accept=frozenset({404}))
        files: list[File] = []
        if head.status_code == 200:
            size_int = _parse_content_length(head.headers, curie.local)
            files.append(
                File(
                    name=f"{curie.local}.annot.gz",
                    urls=(f"{self.ftp.url.rstrip('/')}/{rel_annot}", f"{FTP}geo/platforms/{rel_annot}"),
                    size=size_int,
                    media_type="application/gzip",
                    verified="head",
                )
            )
        elif head.status_code != 404:
            raise UpstreamError(f"geo ftp {curie.local}: unexpected HTTP {head.status_code}")

        for el in platform:
            if _local(el.tag) != "Supplementary-Data":
                continue
            url = (el.text or "").strip()
            if url == "NONE":
                continue
            if not url or any(not (0x21 <= ord(c) <= 0x7E) for c in url):
                raise UpstreamError("geo miniml: a supplementary file URL could not be read")
            if not url.startswith(FTP):
                raise UpstreamError(f"geo miniml: a supplementary file is not under ftp.ncbi.nlm.nih.gov: {url}")
            rel_path = url[len(FTP):]
            basename = rel_path.rsplit("/", 1)[-1]
            if not basename or basename in {".", ".."}:
                raise UpstreamError(f"geo miniml: unreadable supplementary file name in {url}")
            files.append(File(name=basename, urls=(f"https://ftp.ncbi.nlm.nih.gov/{rel_path}", url)))

        if _has_internal_table(platform, curie.local):
            files.append(
                File(
                    name=f"{curie.local}.soft",
                    urls=(f"{self.web.url.rstrip('/')}/acc.cgi?acc={curie.local}&targ=self&form=text&view=data",),
                    media_type="text/plain",
                )
            )

        seen_names: set[str] = set()
        for f in files:
            if f.name in seen_names:
                raise UpstreamError(f"geo miniml {curie.local}: duplicate file name {f.name!r}")
            seen_names.add(f.name)
        return files

    def show(self, client: Client, curie: Curie) -> Result:
        kind_tag, digits = _parse_geo_curie(curie)
        if kind_tag == "GPL":
            return self._fetch_platform(client, curie, digits)[0]
        return self._series_result(*self._fetch_series(client, curie))

    def _series_matrix_files(self, client: Client, curie: Curie, subdir: str, platforms: list[str]) -> list[File]:
        names = (
            [f"{curie.local}_series_matrix.txt.gz"]
            if len(platforms) == 1
            else [f"{curie.local}-{gpl}_series_matrix.txt.gz" for gpl in platforms]
        )
        matrices: list[File] = []
        for name in names:
            rel_matrix = f"{subdir}/{curie.local}/matrix/{name}"
            head = client.request(self.series_ftp, "HEAD", rel_matrix, accept=frozenset({404}))
            if head.status_code == 404:
                raise UpstreamError(
                    f"geo ftp {curie.local}: expected series matrix {name} returned HTTP 404",
                    status_code=404,
                )
            if head.status_code != 200:
                raise UpstreamError(
                    f"geo ftp {curie.local}: unexpected HTTP {head.status_code} for {name}",
                    status_code=head.status_code,
                )
            size_int = _parse_content_length(head.headers, f"{curie.local} {name}")
            matrices.append(
                File(
                    name=name,
                    urls=(f"{self.series_ftp.url.rstrip('/')}/{rel_matrix}", f"{FTP}geo/series/{rel_matrix}"),
                    size=size_int,
                    media_type="application/gzip",
                    verified="head",
                )
            )
        return matrices

    def _raw_inventory(self, client: Client, curie: Curie, subdir: str, raw_name: str) -> tuple[int | None, ArchiveInventory | Literal["unknown"]]:
        rel_list = f"{subdir}/{curie.local}/suppl/filelist.txt"
        response = client.request(self.series_ftp, "GET", rel_list, accept=frozenset({404}))
        if response.status_code == 404:
            return None, "unknown"
        if response.status_code != 200:
            raise UpstreamError(
                f"geo ftp {curie.local}: unexpected HTTP {response.status_code} for suppl/filelist.txt",
                status_code=response.status_code,
            )
        return _parse_filelist(response.text, curie.local, raw_name)

    def files(self, client: Client, curie: Curie, *, inventory: bool = False) -> tuple[Result, list[File]]:
        kind_tag, digits = _parse_geo_curie(curie)
        if inventory and kind_tag != "GSE":
            raise QuarryError("unsupported_id", f"{curie}: --inventory needs a GEO series (GSE)")
        if kind_tag == "GPL":
            result, platform = self._fetch_platform(client, curie, digits)
            return result, self._platform_files(client, curie, digits, platform)
        summary, text = self._fetch_series(client, curie)
        platforms = _series_platforms(text, curie.local)
        urls = SUPPL.findall(text)
        if len(urls) != sum(line.startswith("!Series_supplementary_file") for line in text.split("\n")):
            raise UpstreamError("geo brief: a supplementary file line could not be read")
        suppl_rows: list[tuple[str, tuple[str, ...]]] = []
        for url in urls:
            if url == "NONE":                       # GEO's SOFT spelling of "no supplementary files"
                continue
            if not url.startswith(FTP):
                raise UpstreamError(f"geo brief: a supplementary file is not under ftp.ncbi.nlm.nih.gov: {url}")
            suppl_rows.append((url.rsplit("/", 1)[1], (f"https://ftp.ncbi.nlm.nih.gov/{url[len(FTP):]}", url)))

        subdir = _geo_subdir("GSE", digits)
        files = self._series_matrix_files(client, curie, subdir, platforms)
        raw_name = f"{curie.local}_RAW.tar"
        raw_url = f"{FTP}geo/series/{subdir}/{curie.local}/suppl/{raw_name}"
        raw_size: int | None = None
        raw_inv: ArchiveInventory | Literal["unknown"] | None = None
        if inventory and any(row_urls[1] == raw_url for _, row_urls in suppl_rows):
            raw_size, raw_inv = self._raw_inventory(client, curie, subdir, raw_name)

        for name, row_urls in suppl_rows:
            size: int | None = None
            row_inv: ArchiveInventory | Literal["unknown"] | None = None
            if inventory:
                if row_urls[1] == raw_url:
                    size = raw_size
                    row_inv = raw_inv
                elif _is_archive(name):
                    row_inv = "unknown"
            files.append(File(name=name, urls=row_urls, size=size, inventory=row_inv))

        seen_names: set[str] = set()
        for f in files:
            if f.name in seen_names:
                raise UpstreamError(f"geo brief {curie.local}: duplicate file name {f.name!r}")
            seen_names.add(f.name)
        return self._series_result(summary, text), files


def make(resource: Resource) -> Geo:
    if len(resource.routes) < 4:
        raise QuarryError(
            "catalog_invalid",
            f"the {resource.id} resource needs four routes (E-utilities, accession display, platform FTP and series FTP)",
        )
    return Geo(resource)
