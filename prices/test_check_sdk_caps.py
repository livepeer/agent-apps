"""check_caps.py compares an SDK's /capabilities with schemas.json (offline: a fake SDK built from schemas.json)."""
from __future__ import annotations

import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check_caps as cc  # noqa: E402

WANT = json.loads(cc.SCHEMAS.read_text())["caps"]


def _sdk(monkeypatch, body):
    class Res:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(body).encode()
    monkeypatch.setattr(cc.urllib.request, "urlopen", lambda req, timeout=0: Res())


def _body(**tamper):
    caps = json.loads(json.dumps(WANT))
    for cap, change in tamper.items():
        caps[cap.replace("_", "-")].update(change)
    return {"capabilities": [{"name": c, **r} for c, r in caps.items()]}


def test_an_sdk_serving_schemas_json_has_no_mismatch(monkeypatch, capsys):
    _sdk(monkeypatch, _body())
    assert cc.main(["--sdk", "http://sdk"]) == 0
    assert f"{len(WANT)} caps in schemas.json, {len(WANT)} served by the SDK, 0 mismatches" in capsys.readouterr().out


def test_one_tampered_row_is_one_mismatch(monkeypatch, capsys):
    _sdk(monkeypatch, _body(flux_dev={"unit_kind": "call"}))
    assert cc.main(["--sdk", "http://sdk"]) == 1
    assert "1 mismatches" in capsys.readouterr().out


def test_missing_extra_and_tier_differences(monkeypatch):
    body = _body()
    body["capabilities"] = [r for r in body["capabilities"] if r["name"] != "flux-dev"]
    body["capabilities"].append({"name": "ghost"})
    tiered = next(r for r in body["capabilities"] if (r.get("size") or {}).get("offered_tiers"))
    tiered["size"] = {**tiered["size"], "offered_tiers": tiered["size"]["offered_tiers"][:-1]}
    problems = cc.compare(WANT, cc.rows_of(body))
    assert any("flux-dev: in schemas.json, missing" in p for p in problems)
    assert any("ghost: served by the SDK" in p for p in problems)
    assert any("offered_tiers differs" in p for p in problems)


def test_baseline_diffs_the_cap_names(monkeypatch, tmp_path, capsys):
    saved = _body()
    saved["capabilities"] = [r for r in saved["capabilities"] if r["name"] != "flux-dev"] + [{"name": "old-cap"}]
    path = tmp_path / "before.json"
    path.write_text(json.dumps(saved))
    _sdk(monkeypatch, _body())
    assert cc.main(["--sdk", "http://sdk", "--baseline", str(path)]) == 1
    err = capsys.readouterr().err
    assert "flux-dev: new since the baseline" in err and "old-cap: in the baseline, gone" in err
