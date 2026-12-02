"""Acquisition fixtures exercise the producer and its offline successor boundary."""
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from quarry.traversal import Adapter, make_plan

# Queries from sun b94145af, scripts/phase-2b/p2b/retrieve.py.
START = "2024-01-01T00:00:00Z"
END = "2024-02-01T00:00:00Z"
HEK = {"event_types": ["FL", "AR", "CE"], "windows": [[START, END]]}
DONKI = {"catalogs": {"FLR": "M2M_CATALOG", "CME": "ALL"}, "windows": [["2024-01-01", "2024-02-01"]]}
GOES = {"observatory": "g16", "product": "flsum", "start": "2024-01-01", "end": "2024-02-01"}
SILSO = {"series": ["SN_d_tot_V2.0"], "formats": ["txt"]}


def test_hek_full_rows_and_paging(tmp_path):
    plan = make_plan("hek", HEK)
    reverse = dict(HEK, event_types=list(reversed(HEK["event_types"])))
    assert make_plan("hek", reverse) == plan
    assert len(plan["seeds"]) == 3
    request = plan["seeds"][-1]
    assert parse_qs(urlsplit(request["url"]).query) == {k: [v] for k, v in {
        "cmd": "search", "type": "column", "cosec": "2", "event_type": "FL", "event_starttime": START,
        "event_endtime": END, "event_coordsys": "helioprojective", "x1": "-5000", "y1": "-5000",
        "x2": "5000", "y2": "5000", "result_limit": "1000", "page": "1"}.items()}
    adapter = Adapter("hek")
    path = tmp_path / "response"
    path.write_text('{"result":[{"fl_goescls":"X2"}],"overmax":true}')
    child, = adapter.expand(plan, request, path)
    assert parse_qs(urlsplit(child["url"]).query)["page"] == ["2"]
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
    for row in plan["seeds"]:
        endpoint = urlsplit(row["url"]).path.split("/")[-1]
        cat = DONKI["catalogs"][endpoint]
        assert parse_qs(urlsplit(row["url"]).query)["catalog"] == [cat]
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
    for invalid in [line + line, line.replace("sidc/archive", "sidc/../archive"), line[1:]]:
        path.write_text(invalid)
        with pytest.raises(ValueError):
            adapter.expand(plan, seed, path)


@pytest.mark.parametrize("resource,params", [("hek", HEK), ("donki", DONKI), ("goes-xrs", GOES), ("silso", SILSO)])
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


@pytest.mark.parametrize("resource", ["hek", "donki", "goes-xrs", "silso"])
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
    ("goes-xrs", dict(GOES, extra=True)), ("silso", dict(SILSO, formats=["other"]))])
def test_invalid_provider_selectors(resource, params):
    with pytest.raises(ValueError):
        make_plan(resource, params)
