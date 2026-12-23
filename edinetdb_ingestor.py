"""EdinetDB REST を既存 BigQuery ``edinet.*`` へ格納する一次ingestor。"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from db_rest_client import DBRestClient


def _brief_error(exc: Exception, limit: int = 240) -> str:
    """例外メッセージからURLを畳んで、理由の部分だけを残す。

    google-cloud-bigquery の例外は
    `400 GET https://bigquery.googleapis.com/.../queries/<uuid>?...: <理由>`
    という形で、素朴に先頭を切るとURLだけが残って理由が消える。
    """
    text = " ".join(str(exc).split())
    text = re.sub(r"https?://\S+", "<url>", text)
    return text[:limit]


def _stop_ingest(client) -> bool:
    """予算枯渇・レート制限に入ったか（以降の企業は必ず失敗するため周回を止める）。"""
    return getattr(client, "last_error", None) in ("budget", "rate_limited")


def _ratio(numerator, denominator):
    try:
        if numerator is None or denominator is None or float(denominator) == 0:
            return None
        return round(float(numerator) / float(denominator), 6)
    except (TypeError, ValueError):
        return None


def _number(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _integer(value):
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _explicit_date(row: dict) -> str | None:
    """APIが明示した決算期末だけを採用し、submit_dateからは推測しない。"""
    for key in ("fiscal_year_end", "period_end", "accounting_period_end"):
        value = str(row.get(key) or "")[:10]
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            continue
    return None


def map_edinetdb_financials(
    row: dict,
    *,
    edinet_code: str = "",
    company_code: str = "",
    now: str | None = None,
) -> dict:
    """OpenAPI ``Financial`` を既存 ``edinet.financials`` 行へ写像する。"""
    now = now or datetime.now(timezone.utc).isoformat()
    fiscal_year = _integer(row.get("fiscal_year") or row.get("fiscalYear"))
    doc_id = str(row.get("doc_id") or row.get("docId") or "")
    if not doc_id:
        doc_id = f"edinetdb_{edinet_code}_{fiscal_year or 'unknown'}"
    op_cf = _number(row.get("cf_operating"))
    inv_cf = _number(row.get("cf_investing"))
    net_sales = _number(row.get("revenue"))
    operating_income = _number(row.get("operating_income"))
    net_income = _number(row.get("net_income"))
    total_assets = _number(row.get("total_assets"))
    equity = _number(row.get("net_assets"))
    employee_count = _integer(row.get("num_employees"))
    debt_parts = [row.get("ibd_current"), row.get("ibd_noncurrent")]
    debt_values = [_number(value) for value in debt_parts if value is not None]
    interest_bearing_debt = sum(debt_values) if debt_values else None
    free_cf = op_cf + inv_cf if op_cf is not None and inv_cf is not None else None
    roe = _number(row.get("roe_official"))
    if roe is None:
        roe = _ratio(net_income, equity)
    return {
        "fin_id": f"{edinet_code}_{fiscal_year or _explicit_date(row) or doc_id}",
        "doc_id": doc_id,
        "company_code": company_code or None,
        "edinet_code": edinet_code or None,
        "fiscal_year": fiscal_year,
        "fiscal_year_end": _explicit_date(row),
        "report_period": "FY",
        "net_sales": net_sales,
        "operating_income": operating_income,
        "ordinary_income": _number(row.get("ordinary_income")),
        "net_income": net_income,
        "total_assets": total_assets,
        "equity": equity,
        "interest_bearing_debt": interest_bearing_debt,
        "cash_and_equiv": _number(row.get("cash")),
        "operating_cf": op_cf,
        "investing_cf": inv_cf,
        "free_cf": free_cf,
        "employee_count": employee_count,
        "avg_age_years": _number(row.get("avg_age")),
        "avg_annual_salary": _number(row.get("avg_annual_salary")),
        "total_director_comp": _number(row.get("director_remuneration_total")),
        "max_single_comp": None,
        "capex": _number(row.get("capex")),
        "depreciation": _number(row.get("depreciation")),
        "roe": roe,
        "roa": _ratio(net_income, total_assets),
        "operating_margin": _ratio(operating_income, net_sales),
        # 純利益と営業CFが揃うときだけ算出（どちらか欠ければ None）
        "accrual_ratio": _ratio(net_income - op_cf, total_assets)
        if net_income is not None and op_cf is not None else None,
        "fcf_yield": None,
        "labor_productivity": _ratio(net_sales, employee_count),
        "currency": "JPY",
        "source": "edinetdb",
        "updated_at": now,
    }


def map_edinetdb_financial_items(
    row: dict,
    *,
    edinet_code: str,
    company_code: str = "",
    fiscal_year_end: str | None = None,
    now: str | None = None,
) -> list[dict]:
    """1年度分の財務レコードを、数値項目ごとの縦持ち行（edinet.financial_items）にする。

    /financials は1年度178項目（売上原価・販管費・研究開発費・支払利息・
    棚卸資産・のれん・支払配当金など）を返すが、edinet.financials は約25項目だけ。
    残りをここで全数値項目として残す（追加のAPI呼び出しなし）。
    定義に無い数値項目（API側の追加分）も区分「その他」で残す。
    """
    from edinetdb_fields import ITEM_META
    now = now or datetime.now(timezone.utc).isoformat()
    fy = _integer(row.get("fiscal_year") or row.get("fiscalYear"))
    if not edinet_code or fy is None:
        return []
    doc_id = str(row.get("doc_id") or row.get("docId") or "") or None
    out = []
    for key, raw in row.items():
        if key in ("fiscal_year", "fiscalYear") or isinstance(raw, bool):
            continue
        if not isinstance(raw, (int, float)):
            continue
        value = _number(raw)
        if value is None or value != value:   # NaN
            continue
        statement, label, unit = ITEM_META.get(key, ("その他", key, ""))
        out.append({
            "item_id": f"{edinet_code}_{fy}_{key}",
            "edinet_code": edinet_code, "company_code": company_code or None,
            "fiscal_year": fy, "fiscal_year_end": fiscal_year_end,
            "statement": statement, "item": key, "label_ja": label, "unit": unit,
            "value": value,
            "accounting_standard": row.get("accounting_standard"),
            "basis": row.get("basis"),
            "doc_id": doc_id, "source": "edinetdb", "updated_at": now,
        })
    return out


def map_edinetdb_quarterly_items(row: dict, *, edinet_code: str, company_code: str = "",
                                 now: str | None = None) -> list[dict]:
    """単四半期（period=quarterly_standalone）の1行を edinet.financial_items_q の縦持ち行にする。

    yfinance の日本株は四半期損益が1〜2期分しか無く、利益の加速度
    （四半期の前年同期比−通期の前年比）が計算できない銘柄が多い。EdinetDB API の
    単四半期データで補う。キーは <EDINETコード>_<年度>_<Qn>_<項目>。
    """
    q = str(row.get("quarter") or "").upper()
    rows = map_edinetdb_financial_items(row, edinet_code=edinet_code, company_code=company_code,
                                        now=now)
    if not q:
        return []
    for r in rows:
        r["item_id"] = f"{edinet_code}_{r['fiscal_year']}_{q}_{r['item']}"
        r["quarter"] = q
        r["derivation_method"] = row.get("derivation_method")
    return rows


def map_edinetdb_doc_index(
    row: dict,
    company: dict,
    *,
    edinet_code: str = "",
    company_code: str = "",
    now: str | None = None,
) -> dict | None:
    """財務の年次レコードから doc_index 行を作る（追加のAPI呼び出しなし）。

    EdinetDB の年次財務レコードは EDINET 書類ID（doc_id / docID）と
    提出日時（submit_date_time / submitDateTime）を持つ。別の開示エンドポイントは
    doc_id が空で返るため使えない。同じ応答から作れば呼び出しは増えない。
    書類IDが EDINET 形式（S1xxxxxx）でない合成IDの年度は作らない。
    """
    now = now or datetime.now(timezone.utc).isoformat()
    doc_id = str(_field(row, "doc_id", "docId", "docID") or "").strip()
    if not re.match(r"^S1[0-9A-Z]{6}$", doc_id):
        return None
    submitted = str(_field(row, "submit_date_time", "submitDateTime",
                           "submit_date", "submitDate") or "")[:10]
    try:
        disclosure_date = date.fromisoformat(submitted).isoformat()
    except ValueError:
        disclosure_date = None
    standard = str(_field(row, "accounting_standard", "accountingStandard")
                   or company.get("accounting_standard") or "").upper()
    return {
        "doc_id": doc_id,
        "company_code": company_code or None,
        "edinet_code": edinet_code or None,
        "company_name": company.get("name") or company.get("name_ja"),
        "doc_type": "有価証券報告書",
        "fiscal_year_end": _explicit_date(row),
        "disclosure_date": disclosure_date,
        "xbrl_available": True,
        "html_available": False,
        "fetched_flag": True,
        "fetched_at": now,
        "ifrs_flag": standard == "IFRS",
        "updated_at": now,
    }


def _field(row: dict, *names):
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return None


def map_edinetdb_segments(
    code: str,
    seg_list: list[dict],
    period: str | int | None,
    *,
    company_code: str = "",
    now: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """公式契約のcamelCase/snake_case双方を既存2表へ写像する。"""
    now = now or datetime.now(timezone.utc).isoformat()
    period_str = str(period) if period is not None else None
    segments_rows, finance_rows = [], []
    for index, item in enumerate(seg_list or []):
        if not isinstance(item, dict):
            continue
        name = str(_field(item, "segmentName", "segment_name", "name") or "").strip()
        if not name:
            continue
        segment_type = str(
            _field(item, "segmentType", "segment_type") or "reportable"
        ).lower()
        fiscal_year = _field(item, "fiscalYear", "fiscal_year") or period_str or "unknown"
        digest = hashlib.sha1(
            f"{code}|{fiscal_year}|{segment_type}|{name}".encode("utf-8")
        ).hexdigest()[:16]
        segment_id = f"{code}_{fiscal_year}_{digest}"
        doc_id = str(_field(item, "docId", "doc_id") or f"edinetdb_{code}_{fiscal_year}")
        revenue = _number(_field(item, "revenue", "segmentRevenue", "segment_sales"))
        operating_profit = _number(
            _field(item, "operatingIncome", "operating_income", "segment_profit")
        )
        revenue_ratio = _number(_field(item, "revenueShare", "revenue_share"))
        if revenue_ratio is not None and revenue_ratio > 1:
            revenue_ratio = revenue_ratio / 100.0
        margin = _number(_field(item, "oiMargin", "oi_margin", "operating_margin"))
        if margin is not None and abs(margin) > 1:
            margin = margin / 100.0
        if margin is None:
            margin = _ratio(operating_profit, revenue)
        segments_rows.append({
            "segment_id": segment_id,
            "doc_id": doc_id,
            "company_code": company_code or None,
            "segment_name": name,
            "segment_name_norm": "".join(name.lower().split()),
            "segment_type": segment_type,
            "parent_segment_id": None,
            "report_period": period_str,
            "source_id": doc_id,
            "updated_at": now,
        })
        finance_rows.append({
            "sf_id": f"{segment_id}_fin",
            "segment_id": segment_id,
            "revenue": revenue,
            "revenue_ratio": revenue_ratio,
            "operating_profit": operating_profit,
            "operating_margin": margin,
            "assets": _number(_field(item, "assets", "segmentAssets", "segment_assets")),
            "geography": _field(item, "geography", "region"),
            "currency": "JPY",
            "report_period": period_str,
            "updated_at": now,
        })
    return segments_rows, finance_rows


def map_edinetdb_text_blocks(
    code: str,
    blocks: list[dict],
    fiscal_year: int | None,
    *,
    company_code: str = "",
    fiscal_year_end: str | None = None,
    now: str | None = None,
) -> list[dict]:
    now = now or datetime.now(timezone.utc).isoformat()
    rows = []
    doc_id = f"edinetdb_{code}_{fiscal_year or 'latest'}"
    # finbert_* / yoy_delta / risk_* は行に含めない。merge_rows は行にある列だけを
    # UPDATE するため、None で入れると再取込のたびに別経路が書いた値を NULL で潰す。
    for block in blocks or []:
        section = str(block.get("section") or "").strip()
        raw_text = str(block.get("text") or "").strip()
        if not section or not raw_text:
            continue
        digest = hashlib.sha1(section.encode("utf-8")).hexdigest()[:12]
        rows.append({
            "text_id": f"{code}_{fiscal_year or 'latest'}_{digest}",
            "doc_id": doc_id,
            "company_code": company_code or None,
            "fiscal_year_end": fiscal_year_end,
            "section_type": section,
            "raw_text": raw_text,
            "source": "edinetdb",
            "updated_at": now,
        })
    return rows


def text_block_params(fiscal_year: int | None) -> dict:
    """全セクションの全文を1 request unitで取得する契約パラメータ。"""
    params = {"full": "true"}
    if fiscal_year is not None:
        params["fiscal_year"] = int(fiscal_year)
    return params


def reconcile_meta_with_bq(meta: dict, companies: Iterable,
                           bq_latest: dict) -> tuple[dict, int]:
    """BQ にある取得済みデータをローテ台帳へ反映する（純関数・pytest対象）。

    【なぜ必要か】
    ローテ台帳（edinetdb_rotation_meta.json）はローカルJSONのキャッシュに
    過ぎず、Actions の状態コミットが飛ぶと BQ より遅れる。遅れたままだと
    BQ に格納済みの会社を毎日再取得して API 予算を空費する。
    BQ を正とみなして台帳を補完し、「取れているもの／取れていないもの」を
    はっきりさせる。

    Args:
        meta:      現在のローテ台帳 {edinet_code: {"last_fetched": "YYYY-MM-DD"}}
        companies: company cache の全社（edinet_code と sec_code を持つ）
        bq_latest: BQ から得た {証券コード4桁: "YYYY-MM-DD"}

    Returns:
        (更新後meta, 補完した件数)
    """
    if not bq_latest:
        return meta, 0
    # sec_code は5桁（末尾0）で入っているため先頭4桁で突合する
    sec_to_edinet: dict[str, str] = {}
    for company in companies or []:
        if not isinstance(company, dict):
            continue
        edinet_code = str(company.get("edinet_code") or "").strip()
        sec_code = str(company.get("sec_code") or "").strip()
        if edinet_code and len(sec_code) >= 4:
            sec_to_edinet.setdefault(sec_code[:4], edinet_code)

    filled = 0
    for sec_code, fetched_at in bq_latest.items():
        edinet_code = sec_to_edinet.get(str(sec_code)[:4])
        if not edinet_code or not fetched_at:
            continue
        current = str((meta.get(edinet_code) or {}).get("last_fetched") or "")[:10]
        new_value = str(fetched_at)[:10]
        # BQ の方が新しい（または台帳に無い）ときだけ書き換える
        if new_value > current:
            entry = dict(meta.get(edinet_code) or {})
            entry["last_fetched"] = new_value
            entry["source"] = "bq"
            meta[edinet_code] = entry
            filled += 1
    return meta, filled


def _bq_ingested_latest(cfg) -> dict:
    """BQ の取得済み企業と最終更新日を {証券コード: "YYYY-MM-DD"} で返す。

    読み取り1クエリのみ（EdinetDB の API 予算は消費しない）。
    BQ が使えない環境では空dictを返し、台帳のみで動く。
    """
    try:
        from edinet_bq_client import EDINETBQClient
        bq = EDINETBQClient()
    except Exception:
        return {}
    sql = f"""
        SELECT company_code, CAST(MAX(updated_at) AS STRING) AS latest
        FROM `{bq.project}.edinet.financials`
        WHERE company_code IS NOT NULL
        GROUP BY company_code
    """
    try:
        rows = list(bq.client.query(sql).result())
    except Exception as exc:
        print(f"  ⚠️ BQ 取得済み照会に失敗（台帳のみで継続）: {str(exc)[:70]}")
        return {}
    return {str(r.company_code): str(r.latest or "")[:10] for r in rows}


def select_ingest_targets(
    holdings: Iterable,
    screener: Iterable,
    representatives: Iterable,
    remaining: Iterable,
    meta: dict,
    budget: int,
    *,
    calls_per_company: int = 3,
    refresh_days: int = 180,
    fail_backoff_max_days: int = 30,
    today: date | None = None,
    web_annual: bool = False,
    new_filings: dict | None = None,
    missing_recheck_days: int = 0,
    missing_max_days: int = 60,
    filed_annual: set | None = None,
) -> list[str]:
    """P0→P4順、重複排除、鮮度除外、予算上限で対象を返す純関数。

    filed_annual は政府 EDINET の書類一覧に有報が1件でもある会社の集合。EdinetDB の財務は有報が元なので、
    まだ一度も取れていない会社のうち有報が無い会社（新規上場の直後など）は必ず404になる。聞かずに飛ばす
    （None＝一覧が読めない日は従来どおり絞らない）。有報が出れば次の回から対象に戻る。

    new_filings（{EDINETコード: 有報の提出日}）は政府 EDINET の書類一覧で新しい有報が出たと分かった会社。
    提出日までにしか取っていなければ鮮度に関係なく先頭（P0）で取る（EdinetDB の反映は提出の翌日以降なので、翌日以降に取れていれば取り直さない）。
    データ無しの会社（backing_off）だけは、提出の翌日の試行が「まだ反映されていない」の答えかもしれないので、翌々日に1回だけ聞き直す。
    """
    today = today or date.today()
    limit = max(0, int(budget)) // max(1, int(calls_per_company))
    if limit <= 0:
        return []
    selected, seen = [], set()

    def code_of(item) -> str:
        if isinstance(item, dict):
            return str(item.get("edinet_code") or item.get("code") or "").strip()
        return str(item or "").strip()

    new_filings = new_filings or {}

    def fresh(code: str) -> bool:
        info = meta.get(code) or {}
        if code in new_filings:
            last = str(info.get("last_fetched") or "")[:10]
            try:
                # 提出日（当日を含む）までに取った分だけが古い。提出の翌日に取れていれば反映後の取得なので、
                # 翌日・翌々日と続けて取り直さない
                if date.fromisoformat(last) <= date.fromisoformat(str(new_filings[code])[:10]):
                    return False
            except ValueError:
                return False
        # 年次財務を会社ページから取る運用では、API は「本文・セグメント」用。
        # 手元の最新年度（held_fy＝Webで更新）より API で本文を取った年度（api_fy）が古ければ取り直す
        if web_annual and info.get("held_fy") is not None:
            return info.get("api_fy") is not None and int(info["api_fy"]) >= int(info["held_fy"])
        value = str(info.get("last_fetched") or "")[:10]
        try:
            recent = (today - date.fromisoformat(value)).days < refresh_days
        except ValueError:
            return False
        # 新年度の有報が出ているはずなら、180日以内でも取り直す
        return recent and not report_due(info, today)

    def backing_off(code: str) -> bool:
        """直近に失敗した企業を一定日数スキップする。

        last_fetched は**成功時にしか書かれない**ため、毎回失敗する企業は
        永久に fresh にならず、これが無いと優先度P1/P2の先頭に居座って
        同じ失敗の再試行で枠を塞ぐ。
        指数的に間隔を空け、EdinetDB側にデータが増えたら拾い直す。
        """
        info = meta.get(code) or {}
        value = str(info.get("last_attempt") or "")[:10]
        if not value:
            return False
        # 政府 EDINET に新しい有報の提出が見え、その提出の翌日以降に試していなければ待たずに取る
        if code in new_filings:
            try:
                if value <= (date.fromisoformat(str(new_filings[code])[:10]) + timedelta(days=1)).isoformat():
                    return False
            except ValueError:
                pass
        fails = int(info.get("fail_count") or 1)
        # 1日 → 2 → 4 → 8 …（上限 fail_backoff_max_days）
        wait = min(2 ** max(0, fails - 1), max(1, int(fail_backoff_max_days)))
        if info.get("missing_since") and missing_recheck_days > 0:
            # EdinetDB に財務がまだ無い会社は、毎日聞いても答えが変わらない。長めに空けて2倍ずつ延ばす
            wait = min(int(missing_recheck_days) * 2 ** max(0, fails - 1),
                       max(int(missing_recheck_days), int(missing_max_days)))
        try:
            return (today - date.fromisoformat(value)).days < wait
        except ValueError:
            return False

    # P4だけは「未取得→最終取得が古い順」のFIFOにする。
    remaining_fifo = sorted(
        remaining or [],
        key=lambda item: str(
            (meta.get(code_of(item)) or {}).get("last_fetched") or "0000-00-00"
        ),
    )
    # 新年度の有報が出ているはずの会社は、代表銘柄・未取得より先に取り直す
    due_group = [] if web_annual else [item for item in remaining or []
                                       if report_due(meta.get(code_of(item)) or {}, today)]
    p0 = sorted(new_filings, key=lambda c: str(new_filings[c]))   # 提出の古い順（反映済みの可能性が高い方から）
    for group in (p0, holdings, screener, due_group, representatives, remaining_fifo):
        for item in group or []:
            code = code_of(item)
            if not code or code in seen:
                continue
            seen.add(code)
            if filed_annual is not None and code not in filed_annual \
                    and not (meta.get(code) or {}).get("last_fetched"):
                continue
            if fresh(code) or backing_off(code):
                continue
            selected.append(code)
            if len(selected) >= limit:
                return selected
    return selected


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _save_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def _sec4(value) -> str:
    # 2024年以降の新規上場は英字入りの証券コード（例: 624A・154A）。
    # 数字4桁だけに絞ると空文字になり、BQ に company_code=None で格納されてしまう
    value = str(value or "").upper().replace(".T", "").strip()
    if len(value) == 5 and value.endswith("0"):
        value = value[:4]
    return value if re.fullmatch(r"\d{3}[0-9A-Z]", value) else ""


def _priority_tickers(cfg) -> tuple[list[str], list[str], list[str]]:
    holdings = []
    candidates = [
        Path(getattr(cfg, "DATA_DIR", "stock_data/data")) / "portfolio_holdings.csv",
        Path(__file__).parent / "data" / "portfolio_holdings.csv",
    ]
    for path in candidates:
        try:
            with path.open(encoding="utf-8-sig") as handle:
                holdings = [
                    row.get("ticker", "") for row in csv.DictReader(handle)
                    if str(row.get("market", "JP")).upper() == "JP"
                ]
            break
        except OSError:
            continue

    screener = []
    history = _load_json(
        Path(getattr(cfg, "DATA_DIR", "stock_data/data")) / "screener_history.json", {}
    )
    if isinstance(history, dict) and history:
        latest = history[sorted(history)[-1]]
        items = latest.get("candidates", []) if isinstance(latest, dict) else latest
        for item in items or []:
            if isinstance(item, dict):
                screener.append(item.get("ticker") or item.get("code") or "")

    # config.EDINET_SKIP_SECTORS = EdinetDB取得をスキップする業種コード（APIコール節約）。
    # 保有銘柄（P1）と screener 候補（P2）は投資判断に直結するため除外しない。
    # 対象は第3優先の代表銘柄のみ＝業種まるごとの取得を間引く、という設計意図に沿う。
    _skip = {str(s) for s in (getattr(cfg, "EDINET_SKIP_SECTORS", None) or [])}
    representatives = []
    for _sector_code, tickers in getattr(
            cfg, "SECTOR_REPRESENTATIVE_TICKERS", {}).items():
        if str(_sector_code) in _skip:
            continue
        representatives.extend(tickers)
    return holdings, screener[:50], representatives


def _company_row(company: dict, now: str) -> dict:
    return {
        "edinet_code": company.get("edinet_code"),
        "sec_code": company.get("sec_code"),
        "name": company.get("name") or company.get("name_ja"),
        "name_en": company.get("name_en"),
        "industry": company.get("industry"),
        "listing_status": company.get("listing_status"),
        "is_delisted": bool(company.get("is_delisted", False)),
        "accounting_standard": company.get("accounting_standard"),
        "credit_score": _integer(company.get("credit_score")),
        "corporate_number": company.get("corporate_number"),
        "last_fetched_at": now,
        "updated_at": now,
    }


# ==============================================================
# Web事前確認
# EdinetDB に財務が無い会社（主に新規上場）を API で取りに行くと毎日の枠を
# 空振りで潰す。取り込み前に EdinetDB の公開Webページ（APIではない・予算を
# 消費しない）を見て、財務が無ければその会社は飛ばし、次の候補へ進む。
# ==============================================================
_WEB_HAS = "開示財務データ"
_WEB_LACK = "分析に必要なデータが不足"


def page_has_financials(html: str | None, status: int = 200):
    """会社ページのHTMLから財務データの有無を判定する（純関数）。

    True=財務あり / False=財務なし・ページなし / None=判定不能（通信失敗など）
    財務ありの会社は「開示財務データ」欄と「FY20xxに売上高…」の要約文があり、
    APIで not_found になる会社は「分析に必要なデータが不足」と表示される。
    """
    if status == 404:
        return False
    if status != 200 or not html:
        return None
    if _WEB_HAS in html:
        return True
    if _WEB_LACK in html:
        return False
    return None


def parse_company_page(html: str | None, status: int = 200) -> dict:
    """会社ページから財務の有無・掲載中の最新年度・決算月を読む（純関数）。

    例: 「12月期」「FY2025 開示財務データ」なら 2025年12月期が最新。
    """
    import re as _re
    out = {"has": page_has_financials(html, status), "latest_fy": None, "fy_month": None}
    if not html or status != 200:
        return out
    fys = [int(y) for y in _re.findall(r"FY(20\d\d)\s*開示財務データ", html)]
    fys += [int(y) for y in _re.findall(r'"fiscalYear":\s*(20\d\d)', html)]
    if fys:
        out["latest_fy"] = max(fys)
    m = _re.search(r"(?<![0-9])(1[0-2]|[1-9])月期", html)
    if m:
        out["fy_month"] = int(m.group(1))
    return out


def _web_check(code: str, cfg) -> dict:
    # Web サイトをプログラムで読むのは EdinetDB の利用規約で禁止（config EDINETDB_WEB_SCRAPE_ALLOWED）
    if not getattr(cfg, "EDINETDB_WEB_SCRAPE_ALLOWED", False):
        return {"has": None, "latest_fy": None, "fy_month": None}
    base = getattr(cfg, "EDINETDB_WEB_BASE", "https://edinetdb.jp/company/")
    try:
        import requests
        r = requests.get(base + code, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"})
        return parse_company_page(r.text, r.status_code)
    except Exception:
        return {"has": None, "latest_fy": None, "fy_month": None}


def fiscal_year_end_date(fiscal_year, fy_month) -> str | None:
    """FY ラベル（決算期末の年）と決算月から期末日を返す。EdinetDB の FY2025 は
    12月決算なら 2025-12-31、3月決算なら 2025-03-31（期末の年）。"""
    import calendar
    try:
        y, m = int(fiscal_year), int(fy_month)
        return date(y, m, calendar.monthrange(y, m)[1]).isoformat()
    except (TypeError, ValueError):
        return None


def infer_fy_month(submit_dates) -> int | None:
    """有報の提出日から決算月を推定する（純関数）。

    有報は決算期末から3か月以内に出し、ほぼ全社が3か月目に提出する
    （3月決算→6月、12月決算→3月）。年度ごとの「提出月−3」の最頻値を返す。
    会社ページに「◯月期」の表記が無い会社（例 E00004）の期末日補完に使う。
    """
    import collections
    months = []
    for v in submit_dates or []:
        try:
            m = int(str(v)[5:7])
        except (TypeError, ValueError):
            continue
        if 1 <= m <= 12:
            months.append((m - 3 - 1) % 12 + 1)
    if not months:
        return None
    month, count = collections.Counter(months).most_common(1)[0]
    return month if count * 2 > len(months) or len(months) == 1 else None


def report_due(info: dict, today: date | None = None, grace_days: int = 100,
               retry_days: int = 14) -> bool:
    """新しい年度の有報が出ているはずなのに、手元の最新年度が古いか（純関数）。

    鮮度を「最終取得から180日」だけで見ると、取得直後に新しい有報が出たとき
    最大180日古いまま残る。そこで決算月から「期末+100日」を過ぎた
    年度を期待年度とし、手元（held_fy）がそれより古ければ取り直す。
    Webページに新しい年度が載っていれば、それも根拠にする。
    直近 retry_days 以内に取り直して増えていなければ待つ（EdinetDB側の反映待ち）。
    """
    today = today or date.today()
    held = info.get("held_fy")
    if held is None:
        return False
    held = int(held)
    try:
        last = date.fromisoformat(str(info.get("last_fetched") or "")[:10])
        if (today - last).days < retry_days:
            return False
    except ValueError:
        pass
    web_fy = (info.get("web_check") or {}).get("latest_fy")
    if web_fy and int(web_fy) > held:
        return True
    m = info.get("fy_month")
    if not m:
        return held < today.year - 1
    expected = today.year
    end = fiscal_year_end_date(expected, m)
    if end is None or (today - date.fromisoformat(end)).days < grace_days:
        expected -= 1
    return held < expected


def web_checked(candidates: list[str], meta: dict, cfg, skipped: list, checker=None,
                today: date | None = None, sleep=None, max_checks: int | None = None):
    """候補を順に Web で確かめ、財務がある（か判定できない）会社だけを1社ずつ返す（ジェネレータ）。

    財務なしの会社は skipped に足して飛ばす。呼び出し側が API の枠を使い切るまで次の会社を取りに来るので、
    財務なしの会社が続いても、枠が残っている限り先の候補を確かめ続ける。
    確認結果は meta[code]["web_check"]={"date","has",...} に残す。財務なしは RECHECK 日後に再確認
    （後から載ることがある）、財務ありは30日有効。判定不能（通信失敗）は API で取りに行く。
    Web 確認は相手サイトに配慮して1秒に1回・1日 max_checks 回まで（超えたら確認済みの会社だけ返す）。
    """
    import time as _t
    today = today or date.today()
    checker = checker or (lambda c: _web_check(c, cfg))
    sleep = sleep or _t.sleep
    recheck = int(getattr(cfg, "EDINETDB_WEB_RECHECK_DAYS", 7))
    if max_checks is None:
        max_checks = int(getattr(cfg, "EDINETDB_WEB_MAX_CHECKS", 300))
    checks = 0
    for code in candidates:
        info = dict(meta.get(code) or {})
        wc = info.get("web_check") or {}
        try:
            age = (today - date.fromisoformat(str(wc.get("date", ""))[:10])).days
        except ValueError:
            age = 10 ** 6
        if wc.get("has") is False and age < recheck:
            skipped.append(code)
            continue
        # 決算月が未記録の旧形式は、ついでに読み直す
        if wc.get("has") is True and age < 30 and "fy_month" in wc:
            yield code
            continue
        if checks >= max_checks:
            if wc.get("has") is True:
                yield code
            continue
        if checks:
            sleep(1.0)          # 相手サイトへの配慮（1秒に1回まで）
        checks += 1
        res = checker(code)
        if not isinstance(res, dict):
            res = {"has": res, "latest_fy": None, "fy_month": None}
        has = res.get("has")
        if has is not None:
            info["web_check"] = {"date": today.isoformat(), **res}
            if res.get("fy_month"):
                info["fy_month"] = res["fy_month"]
            meta[code] = info
        if has is False:
            skipped.append(code)
        else:
            yield code


def prefilter_targets(candidates: list[str], want: int, meta: dict, cfg,
                      checker=None, today: date | None = None,
                      sleep=None) -> tuple[list[str], list[str]]:
    """Webで財務が確認できた会社を want 社まで選ぶ（web_checked の先頭 want 社）。Returns: (selected, skipped_no_data)"""
    skipped: list = []
    gen = web_checked(candidates, meta, cfg, skipped, checker, today, sleep,
                      max(want, int(getattr(cfg, "EDINETDB_WEB_MAX_CHECKS", want * 5))))
    selected = []
    for code in gen:
        selected.append(code)
        if len(selected) >= want:
            break
    return selected, skipped


def budget_cap_breakdown(config_budget: int, usage: dict | None, monthly_guard: int) -> dict:
    """その日の API 枠を何が決めたか（純関数）。

    設定の日次予算・EdinetDB 側の日次残り・月次残り・月次ガード（設定の月上限−今月の使用）の
    最小が当日の枠。メールで「月の上限に近いので抑えた」などを説明するために内訳を返す。
    """
    usage = usage or {}
    caps = {"config": max(0, int(config_budget))}

    def num(key):
        try:
            return max(0, int(usage[key])) if usage.get(key) is not None else None
        except (TypeError, ValueError):
            return None

    if num("daily_remaining") is not None:
        caps["daily_remaining"] = num("daily_remaining")
    if num("monthly_remaining") is not None:
        caps["monthly_remaining"] = num("monthly_remaining")
    if num("monthly_used") is not None:
        caps["monthly_guard"] = max(0, int(monthly_guard) - num("monthly_used"))
    limiter = min(caps, key=lambda k: (caps[k], k != "config"))
    return {"caps": caps, "final": caps[limiter], "limiter": limiter,
            "monthly_used": num("monthly_used"), "monthly_guard": int(monthly_guard)}


def recent_web_nodata(meta: dict, recheck_days: int, today: date | None = None) -> set:
    """Web確認で「財務なし」と分かってから recheck_days 日以内の会社（純関数）。

    これを候補の計画から外さないと、財務の無い会社が優先順の上位に居座り、
    Web確認で飛ばしたあとに採用できる会社がほとんど残らない（API枠が余る）。
    """
    today = today or date.today()
    out = set()
    for code, info in (meta or {}).items():
        wc = (info or {}).get("web_check") or {}
        if wc.get("has") is not False:
            continue
        try:
            if (today - date.fromisoformat(str(wc.get("date", ""))[:10])).days < recheck_days:
                out.add(code)
        except ValueError:
            continue
    return out


def _plan_targets(companies: list[dict], cfg, meta: dict, budget: int) -> list[str]:
    skip = (recent_web_nodata(meta, int(getattr(cfg, "EDINETDB_WEB_RECHECK_DAYS", 7)))
            if getattr(cfg, "EDINETDB_WEB_PRECHECK", False) else set())
    companies = [c for c in companies if str(c.get("edinet_code")) not in skip]
    by_sec = {
        _sec4(company.get("sec_code")): company
        for company in companies if _sec4(company.get("sec_code"))
    }
    holdings_t, screener_t, representatives_t = _priority_tickers(cfg)
    to_codes = lambda values: [
        by_sec[_sec4(value)]["edinet_code"]
        for value in values if _sec4(value) in by_sec
    ]
    return select_ingest_targets(
        to_codes(holdings_t), to_codes(screener_t), to_codes(representatives_t),
        [company.get("edinet_code") for company in companies if not company.get("is_delisted")],
        meta, budget, calls_per_company=3,
        refresh_days=int(getattr(cfg, "EDINETDB_REFRESH_DAYS", 180)),
        web_annual=bool(getattr(cfg, "EDINETDB_ANNUAL_FROM_WEB", False)),
        new_filings=recent_annual_filings(cfg),
        filed_annual=filed_annual_codes(cfg),
        missing_recheck_days=int(getattr(cfg, "EDINETDB_MISSING_RECHECK_DAYS", 0)),
        missing_max_days=int(getattr(cfg, "EDINETDB_MISSING_MAX_DAYS", 60)),
    )


ANNUAL_FILING_DATES_SQL = """
SELECT edinet_code, MAX(submit_date) d FROM `{p}.edinet.gov_documents`
WHERE doc_type_code IN ('120', '130') AND ordinance_code = '010' AND fund_code IS NULL
  AND withdrawal_status = '0' AND edinet_code IS NOT NULL
  AND submit_date < CURRENT_DATE('Asia/Tokyo')
GROUP BY edinet_code
"""


def annual_filing_dates(cfg) -> dict | None:
    """政府 EDINET の書類一覧（edinet.gov_documents）で、有報（訂正を含む）を出した会社の最新の提出日
    {EDINETコード: 提出日}。全期間を1クエリ（列は2つだけ・約11MB）で読み、同じ実行の中では使い回す。
    読めない（または空の）ときは None（有報の有無で絞らず、従来の推測だけで選ぶ）。"""
    if not getattr(cfg, "EDINETDB_REQUIRE_FILING", True):
        return None
    _memo = getattr(annual_filing_dates, "_memo", False)
    if _memo is not False:
        return _memo
    try:
        import state_store
        client = state_store.make_client(cfg)
        out = {r.edinet_code: r.d.isoformat() for r in
               client.query(ANNUAL_FILING_DATES_SQL.format(p=client.project), location="asia-northeast1").result()}
    except Exception as e:
        print(f"  ⚠️ 有報の提出一覧（gov_documents）を読めない: {type(e).__name__}")
        out = None
    out = out or None
    annual_filing_dates._memo = out
    return out


def filed_annual_codes(cfg) -> set | None:
    """有報を1件でも出したことがある会社の集合。一覧が読めなければ None。"""
    dates = annual_filing_dates(cfg)
    return None if dates is None else set(dates)


def recent_annual_filings(cfg) -> dict:
    """直近 EDINETDB_NEW_FILING_DAYS 日に有報（訂正を含む）を出した会社 {EDINETコード: 提出日}。
    読めなければ {}（従来の推測 report_due だけで選ぶ）。"""
    days = int(getattr(cfg, "EDINETDB_NEW_FILING_DAYS", 30))
    dates = annual_filing_dates(cfg) if days > 0 else None
    if not dates:
        return {}
    since = (date.today() - timedelta(days=days)).isoformat()
    return {c: d for c, d in dates.items() if d >= since}


def mark_unfiled(meta: dict, companies: list[dict], filed: set | None) -> tuple[int, int]:
    """有報が無くてまだ取れていない上場会社を meta["_no_filing"]（{EDINETコード: 気づいた日}）に残す。

    有報が出た会社は印を外し、404 の履歴（待ち日数）も消して次の回で取る。
    Returns: (有報未提出の社数, この回で有報が出て対象に戻った社数)。filed が None なら何もしない。
    """
    if filed is None:
        return 0, 0
    today = date.today().isoformat()
    prev = meta.get("_no_filing") if isinstance(meta.get("_no_filing"), dict) else {}
    now: dict = {}
    for c in companies:
        code = str(c.get("edinet_code") or "")
        if not code or c.get("is_delisted") or code in filed:
            continue
        if not (meta.get(code) or {}).get("last_fetched"):
            now[code] = prev.get(code) or today
    released = 0
    for code in set(prev) - set(now):
        if code in filed:
            released += 1
            info = meta.get(code)
            if isinstance(info, dict):
                for k in ("last_attempt", "fail_count", "missing_since"):
                    info.pop(k, None)
    meta["_no_filing"] = now
    return len(now), released


def _company_cache_fresh(cfg, company_cache) -> bool:
    cache_date = str(company_cache.get("fetched_at", ""))[:10] if isinstance(company_cache, dict) else ""
    try:
        return (date.today() - date.fromisoformat(cache_date)).days < int(
            getattr(cfg, "EDINETDB_COMPANY_CACHE_DAYS", 7))
    except ValueError:
        return False


def _quarterly_targets(cfg, companies: list[dict], meta: dict, today: date | None = None) -> list[str]:
    """四半期財務を取り直す会社（保有・スクリーナー候補で q_fetched が期限切れか未取得）。"""
    if int(getattr(cfg, "EDINETDB_QUARTERLY_DAILY_CALLS", 0) or 0) <= 0:
        return []
    today = today or date.today()
    q_refresh = int(getattr(cfg, "EDINETDB_QUARTERLY_REFRESH_DAYS", 30))
    holdings_t, screener_t, _reps = _priority_tickers(cfg)
    by_sec = {_sec4(c.get("sec_code")): c.get("edinet_code") for c in companies if c.get("sec_code")}
    out: list[str] = []
    for t in list(holdings_t) + list(screener_t):
        ec = by_sec.get(_sec4(t))
        if not ec or ec in out:
            continue
        last = str((meta.get(ec) or {}).get("q_fetched") or "")[:10]
        try:
            if (today - date.fromisoformat(last)).days < q_refresh:
                continue
        except ValueError:
            pass
        out.append(ec)
    return out


def _reserved_calls(cfg) -> int:
    """本体の後で動く書類一覧（edinet_doc_indexer）と追加の窓口（edinetdb_extras）に残す回数。"""
    return (max(0, int(getattr(cfg, "EDINETDB_DOC_INDEX_RESERVE", 11)))
            + max(0, int(getattr(cfg, "EDINETDB_EXTRAS_DAILY_CALLS", 0))))


def _w3_company_budget(cfg, daily_budget: int) -> int:
    """usage/company-master/W4 doc-index分と、後で動く追加の窓口（edinetdb_extras）の分を除いた個社3 endpoint枠。"""
    return max(0, int(daily_budget) - 2 - _reserved_calls(cfg))


def run_edinetdb_ingest(
    cfg,
    results: dict | int | None = None,
    budget: int | None = None,
    *,
    dry_run: bool = False,
    target_limit: int | None = None,
    doc_index_only: bool = False,
) -> dict:
    """優先対象を取得し、各BQ表へ冪等MERGEする。すべての障害はfail-soft。"""
    # 旧呼出し ``run_edinetdb_ingest(cfg, results)`` と、先行実装の
    # ``run_edinetdb_ingest(cfg, budget)`` の双方を壊さない。
    if budget is None and isinstance(results, int) and not isinstance(results, bool):
        budget = results
    if doc_index_only:
        from edinet_doc_indexer import run_doc_indexer
        return run_doc_indexer(
            days_back=int(getattr(cfg, "EDINETDB_LOOKBACK_DAYS", 7)), cfg=cfg
        )
    if not getattr(cfg, "ENABLE_EDINETDB_INGEST", True):
        return {"skipped": True, "reason": "disabled"}
    daily_budget = min(
        int(budget) if budget is not None else int(getattr(cfg, "EDINETDB_DAILY_BUDGET", 90)),
        int(getattr(cfg, "EDINETDB_DAILY_BUDGET", 90)),
    )
    # 通常運用はW4分も先取りする。明示budgetは受入試験・限定実行の総枠なので、
    # usage/company masterの2回だけを控除し、budget=5なら個社1件を計画できる。
    company_budget = (
        _w3_company_budget(cfg, daily_budget)
        if budget is None else max(0, daily_budget - 2)
    )
    data_dir = Path(getattr(cfg, "DATA_DIR", "stock_data/data"))
    company_cache_path = data_dir / "edinetdb_company_cache.json"
    company_cache = _load_json(company_cache_path, {})
    cached_companies = company_cache.get("companies", []) if isinstance(company_cache, dict) else []
    meta_path = data_dir / getattr(cfg, "EDINETDB_ROTATION_META", "edinetdb_rotation_meta.json")
    meta = _load_json(meta_path, {})

    # 取得ローテを回す前に「BQに既にあるもの」を台帳へ反映する。
    # 台帳はローカルJSONのキャッシュに過ぎず BQ より遅れることがあり、
    # そのままだと格納済みの会社を無駄に再取得する。
    # 読み取り1クエリだけで、EdinetDB の API 予算は消費しない。
    if getattr(cfg, "EDINETDB_RECONCILE_WITH_BQ", True) and cached_companies:
        meta, _filled = reconcile_meta_with_bq(
            meta, cached_companies, _bq_ingested_latest(cfg))
        if _filled:
            print(f"  🔁 BQ照合: 取得済み{_filled}社を台帳へ補完（再取得を回避）")
            if not dry_run:
                _save_json(meta_path, meta)

    # 有報が無い会社は EdinetDB に聞かない（必ず404）。印を台帳に残し、有報が出た会社は待ちを解いて次の回に取る
    no_filing, released = mark_unfiled(meta, cached_companies, filed_annual_codes(cfg)) if cached_companies else (0, 0)
    if no_filing or released:
        print(f"  📭 有報未提出で聞かない会社{no_filing}社 / 有報が出て対象に戻った{released}社")
        if not dry_run:
            _save_json(meta_path, meta)

    if dry_run:
        if not cached_companies:
            holdings, screener, representatives = _priority_tickers(cfg)
            targets = select_ingest_targets(
                holdings, screener, representatives, [], {}, company_budget,
                calls_per_company=3,
                refresh_days=int(getattr(cfg, "EDINETDB_REFRESH_DAYS", 180)),
            )
            identifier = "ticker (company cache未生成)"
        else:
            targets = _plan_targets(cached_companies, cfg, meta, company_budget)
            identifier = "edinet_code"
        if target_limit is not None:
            targets = targets[:max(0, int(target_limit))]
        return {
            "skipped": False, "dry_run": True, "targets": targets,
            "identifier": identifier, "budget": daily_budget,
        }

    api_key = str(getattr(cfg, "EDINETDB_API_KEY", "") or "").strip()
    if not api_key:
        return {"skipped": True, "reason": "EDINETDB_API_KEY missing"}
    # 会社マスタが新しく、取る会社も四半期の対象も無い日は API を1回も呼ばずに終える
    if budget is None and target_limit is None and cached_companies and _company_cache_fresh(cfg, company_cache) \
            and not getattr(cfg, "EDINETDB_ITEMS_BACKFILL", True) \
            and not _plan_targets(cached_companies, cfg, meta, _w3_company_budget(cfg, daily_budget)) \
            and not _quarterly_targets(cfg, cached_companies, meta):
        return {
            "skipped": False, "success": 0, "failure": 0, "missing": 0, "doc_index_rows": 0,
            "ingested": [], "missing_companies": [], "web_skipped": [],
            "reasons": {"financials": 0, "segments": 0, "text_blocks": 0, "bq_merge": 0, "missing": 0},
            "targets": [], "budget": daily_budget, "api_calls": 0, "items_rows": 0,
            "items_companies": 0, "items_backfilled": 0, "quarterly_companies": 0,
            "quarterly_rows": 0, "budget_caps": {}, "usage": {}, "no_new_targets": True,
            "no_filing": no_filing, "filing_released": released,
        }
    client = DBRestClient(
        getattr(cfg, "EDINETDB_BASE_URL", "https://edinetdb.jp/v1"), api_key,
        data_dir / "edinetdb_cache", daily_budget, "edinetdb",
    )
    usage = client.usage() or {}
    budget_caps = budget_cap_breakdown(
        daily_budget, usage, int(getattr(cfg, "EDINETDB_MONTHLY_GUARD", 1450)))
    if budget_caps["final"] < daily_budget:
        daily_budget = budget_caps["final"]
        client.daily_budget = daily_budget
    try:
        from edinet_bq_client import EDINETBQClient
        bq = EDINETBQClient()
    except Exception as exc:
        return {"skipped": True, "reason": f"BQ unavailable: {type(exc).__name__}"}

    companies = cached_companies
    cache_date = str(company_cache.get("fetched_at", ""))[:10] if isinstance(company_cache, dict) else ""
    try:
        # 既定7日。社名変更・上場廃止・持株会社化を早く反映する（1回で全社取得）
        cache_fresh = (date.today() - date.fromisoformat(cache_date)).days < int(
            getattr(cfg, "EDINETDB_COMPANY_CACHE_DAYS", 7))
    except ValueError:
        cache_fresh = False
    if not companies or not cache_fresh:
        fetched = client.get("/companies", {"per_page": 5000, "page": 1})
        if not isinstance(fetched, list):
            return {"skipped": True, "reason": "company master unavailable"}
        companies = fetched
        _save_json(company_cache_path, {
            "fetched_at": date.today().isoformat(), "companies": companies
        })

    now = datetime.now(timezone.utc).isoformat()
    company_rows = [_company_row(c, now) for c in companies if c.get("edinet_code")]
    try:
        bq.merge_rows("company", company_rows, ["edinet_code"])
    except Exception as exc:
        return {"skipped": True, "reason": f"company MERGE failed: {type(exc).__name__}"}

    by_edinet = {str(company.get("edinet_code")): company for company in companies}
    targets = _plan_targets(companies, cfg, meta, company_budget)
    if target_limit is not None:
        targets = targets[:max(0, int(target_limit))]
    web_skipped: list[str] = []
    # 計画は1社3回で見積もるが、text-blocks は2回に1回しか取らないため
    # 実際は約2.5回/社で、そのままだと毎日枠が余る。
    # 予備の候補を後ろに足しておき、ループ側で「残り枠が1社分(3回)を切るまで」回す。
    reserve_calls = _reserved_calls(cfg) if budget is None else 0
    lazy_targets = False
    if target_limit is None and targets:
        # 全社が2回/社で済んだ場合でも枠を埋められる数まで候補を広げる
        pool = _plan_targets(companies, cfg, meta, company_budget * 3 // 2 + 3)
        if getattr(cfg, "EDINETDB_WEB_PRECHECK", False):
            # 候補を全部並べ、API の枠を使い切るまで「次の会社を Web で確かめ、財務があれば取る」を続ける。
            # 先に社数を決めて確かめると、財務なしの会社が多い日に候補が尽きて枠が余る（2026-10-10 は 27/100回）
            wide = _plan_targets(companies, cfg, meta, max(company_budget * 5, len(companies) * 3))
            targets = web_checked(wide, meta, cfg, web_skipped)
            lazy_targets = True
        else:
            targets = pool
    success = failure = missing = 0
    # 取り込んだ会社を通知メールに載せるため、社名つきで返す
    ingested: list[dict] = []
    missing_list: list[dict] = []
    doc_index_rows = 0
    # failure は4つの別原因（financials欠落 / segments欠落 /
    # text-blocks欠落 / BQ MERGE例外）がありうるので内訳を数える。
    # EdinetDB側にデータが無いだけの not_found は
    # 障害ではなく "missing" として区別する。
    reasons: dict = {"financials": 0, "segments": 0, "text_blocks": 0,
                     "bq_merge": 0, "missing": 0}
    today_str = date.today().isoformat()

    def _note_attempt(code: str, company_code: str, *, missing: bool) -> None:
        """失敗も台帳に残してローテーションを前へ進める。

        last_fetched は成功時にしか書かれないため、毎回失敗する企業は
        永久に「未取得」のまま優先度上位に居座り、枠を塞いでいた。
        """
        info = dict(meta.get(code) or {})
        info["last_attempt"] = today_str
        info["fail_count"] = int(info.get("fail_count") or 0) + 1
        info["company_code"] = company_code or info.get("company_code")
        if missing:
            info.setdefault("missing_since", today_str)
        meta[code] = info

    def _record_failure(code: str, company_code: str, kind: str) -> None:
        """失敗を記録する。

        EdinetDB側にそもそも当該企業のデータが無い（404）のは
        こちらの障害ではなく正常な結果なので `failure` に数えない。
        混ぜると実問題が0でも台帳が alert になり、直すべき失敗が埋もれる。
        `missing` は reasons と戻り値で別建てにする。
        """
        nonlocal failure, missing
        is_missing = getattr(client, "last_error", None) == "not_found"
        if is_missing:
            reasons["missing"] += 1
            missing += 1
            _c = by_edinet.get(code, {})
            missing_list.append({"edinet_code": code, "sec_code": company_code,
                                 "name": _c.get("name") or _c.get("name_ja") or ""})
        else:
            reasons[kind] += 1
            failure += 1
        _note_attempt(code, company_code, missing=is_missing)

    item_rows: list[dict] = []          # 財務三表の細目（edinet.financial_items）
    items_done: set[str] = set()

    def _items_from(financials, code, company_code, fin_rows):
        fye = {r.get("fiscal_year"): r.get("fiscal_year_end") for r in fin_rows}
        rows = []
        for item in financials:
            if isinstance(item, dict):
                fy = _integer(item.get("fiscal_year") or item.get("fiscalYear"))
                rows += map_edinetdb_financial_items(
                    item, edinet_code=code, company_code=company_code,
                    fiscal_year_end=fye.get(fy), now=now)
        items_done.add(code)
        return rows

    # 四半期財務（単四半期）。保有・スクリーナー候補を優先し、30日に1回取り直す。
    # 利益の加速度（決算サプライズ・スクリーナーの加速点）を日本株でも計算できるようにする
    q_rows: list[dict] = []
    q_done: list[str] = []
    q_budget = int(getattr(cfg, "EDINETDB_QUARTERLY_DAILY_CALLS", 0) or 0)
    if q_budget > 0 and not _stop_ingest(client):
        q_targets = _quarterly_targets(cfg, companies, meta)
        for ec in q_targets[:q_budget]:
            if _stop_ingest(client) or (
                    getattr(client, "daily_budget", daily_budget) - client.calls - reserve_calls < 1):
                break
            qs = client.get(f"/companies/{ec}/financials",
                            {"years": 3, "period": "quarterly_standalone"})
            if not isinstance(qs, list):
                continue
            cc = _sec4((by_edinet.get(ec) or {}).get("sec_code"))
            for item in qs:
                if isinstance(item, dict):
                    q_rows += map_edinetdb_quarterly_items(item, edinet_code=ec, company_code=cc, now=now)
            q_done.append(ec)
        if q_rows:
            try:
                for i in range(0, len(q_rows), 4000):
                    bq.merge_rows("financial_items_q", q_rows[i:i + 4000], ["item_id"])
                for ec in q_done:
                    meta.setdefault(ec, {})["q_fetched"] = today_str
            except Exception as exc:
                print(f"    ⚠️  [edinetdb] financial_items_q MERGE失敗: {type(exc).__name__}: {_brief_error(exc)}")
                q_done = []
        print(f"    📅 [edinetdb] 四半期財務: {len(q_done)}社 / {len(q_rows)}行（候補{len(q_targets)}社）")

    adopted: list[str] = []
    # 本文（text_analysis）は表が大きく、MERGE のたびに表全体を読む。会社ごとではなくこの回の最後に1回でまとめて入れる
    text_buf: list[dict] = []
    text_meta_prev: dict = {}
    for code in targets:
        # 枠の残りが最小の1社分（2回）を切ったら、それ以上 Web 確認も続けない
        if lazy_targets and getattr(client, "daily_budget", daily_budget) - client.calls - reserve_calls < 2:
            break
        adopted.append(code)
        company = by_edinet.get(code, {})
        company_code = _sec4(company.get("sec_code"))
        # 予算枯渇・レート制限に入ったら以降の企業は必ず失敗するので打ち切る。
        if _stop_ingest(client):
            break
        # 残り枠がこの会社の分（2回＋本文を取る回なら1回）を切ったら止める。
        # 3回固定で見ると、2回で済む会社の分の枠が余る
        _fc = int((meta.get(code) or {}).get("fetch_count", 0))
        _held = (meta.get(code) or {}).get("held_fy")
        # 年次財務は会社ページ（edinetdb_web_backfill）から取る。API は本文・セグメントだけ
        web_annual = bool(getattr(cfg, "EDINETDB_ANNUAL_FROM_WEB", False)) and _held is not None
        if web_annual:
            _need = 2
        else:
            _need = 2 + (1 if _fc % max(1, int(getattr(cfg, "EDINETDB_TEXTBLOCK_EVERY_N", 2))) == 0 else 0)
        if getattr(client, "daily_budget", daily_budget) - client.calls - reserve_calls < _need:
            continue
        financials = [] if web_annual else client.get(
            f"/companies/{code}/financials", {"years": 5, "period": "annual"})
        if not isinstance(financials, list):
            # 予算枯渇・レート制限で落ちた分は「その企業の失敗」ではないので
            # 台帳を進めない（次回そのまま再試行させる）。
            if _stop_ingest(client):
                break
            _record_failure(code, company_code, "financials")
            continue
        segments = client.get(f"/companies/{code}/segments", {"empty_as_200": "true"})
        if not isinstance(segments, list):
            # 予算枯渇や一時障害を空データと誤認すると、refresh期間中ずっと
            # segmentsが欠落する。成功台帳を進めず、次回に再試行させる。
            if _stop_ingest(client):
                break
            _record_failure(code, company_code, "segments")
            continue
        fin_rows = [
            map_edinetdb_financials(item, edinet_code=code, company_code=company_code, now=now)
            for item in financials if isinstance(item, dict)
        ]
        # APIに期末日が無いため、fiscal_year_end は
        # 会社ページの決算月（例「12月期」）から埋める
        _fm = (meta.get(code) or {}).get("fy_month") or infer_fy_month(
            [_field(i, "submit_date_time", "submitDateTime", "submit_date") for i in financials
             if isinstance(i, dict)])
        for _r in fin_rows:
            if not _r.get("fiscal_year_end") and _fm:
                _r["fiscal_year_end"] = fiscal_year_end_date(_r.get("fiscal_year"), _fm)
        # 書類一覧は同じ財務応答から作る（追加のAPI呼び出しなし）
        doc_rows = [
            r for r in (
                map_edinetdb_doc_index(item, company, edinet_code=code,
                                       company_code=company_code, now=now)
                for item in financials if isinstance(item, dict)
            ) if r
        ]
        item_rows.extend(_items_from(financials, code, company_code, fin_rows))
        # 書類一覧の期末日も、同じ書類IDの財務行から埋める
        _fye_by_doc = {r.get("doc_id"): r.get("fiscal_year_end") for r in fin_rows}
        for _d in doc_rows:
            if not _d.get("fiscal_year_end"):
                _d["fiscal_year_end"] = _fye_by_doc.get(_d.get("doc_id"))
        latest_year = max(
            [row.get("fiscal_year") for row in fin_rows if row.get("fiscal_year") is not None],
            default=None,
        )
        if web_annual:
            latest_year = int(_held)
        seg_rows, sf_rows = map_edinetdb_segments(
            code, segments if isinstance(segments, list) else [], latest_year,
            company_code=company_code, now=now,
        )
        text_rows = []
        fetch_count = int((meta.get(code) or {}).get("fetch_count", 0))
        every_n = max(1, int(getattr(cfg, "EDINETDB_TEXTBLOCK_EVERY_N", 2)))
        if web_annual or fetch_count % every_n == 0:
            blocks = client.get(
                f"/companies/{code}/text-blocks",
                text_block_params(latest_year),
            )
            if not isinstance(blocks, list):
                # full text未取得を成功扱いせず、同じfetch_countで再試行する。
                if _stop_ingest(client):
                    break
                _record_failure(code, company_code, "text_blocks")
                continue
            text_rows = map_edinetdb_text_blocks(
                code, blocks, latest_year,
                company_code=company_code,
                fiscal_year_end=next(
                    (row.get("fiscal_year_end") for row in fin_rows if row.get("fiscal_year_end")), None
                ), now=now,
            )
        try:
            bq.merge_rows("financials", fin_rows, ["edinet_code", "fiscal_year"])
            bq.merge_rows("segments", seg_rows, ["segment_id"])
            bq.merge_rows("segment_finance", sf_rows, ["sf_id"])
            if text_rows:
                text_buf.extend(text_rows)
                text_meta_prev[code] = meta.get(code)
            # 成功したら失敗カウンタを消す（バックオフを解除する）
            _prev = meta.get(code) or {}
            meta[code] = {
                "last_fetched": today_str,
                "fetch_count": fetch_count + 1, "company_code": company_code,
                "held_fy": max(int(latest_year or 0), int(_held or 0)) or None,
                "api_fy": latest_year if (web_annual or text_rows) else (meta.get(code) or {}).get("api_fy"),
                # 決算月とWeb確認の結果は残す（次の取り直し時期の判定に使う）
                **{k: _prev[k] for k in ("fy_month", "web_check", "items_v1", "q_fetched") if k in _prev},
            }
            success += 1
            ingested.append({
                "edinet_code": code, "sec_code": company_code,
                "name": company.get("name") or company.get("name_ja") or "",
                "fiscal_year": latest_year, "financial_rows": len(fin_rows),
                "text_rows": len(text_rows),
            })
            # 書類一覧の MERGE 失敗は財務取込の成否に影響させない
            if doc_rows:
                try:
                    bq.merge_rows("doc_index", doc_rows, ["doc_id"])
                    doc_index_rows += len(doc_rows)
                except Exception as _doc_exc:
                    print(f"    ⚠️  [edinetdb] doc_index MERGE失敗 [{code}]: "
                          f"{_brief_error(_doc_exc)}")
        except Exception as exc:
            # BQ側の理由（スキーマ不一致・型不正など）を必ずログに出す。
            # 先頭だけ切り出すと google-cloud-bigquery が差し込む
            # `400 GET https://bigquery.googleapis.com/.../queries/<uuid>?...`
            # で埋まり理由が切り落とされるため、URLを畳んでから出す。
            print(f"    ⚠️  [edinetdb] BQ MERGE失敗 [{code}]: "
                  f"{type(exc).__name__}: {_brief_error(exc)}")
            reasons["bq_merge"] += 1
            failure += 1
            _note_attempt(code, company_code, missing=False)
    if text_buf:
        try:
            bq.merge_rows("text_analysis", text_buf, ["text_id"])
        except Exception as exc:
            # 本文が入らなかった会社は「取得済み」を戻し、次の回に取り直す
            print(f"    ⚠️  [edinetdb] 本文の MERGE失敗（{len(text_meta_prev)}社は次の回に取り直す）: "
                  f"{type(exc).__name__}: {_brief_error(exc)}")
            for _c, _m in text_meta_prev.items():
                if _m is None:
                    meta.pop(_c, None)
                else:
                    meta[_c] = _m
            reasons["bq_merge"] += len(text_meta_prev)
            failure += len(text_meta_prev)
            success -= len(text_meta_prev)
            ingested = [i for i in ingested if i["edinet_code"] not in text_meta_prev]
    if lazy_targets:
        targets = adopted
        print(f"    🔎 [edinetdb] Web事前確認: 採用{len(adopted)}社 / 財務なしで対象外{len(web_skipped)}社 "
              f"（API {client.calls}/{getattr(client, 'daily_budget', daily_budget)}回まで確認を続けた）")
    # 取得済みでも細目（financial_items）が未格納の会社がある。残り枠で
    # /financials だけ（1社1回）取り直して埋める。最近取った会社から順に。
    backfilled = 0
    if not _stop_ingest(client) and getattr(cfg, "EDINETDB_ITEMS_BACKFILL", True):
        pending = sorted(
            (c for c, info in meta.items()
             if isinstance(info, dict) and info.get("last_fetched")
             and not info.get("items_v1") and c not in items_done and c in by_edinet),
            key=lambda c: str(meta[c].get("last_fetched")), reverse=True)
        for code in pending:
            if _stop_ingest(client) or (
                    getattr(client, "daily_budget", daily_budget) - client.calls - reserve_calls < 1):
                break
            company = by_edinet.get(code, {})
            company_code = _sec4(company.get("sec_code"))
            financials = client.get(f"/companies/{code}/financials", {"years": 5, "period": "annual"})
            if not isinstance(financials, list):
                continue
            fin_rows = [map_edinetdb_financials(item, edinet_code=code, company_code=company_code, now=now)
                        for item in financials if isinstance(item, dict)]
            _fm = (meta.get(code) or {}).get("fy_month") or infer_fy_month(
                [_field(i, "submit_date_time", "submitDateTime", "submit_date") for i in financials
                 if isinstance(i, dict)])
            for _r in fin_rows:
                if not _r.get("fiscal_year_end") and _fm:
                    _r["fiscal_year_end"] = fiscal_year_end_date(_r.get("fiscal_year"), _fm)
            try:
                bq.merge_rows("financials", fin_rows, ["edinet_code", "fiscal_year"])
            except Exception as exc:
                print(f"    ⚠️  [edinetdb] 細目補完の financials MERGE失敗 [{code}]: {_brief_error(exc)}")
                continue
            item_rows.extend(_items_from(financials, code, company_code, fin_rows))
            backfilled += 1

    items_merged = 0
    if item_rows:
        chunk = int(getattr(cfg, "EDINETDB_ITEMS_MERGE_CHUNK", 4000))
        for i in range(0, len(item_rows), chunk):
            part = item_rows[i:i + chunk]
            try:
                bq.merge_rows("financial_items", part, ["item_id"])
                items_merged += len(part)
            except Exception as exc:
                print(f"    ⚠️  [edinetdb] financial_items MERGE失敗: {type(exc).__name__}: "
                      f"{_brief_error(exc)}")
                items_done.difference_update({r["edinet_code"] for r in part})
        for code in items_done:
            if code in meta and isinstance(meta[code], dict):
                meta[code]["items_v1"] = today_str
        print(f"    🧾 [edinetdb] 財務細目: {items_merged}行（{len(items_done)}社・うち補完{backfilled}社）")
    _save_json(meta_path, meta)
    if failure or missing:
        print(f"    ℹ️  [edinetdb] 失敗{failure}件 / データ無し{missing}件の内訳: "
              f"EdinetDBにデータ無し={reasons['missing']} / "
              f"financials欠落={reasons['financials']} / "
              f"segments欠落={reasons['segments']} / "
              f"text-blocks欠落={reasons['text_blocks']} / "
              f"BQ MERGE={reasons['bq_merge']}")
    return {
        "skipped": False, "success": success, "failure": failure,
        # EdinetDBにデータが無いだけのものは障害ではないので別建てにする
        "missing": missing,
        "doc_index_rows": doc_index_rows,
        "ingested": ingested,
        "missing_companies": missing_list,
        "web_skipped": [
            {"edinet_code": c, "sec_code": _sec4(by_edinet.get(c, {}).get("sec_code")),
             "name": by_edinet.get(c, {}).get("name") or by_edinet.get(c, {}).get("name_ja") or ""}
            for c in web_skipped],
        "reasons": reasons,
        "targets": targets, "budget": daily_budget, "api_calls": client.calls,
        "items_rows": items_merged, "items_companies": len(items_done),
        "items_backfilled": backfilled, "no_filing": no_filing, "filing_released": released,
        "quarterly_companies": len(q_done), "quarterly_rows": len(q_rows),
        "budget_caps": budget_caps, "usage": usage,
    }


if __name__ == "__main__":
    import argparse
    import config as cfg
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None, help="対象企業数上限")
    args = parser.parse_args()
    print(json.dumps(
        run_edinetdb_ingest(cfg, dry_run=args.dry_run, target_limit=args.limit),
        ensure_ascii=False, indent=2,
    ))
