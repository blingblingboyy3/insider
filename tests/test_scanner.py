"""python -m pytest tests  (or just python tests/test_scanner.py)"""
import json, subprocess, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scanner"))
import edgar, score  # noqa: E402

def test_parse_and_filter():
    recs = edgar.parse_form4((ROOT / "tests/fixtures/0001-26-000007.xml").read_bytes(), adsh="x")
    assert len(recs) == 2 and not any(edgar.is_open_market_buy(r) for r in recs)
    assert edgar.role_of(recs[0]["owner"]) == "CEO"

def test_cluster_scores_strong_and_fund_scores_weak():
    buys = []
    for p in sorted((ROOT / "tests/fixtures").glob("*.xml")):
        buys += [r for r in edgar.parse_form4(p.read_bytes(), adsh=p.stem) if edgar.is_open_market_buy(r)]
    g = score.group_buys(buys)
    assert score.score_company(g["HRBR"], {"tier": "small"})["label"] == "Strong"
    assert score.score_company(g["TNYR"], {"tier": "micro"})["label"] == "Weak"
    assert score.score_company(g["PLNC"], {"tier": "mid"})["points"]["penalty"] == -10

def test_run_offline(tmp_path):
    import os, tempfile
    data = Path(tmp_path or tempfile.mkdtemp())
    r = subprocess.run([sys.executable, str(ROOT / "scanner/run.py"), "--fixtures", str(ROOT / "tests/fixtures"), "--no-market", "--dry"], capture_output=True, text=True, cwd=ROOT,
                       env=dict(os.environ, INSIDER_DATA=str(data)))
    assert r.returncode == 0, r.stderr
    alerts = json.loads((data / "alerts.json").read_text())
    assert any(a["ticker"] == "HRBR" and a["label"] == "Strong" for a in alerts)

def _run_module(data):
    import importlib, os
    os.environ["INSIDER_DATA"] = str(data)
    import run
    return importlib.reload(run)

def test_seen_list_drops_old_days_not_recent_filings():
    import tempfile
    from datetime import date
    data = Path(tempfile.mkdtemp()); run = _run_module(data)
    today = date(2026, 12, 7)
    # old format: a bare list. Low-numbered and high-numbered filer ids must both survive.
    (data / "seen.json").write_text(json.dumps(["0000001111-26-000001", "0009999999-26-000001"]))
    seen = run.load_seen("seen.json", today)
    seen["0000002222-26-000009"] = "2026-12-06"
    seen["0000003333-26-000009"] = "2026-11-01"          # older than the keep window: dropped
    run.save_seen("seen.json", seen, today)
    again = run.load_seen("seen.json", today)
    assert set(again) == {"0000001111-26-000001", "0009999999-26-000001", "0000002222-26-000009"}

def test_damaged_file_stops_the_run_and_saves_are_whole():
    import tempfile
    data = Path(tempfile.mkdtemp()); run = _run_module(data)
    assert run.load("nothing.json", []) == []            # missing is fine: a first run
    (data / "alerts.json").write_text('[{"id": "x"')      # cut off mid-write
    try:
        run.load("alerts.json", [])
        assert False, "a damaged file must not be read as empty"
    except SystemExit:
        pass
    run.save("alerts.json", [1, 2]); assert json.loads((data / "alerts.json").read_text()) == [1, 2]
    assert not list(data.glob("*.tmp"))

def test_pushes_are_queued_then_sent_once():
    import os, tempfile
    data = Path(tempfile.mkdtemp())
    env = dict(os.environ, INSIDER_DATA=str(data)); env.pop("VAPID_PRIVATE_KEY", None)
    r = subprocess.run([sys.executable, str(ROOT / "scanner/run.py"), "--fixtures", str(ROOT / "tests/fixtures"), "--no-market"], capture_output=True, text=True, cwd=ROOT, env=env)
    assert r.returncode == 0, r.stderr
    box = json.loads((data / "outbox.json").read_text())
    assert [b["id"].split("-")[0] for b in box] == ["HRBR"] and "HRBR" in box[0]["msg"]["title"]
    r = subprocess.run([sys.executable, str(ROOT / "scanner/send.py")], capture_output=True, text=True, cwd=ROOT, env=env)
    assert r.returncode == 0, r.stderr
    assert json.loads((data / "outbox.json").read_text()) == []
    assert len(json.loads((data / "pushlog.json").read_text())) == 1

TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in TESTS:
        t(None) if t.__code__.co_argcount else t()
    print("all good")
