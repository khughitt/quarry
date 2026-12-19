"""The catalog commands (`domains`, `resources`, `check`) and global option hoisting, in-process."""
import json
import os
import re

import pytest
from click.testing import CliRunner

from quarry import catalog as catalog_mod
from quarry.cli import hoist_globals, main

ALPHA = """
id = "alpha"
name = "Alpha archive"
roles = ["repository"]
prefixes = []
adapter = "quarry.adapters"
[[routes]]
kind = "rest"
url = "https://alpha.example"
min_interval = 0.5
service = "alpha"
auth = "none"
reports_total = true
"""


def invoke(*args, env=None):
    return CliRunner().invoke(main, list(args), env=env, catch_exceptions=False)


def test_domains_list_json():
    out = invoke("--json", "domains", "list")
    assert out.exit_code == 0
    rows = {d["id"]: d for d in json.loads(out.stdout)["domains"]}
    assert rows["biology"]["includes"] == ["core"] and rows["biology"]["beliefs_contract"] == "biology"
    assert set(rows["biology"]) == {"id", "summary", "includes", "resources", "beliefs_contract"}
    assert rows["core"]["beliefs_contract"] is None


def test_domains_list_pretty_names_the_contract():
    out = invoke("domains", "list", "--pretty")
    assert out.exit_code == 0
    lines = {line.split("\t")[0]: line.split("\t") for line in out.stdout.splitlines()}
    assert lines["biology"][-1] == "biology" and lines["core"][-1] == "-" and len(lines["biology"]) == 3


def test_resources_list_filters_by_role(make_catalog):
    make_catalog({"alpha": ALPHA}, ["alpha"], [])
    listed = json.loads(invoke("--json", "resources", "list", "--domain", "biology").stdout)["resources"]
    assert [r["id"] for r in listed] == ["alpha"]
    assert json.loads(invoke("--json", "resources", "list", "--domain", "biology", "--role", "ontology").stdout)["resources"] == []
    shown = json.loads(invoke("--json", "resources", "show", "alpha").stdout)
    assert shown["roles"] == ["repository"] and shown["routes"][0]["service"] == "alpha"


def test_resources_show_unknown_is_an_error_object():
    out = invoke("--json", "resources", "show", "nope")
    assert out.exit_code == 1 and out.stdout == ""
    assert json.loads(out.stderr)["error"]["kind"] == "unknown_resource"


@pytest.mark.parametrize("resource_id", sorted(catalog_mod.load().resources))
def test_shipped_resource_evidence_is_public(resource_id):
    out = invoke("--json", "resources", "show", resource_id)
    assert out.exit_code == 0, out.stderr
    for pitfall in json.loads(out.stdout)["pitfalls"]:
        evidence = pitfall["evidence"]
        assert isinstance(evidence, str) and evidence.strip()
        assert re.search(r"\b[a-z][a-z0-9-]*-[0-9a-f]{6}\b", evidence) is None


def test_check_is_silent_when_clean():
    out = invoke("check")
    assert (out.exit_code, out.stdout) == (0, "")


def test_check_reports_findings(make_catalog):
    make_catalog({}, ["ghost"], [])
    out = invoke("--json", "check")
    assert out.exit_code == 1
    assert [f["kind"] for f in json.loads(out.stdout)["findings"]] == ["missing_resource"]
    other = invoke("--json", "domains", "list")   # every other command refuses an invalid catalog
    assert other.exit_code == 1
    error = json.loads(other.stderr)["error"]
    assert error["kind"] == "catalog_invalid" and "(run `quarry check`)" in error["detail"]


def test_root_config_option_sets_the_domain(tmp_path):
    cfg = tmp_path / "q.toml"
    cfg.write_text('domain = "biology"\n')
    out = invoke("--json", "--config", str(cfg), "resources", "list")
    assert json.loads(out.stdout)["domain"] == "biology"
    assert json.loads(invoke("--json", "resources", "list", env={"QUARRY_DOMAIN": "biology"}).stdout)["domain"] == "biology"

def test_hoist_globals():
    assert hoist_globals(["resources", "list", "--config", "q.toml", "-C", "d", "--trace"]) == \
        ["--config", "q.toml", "-C", "d", "--trace", "resources", "list"]
    assert hoist_globals(["search", "--config=q.toml", "x"]) == ["--config=q.toml", "search", "x"]
    assert hoist_globals(["search", "--", "-C", "x"]) == ["search", "--", "-C", "x"]


@pytest.mark.parametrize("place", ["root", "group", "leaf"])
def test_config_in_every_position(tmp_path, place):
    cfg = tmp_path / "q.toml"
    cfg.write_text('domain = "biology"\n')
    args = {"root": ["--config", str(cfg), "resources", "list"],
            "group": ["resources", "--config", str(cfg), "list"],
            "leaf": ["resources", "list", "--config", str(cfg)]}[place]
    out = invoke("--json", *args)
    assert out.exit_code == 0 and json.loads(out.stdout)["domain"] == "biology"


def test_chdir_after_the_command(tmp_path, monkeypatch):
    monkeypatch.chdir(os.getcwd())                     # restored after the test
    (tmp_path / "quarry.toml").write_text('domain = "biology"\n')
    out = invoke("--json", "resources", "list", "-C", str(tmp_path))
    assert json.loads(out.stdout)["domain"] == "biology"


def test_attached_chdir_after_the_command(tmp_path, monkeypatch):
    monkeypatch.chdir(os.getcwd())
    (tmp_path / 'quarry.toml').write_text('domain = "biology"\n')
    out = invoke('--json', 'resources', 'list', f'-C{tmp_path}')
    assert out.exit_code == 0 and json.loads(out.stdout)['domain'] == 'biology'
    assert hoist_globals(['resources', 'show', '--', '-Cdata']) == \
        ['resources', 'show', '--', '-Cdata']


def test_invalid_config_encoding_is_a_json_error(tmp_path):
    cfg = tmp_path / 'q.toml'
    cfg.write_bytes(b'\xff')
    out = invoke('--json', '--config', str(cfg), 'resources', 'list')
    assert out.exit_code == 1 and out.stdout == ''
    assert json.loads(out.stderr)['error']['kind'] == 'config_invalid'


def test_output_flags_on_a_group():
    assert json.loads(invoke("domains", "--json", "list").stdout)["domains"]


def test_resources_list_filters_by_route(make_catalog):
    make_catalog({'alpha': ALPHA}, ['alpha'], [])
    out = invoke('resources', '--json', 'list', '--domain', 'biology', '--route', 'rest')
    assert [r['id'] for r in json.loads(out.stdout)['resources']] == ['alpha']
    out = invoke('resources', 'list', '--json', '--domain', 'biology', '--route', 'bulk')
    assert json.loads(out.stdout)['resources'] == []


def test_output_flags_conflict_across_group_and_leaf():
    out = invoke('domains', '--json', 'list', '--pretty')
    assert out.exit_code == 2 and out.stdout == ''


def test_check_reports_malformed_catalog(make_catalog):
    root = make_catalog({'alpha': ALPHA}, ['alpha'], [])
    (root / 'resources' / 'alpha.toml').write_text('id = [\n')
    out = invoke('--json', 'check')
    assert out.exit_code == 1 and out.stderr == ''
    finding = json.loads(out.stdout)['findings'][0]
    assert finding['kind'] == 'catalog_invalid' and 'quarry check' not in finding['detail']
    out = invoke('--json', 'domains', 'list')
    assert out.exit_code == 1 and out.stdout == ''
    error = json.loads(out.stderr)['error']
    assert error['kind'] == 'catalog_invalid'
    assert 'resources/alpha.toml' in error['detail'] and '(run `quarry check`)' in error['detail']


def test_load_refusals_point_at_quarry_check_across_catalog_commands(make_catalog):
    root = make_catalog({'alpha': ALPHA}, ['alpha'], [])
    biology = root / 'domains' / 'biology.toml'
    biology.write_text(biology.read_text() + 'unexpected = "x"\n')

    check_out = invoke('--json', 'check')
    assert check_out.exit_code == 1 and check_out.stderr == ''
    finding = json.loads(check_out.stdout)['findings'][0]
    assert finding['kind'] == 'catalog_invalid'
    assert "domains/biology.toml: unknown keys ['unexpected']" in finding['detail']
    assert 'quarry check' not in finding['detail']

    for cmd in (('--json', 'domains', 'list'), ('--json', 'resources', 'list')):
        out = invoke(*cmd)
        assert out.exit_code == 1 and out.stdout == ''
        error = json.loads(out.stderr)['error']
        assert error['kind'] == 'catalog_invalid'
        assert "domains/biology.toml: unknown keys ['unexpected']" in error['detail']
        assert '(run `quarry check`)' in error['detail']

    pretty = invoke('domains', 'list', '--pretty')
    assert pretty.exit_code == 1 and pretty.stdout == ''
    assert '(run `quarry check`)' in pretty.stderr


@pytest.mark.parametrize("place", ["root", "group", "leaf"])
def test_trace_in_every_position(place):
    args = {"root": ["--trace", "resources", "list"],
            "group": ["resources", "--trace", "list"],
            "leaf": ["resources", "list", "--trace"]}[place]
    out = invoke("--json", *args)
    assert out.exit_code == 0, out.stderr
    assert json.loads(out.stdout)["domain"] == "core"


@pytest.mark.parametrize("place", ["root", "group", "leaf"])
def test_chdir_in_every_position(tmp_path, monkeypatch, place):
    monkeypatch.chdir(os.getcwd())
    (tmp_path / "quarry.toml").write_text('domain = "biology"\n')
    args = {"root": ["-C", str(tmp_path), "resources", "list"],
            "group": ["resources", "-C", str(tmp_path), "list"],
            "leaf": ["resources", "list", "-C", str(tmp_path)]}[place]
    out = invoke("--json", *args)
    assert out.exit_code == 0, out.stderr
    assert json.loads(out.stdout)["domain"] == "biology"
