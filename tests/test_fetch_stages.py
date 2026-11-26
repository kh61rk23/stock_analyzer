"""fetch_stages: 取得 workflow の結果ファイルの受け渡し（保存 → 日次本体での写し）。"""
from datetime import date
from types import SimpleNamespace

import fetch_stages as fs


class _Log:
    def __init__(self):
        self.rows = []

    def add(self, m, s, n=""):
        self.rows.append((m, s, n))


def _cfg(tmp_path):
    return SimpleNamespace(DATA_DIR=tmp_path / "data")


def test_roundtrip_copies_results_and_ledger(tmp_path, monkeypatch):
    cfg, d = _cfg(tmp_path), date(2026, 10, 23)
    fs.save_external(cfg, "jp_filings", {"edinetdb_ingest": {"success": 24}, "other": 1},
                     [{"module": "edinetdb_ingest", "status": "success", "note": "取込24社"}], d)
    monkeypatch.setenv(fs.EXTERNAL_ENV, "jp_filings")
    results, log = {}, _Log()
    assert fs.apply_external(cfg, "jp_filings", results, log, d)
    assert results == {"edinetdb_ingest": {"success": 24}}          # グループ外のキーは持ち込まない
    assert log.rows == [("edinetdb_ingest", "success", "取込24社")]


def test_without_env_or_file_the_caller_fetches_itself(tmp_path, monkeypatch):
    cfg, d = _cfg(tmp_path), date(2026, 10, 23)
    monkeypatch.delenv(fs.EXTERNAL_ENV, raising=False)
    fs.save_external(cfg, "jp_filings", {}, [{"module": "x", "status": "success"}], d)
    assert not fs.apply_external(cfg, "jp_filings", {}, _Log(), d)   # 環境変数が無い（Mac 等）
    monkeypatch.setenv(fs.EXTERNAL_ENV, "jp_filings")
    assert not fs.apply_external(cfg, "jp_filings", {}, _Log(), date(2026, 10, 24))   # その日のファイルが無い


def test_recorder_passes_through():
    inner = _Log()
    rec = fs.LedgerRecorder(inner)
    rec.add("a", "success", "n")
    assert rec.entries == [{"module": "a", "status": "success", "note": "n"}] and inner.rows == [("a", "success", "n")]


def test_main_uses_fetch_stages_for_jp_filings():
    from pathlib import Path
    src = (Path(fs.__file__).parent / "stock_analyzer_main.py").read_text(encoding="utf-8")
    assert '_fs.apply_external(cfg, "jp_filings", results, logger)' in src
    assert "run_edinetdb_ingest" not in src            # 取得の本体は fetch_stages の1か所だけ


def test_policy_db_is_fetched_before_analysis_with_large_budget():
    from pathlib import Path
    import config as cfg
    assert "seisakudb" in fs.GROUPS["jp_filings"] and "edinetdb_extras" in fs.GROUPS["jp_filings"]
    assert 500 <= cfg.SEISAKUDB_DAILY_BUDGET < 1000          # API の上限は1日1000回
    src = (Path(fs.__file__).parent / "stock_analyzer_main.py").read_text(encoding="utf-8")
    assert 'and "seisakudb" not in results:' in src            # 取得 workflow が取った日は日次本体で取り直さない
    wf = (Path(fs.__file__).parent / ".github/workflows/fetch_jp_filings.yml").read_text(encoding="utf-8")
    assert "SEISAKUDB_API_KEY" in wf


class _Client:
    project = "p"

    def __init__(self, exc=None):
        self.exc, self.sql = exc, []

    def query(self, sql):
        self.sql.append(sql)
        if self.exc:
            raise self.exc
        return SimpleNamespace(result=lambda: [])


def test_bq_probe_reads_a_small_table():
    c = _Client()
    assert fs.bq_unavailable(c) == "" and "`p.master.tax_level`" in c.sql[0]
    assert "上限" in fs.bq_unavailable(_Client(Exception("403 Custom quota exceeded: QueryUsagePerDay")))


def test_no_paid_api_calls_when_bigquery_is_down(monkeypatch):
    import sys
    called = []
    monkeypatch.setitem(sys.modules, "rental_property_ingestor", SimpleNamespace(run=lambda cfg: called.append(1)))
    results, log = {}, _Log()
    fs.run_jp_filings(SimpleNamespace(), results, log, probe=lambda: _Client(Exception("Quota exceeded")))
    assert called == []
    assert set(results) == set(fs.GROUPS["jp_filings"]) and all(v["skipped"] for v in results.values())
    assert log.rows[0][1] == "alert" and "API の枠は使っていない" in log.rows[0][2]


def test_fetch_runner_summary_does_not_hide_warnings():
    import fetch_runner as fr
    ok = [{"module": "a", "status": "success", "note": ""}, {"module": "b", "status": "skipped", "note": "週1"}]
    assert fr.summary_line("jp_filings", ok, "x.json").startswith("✅ jp_filings: 2モジュール")
    mixed = ok + [{"module": "edinetdb_ingest", "status": "warn", "note": ""},
                  {"module": "fudosan_ingest", "status": "alert", "note": ""}]
    line = fr.summary_line("jp_filings", mixed, "x.json")
    assert line.startswith("⚠️") and "警告1" in line and "失敗1" in line and "edinetdb_ingest、fudosan_ingest" in line
    assert fr.entry_line({"module": "m", "status": "alert", "note": "n"}).lstrip().startswith("❌")
    assert fr.entry_line({"module": "m", "status": "success", "note": "n"}).lstrip().startswith("✅")


def test_seisakudb_status_429_with_progress_is_success():
    # 日次の枠（429）に届いても個社を進めた回は正常。毎日 ⚠️ が付く原因だった
    assert fs.seisakudb_status({"stopped": "HTTP 429（レート上限）", "companies_ok": 163, "companies_empty": 390}) == "success"
    assert fs.seisakudb_status({"stopped": "HTTP 429（レート上限）", "companies_ok": 0, "companies_empty": 12}) == "success"
    assert fs.seisakudb_status({"stopped": "budget", "companies_ok": 300}) == "success"
    assert fs.seisakudb_status({"stopped": ""}) == "success"


def test_seisakudb_status_real_problems_stay_warn():
    assert fs.seisakudb_status({"stopped": "HTTP 429（レート上限）", "companies_ok": 0, "companies_empty": 0}) == "warn"
    assert fs.seisakudb_status({"stopped": "HTTP 401（APIキーを確認）", "companies_ok": 5}) == "warn"
    assert fs.seisakudb_status({"stopped": "budget", "companies_ok": 300, "errors": 1}) == "warn"
