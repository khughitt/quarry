"""The live probes' bookkeeping, with fake probes: no network."""
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import httpx
import pytest

from quarry import catalog as catalog_mod
from quarry.errors import QuarryError
from scripts import live

REPO = Path(__file__).resolve().parents[1]


def test_every_route_has_a_probe():
    routes = {(r.id, route.url) for r in catalog_mod.load().resources.values() for route in r.routes}
    assert routes == set(live.PROBES)


class Route:
    def __init__(self, url):
        self.url = url


class Resource:
    def __init__(self, id, url, adapter="fake", urls=None):
        self.id = id
        self.routes = [Route(u) for u in (urls if urls is not None else [url])]
        self.adapter = adapter


class Catalog:
    resources = {"a": Resource("a", "https://a"), "b": Resource("b", "https://b")}


class MultiRouteCatalog:
    resources = {
        "a": Resource("a", None, urls=["https://a/1", "https://a/2"]),
        "b": Resource("b", "https://b"),
        "c": Resource("c", "https://c"),
    }


def ok(adapter, client):
    return None


def boom(adapter, client):
    raise QuarryError("upstream_failed", "x")


def fake_run(monkeypatch, probes, catalog=Catalog):
    monkeypatch.setattr(live.catalog_mod, "load", lambda: catalog)
    monkeypatch.setattr(live.base, "make", lambda resource: object())
    monkeypatch.setattr(live, "PROBES", probes)


def test_run_reports_each_route(monkeypatch):
    monkeypatch.setattr(live.base, "make", lambda resource: object())
    probes = {("a", "https://a"): ok, ("b", "https://b"): boom}
    assert live.run(Catalog, None, probes) == [("a", "https://a", "ok"), ("b", "https://b", "upstream_failed: x")]


def test_main_exit_status(capsys, monkeypatch):
    fake_run(monkeypatch, {("a", "https://a"): ok, ("b", "https://b"): boom})
    assert live.main() == 1
    out = capsys.readouterr().out
    assert "ok\ta\thttps://a\n" in out and "failed\tb\thttps://b\tupstream_failed: x\n" in out
    fake_run(monkeypatch, {("a", "https://a"): ok, ("b", "https://b"): ok})
    assert live.main() == 0
    assert "failed" not in capsys.readouterr().out


def test_main_filters_deduplicates_and_keeps_catalog_order(capsys, monkeypatch):
    ran = []

    def record(name):
        def probe(adapter, client):
            ran.append(name)
        return probe

    probes = {
        ("a", "https://a/1"): record("a/1"),
        ("a", "https://a/2"): record("a/2"),
        ("b", "https://b"): boom,
        ("c", "https://c"): record("c"),
    }
    fake_run(monkeypatch, probes, catalog=MultiRouteCatalog)

    # Single resource runs only its routes and skips unselected failing resource b
    assert live.main(["a"]) == 0
    assert ran == ["a/1", "a/2"]
    assert capsys.readouterr().out == "ok\ta\thttps://a/1\nok\ta\thttps://a/2\n"

    # Multiple resources with reverse order and duplicates run once each in catalog order
    ran.clear()
    assert live.main(["c", "a", "c"]) == 0
    assert ran == ["a/1", "a/2", "c"]
    assert capsys.readouterr().out == "ok\ta\thttps://a/1\nok\ta\thttps://a/2\nok\tc\thttps://c\n"

    # Selected failing route exits 1 while still running remaining selected routes
    ran.clear()
    assert live.main(["c", "b"]) == 1
    assert ran == ["c"]
    assert capsys.readouterr().out == "failed\tb\thttps://b\tupstream_failed: x\nok\tc\thttps://c\n"


def test_main_rejects_invalid_selectors_before_any_probe(capsys, monkeypatch):
    ran = []

    def must_not_run(adapter, client):
        ran.append("ran")

    class MustNotOpenClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("Client must not be constructed for invalid selectors")

    fake_run(
        monkeypatch,
        {("a", "https://a"): must_not_run, ("b", "https://b"): must_not_run},
    )
    monkeypatch.setattr(live, "Client", MustNotOpenClient)

    code = live.main(["a", "missing", "bad", "missing", ""])
    captured = capsys.readouterr()
    assert code == 2
    assert ran == []
    assert captured.out == ""
    assert "missing" in captured.err and "bad" in captured.err and "''" in captured.err
    assert captured.err.count("missing") == 1


def test_run_rejects_invalid_selector_before_probing(monkeypatch):
    ran = []
    monkeypatch.setattr(live.base, "make", lambda resource: object())
    probes = {("a", "https://a"): lambda a, c: ran.append("a"), ("b", "https://b"): ok}
    with pytest.raises(QuarryError) as caught:
        live.run(Catalog, None, probes, resources=["a", "nope"])
    assert caught.value.kind == "unknown_resource" and "nope" in caught.value.detail
    assert ran == []


def test_main_streams_and_flushes_each_outcome_before_next_probe(monkeypatch):
    class TrackingStdout(io.StringIO):
        def __init__(self):
            super().__init__()
            self.flushed: list[str] = []

        def flush(self):
            super().flush()
            self.flushed.append(self.getvalue())

    stream = TrackingStdout()
    seen_before_second = []
    seen_before_third = []

    def probe_a1(adapter, client):
        return None

    def probe_a2(adapter, client):
        seen_before_second.append(list(stream.flushed))
        raise QuarryError("upstream_failed", "boom")

    def probe_b(adapter, client):
        seen_before_third.append(list(stream.flushed))

    probes = {
        ("a", "https://a/1"): probe_a1,
        ("a", "https://a/2"): probe_a2,
        ("b", "https://b"): probe_b,
        ("c", "https://c"): ok,
    }
    fake_run(monkeypatch, probes, catalog=MultiRouteCatalog)
    monkeypatch.setattr(live.sys, "stdout", stream)

    assert live.main(["a", "b"]) == 1
    assert seen_before_second == [["ok\ta\thttps://a/1\n"]]
    assert seen_before_third == [[
        "ok\ta\thttps://a/1\n",
        "ok\ta\thttps://a/1\nfailed\ta\thttps://a/2\tupstream_failed: boom\n",
    ]]
    assert stream.flushed[-1] == (
        "ok\ta\thttps://a/1\n"
        "failed\ta\thttps://a/2\tupstream_failed: boom\n"
        "ok\tb\thttps://b\n"
    )


def test_just_live_forwards_optional_resource_arguments_offline(tmp_path):
    repo = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    home = tmp_path / "home"
    config = tmp_path / "config"
    data = tmp_path / "data"
    cache = tmp_path / "cache"
    tmp_dir = tmp_path / "tmp"
    for directory in (repo, bin_dir, home, config, data, cache, tmp_dir):
        directory.mkdir(parents=True, exist_ok=True)

    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "with (Path.cwd() / 'uv_calls.jsonl').open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(int(os.environ.get('STUB_EXIT', '0')))\n",
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)

    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(config),
        "XDG_DATA_HOME": str(data),
        "XDG_CACHE_HOME": str(cache),
        "TMPDIR": str(tmp_dir),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "TT_LOG": str(data / "ops" / "runs.jsonl"),
    }
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], env=env, check=True)
    top = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
        env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()
    git_dir = Path(subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"],
        env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()).resolve()
    index_path = Path(subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-path", "index"],
        env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()).resolve()
    assert Path(top).resolve() == repo.resolve()
    assert git_dir.is_relative_to(repo.resolve())
    assert index_path.is_relative_to(repo.resolve())

    (repo / "tools").mkdir()
    shutil.copy2(REPO / "justfile", repo / "justfile")
    shutil.copy2(REPO / "tools" / "tt", repo / "tools" / "tt")

    for args in ([], ["geo"], ["geo", "jsoc"]):
        res = subprocess.run(["just", "live", *args], cwd=repo, env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr

    calls = [json.loads(line) for line in (repo / "uv_calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert calls == [
        ["run", "python", "scripts/live.py"],
        ["run", "python", "scripts/live.py", "geo"],
        ["run", "python", "scripts/live.py", "geo", "jsoc"],
    ]

    # Propagates non-zero exit code from scripts/live.py
    fail_env = dict(env)
    fail_env["STUB_EXIT"] = "2"
    res_fail = subprocess.run(["just", "live", "nope"], cwd=repo, env=fail_env, capture_output=True, text=True, check=False)
    assert res_fail.returncode == 2


def test_live_script_entrypoint_rejects_unknown_resource_offline(capsys, monkeypatch):
    def forbid_network(*args, **kwargs):
        raise AssertionError("network must not be contacted during offline entrypoint check")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbid_network)
    monkeypatch.setattr(sys, "argv", [str(REPO / "scripts" / "live.py"), "not-a-resource"])

    with pytest.raises(SystemExit) as caught:
        runpy.run_path(str(REPO / "scripts" / "live.py"), run_name="__main__")

    captured = capsys.readouterr()
    assert caught.value.code == 2
    assert captured.out == ""
    assert "not-a-resource" in captured.err


def test_run_continues_after_an_unexpected_exception(monkeypatch):
    def broken(adapter, client):
        raise TypeError("adapter bug")

    monkeypatch.setattr(live.base, "make", lambda resource: object())
    probes = {("a", "https://a"): broken, ("b", "https://b"): ok}
    assert live.run(Catalog, None, probes) == [("a", "https://a", "TypeError: adapter bug"), ("b", "https://b", "ok")]


def test_run_reports_a_failing_make_and_continues(monkeypatch):
    def make(resource):
        if resource.id == "a":
            raise AttributeError("no adapter")
        return object()

    monkeypatch.setattr(live.base, "make", make)
    probes = {("a", "https://a"): ok, ("b", "https://b"): ok}
    assert live.run(Catalog, None, probes) == [("a", "https://a", "AttributeError: no adapter"), ("b", "https://b", "ok")]


def test_run_passes_resource_directly_when_adapter_is_none(monkeypatch):
    seen = []

    class NoAdapterCatalog:
        resources = {"m": Resource("m", "https://m", adapter=None)}

    monkeypatch.setattr(live.base, "make", lambda resource: pytest.fail("base.make must not run without an adapter"))
    probes = {("m", "https://m"): lambda target, client: seen.append(target)}
    assert live.run(NoAdapterCatalog, None, probes) == [("m", "https://m", "ok")]
    assert seen == [NoAdapterCatalog.resources["m"]]


class Terms:
    """Records which OLS paths a term probe asks for; `found` is what search answers."""

    def __init__(self, found):
        self.calls, self.found = [], found

    def show(self, client, registry, curie):
        self.calls.append("show")

    def ancestors(self, client, registry, curie):
        self.calls.append("ancestors")

    def search(self, client, registry, text, *, exact, limit):
        self.calls.append(("search", limit))
        return None, self.found, None, []


def test_ols_probes_reach_ancestors_and_search():
    for rid in ("go", "uberon", "ncbitaxon"):
        probe = live.PROBES[(rid, f"https://www.ebi.ac.uk/ols4/api/ontologies/{rid}")]
        adapter = Terms(found=["a term"])
        probe(adapter, None)
        assert "ancestors" in adapter.calls and ("search", 1) in adapter.calls


def test_a_term_search_with_no_terms_fails_the_probe():
    probe = live.PROBES[("go", "https://www.ebi.ac.uk/ols4/api/ontologies/go")]
    with pytest.raises(QuarryError) as caught:
        probe(Terms(found=[]), None)
    assert caught.value.kind == "upstream_failed"


ASSIGNMENT_SAMPLE = """\
# Epoch assignment 17

## Epochs

| epoch | from | to | role |
|---|---|---|---|
| `X-pre24` | start of each series | 2007-11-01T00:00:00Z | exploration |
| `G-24a` | 2007-11-01T00:00:00Z | 2008-12-01T00:00:00Z | guard |
| `R-24` | 2008-12-01T00:00:00Z | 2019-12-01T00:00:00Z | reserved (retrospective) |
| `G-24b` | 2019-12-01T00:00:00Z | 2021-01-01T00:00:00Z | guard |
| `X-25` | 2021-01-01T00:00:00Z | 2025-09-29T00:00:00Z | exploration |
| `G-P` | 2025-09-29T00:00:00Z | 2026-10-29T00:00:00Z | guard |
| `R-P` | 2026-10-29T00:00:00Z | open | reserved pool |
"""


def _write_sun(tmp_path, files: dict[str, str]):
    notes = tmp_path / "docs" / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (notes / name).write_text(content)
    return tmp_path


def test_require_exploration_window_picks_highest_assignment_and_checks_bounds(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    # Put assignment-9 (restrictive) alongside assignment-17 (standard) to confirm numeric sorting
    older = ASSIGNMENT_SAMPLE.replace("2025-09-29T00:00:00Z", "2022-01-01T00:00:00Z")
    sun_root = _write_sun(tmp_path, {
        "2026-10-30-epoch-assignment-9.md": older,
        "2026-11-07-epoch-assignment-17.md": ASSIGNMENT_SAMPLE,
    })
    monkeypatch.setenv("QUARRY_SUN_ROOT", str(sun_root))

    # Strictly inside X-25 -> passes and returns assignment 17
    chosen = live.require_exploration_window(
        datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
        datetime(2025, 1, 15, 0, 30, 0, tzinfo=timezone.utc),
    )
    assert chosen.name == "2026-11-07-epoch-assignment-17.md"

    # Strictly inside X-pre24 -> passes
    live.require_exploration_window(
        datetime(2005, 5, 1, 0, 0, 0, tzinfo=timezone.utc),
        datetime(2005, 5, 2, 0, 0, 0, tzinfo=timezone.utc),
    )

    # Guard (G-P), reserved (R-24), prospective (R-P), crossing, or touching boundary -> fails before transport
    for start, end in (
        (datetime(2025, 10, 1, 0, 0, 0, tzinfo=timezone.utc), datetime(2025, 10, 1, 1, 0, 0, tzinfo=timezone.utc)),
        (datetime(2015, 6, 1, 0, 0, 0, tzinfo=timezone.utc), datetime(2015, 6, 2, 0, 0, 0, tzinfo=timezone.utc)),
        (datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc), datetime(2026, 11, 2, 0, 0, 0, tzinfo=timezone.utc)),
        (datetime(2025, 9, 28, 23, 0, 0, tzinfo=timezone.utc), datetime(2025, 9, 29, 0, 0, 0, tzinfo=timezone.utc)),
        (datetime(2021, 1, 1, 0, 0, 0, tzinfo=timezone.utc), datetime(2021, 1, 2, 0, 0, 0, tzinfo=timezone.utc)),
    ):
        with pytest.raises(QuarryError) as caught:
            live.require_exploration_window(start, end)
        assert caught.value.kind == "upstream_failed"


def test_require_exploration_window_fails_when_assignment_missing_or_unparseable(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setenv("QUARRY_SUN_ROOT", str(tmp_path / "missing"))
    with pytest.raises(QuarryError) as caught:
        live.require_exploration_window(
            datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2025, 1, 15, 0, 1, 0, tzinfo=timezone.utc),
        )
    assert caught.value.kind == "upstream_failed"

    bad_root = _write_sun(tmp_path / "bad", {"2026-11-07-epoch-assignment-17.md": "# no epochs table\n"})
    monkeypatch.setenv("QUARRY_SUN_ROOT", str(bad_root))
    with pytest.raises(QuarryError) as caught:
        live.require_exploration_window(
            datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2025, 1, 15, 0, 1, 0, tzinfo=timezone.utc),
        )
    assert caught.value.kind == "upstream_failed"


def test_local_tool_probe_fails_cleanly_when_missing():
    probe = live.local_tool("no_such_optional_package_xyz.net.vso")
    with pytest.raises(QuarryError) as caught:
        probe(object(), None)
    assert caught.value.kind == "upstream_failed" and "no_such_optional_package_xyz" in caught.value.detail
    # Succeeds for an installed stdlib module
    live.local_tool("json")(object(), None)


def test_dated_heliophysics_probes_verify_epoch_before_transport(tmp_path, monkeypatch):
    monkeypatch.setenv("QUARRY_SUN_ROOT", str(tmp_path / "missing"))

    class BoomAdapter:
        def search(self, client, query):
            raise AssertionError("transport must not run when epoch verification fails")

        def files(self, client, curie):
            raise AssertionError("transport must not run when epoch verification fails")

    for key in (
        ("vso", "http://vso.nso.edu/cgi-bin/VSO/PROD/vsoi_wsdl.cgi"),
        ("hek", "https://www.lmsal.com/hek/her"),
        ("jsoc", "http://jsoc.stanford.edu/cgi-bin/ajax"),
        ("jsoc", "http://jsoc.stanford.edu"),
        ("soar", "https://soar.esac.esa.int/soar-sl-tap/tap"),
        ("soar", "https://soar.esac.esa.int/soar-sl-tap/data"),
        ("helioviewer", "https://api.helioviewer.org/v2"),
        ("soho", "https://umbra.nascom.nasa.gov/pub"),
        ("stereo-ssc", "https://stereo-ssc.nascom.nasa.gov/data/ins_data"),
        ("goes-xrs", "https://data.ngdc.noaa.gov/platforms/solar-space-observing-satellites/goes"),
        ("omniweb", "https://spdf.gsfc.nasa.gov/pub/data/omni"),
        ("swpc-events", "https://www.ngdc.noaa.gov/stp/space-weather/swpc-products/daily_reports"),
        ("cdaw-cme", "https://cdaw.gsfc.nasa.gov/CME_list/UNIVERSAL_ver2/text_ver"),
        ("donki", "https://ccmc.gsfc.nasa.gov/DONKI-API/get"),
    ):
        with pytest.raises(QuarryError) as caught:
            live.PROBES[key](BoomAdapter(), None)
        assert caught.value.kind == "upstream_failed", key


def test_require_exploration_window_resolves_sibling_sun_from_git_common_dir(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import subprocess

    monkeypatch.delenv("QUARRY_SUN_ROOT", raising=False)
    _write_sun(tmp_path / "sun", {"2026-11-07-epoch-assignment-17.md": ASSIGNMENT_SAMPLE})
    fake_git_dir = tmp_path / "quarry" / ".git"
    fake_git_dir.mkdir(parents=True)

    monkeypatch.setattr(
        live.subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout=f"{fake_git_dir}\n", stderr=""),
    )
    chosen = live.require_exploration_window(
        datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc),
        datetime(2025, 1, 15, 0, 5, 0, tzinfo=timezone.utc),
    )
    assert chosen == tmp_path / "sun" / "docs" / "notes" / "2026-11-07-epoch-assignment-17.md"


def test_cdaweb_hapi_and_bulk_probes_offline():
    import json
    from quarry.adapters import cdaweb
    from quarry.testing import ReplayTransport, exchange, replay_client

    adapter = cdaweb.make(catalog_mod.load().resources["cdaweb"])
    hapi_t = ReplayTransport([
        exchange("GET", "https://cdaweb.gsfc.nasa.gov/hapi/catalog",
                 body=json.dumps({"HAPI": "2.0", "catalog": [{"id": "OMNI_HRO2_1MIN"}]})),
        exchange("GET", "https://cdaweb.gsfc.nasa.gov/hapi/info", params={"id": "OMNI_HRO2_1MIN"},
                 body=json.dumps({"HAPI": "2.0", "parameters": [{"name": "Time"}]})),
    ])
    live.PROBES[("cdaweb", "https://cdaweb.gsfc.nasa.gov/hapi")](adapter, replay_client(hapi_t))
    assert hapi_t.pending == []

    bulk_t = ReplayTransport([
        exchange("HEAD", "https://cdaweb.gsfc.nasa.gov/sp_phys/data/", status=200, body="", content_type="text/html"),
    ])
    live.PROBES[("cdaweb", "https://cdaweb.gsfc.nasa.gov/sp_phys/data")](adapter, replay_client(bulk_t))
    assert bulk_t.pending == []


def test_jsoc_soar_helioviewer_probes_offline(tmp_path, monkeypatch):
    import json
    from quarry.adapters import helioviewer, jsoc, soar
    from quarry.testing import ReplayTransport, exchange, replay_client

    sun_root = _write_sun(tmp_path, {"2026-11-07-epoch-assignment-17.md": ASSIGNMENT_SAMPLE})
    monkeypatch.setenv("QUARRY_SUN_ROOT", str(sun_root))

    cat = catalog_mod.load()
    # 1. JSOC export probe: missing JSOC_NOTIFY_EMAIL fails before transport; keyed sends non-submitting op=exp_status
    jsoc_adapter = jsoc.make(cat.resources["jsoc"])
    no_key = replay_client(ReplayTransport([]))
    no_key._environ = {}
    with pytest.raises(QuarryError) as caught:
        live.PROBES[("jsoc", "http://jsoc.stanford.edu/cgi-bin/ajax/jsoc_fetch")](jsoc_adapter, no_key)
    assert caught.value.kind == "missing_required_key" and "JSOC_NOTIFY_EMAIL" in caught.value.detail

    exp_t = ReplayTransport(
        [exchange("GET", "http://jsoc.stanford.edu/cgi-bin/ajax/jsoc_fetch",
                  params={"op": "exp_status", "requestid": "JSOC_20000101_000"},
                  body=json.dumps({"status": 4, "error": "invalid export DRMS record"}))],
        secrets=frozenset({"notify"}),
    )
    keyed = replay_client(exp_t)
    keyed._environ = {"JSOC_NOTIFY_EMAIL": "probe@example.invalid"}
    live.PROBES[("jsoc", "http://jsoc.stanford.edu/cgi-bin/ajax/jsoc_fetch")](jsoc_adapter, keyed)
    assert exp_t.pending == []

    # 2. JSOC SUMS HEAD probe: resolves segment via R=1 then sends HEAD (zero image bytes)
    sums_t = ReplayTransport([
        exchange("GET", "http://jsoc.stanford.edu/cgi-bin/ajax/jsoc_info",
                 params={"op": "rs_list", "ds": live.JSOC_SAMPLE_CURIE.local,
                         "key": "T_REC,DATE", "seg": "**ALL**", "R": "1"},
                 body=json.dumps({
                     "recinfo": [{"name": live.JSOC_SAMPLE_CURIE.local, "online": 1}],
                     "keywords": [
                         {"name": "T_REC", "values": ["2025-01-15T00:00:11Z"]},
                         {"name": "DATE", "values": ["2025-01-24T00:07:47Z"]},
                     ],
                     "segments": [{"name": "image", "values": ["/SUM95/D1825993008/S00000/image_lev1.fits"]}],
                     "links": [], "count": 1, "status": 0,
                 })),
        exchange("HEAD", "http://jsoc.stanford.edu/SUM95/D1825993008/S00000/image_lev1.fits",
                 status=200, body="", content_type="application/fits", headers={"content-length": "12363840"}),
    ])
    live.PROBES[("jsoc", "http://jsoc.stanford.edu")](jsoc_adapter, replay_client(sums_t))
    assert sums_t.pending == []

    # 3. SOAR download metadata probe: TAP lookup + HEAD with Content-Length (zero file bytes)
    soar_adapter = soar.make(cat.resources["soar"])
    item_id = live.SOAR_SAMPLE_CURIE.local
    soar_sql = f"SELECT {soar.COLUMNS_SQL} FROM v_sc_data_item WHERE data_item_id = '{item_id}'"
    soar_t = ReplayTransport([
        exchange("GET", "https://soar.esac.esa.int/soar-sl-tap/tap/sync",
                 params={"REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": "json", "QUERY": soar_sql},
                 body=json.dumps({
                     "metadata": [{"name": c, "datatype": "char"} for c in soar.COLUMNS],
                     "data": [[item_id, f"{item_id}_V02.fits", 207360, "EUI", "eui-fsi304-image-short", "L1",
                               "2025-01-15T00:00:15.208", "2025-01-15T00:00:15.408",
                               "2025-11-03T06:23:27.805", True]],
                 })),
        exchange("HEAD", "https://soar.esac.esa.int/soar-sl-tap/data",
                 params={"retrieval_type": "LAST_PRODUCT", "data_item_id": item_id, "product_type": "SCIENCE"},
                 status=200, body="", content_type="application/octet-stream", headers={"content-length": "207360"}),
    ])
    live.PROBES[("soar", "https://soar.esac.esa.int/soar-sl-tap/data")](soar_adapter, replay_client(soar_t))
    assert soar_t.pending == []

    # 4. Helioviewer probe: getDataSources + getClosestImage inside X-25 (zero image bytes)
    hv_adapter = helioviewer.make(cat.resources["helioviewer"])
    hv_t = ReplayTransport([
        exchange("GET", "https://api.helioviewer.org/v2/getDataSources/",
                 body=json.dumps({"SDO": {"AIA": {"335": {"sourceId": 14, "nickname": "AIA 335"}}}})),
        exchange("GET", "https://api.helioviewer.org/v2/getClosestImage/",
                 params={"date": "2025-01-15T00:00:00Z", "sourceId": "14"},
                 body=json.dumps({"id": "169781913", "date": "2025-01-14 23:59:49", "name": "AIA 335"})),
    ])
    live.PROBES[("helioviewer", "https://api.helioviewer.org/v2")](hv_adapter, replay_client(hv_t))
    assert hv_t.pending == []


def test_goes_swpc_rolling_probe_is_head_only_offline():
    from quarry.adapters import goes_xrs
    from quarry.testing import ReplayTransport, exchange, replay_client

    adapter = goes_xrs.make(catalog_mod.load().resources["goes-xrs"])
    t = ReplayTransport([
        exchange("HEAD", "https://services.swpc.noaa.gov/json/goes/primary/xrays-6-hour.json",
                 status=200, body="", content_type="application/json"),
    ])
    live.PROBES[("goes-xrs", "https://services.swpc.noaa.gov/json/goes/primary")](adapter, replay_client(t))
    assert t.pending == []

    bad_t = ReplayTransport([
        exchange("HEAD", "https://services.swpc.noaa.gov/json/goes/primary/xrays-6-hour.json",
                 status=200, body="", content_type="text/html"),
    ])
    with pytest.raises(QuarryError) as caught:
        live.PROBES[("goes-xrs", "https://services.swpc.noaa.gov/json/goes/primary")](adapter, replay_client(bad_t))
    assert caught.value.kind == "upstream_failed"


def test_silso_and_omniweb_cgi_probes_are_metadata_only_offline():
    from quarry.adapters import omniweb, silso
    from quarry.testing import ReplayTransport, exchange, replay_client

    cat = catalog_mod.load()
    silso_adapter = silso.make(cat.resources["silso"])
    sha = "a" * 64
    silso_t = ReplayTransport([
        exchange("GET", "https://www.sidc.be/SILSO/DATA/manifest-paired.sha256",
                 body=f"{sha}  /home/wds/sidc/archive/SN_d_tot_V2.0.txt\n", content_type="text/plain",
                 headers={"last-modified": "Sun, 01 Nov 2026 09:45:38 GMT"}),
        exchange("HEAD", "https://www.sidc.be/SILSO/DATA/SN_d_tot_V2.0.txt",
                 status=200, body="", content_type="text/plain"),
    ])
    live.PROBES[("silso", "https://www.sidc.be/SILSO/DATA")](silso_adapter, replay_client(silso_t))
    assert silso_t.pending == []

    omni_adapter = omniweb.make(cat.resources["omniweb"])
    omni_t = ReplayTransport([
        exchange("HEAD", "https://omniweb.gsfc.nasa.gov/cgi/nx1.cgi",
                 status=200, body="", content_type="text/html"),
    ])
    live.PROBES[("omniweb", "https://omniweb.gsfc.nasa.gov/cgi/nx1.cgi")](omni_adapter, replay_client(omni_t))
    assert omni_t.pending == []


def test_swpc_current_text_probe_is_head_only_offline():
    from quarry.adapters import swpc_events
    from quarry.testing import ReplayTransport, exchange, replay_client

    adapter = swpc_events.make(catalog_mod.load().resources["swpc-events"])
    t = ReplayTransport([
        exchange("HEAD", "https://services.swpc.noaa.gov/text/solar-geophysical-event-reports.txt",
                 status=200, body="", content_type="text/plain"),
    ])
    live.PROBES[("swpc-events", "https://services.swpc.noaa.gov/text")](adapter, replay_client(t))
    assert t.pending == []

    bad_t = ReplayTransport([
        exchange("HEAD", "https://services.swpc.noaa.gov/text/solar-geophysical-event-reports.txt",
                 status=200, body="", content_type="text/html"),
    ])
    with pytest.raises(QuarryError) as caught:
        live.PROBES[("swpc-events", "https://services.swpc.noaa.gov/text")](adapter, replay_client(bad_t))
    assert caught.value.kind == "upstream_failed"


def test_hpde_rest_and_github_probes_offline():
    import json
    from quarry.adapters import hpde
    from quarry.testing import ReplayTransport, exchange, replay_client

    adapter = hpde.make(catalog_mod.load().resources["hpde"])
    rest_t = ReplayTransport([
        exchange(
            "GET",
            f"https://spase-metadata.org/{live.HPDE_OMNI_CURIE.local}.json",
            body=json.dumps({
                "Spase": {
                    "Version": "2.7.2",
                    "NumericalData": {
                        "ResourceID": f"spase://{live.HPDE_OMNI_CURIE.local}",
                        "ResourceHeader": {"ResourceName": "OMNI 1-min"},
                    },
                }
            }),
        ),
    ])
    live.PROBES[("hpde", "https://spase-metadata.org")](adapter, replay_client(rest_t))
    assert rest_t.pending == []

    gh_xml = (
        '<Spase xmlns="http://www.spase-group.org/data/schema">'
        "<Version>2.7.0</Version>"
        "<Repository>"
        f"<ResourceID>spase://{live.HPDE_SPDF_CURIE.local}</ResourceID>"
        "<ResourceHeader><ResourceName>SPDF</ResourceName></ResourceHeader>"
        "</Repository></Spase>"
    )
    gh_t = ReplayTransport([
        exchange(
            "GET",
            "https://raw.githubusercontent.com/hpde/SMWG/master/Repository/NASA/GSFC/SPDF.xml",
            body=gh_xml,
            content_type="text/plain; charset=utf-8",
        ),
    ])
    live.PROBES[("hpde", "https://raw.githubusercontent.com/hpde")](adapter, replay_client(gh_t))
    assert gh_t.pending == []


def test_spase_and_goes_class_probes_offline():
    from quarry.adapters import goes_class, spase
    from quarry.testing import ReplayTransport, exchange, replay_client
    from tests.adapters.test_spase import MINI_XSD, SCHEMA_URL

    cat = catalog_mod.load()
    spase_adapter = spase.make(cat.resources["spase"])
    spase_t = ReplayTransport([
        exchange("GET", SCHEMA_URL, body=MINI_XSD, content_type="application/xml"),
        exchange("GET", SCHEMA_URL, body=MINI_XSD, content_type="application/xml"),
    ])
    live.PROBES[("spase", "https://spase-group.org/data/schema")](spase_adapter, replay_client(spase_t))
    assert spase_t.pending == []

    wrong_ver = ReplayTransport([
        exchange("GET", SCHEMA_URL, body=MINI_XSD.replace('version="2.7.2"', 'version="2.7.1"'),
                 content_type="application/xml"),
    ])
    with pytest.raises(QuarryError) as caught:
        live.PROBES[("spase", "https://spase-group.org/data/schema")](spase_adapter, replay_client(wrong_ver))
    assert caught.value.kind == "upstream_failed"

    goes_adapter = goes_class.make(cat.resources["goes-class"])
    goes_url = "https://www.swpc.noaa.gov/phenomena/solar-flares-radio-blackouts"
    goes_t = ReplayTransport([
        exchange("HEAD", goes_url, status=200, body="", content_type="text/html; charset=UTF-8"),
    ])
    live.PROBES[("goes-class", goes_url)](goes_adapter, replay_client(goes_t))
    assert goes_t.pending == []

    goes_bad = ReplayTransport([
        exchange("HEAD", goes_url, status=200, body="", content_type="application/json"),
    ])
    with pytest.raises(QuarryError) as caught:
        live.PROBES[("goes-class", goes_url)](goes_adapter, replay_client(goes_bad))
    assert caught.value.kind == "upstream_failed"


def test_biolink_model_probe_is_head_only_offline():
    from quarry.testing import ReplayTransport, exchange, replay_client

    resource = catalog_mod.load().resources["biolink-model"]
    url = "https://github.com/biolink/biolink-model"
    ok_t = ReplayTransport([
        exchange("HEAD", url, status=200, body="", content_type="text/html; charset=utf-8"),
    ])
    live.PROBES[("biolink-model", url)](resource, replay_client(ok_t))
    assert ok_t.pending == []

    bad_t = ReplayTransport([
        exchange("HEAD", url, status=200, body="", content_type="application/json"),
    ])
    with pytest.raises(QuarryError) as caught:
        live.PROBES[("biolink-model", url)](resource, replay_client(bad_t))
    assert caught.value.kind == "upstream_failed"


def test_ads_and_arxiv_probes_offline():
    import json
    from quarry.adapters import ads, arxiv
    from quarry.testing import ReplayTransport, exchange, replay_client
    from tests.adapters.test_arxiv import ENTRY_MODERN, atom_feed

    cat = catalog_mod.load()

    # 1. ADS probe: missing ADS_DEV_KEY refuses before transport; with fake key succeeds
    ads_adapter = ads.make(cat.resources["ads"])
    no_key = replay_client(ReplayTransport([]))
    no_key._environ = {}
    with pytest.raises(QuarryError) as caught:
        live.PROBES[("ads", "https://api.adsabs.harvard.edu/v1")](ads_adapter, no_key)
    assert caught.value.kind == "missing_required_key" and "ADS_DEV_KEY" in caught.value.detail

    ads_t = ReplayTransport([
        exchange(
            "GET",
            "https://api.adsabs.harvard.edu/v1/search/query",
            params={
                "q": '("Atmospheric Imaging Assembly")',
                "fl": ads.FIELDS,
                "rows": "1",
                "start": "0",
                "sort": "bibcode asc",
            },
            body=json.dumps({
                "responseHeader": {"status": 0},
                "response": {
                    "numFound": 1,
                    "start": 0,
                    "docs": [{"bibcode": "2012SoPh..275...17L", "title": ["AIA"], "pubdate": "2012-01-00"}],
                },
            }),
        ),
    ])
    keyed = replay_client(ads_t)
    keyed._environ = {"ADS_DEV_KEY": "probe-token"}
    live.PROBES[("ads", "https://api.adsabs.harvard.edu/v1")](ads_adapter, keyed)
    assert ads_t.pending == []

    # 2. arXiv probe: show classic solar-instrumentation paper
    arxiv_adapter = arxiv.make(cat.resources["arxiv"])
    arxiv_t = ReplayTransport([
        exchange(
            "GET",
            "http://export.arxiv.org/api/query",
            params={"id_list": "2108.02624v2", "start": "0", "max_results": "2"},
            body=atom_feed([ENTRY_MODERN], total=1),
            content_type="application/atom+xml; charset=utf-8",
        ),
    ])
    live.PROBES[("arxiv", "http://export.arxiv.org/api/query")](arxiv_adapter, replay_client(arxiv_t))
    assert arxiv_t.pending == []


def test_geo_platform_and_series_ftp_probes_are_head_only_with_content_length_offline():
    from quarry.adapters import geo
    from quarry.testing import ReplayTransport, exchange, replay_client

    adapter = geo.make(catalog_mod.load().resources["geo"])
    cases = (
        ("https://ftp.ncbi.nlm.nih.gov/geo/platforms",
         "https://ftp.ncbi.nlm.nih.gov/geo/platforms/GPLnnn/GPL570/annot/GPL570.annot.gz",
         "21254875"),
        ("https://ftp.ncbi.nlm.nih.gov/geo/series",
         "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE24nnn/GSE24080/matrix/GSE24080_series_matrix.txt.gz",
         "63487312"),
    )
    for ftp_url, head_url, size in cases:
        ok_t = ReplayTransport([
            exchange("HEAD", head_url, status=200, body="", content_type="application/x-gzip",
                     headers={"content-length": size}),
        ])
        live.PROBES[("geo", ftp_url)](adapter, replay_client(ok_t))
        assert ok_t.pending == []

        for headers in ({"content-length": ""}, {"content-length": "abc"}, {}):
            bad_t = ReplayTransport([
                exchange("HEAD", head_url, status=200, body="", content_type="application/x-gzip",
                         headers=headers),
            ])
            with pytest.raises(QuarryError) as caught:
                live.PROBES[("geo", ftp_url)](adapter, replay_client(bad_t))
            assert caught.value.kind == "upstream_failed", f"expected upstream_failed for {ftp_url} headers={headers!r}"
            assert bad_t.pending == [], f"expected HEAD exchange consumed for {ftp_url} headers={headers!r}"

