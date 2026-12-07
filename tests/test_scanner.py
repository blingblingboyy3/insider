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

REAL = ROOT / "tests/real"       # real SEC filings that the app once got wrong

def _real(adsh, filed="2026-12-05"):
    return edgar.parse_form4((REAL / f"{adsh}.xml").read_bytes(), adsh=adsh, filed=filed)

def test_joint_filing_is_one_trade_with_co_filers():
    recs = _real("0001012975-26-001116")                  # PLBY: one holder, four names on the form
    assert len(recs) == 3 and recs[0]["owner"]["name"] == "Gattyan Gyorgy" and len(recs[0]["co_owners"]) == 3

def test_same_trade_on_two_forms_counts_once():
    both = [r for a in ("0001213900-26-126612", "0001213900-26-126614") for r in _real(a) if edgar.is_open_market_buy(r)]
    one = edgar.collapse(both)                             # JBS: two brothers, one shared fund, one purchase
    assert len(both) == 2 and len(one) == 1 and one[0]["co_owners"][0]["name"].startswith("Batista")
    assert len(edgar.collapse(one)) == 1

def test_look_alike_rows_in_one_filing_are_all_kept():
    import tempfile
    sales = [r for r in _real("0001596532-26-000316") if r["code"] == "S"]     # ANET: two children's trusts, same size and price
    run = _run_module(Path(tempfile.mkdtemp()))
    assert len(sales) == 5 and len({run.tkey(r) for r in sales}) == 5 and len(edgar.collapse(sales)) == 5

def test_trade_date_after_filing_date_is_corrected():
    recs = _real("0000912282-26-001553", filed="2026-11-25")                   # BGDE: filer typed Dec 24 for a Nov trade
    assert all(r["trade_date"] <= "2026-11-25" for r in recs) and [r.get("date_fixed") for r in recs].count("2026-12-24") == 1

def test_total_holdings_and_plan_box():
    assert _real("0001708035-26-000113")[0]["owned_total"] == 277498.0          # ECVT: 61,500 in one account + 215,998 direct
    pltr = _real("0001211060-26-000012", filed="2026-11-24")
    assert all(r["plan_10b5_1"] for r in pltr) and pltr[0]["owned_total"] > 60_000_000
    assert edgar.is_plan("sold under a Rule 10b-5 trading plan") and edgar.is_plan("", box=True)
    assert not edgar.is_plan("This sale was not made pursuant to a Rule 10b5-1 plan")

def test_job_titles():
    r = lambda title, **k: edgar.role_of(dict({"officer": True, "title": title}, **k))
    assert r("Senior Vice-President") == "VP" and r("EXECUTIVE VICE PRESIDENT") == "VP" and r("Vicepresident") == "VP" and r("SVP, Sales") == "VP"
    assert r("President & COO") == "President" and r("EVP and Chief Financial Officer") == "CFO" and r("President and CEO") == "CEO"
    assert r("Vice Chairman") == "Vice Chair" and r("Chairman of the Board") == "Chair" and r("Chief Legal Officer") == "General Counsel"
    assert r("Former CEO") == "Officer" and r("Chief Accounting Officer") == "C-suite"
    assert edgar.role_of({"ten_percent": True, "title": "See remarks"}) == "10% owner" and edgar.role_of({"director": True}) == "Director"
    import explain
    assert explain.role({"officer": True, "title": "Vice President"}) == "VP"

def test_wrong_prices_are_left_out_not_counted():
    ctx = {"low_52w": 0.15, "high_52w": 0.60, "market_cap": 9.1e6, "price": 0.187, "tier": "micro"}
    assert edgar.price_check(203.0, 3.2e9, ctx) == "typo" and edgar.price_check(0.203, 41720, ctx) == ""
    assert edgar.price_check(3.59, 30000, {"low_52w": 28, "high_52w": 57, "market_cap": 1.3e10}) == "class"   # local shares vs the US listing
    from datetime import date
    buys = [r for r in _real("0001733547-26-000004", "2026-12-01") if edgar.is_open_market_buy(r)]            # LOOP: $203 typed for $0.203
    sc = score.score_company(buys, ctx, date(2026, 12, 2))
    assert sc["total_value"] < 5e6 and sc["n_left_out"] == 1 and any("cannot be right" in r for r in sc["reasons"])
    import explain
    assert "typo" in explain.explain(next(b for b in buys if b.get("suspect")))["plain"]

def test_placements_offerings_and_preferred():
    import explain
    fbdt = [r for r in _real("0001213900-26-126592") if r["code"] == "P" and not r.get("derivative")]
    assert fbdt[0]["placement"] and "directly from the company" in explain.explain(fbdt[0])["plain"]           # shares sold with warrants
    ref = [r for r in _real("0001628280-26-077469") if r["code"] == "S"]
    assert len(ref) == 1 and ref[0]["offering"] and "open market" not in explain.explain(ref[0])["plain"]       # one sale, an underwritten offering
    bhr = _real("0001104659-26-133376")
    assert any("referred" in r["security"] for r in bhr) and not any(edgar.is_open_market_buy(r) for r in bhr if "referred" in r["security"])
    pltr = _real("0001211060-26-000012", "2026-11-24")[0]
    assert "pre-set plan" in explain.explain(pltr)["plain"] and "first shares" not in explain.explain(pltr)["plain"]

def test_stake_growth_uses_all_accounts():
    from datetime import date
    sc = score.score_company([r for r in _real("0001708035-26-000113") if edgar.is_open_market_buy(r)], {"tier": "small"}, date(2026, 12, 5))
    assert 0.08 < sc["buyers"][0]["stake_increase"] < 0.09                                                      # ECVT: 8.4%, not 54%

def test_repeat_rule_and_one_push_cap():
    import tempfile
    from datetime import date
    run = _run_module(Path(tempfile.mkdtemp()))
    today = date(2026, 12, 7)
    prev = {"date": "2026-12-01", "score": 70, "label": "Notable"}
    assert run.may_alert(None, 50, "Notable", today)
    assert not run.may_alert(prev, 80, "Notable", today)          # +10 inside 30 days: held back
    assert run.may_alert(prev, 85, "Notable", today)              # +15: allowed
    assert run.may_alert(prev, 70, "Strong", today)               # newly Strong: allowed
    assert run.may_alert(dict(prev, date="2026-11-01"), 40, "Notable", today)
    alerts = [{"id": "a", "key": "PLBY", "date": "2026-12-01", "score": 84, "label": "Strong"},
              {"id": "b", "key": "PLBY", "kind": "13d", "date": "2026-12-04", "score": 49, "label": "Notable"}]
    assert run.last_alert(alerts, "PLBY", "insider")["id"] == "a"   # a 13D alert must not reset the insider comparison
    assert run.new_id(alerts, "a") == "a-2"
    src = (ROOT / "scanner/run.py").read_text()
    assert src.count("[:MAX_PUSHES_PER_RUN]") == 1                # one cap for every kind of alert together

def test_since_alert_numbers_share_one_starting_day():
    import tempfile
    from datetime import date
    run = _run_module(Path(tempfile.mkdtemp()))
    d = lambda n: date(2026, 12, n)
    hist = [(d(1), 10.0), (d(2), 11.0), (d(3), 12.1)]
    spy = [(d(1), 100.0), (d(2), 101.0), (d(3), 102.01)]
    a = {"date": "2026-12-03", "ctx": {"as_of": "2026-12-03"}, "price_at_alert": 12.1}
    assert run.perf_since(a, hist, spy) is None                        # no trading day since the alert: say nothing, not 0.0%
    a = {"date": "2026-12-02", "ctx": {"as_of": "2026-12-01"}, "price_at_alert": 99.0}   # stored price is ignored (splits)
    p = run.perf_since(a, hist, spy)
    assert abs(p["ret"] - 0.21) < 1e-9 and abs(p["spy"] - 0.0201) < 1e-9 and p["days"] == 2

def test_13d_group_and_name_lists():
    import bigmoney
    r = bigmoney.parse_13d((REAL / "13d-0001193125-26-488716.xml").read_bytes(), adsh="x", filed="2026-12-04")   # RDVT: four executives as a group
    assert r["percent"] > 7 and r["shares"] == 1163459 and r["filers"][0]["cik"] == "1636349" and r["filers"][3]["cik"] == "1684823"
    kind = bigmoney.filer_kind
    assert kind("Cobblers Cove Capital") == "fund" and kind("Teton Trust") != "activist" and kind("Apollo Principal Holdings") != "passive"
    assert kind("Elliott Investment Management L.P.") == "activist" and kind("Vanguard Group Inc") == "passive"

def test_rescored_13d_is_not_new_today():
    import run
    a = [{"id": "13d-x", "kind": "13d", "ticker": "ZZ", "date": "2026-11-30", "label": "Notable", "score": 50, "added_at": "2026-12-07T06:37:17+00:00"},
         {"id": "13d-y", "kind": "13d", "ticker": "YY", "date": "2026-11-17", "label": "Notable", "score": 50, "rescored": "2026-12-07"}]
    run.stamp_added(a, [])
    assert "added_at" not in a[0] and a[0]["rescored"] == "2026-12-07" and "added_at" not in a[1]

def test_home_rows_are_slim_and_keep_what_lists_show():
    import run
    full = {"id": "i-1", "ticker": "AB", "name": "AB Corp", "date": "2026-12-01", "added_at": "2026-12-01T10:00:00+00:00", "label": "Strong", "score": 80,
            "n_insiders": 3, "total_value": 5e5, "buyers": [{"name": "x"}] * 9, "take": "long text", "ctx": {"price": 1}, "revised": {"at": "x"},
            "owner": {"name": "Jo", "cik": "1"}, "spark": [["2026-01-%02d" % (i % 28 + 1), float(i)] for i in range(90)]}
    r = run.home_rows([full, {"id": "i-2", "label": "Weak", "score": 5, "date": "2026-12-02"}])
    assert r[0]["id"] == "i-1" and r[0]["label"] == "Strong" and r[0]["n_insiders"] == 3 and r[0]["revised"] == 1 and r[0]["owner"] == {"name": "Jo"}
    assert "buyers" not in r[0] and "take" not in r[0] and "ctx" not in r[0]
    assert len(r[0]["spark"]) == 24 and r[0]["spark"][0] == 0.0 and r[0]["spark"][-1] == 89.0      # same start and end, fewer points
    assert r[1] == {"id": "i-2", "label": "Weak", "score": 5, "date": "2026-12-02", "spark": []}

TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in TESTS:
        t(None) if t.__code__.co_argcount else t()
    print("all good")
