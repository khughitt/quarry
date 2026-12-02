"""Acquisition fixtures exercise the producer and its offline successor boundary."""
import hashlib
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
