"""Acquisition fixtures exercise the producer and its offline successor boundary."""
import hashlib
import json

import pytest

from quarry.traversal import Adapter, make_plan

# Queries from sun b94145af, scripts/phase-2b/p2b/retrieve.py.
START = "2024-01-01T00:00:00Z"
END = "2024-02-01T00:00:00Z"
HEK = {"event_types": ["FL", "AR", "CE"], "windows": [[START, END]]}
DONKI = {"catalogs": {"FLR": "M2M_CATALOG", "CME": "ALL"}, "windows": [["2024-01-01", "2024-02-01"]]}
GOES = {"observatory": "g16", "product": "flsum", "start": "2024-01-01", "end": "2024-02-01"}
SILSO = {"series": ["SN_d_tot_V2.0"], "formats": ["txt"]}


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


def test_open_refuses_changed_seeds_with_identity():
    from io import StringIO
    from quarry.traversal import serve
    plan = make_plan("hek", HEK)
    plan["seeds"][0]["url"] += "&extra=1"
    out = StringIO()
    serve(StringIO(json.dumps({"plan": plan}) + "\n"), out)
    assert json.loads(out.getvalue()) == {"identity": plan["traversal_identity"], "drift": "plan seeds or metadata differ"}
