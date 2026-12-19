"""Live checks: `just live [resource ...]` makes the smallest real request on each
selected catalog route (all routes by default) and streams each outcome as it finishes.
Opt-in and never part of a test run; it reports, it does not gate."""
import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from quarry import catalog as catalog_mod, ids
from quarry.adapters import base
from quarry.errors import QuarryError
from quarry.http import Client
from quarry.ids import Curie
from quarry.query import Query, Window, parse_instant

__all__ = ["PROBES", "Probe", "local_tool", "main", "require_exploration_window", "run"]

Probe = Callable[[object, Client], None]

REGISTRY = ids.registry_for(catalog_mod.load())
SMOLDERING = Query(phrases=("smoldering myeloma",), limit=1)
MYELOMA_SINCE = Query(phrases=("multiple myeloma",), since=date(2024, 1, 1), limit=1)

ASSIGNMENT_RE = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})-epoch-assignment-([0-9]+)\.md$")
VSO_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                    datetime(2025, 1, 15, 0, 1, 0, tzinfo=timezone.utc))
HEK_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                    datetime(2025, 1, 15, 0, 30, 0, tzinfo=timezone.utc))
JSOC_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                     datetime(2025, 1, 15, 0, 0, 36, tzinfo=timezone.utc))
SOAR_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                     datetime(2025, 1, 15, 0, 5, 0, tzinfo=timezone.utc))
SOHO_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                     datetime(2025, 1, 16, 0, 0, 0, tzinfo=timezone.utc))
STEREO_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                       datetime(2025, 1, 15, 0, 15, 0, tzinfo=timezone.utc))
GOES_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                     datetime(2025, 1, 16, 0, 0, 0, tzinfo=timezone.utc))
OMNI_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                     datetime(2025, 1, 16, 0, 0, 0, tzinfo=timezone.utc))
SWPC_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                     datetime(2025, 1, 16, 0, 0, 0, tzinfo=timezone.utc))
CDAW_WINDOW = Window(datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
                     datetime(2025, 1, 16, 0, 0, 0, tzinfo=timezone.utc))
DONKI_WINDOW = Window(datetime(2025, 1, 4, 0, 0, 0, tzinfo=timezone.utc),
                      datetime(2025, 1, 5, 0, 0, 0, tzinfo=timezone.utc))
HV_INSTANT = datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc)
JSOC_SAMPLE_CURIE = Curie("jsoc", "aia.lev1_euv_12s[2025-01-15T00:00:11Z][193]")
SOAR_SAMPLE_CURIE = Curie("soar", "solo_L1_eui-fsi304-image-short_20250115T000015208")
HPDE_OMNI_CURIE = Curie("spase", "NASA/NumericalData/OMNI/HighResolutionObservations/Version2/PT1M")
HPDE_SPDF_CURIE = Curie("spase", "SMWG/Repository/NASA/GSFC/SPDF")
ADS_PROBE = Query(phrases=("Atmospheric Imaging Assembly",), limit=1)
DOI_SAMPLE_CURIE = Curie("doi", "10.1002/rmv.2424")
ARXIV_SAMPLE_CURIE = Curie("arxiv", "2108.02624v2")


def _resolve_sun_root(sun_root: Path | None = None) -> Path:
    if sun_root is not None:
        return sun_root
    env = os.environ.get("QUARRY_SUN_ROOT", "").strip()
    if env:
        return Path(env)
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        common = Path(out)
        if not common.is_absolute():
            common = (Path(__file__).resolve().parent / common).resolve()
        else:
            common = common.resolve()
        return common.parent.parent / "sun"
    except (OSError, subprocess.SubprocessError) as exc:
        raise QuarryError("upstream_failed", f"cannot locate sun checkout for epoch verification: {exc}") from None


def _parse_exploration_epochs(text: str) -> list[tuple[datetime | None, datetime | None]]:
    in_section = False
    epochs: list[tuple[datetime | None, datetime | None]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            if in_section:
                break
            in_section = line == "## Epochs"
            continue
        if not in_section or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 4 or cells[0].lower() == "epoch" or set(cells[0]) <= {"-"}:
            continue
        _, raw_from, raw_to, role = cells[:4]
        if role.lower() != "exploration":
            continue
        lower = None if raw_from.lower() == "start of each series" else parse_instant(raw_from)
        upper = None if raw_to.lower() == "open" else parse_instant(raw_to)
        epochs.append((lower, upper))
    return epochs


def require_exploration_window(start: datetime, end: datetime, *, sun_root: Path | None = None) -> Path:
    """Verify [start, end) lies strictly inside an exploration epoch in sun's latest epoch assignment."""
    if start.tzinfo is not timezone.utc or end.tzinfo is not timezone.utc or start >= end:
        raise QuarryError("upstream_failed", "probe window must be a non-empty UTC interval [start, end)")
    root = _resolve_sun_root(sun_root)
    notes_dir = root / "docs" / "notes"
    if not notes_dir.is_dir():
        raise QuarryError("upstream_failed", f"sun epoch assignment directory not found: {notes_dir}")
    candidates: list[tuple[int, str, Path]] = []
    for path in notes_dir.iterdir():
        m = ASSIGNMENT_RE.fullmatch(path.name)
        if m and path.is_file():
            candidates.append((int(m.group(2)), m.group(1), path))
    if not candidates:
        raise QuarryError("upstream_failed", f"no epoch assignment file found under {notes_dir}")
    _, _, latest = max(candidates)
    try:
        epochs = _parse_exploration_epochs(latest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise QuarryError("upstream_failed", f"cannot parse exploration epochs from {latest.name}: {exc}") from None
    if not epochs:
        raise QuarryError("upstream_failed", f"no exploration epochs found in {latest.name}")
    for lower, upper in epochs:
        lower_ok = lower is None or start > lower
        upper_ok = upper is None or end < upper
        if lower_ok and upper_ok:
            return latest
    raise QuarryError(
        "upstream_failed",
        f"probe window {start.isoformat()}..{end.isoformat()} is not strictly inside an exploration epoch in {latest.name}",
    )


def search_one(query: Query) -> Probe:
    def probe(adapter, client):
        _, rows = adapter.search(client, query)
        if not rows:
            raise QuarryError("upstream_failed", "the search answered no results")
    return probe


def dated_search_one(query: Query) -> Probe:
    assert query.during is not None
    window = query.during

    def probe(adapter, client):
        require_exploration_window(window.start, window.end)
        _, rows = adapter.search(client, query)
        if not rows:
            raise QuarryError("upstream_failed", "the search answered no results")
    return probe


def show(curie: Curie) -> Probe:
    return lambda adapter, client: adapter.show(client, curie)


def files(curie: Curie) -> Probe:
    return lambda adapter, client: adapter.files(client, curie)


def local_tool(module_name: str) -> Probe:
    def probe(adapter, client):
        try:
            spec = importlib.util.find_spec(module_name)
        except ModuleNotFoundError:
            spec = None
        if spec is None:
            raise QuarryError("upstream_failed", f"optional local tool {module_name!r} is not installed")
        importlib.import_module(module_name)
    return probe


def cdaweb_hapi(adapter, client: Client) -> None:
    route = next(r for r in adapter.resource.routes if r.url == "https://cdaweb.gsfc.nasa.gov/hapi")
    cat = json.loads(client.request(route, "GET", "catalog").text)
    if type(cat) is not dict or not cat.get("catalog"):
        raise QuarryError("upstream_failed", "CDAWeb HAPI /catalog returned no datasets")
    info = json.loads(client.request(route, "GET", "info", params={"id": "OMNI_HRO2_1MIN"}).text)
    if type(info) is not dict or not info.get("parameters"):
        raise QuarryError("upstream_failed", "CDAWeb HAPI /info returned no parameters")


def cdaweb_bulk(adapter, client: Client) -> None:
    route = next(r for r in adapter.resource.routes if r.url == "https://cdaweb.gsfc.nasa.gov/sp_phys/data")
    client.request(route, "HEAD", f"{route.url}/")


def jsoc_export_status(adapter, client: Client) -> None:
    """Non-submitting op=exp_status metadata probe; refuses via MissingKeyError when JSOC_NOTIFY_EMAIL is absent."""
    adapter.export_status(client, "JSOC_20000101_000")


def jsoc_sums_head(adapter, client: Client) -> None:
    """Metadata-only HEAD on one online X-25 SUMS segment (no image bytes)."""
    require_exploration_window(JSOC_WINDOW.start, JSOC_WINDOW.end)
    _, seg_files = adapter.files(client, JSOC_SAMPLE_CURIE)
    if not seg_files or not seg_files[0].urls:
        raise QuarryError("upstream_failed", "JSOC sample record has no online SUMS segment URL")
    client.request(adapter.sums_route, "HEAD", seg_files[0].urls[0])


def soar_download_metadata(adapter, client: Client) -> None:
    """Metadata-only HEAD on one public X-25 SOAR item download URL (no file bytes)."""
    require_exploration_window(SOAR_WINDOW.start, SOAR_WINDOW.end)
    _, item_files = adapter.files(client, SOAR_SAMPLE_CURIE)
    if not item_files or not item_files[0].urls:
        raise QuarryError("upstream_failed", "SOAR sample public item returned no download URL")
    resp = client.request(adapter.data_route, "HEAD", item_files[0].urls[0])
    if not resp.headers.get("content-length"):
        raise QuarryError("upstream_failed", "SOAR download HEAD returned no Content-Length")


def helioviewer_nearest(adapter, client: Client) -> None:
    """Metadata-only getDataSources + getClosestImage probe inside X-25 (no image bytes)."""
    require_exploration_window(HV_INSTANT, HV_INSTANT + timedelta(minutes=1))
    _, rows = adapter.search(client, Query(at=HV_INSTANT, filters={"instrument": "AIA 335"}))
    if not rows:
        raise QuarryError("upstream_failed", "Helioviewer nearest search answered no image")


def goes_swpc_rolling_head(adapter, client: Client) -> None:
    """HEAD-only metadata probe on SWPC rolling GOES JSON (zero body bytes read under sun controls)."""
    resp = client.request(adapter.swpc_route, "HEAD", "xrays-6-hour.json")
    ct = (resp.headers.get("content-type") or "").lower()
    if "json" not in ct:
        raise QuarryError("upstream_failed", f"SWPC GOES rolling HEAD returned unexpected content-type {ct!r}")


def silso_manifest_and_head(adapter, client: Client) -> None:
    """Metadata-only SILSO probe: checksum manifest + HEAD on SN_d_tot_V2.0 (zero data file bytes)."""
    _, listed = adapter.files(client, Curie("silso", "SN_d_tot_V2.0"))
    if not listed or not listed[0].checksums.get("sha256"):
        raise QuarryError("upstream_failed", "SILSO manifest probe returned no SHA-256 digest")


def omniweb_cgi_head(adapter, client: Client) -> None:
    """HEAD-only metadata probe on OMNIWeb CGI form (no scientific query, zero body bytes)."""
    resp = client.request(adapter.cgi_route, "HEAD", adapter.cgi_route.url)
    ct = (resp.headers.get("content-type") or "").lower()
    if "html" not in ct:
        raise QuarryError("upstream_failed", f"OMNIWeb CGI HEAD returned unexpected content-type {ct!r}")


def swpc_current_text_head(adapter, client: Client) -> None:
    """HEAD-only metadata probe on current SWPC text route (zero body bytes read under sun controls)."""
    resp = client.request(adapter.current_route, "HEAD", "solar-geophysical-event-reports.txt")
    ct = (resp.headers.get("content-type") or "").lower()
    if "text/plain" not in ct:
        raise QuarryError("upstream_failed", f"SWPC current text HEAD returned unexpected content-type {ct!r}")


def hpde_github_raw(adapter, client: Client) -> None:
    """Independent GitHub raw SPASE XML metadata probe (pure registry metadata, no observation values)."""
    rec = adapter.show_github(client, HPDE_SPDF_CURIE)
    if not rec.domain_fields.get("heliophysics", {}).get("spase_version"):
        raise QuarryError("upstream_failed", "HPDE GitHub raw probe returned no SPASE Version")


def spase_terms(adapter, client: Client) -> None:
    """SPASE 2.7.2 XSD vocabulary probe: show + search MagneticField (pure schema XML)."""
    term, release, _ = adapter.show(client, REGISTRY, Curie("spase.measurement", "MagneticField"))
    if term.id != "spase.measurement:MagneticField" or not term.definition:
        raise QuarryError("upstream_failed", "SPASE show MagneticField returned an unexpected term")
    if release.version != "2.7.2":
        raise QuarryError("upstream_failed", f"SPASE schema reported version {release.version!r}, expected '2.7.2'")
    _, found, _, _ = adapter.search(client, REGISTRY, "MagneticField", exact=False, limit=1)
    if not found:
        raise QuarryError("upstream_failed", "SPASE term search answered no terms")


def goes_class_docs_head(adapter, client: Client) -> None:
    """HEAD-only probe on NOAA SWPC solar flare scale documentation page (zero observation data)."""
    resp = client.request(adapter.route, "HEAD", adapter.route.url)
    ct = (resp.headers.get("content-type") or "").lower()
    if "html" not in ct:
        raise QuarryError("upstream_failed", f"NOAA GOES class docs HEAD returned unexpected content-type {ct!r}")


def biolink_model_head(resource, client: Client) -> None:
    """HEAD-only probe on the Biolink Model repository page (catalog-only data-model resource)."""
    route = resource.routes[0]
    resp = client.request(route, "HEAD", route.url)
    ct = (resp.headers.get("content-type") or "").lower()
    if "html" not in ct:
        raise QuarryError("upstream_failed", f"Biolink Model HEAD returned unexpected content-type {ct!r}")


def geo_platform_annot_head(adapter, client: Client) -> None:
    """Metadata-only HEAD on GPL570.annot.gz (zero payload bytes)."""
    resp = client.request(adapter.ftp, "HEAD", "GPLnnn/GPL570/annot/GPL570.annot.gz")
    cl = (resp.headers.get("content-length") or "").strip()
    if resp.status_code != 200 or not cl or not cl.isascii() or not cl.isdigit():
        raise QuarryError("upstream_failed", "GEO platform FTP HEAD on GPL570.annot.gz returned no valid Content-Length")


def geo_series_matrix_head(adapter, client: Client) -> None:
    """Metadata-only HEAD on GSE24080_series_matrix.txt.gz (zero payload bytes)."""
    resp = client.request(adapter.series_ftp, "HEAD", "GSE24nnn/GSE24080/matrix/GSE24080_series_matrix.txt.gz")
    cl = (resp.headers.get("content-length") or "").strip()
    if resp.status_code != 200 or not cl or not cl.isascii() or not cl.isdigit():
        raise QuarryError("upstream_failed", "GEO series FTP HEAD on GSE24080_series_matrix.txt.gz returned no valid Content-Length")


def terms(curie: Curie, words: str) -> Probe:
    """One OLS route's three paths: the term (through ancestors), its ancestors, and search."""
    def probe(adapter, client):
        adapter.ancestors(client, REGISTRY, curie)
        _, found, _, _ = adapter.search(client, REGISTRY, words, exact=False, limit=1)
        if not found:
            raise QuarryError("upstream_failed", "the term search answered no terms")
    return probe


PROBES: dict[tuple[str, str], Probe] = {
    ("geo", "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"): search_one(MYELOMA_SINCE),
    ("geo", "https://www.ncbi.nlm.nih.gov/geo/query"): files(Curie("geo", "GSE24080")),
    ("geo", "https://ftp.ncbi.nlm.nih.gov/geo/platforms"): geo_platform_annot_head,
    ("geo", "https://ftp.ncbi.nlm.nih.gov/geo/series"): geo_series_matrix_head,
    ("ena", "https://www.ebi.ac.uk/ena/portal/api"): search_one(MYELOMA_SINCE),
    # the taxonomy service answers an organism name before the portal search runs
    ("ena", "https://www.ebi.ac.uk/ena/taxonomy/rest"):
        search_one(Query(phrases=("myeloma",), filters={"organism": "Mus musculus"}, limit=1)),
    ("biostudies", "https://www.ebi.ac.uk/biostudies/api/v1"): search_one(SMOLDERING),
    # the taxonomy service normalises an organism name before the BioStudies search runs
    ("biostudies", "https://www.ebi.ac.uk/ena/taxonomy/rest"):
        search_one(Query(phrases=("smoldering myeloma",), filters={"organism": "human"}, limit=1)),
    ("doi", "https://doi.org"): show(DOI_SAMPLE_CURIE),
    ("zenodo", "https://zenodo.org/api"): search_one(MYELOMA_SINCE),
    ("figshare", "https://api.figshare.com/v2"): search_one(MYELOMA_SINCE),
    ("pubmed", "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"): search_one(SMOLDERING),
    ("pubmed", "https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh"): files(Curie("pubmed", "29401521")),
    ("europepmc", "https://www.ebi.ac.uk/europepmc/webservices/rest"): search_one(SMOLDERING),
    ("go", "https://www.ebi.ac.uk/ols4/api/ontologies/go"): terms(Curie("go", "0006915"), "apoptotic process"),
    ("uberon", "https://www.ebi.ac.uk/ols4/api/ontologies/uberon"): terms(Curie("uberon", "0000948"), "heart"),
    ("ncbitaxon", "https://www.ebi.ac.uk/ols4/api/ontologies/ncbitaxon"): terms(Curie("ncbitaxon", "9606"), "human"),
    ("biolink-model", "https://github.com/biolink/biolink-model"): biolink_model_head,
    ("vso", "http://vso.nso.edu/cgi-bin/VSO/PROD/vsoi_wsdl.cgi"):
        dated_search_one(Query(during=VSO_WINDOW, filters={"instrument": "AIA", "observatory": "SDO"}, limit=1)),
    ("vso", "sunpy.net.vso"): local_tool("sunpy.net.vso"),
    ("cdaweb", "https://cdaweb.gsfc.nasa.gov/WS/cdasr/1/dataviews/sp_phys"): show(Curie("cdaweb", "OMNI_HRO2_1MIN")),
    ("cdaweb", "https://cdaweb.gsfc.nasa.gov/hapi"): cdaweb_hapi,
    ("cdaweb", "https://cdaweb.gsfc.nasa.gov/sp_phys/data"): cdaweb_bulk,
    ("cdaweb", "sunpy.net.cdaweb"): local_tool("sunpy.net.cdaweb"),
    ("hek", "https://www.lmsal.com/hek/her"):
        dated_search_one(Query(during=HEK_WINDOW, filters={"instrument": "HMI"}, limit=1)),
    ("hek", "sunpy.net.hek"): local_tool("sunpy.net.hek"),
    ("jsoc", "http://jsoc.stanford.edu/cgi-bin/ajax"):
        dated_search_one(Query(phrases=("aia.lev1_euv_12s",), during=JSOC_WINDOW, limit=1)),
    ("jsoc", "http://jsoc.stanford.edu/cgi-bin/ajax/jsoc_fetch"): jsoc_export_status,
    ("jsoc", "http://jsoc.stanford.edu"): jsoc_sums_head,
    ("soar", "https://soar.esac.esa.int/soar-sl-tap/tap"):
        dated_search_one(Query(during=SOAR_WINDOW, filters={"instrument": "EUI"}, limit=1)),
    ("soar", "https://soar.esac.esa.int/soar-sl-tap/data"): soar_download_metadata,
    ("soar", "sunpy.net.soar"): local_tool("sunpy.net.soar"),
    ("helioviewer", "https://api.helioviewer.org/v2"): helioviewer_nearest,
    ("soho", "https://umbra.nascom.nasa.gov/pub"):
        dated_search_one(Query(during=SOHO_WINDOW, filters={"instrument": "EIT"}, limit=1)),
    ("stereo-ssc", "https://stereo-ssc.nascom.nasa.gov/data/ins_data"):
        dated_search_one(Query(during=STEREO_WINDOW, filters={"instrument": "EUVI", "observatory": "STEREO-A"}, limit=1)),
    ("goes-xrs", "https://data.ngdc.noaa.gov/platforms/solar-space-observing-satellites/goes"):
        dated_search_one(Query(during=GOES_WINDOW, filters={"observatory": "GOES-18", "instrument": "xrsf-l2-avg1m_science"}, limit=1)),
    ("goes-xrs", "https://services.swpc.noaa.gov/json/goes/primary"): goes_swpc_rolling_head,
    ("goes-xrs", "sunpy.net.dataretriever.sources.goes"): local_tool("sunpy.net.dataretriever.sources.goes"),
    ("silso", "https://www.sidc.be/SILSO/DATA"): silso_manifest_and_head,
    ("omniweb", "https://spdf.gsfc.nasa.gov/pub/data/omni"): dated_search_one(Query(during=OMNI_WINDOW, limit=1)),
    ("omniweb", "https://omniweb.gsfc.nasa.gov/cgi/nx1.cgi"): omniweb_cgi_head,
    ("swpc-events", "https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/daily_reports"):
        dated_search_one(Query(during=SWPC_WINDOW, limit=1)),
    ("swpc-events", "https://services.swpc.noaa.gov/text"): swpc_current_text_head,
    ("swpc-events", "sunpy.net.dataretriever.sources.noaa"): local_tool("sunpy.net.dataretriever.sources.noaa"),
    ("cdaw-cme", "https://cdaw.gsfc.nasa.gov/CME_list/UNIVERSAL_ver2/text_ver"):
        dated_search_one(Query(during=CDAW_WINDOW, limit=1)),
    ("donki", "https://ccmc.gsfc.nasa.gov/DONKI-API/get"):
        dated_search_one(Query(during=DONKI_WINDOW, limit=1)),
    ("hpde", "https://spase-metadata.org"): show(HPDE_OMNI_CURIE),
    ("hpde", "https://raw.githubusercontent.com/hpde"): hpde_github_raw,
    ("spase", "https://spase-group.org/data/schema"): spase_terms,
    ("goes-class", "https://www.swpc.noaa.gov/phenomena/solar-flares-radio-blackouts"): goes_class_docs_head,
    ("ads", "https://api.adsabs.harvard.edu/v1"): search_one(ADS_PROBE),
    ("arxiv", "http://export.arxiv.org/api/query"): show(ARXIV_SAMPLE_CURIE),
}


def _select_resources(catalog, resources: Sequence[str] | None = None) -> list:
    if not resources:
        return list(catalog.resources.values())
    unknown = list(dict.fromkeys(r for r in resources if r not in catalog.resources))
    if unknown:
        formatted = ", ".join(repr(r) if not r or r.strip() != r else r for r in unknown)
        raise QuarryError("unknown_resource", f"unknown resource(s): {formatted}")
    wanted = frozenset(resources)
    return [resource for resource in catalog.resources.values() if resource.id in wanted]


def _format_outcome(resource: str, url: str, outcome: str) -> str:
    return f"ok\t{resource}\t{url}" if outcome == "ok" else f"failed\t{resource}\t{url}\t{outcome}"


def run(
    catalog,
    client: Client,
    probes: dict[tuple[str, str], Probe],
    *,
    resources: Sequence[str] | None = None,
    on_result: Callable[[str, str, str], None] | None = None,
) -> list[tuple[str, str, str]]:
    """One (resource, route url, "ok" | "<kind>: <detail>") per selected route; every selected probe runs."""
    selected = _select_resources(catalog, resources)
    results = []
    for resource in selected:
        for route in resource.routes:
            try:
                adapter = resource if resource.adapter is None else base.make(resource)
                probes[(resource.id, route.url)](adapter, client)
                outcome = "ok"
            except QuarryError as exc:
                outcome = f"{exc.kind}: {exc.detail}"
            except Exception as exc:  # a reporting harness: one broken adapter must not hide the other routes
                outcome = f"{type(exc).__name__}: {exc}"
            entry = (resource.id, route.url, outcome)
            results.append(entry)
            if on_result is not None:
                on_result(*entry)
    return results


def main(argv: Sequence[str] = ()) -> int:
    catalog = catalog_mod.load()
    selected_args = tuple(argv)
    try:
        _select_resources(catalog, selected_args)
    except QuarryError as exc:
        print(exc.detail, file=sys.stderr, flush=True)
        return 2

    def emit(resource: str, url: str, outcome: str) -> None:
        print(_format_outcome(resource, url, outcome), flush=True)

    with Client() as client:
        results = run(catalog, client, PROBES, resources=selected_args, on_result=emit)
    return 1 if any(outcome != "ok" for *_, outcome in results) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
