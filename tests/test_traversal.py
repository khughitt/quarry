"""Acquisition fixtures exercise the producer and its offline successor boundary."""
import hashlib
import json
from io import StringIO
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from quarry.traversal import Adapter, make_plan, serve

# Queries from sun b94145af, scripts/phase-2b/p2b/retrieve.py.
START = "2024-01-01T00:00:00Z"
END = "2024-02-01T00:00:00Z"
HEK = {"event_types": ["FL", "AR", "CE"], "windows": [[START, END]]}
DONKI = {"catalogs": {"FLR": "M2M_CATALOG", "CME": "ALL"}, "windows": [["2024-01-01", "2024-02-01"]]}
GOES = {"observatory": "g16", "product": "flsum", "start": "2024-01-01", "end": "2024-02-01"}
SILSO = {"series": ["SN_d_tot_V2.0"], "formats": ["txt"]}
BIOSTUDIES = {"facet.organism": "Homo sapiens", "pageSize": 2}
BIOSTUDIES_SEARCH = "https://www.ebi.ac.uk/biostudies/api/v1/ArrayExpress/search"
BIOSTUDIES_STUDIES = "https://www.ebi.ac.uk/biostudies/api/v1/studies"


@pytest.mark.parametrize("resource,params", [
    ("hek", HEK), ("donki", DONKI), ("goes-xrs", GOES), ("silso", SILSO), ("biostudies", BIOSTUDIES)])
def test_identity_binds_implementation_and_catalog(tmp_path, resource, params):
    adapter = Adapter(resource)
    source = adapter.module_path.read_bytes()
    catalog = adapter.catalog_path.read_bytes()
    parts = [adapter.name.encode(), source, catalog]
    assert adapter.identity == "sha256:" + hashlib.sha256(
        b"".join(len(x).to_bytes(8, "big") + x for x in parts)).hexdigest()
    for attr, raw in (("module_path", source), ("catalog_path", catalog)):
        original = getattr(adapter, attr)
        setattr(adapter, attr, tmp_path / attr)
        getattr(adapter, attr).write_bytes(raw + b"\n")
        assert adapter.current_identity() != adapter.identity
        setattr(adapter, attr, original)
    adapter.name += "-new"
    assert adapter.current_identity() != adapter.identity


def _check_dependencies(code):
    """Walk local definitions, including class methods and imported aliases."""
    import ast
    import sys
    tree = ast.parse(code)
    definitions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    external = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] not in sys.stdlib_module_names:
            external.update(alias.asname or alias.name for alias in node.names)
        if isinstance(node, ast.Import):
            external.update(a.asname or a.name.split(".")[0] for a in node.names
                            if a.name.split(".")[0] not in sys.stdlib_module_names)
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    definitions[target.id] = node
    seen = set()
    def visit(name):
        if name in seen:
            return
        seen.add(name)
        for node in ast.walk(definitions[name]):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                assert node.id not in external, f"{name} refers to external {node.id}"
                if node.id in definitions:
                    visit(node.id)
    visit("successors")


@pytest.mark.parametrize("resource", ["hek", "donki", "goes-xrs", "silso", "biostudies"])
def test_membership_stays_in_hashed_module(resource):
    code = Adapter(resource).module_path.read_text()
    _check_dependencies(code)
    if resource == "goes-xrs":
        changed = code.replace('parser = _Anchors()', 'parse_index("listing", "goes")\n    parser = _Anchors()')
        with pytest.raises(AssertionError, match="external parse_index"):
            _check_dependencies(changed)


@pytest.mark.parametrize("resource,params,digest", [
    ("hek", HEK, "8365db96decc72b0e09edc4e9be33f394c12cc2fcf3da8ff8ddc55f44ad35b6b"),
    ("donki", DONKI, "e1d724ef34c6fc7362f505326d04e48e71db5ba0b890fba9af5c6102c165c540"),
    ("goes-xrs", GOES, "5adf69330dbd817943c8a3aa41bc15bd2d99c1aef3a760e0ada527d6a251e116"),
    ("silso", SILSO, "d1f0b4657308dce92639c460317c090633cd909396641ddd8e7058506e108230")])
def test_query_locator_golden(resource, params, digest):
    assert make_plan(resource, params)["locator"] == f"instrument:quarry/{resource}/{digest}"
    if resource == "donki":
        variant = dict(params, catalogs={"FLR": "ALL", "CME": "ALL"})
        assert make_plan(resource, variant)["locator"] != make_plan(resource, params)["locator"]


@pytest.mark.parametrize("resource,params", [
    ("hek", dict(HEK, event_types=["FL", "FL"])), ("donki", dict(DONKI, catalogs={"CME": "../unsafe"})),
    ("goes-xrs", dict(GOES, extra=True)), ("silso", dict(SILSO, formats=["other"])),
    ("biostudies", {**BIOSTUDIES, "facet.organism": "human"}),
    ("biostudies", dict(BIOSTUDIES, pageSize=True)),
    ("biostudies", dict(BIOSTUDIES, pageSize=0)),
    ("biostudies", dict(BIOSTUDIES, pageSize=101))])
def test_invalid_provider_selectors(resource, params):
    message = "facet.organism|pageSize" if resource == "biostudies" else None
    with pytest.raises(ValueError, match=message):
        make_plan(resource, params)


def test_open_refuses_changed_seeds_with_identity():
    plan = make_plan("hek", HEK)
    plan["seeds"][0]["url"] += "&extra=1"
    out = StringIO()
    serve(StringIO(json.dumps({"plan": plan}) + "\n"), out)
    assert json.loads(out.getvalue()) == {"identity": plan["traversal_identity"], "drift": "plan seeds or metadata differ"}


def _biostudies_count(total=3, **changes):
    return dict(page=1, pageSize=1, totalHits=total, isTotalHitsExact=True,
                hits=[{"accession": "E-MTAB-1"}] if total else []) | changes


def _biostudies_listing(accessions, cursor, total=8):
    return dict(page=1, pageSize=2, totalHits=total, isTotalHitsExact=False, nextCursor=cursor,
                hits=[{"accession": accession} for accession in accessions])


def _biostudies_reply(tmp_path, plan, request, body):
    held = tmp_path / "held.json"
    held.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    item = dict(seq=1, request=request, path=str(held))
    frames = ({"plan": plan}, {"items": [item]}, {"sync": True})
    out = StringIO()
    serve(StringIO("".join(json.dumps(frame) + "\n" for frame in frames)), out)
    opened, header, *replies, synced = map(json.loads, out.getvalue().splitlines())
    identity = plan["traversal_identity"]
    assert opened == {"identity": identity}
    assert header == {"identity": identity, "count": 1}
    assert synced == {"identity": identity, "synced": True}
    return replies


def _biostudies_children(tmp_path, plan, request, body):
    *rows, done = _biostudies_reply(tmp_path, plan, request, body)
    assert done == {"seq": 1, "done": True}
    assert all(row["seq"] == 1 and row.keys() == {"seq", "child"} for row in rows)
    return [row["child"] for row in rows]


def _assert_biostudies_search(request, member, **parameters):
    assert request["member"] == member
    url = urlsplit(request["url"])
    assert url._replace(query="").geturl() == BIOSTUDIES_SEARCH
    assert parse_qs(url.query, strict_parsing=True) == {
        "facet.organism": ["Homo sapiens"], **{key: [value] for key, value in parameters.items()}
    }


def test_biostudies_cursor_replay(tmp_path):
    plan = make_plan("biostudies", BIOSTUDIES)
    assert plan["parameters"] == BIOSTUDIES
    assert plan["traversal"] == "biostudies-v1"
    assert plan["politeness"] == {"www.ebi.ac.uk": 0.5}
    seed, = plan["seeds"]
    _assert_biostudies_search(seed, "counts/before.json", page="1", pageSize="1")
    first, = _biostudies_children(tmp_path, plan, seed, _biostudies_count())
    _assert_biostudies_search(first, "listings/page-1.json", pageSize="2", pagination="cursor")
    token = "a+b/=?&"
    ids = ["E-GEOD-5900", "E-MTAB-6105"]
    detail1, detail2, second = _biostudies_children(tmp_path, plan, first, _biostudies_listing(ids, token))
    _assert_biostudies_search(second, "listings/page-2.json", pageSize="2", pagination="cursor", cursor=token)
    detail3, count_after = _biostudies_children(
        tmp_path, plan, second, _biostudies_listing(["E-MTAB-99001"], None, total=6))
    assert count_after == {"member": "counts/after.json", "url": seed["url"]}
    for acc, detail in zip([*ids, "E-MTAB-99001"], [detail1, detail2, detail3], strict=True):
        assert detail == {"member": f"studies/{acc}.json", "url": f"{BIOSTUDIES_STUDIES}/{acc}"}
        assert _biostudies_children(tmp_path, plan, detail, {"accno": acc, "section": {}}) == []
    assert _biostudies_children(tmp_path, plan, count_after, _biostudies_count()) == []


def test_biostudies_zero_total_replay(tmp_path):
    plan = make_plan("biostudies", BIOSTUDIES)
    seed, = plan["seeds"]
    listing, = _biostudies_children(tmp_path, plan, seed, _biostudies_count(total=0))
    assert listing["member"] == "listings/page-1.json"
    count_after, = _biostudies_children(tmp_path, plan, listing, _biostudies_listing([], None, total=0))
    assert count_after == {"member": "counts/after.json", "url": seed["url"]}
    assert _biostudies_children(tmp_path, plan, count_after, _biostudies_count(total=0)) == []


@pytest.mark.parametrize("member,body,error", [
    ("listings/page-2.json", "<html/>", "JSON"),
    ("listings/page-2.json", [], "object"),
    ("listings/page-2.json", {"hits": []}, "nextCursor"),
    ("listings/page-2.json", {"hits": None, "nextCursor": None}, "hits"),
    ("listings/page-2.json", _biostudies_listing(["E-GEOD-5900"], True), "nextCursor"),
    ("listings/page-2.json", _biostudies_listing([], "next"), "empty"),
    ("listings/page-2.json", _biostudies_listing(["E-GEOD-5900"], "current"), "repeat"),
    ("listings/page-2.json", _biostudies_listing(["E-GEOD-5900", "E-GEOD-5900"], None), "duplicate"),
    *[("listings/page-2.json", _biostudies_listing([acc], None), "accession")
      for acc in ("../study", "E-GEOD-5900\n", "E-GÉOD-5900", "E-GEOD-５９００")],
    ("listings/page-2.json", {"hits": [None], "nextCursor": None}, "accession"),
    ("listings/page-01.json", _biostudies_listing([], None), "member"),
    ("unexpected.json", _biostudies_count(), "member"),
    ("studies/E-GEOD-5900.json", {"accno": "e-geod-5900", "section": {}}, "accno"),
    ("studies/E-GEOD-5900.json", {"accno": "E-GEOD-5900", "section": []}, "section"),
    *[(member, _biostudies_count(**change), "count")
      for member in ("counts/before.json", "counts/after.json")
      for change in (dict(isTotalHitsExact=False), dict(totalHits=-1), dict(totalHits=True),
                     dict(page=True), dict(page=2), dict(pageSize=True), dict(pageSize=2))],
])
def test_biostudies_traversal_refuses_bad_response(tmp_path, member, body, error):
    plan = make_plan("biostudies", BIOSTUDIES)
    query = urlencode({**BIOSTUDIES, "pagination": "cursor", "cursor": "current"})
    request = {"member": member, "url": f"{BIOSTUDIES_SEARCH}?{query}"}
    reply, = _biostudies_reply(tmp_path, plan, request, body)
    assert reply.keys() == {"seq", "error"}
    assert reply["seq"] == 1
    assert error in reply["error"]


def _request(url):
    parts = urlsplit(url)
    return parts.scheme, parts.netloc, parts.path, parse_qs(parts.query, keep_blank_values=True)


HEK_FL = ("https://www.lmsal.com/hek/her?cmd=search&type=column&cosec=2&event_type=FL"
          "&event_starttime=2024-01-01T00%3A00%3A00Z&event_endtime=2024-02-01T00%3A00%3A00Z"
          "&event_coordsys=helioprojective&x1=-5000&y1=-5000&x2=5000&y2=5000&result_limit=1000&page=1")
DONKI_ROOT = "https://ccmc.gsfc.nasa.gov/DONKI-API/get/"


def test_hek_full_rows_and_paging(tmp_path):
    plan = make_plan("hek", HEK)
    reverse = dict(HEK, event_types=list(reversed(HEK["event_types"])))
    assert make_plan("hek", reverse) == plan
    assert len(plan["seeds"]) == 3
    request = plan["seeds"][-1]
    assert _request(request["url"]) == _request(HEK_FL)
    adapter = Adapter("hek")
    path = tmp_path / "response"
    path.write_text('{"result":[{"fl_goescls":"X2"}],"overmax":true}')
    child, = adapter.expand(plan, request, path)
    assert _request(child["url"]) == _request(HEK_FL.removesuffix("1") + "2")
    assert child["member"] != request["member"]
    path.write_text('{"result":[],"overmax":true}')
    with pytest.raises(ValueError):
        adapter.expand(plan, child, path)
    path.write_text('{"result":[],"overmax":false}')
    assert adapter.expand(plan, child, path) == []


def test_donki_catalogs_all_windows_and_leaf(tmp_path):
    params = dict(DONKI, windows=[*DONKI["windows"], ["2024-02-01", "2024-02-01"]])
    plan = make_plan("donki", params)
    assert len(plan["seeds"]) == 4
    expected = [(endpoint, catalog, start) for endpoint, catalog in [("CME", "ALL"), ("FLR", "M2M_CATALOG")]
                for start in ["2024-01-01", "2024-02-01"]]
    for row, (endpoint, cat, start) in zip(plan["seeds"], expected, strict=True):
        frozen = f"{DONKI_ROOT}{endpoint}?startDate={start}&endDate=2024-02-01&catalog={cat}"
        assert _request(row["url"]) == _request(frozen)
        assert cat in row["member"] and endpoint in row["member"]
    path = tmp_path / "response"
    path.write_text("[]")
    adapter = Adapter("donki")
    assert adapter.expand(plan, row, path) == []
    path.write_text("<html></html>")
    with pytest.raises(ValueError):
        adapter.expand(plan, row, path)


def test_goes_advertised_directories(tmp_path):
    plan = make_plan("goes-xrs", GOES)
    assert make_plan("goes-xrs", dict(GOES, observatory="GOES-16")) == plan
    root, = plan["seeds"]
    path = tmp_path / "listing"
    adapter = Adapter("goes-xrs")
    def expand(row, names):
        path.write_text("".join(f'<a href="{name}">x</a>' for name in names))
        return adapter.expand(plan, row, path)
    year, = expand(root, ["2024/", "2023/", "../", "https://other.example/2024/"])
    month, = expand(year, ["01/", "03/"])
    name = "sci_xrsf-l2-flsum_g16_d20240101_v1-0-0.nc"
    child, = expand(month, [name, name, "../" + name, name.replace("g16", "g17")])
    assert child["url"] == root["url"] + "2024/01/" + name
    assert adapter.expand(plan, child, path) == []


def test_silso_held_manifest(tmp_path):
    plan = make_plan("silso", SILSO)
    seed, = plan["seeds"]
    path = tmp_path / "manifest"
    name = "SN_d_tot_V2.0.txt"
    digest = hashlib.sha256(b"daily").hexdigest()
    line = f"{digest}  /home/wds/sidc/archive/{name}\n"
    path.write_text(line)
    adapter = Adapter("silso")
    row, = adapter.expand(plan, seed, path)
    assert row["expected"] == "sha256:" + digest and row["member"] == name
    for invalid in [line.replace("/home/wds/sidc/archive/", "/backup/"), line + line, line.replace("sidc/archive", "sidc/../archive"), line[1:]]:
        path.write_text(invalid)
        with pytest.raises(ValueError):
            adapter.expand(plan, seed, path)
