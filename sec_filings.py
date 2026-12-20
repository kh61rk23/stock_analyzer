# ==============================================================
# sec_filings.py — SEC EDGAR の全提出一覧・8-K の項目・13D/13G を BigQuery（us データセット）に溜める
# ==============================================================
# 【表】（load job＝無料。日ごとのパーティションを丸ごと入れ替えるので、何度流しても重ならない）
#   us.sec_filings … 日次の提出一覧（daily-index/master.YYYYMMDD.idx）の全書類。filed_date で日分割。
#                    列は cik・form・accession・items（8-K と 8-K/A だけ。"2.02,9.01" の形）。
#                    会社名は us.sec_filers（cik → name。新しい cik だけ追記）に分ける（行を細くして保存量を抑える）
#   us.sec_13dg    … SCHEDULE 13D / 13G（XML 形式・2024-12 以降）を報告者ごとに1行。発行会社（CIK・名前・CUSIP）・
#                    報告者名・種別（IN 個人・IA 投資顧問 等）・保有株数・保有割合・議決権・処分権・事象日。
#                    それより古い SC 13D/13G（文書形式）は一覧（sec_filings）にだけ載る
# 【進め方】edinet_gov_docs.py と同じ。直近 SEC_FILINGS_RECENT_DAYS 日は毎回取り直し、過去は SEC_FILINGS_BACKFILL_FLOOR
#   まで遡る。土日・米国の祝日（連邦の休日＋SEC_EXTRA_CLOSED_DAYS）は一覧が無いので0件として記録する。
#   営業日なのに master.idx が無い（403/404）ときは、同じ日の company.idx（固定幅）を読んで代わりにする。両方無ければ
#   取れていない日として記録しない（済みにすると、その日の提出がずっと空のまま残る）。まだ公開前の日は黙って次の回に回す。
#   1回の実行は時間の予算で区切り、途中の日は記録しない。
#   進み具合は stock_data/data/sec_filings_state.json。
#   入れる書類の種類は SEC_FILINGS_KEEP_FORMS（先頭一致）。8-K の項目・10-K/10-Q・13D/13G など読み手のある種類だけで、
#   Form 3/4/5・424B・144 などは入れない（入れると保存量の約85%がこれらになる）。
# 【容量】全体が BQ_STORAGE_STOP_GB、またはこの3表の合計が SEC_FILINGS_MAX_GB を超えたら書かない。
# 【名乗り】SEC_USER_AGENT（無ければ何もしない）。連続アクセスは SEC_FILINGS_MIN_INTERVAL_SEC 空ける（SEC は1秒10回まで）。
# 【実行】python3 sec_filings.py [--budget-min 20] [--dates 2026-10-21 ...]
# ==============================================================
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DATASET, LOCATION = "us", "US"
T_FILINGS, T_FILERS, T_13DG = "sec_filings", "sec_filers", "sec_13dg"
ARCHIVES = "https://www.sec.gov/Archives/edgar"

FILING_SCHEMA = [("filed_date", "DATE"), ("cik", "INTEGER"), ("form", "STRING"), ("accession", "STRING"),
                 ("items", "STRING")]
FILER_SCHEMA = [("cik", "INTEGER"), ("name", "STRING"), ("first_seen", "DATE")]
DG_SCHEMA = [("filed_date", "DATE"), ("accession", "STRING"), ("form", "STRING"), ("filer_cik", "INTEGER"),
             ("issuer_cik", "INTEGER"), ("issuer_name", "STRING"), ("issuer_cusip", "STRING"),
             ("security_class", "STRING"), ("event_date", "DATE"), ("rule", "STRING"),
             ("person_name", "STRING"), ("person_type", "STRING"), ("citizenship", "STRING"),
             ("shares", "FLOAT"), ("percent", "FLOAT"), ("sole_voting", "FLOAT"), ("shared_voting", "FLOAT"),
             ("sole_dispositive", "FLOAT"), ("shared_dispositive", "FLOAT")]
ITEM_FORMS = ("8-K", "8-K/A")


# ── 純関数 ───────────────────────────────────────────────────

def index_url(day: date, kind: str = "master") -> str:
    """日次の一覧の URL。kind は master（| 区切り）か company（固定幅・会社名順）。"""
    return f"{ARCHIVES}/daily-index/{day.year}/QTR{(day.month - 1) // 3 + 1}/{kind}.{day:%Y%m%d}.idx"


def keep_form(form: str, keep_forms) -> bool:
    """keep_forms（先頭一致の書類種類）に当たるか。空・None は全種類を入れる。"""
    return not keep_forms or str(form or "").upper().startswith(tuple(k.upper() for k in keep_forms))


def parse_master(text: str, day: date, keep_forms=None) -> tuple[list[dict], dict]:
    """master.idx（CIK|Company Name|Form Type|Date Filed|Filename）→ (sec_filings の行, {cik: 会社名})。
    keep_forms があれば、その種類の書類だけ（会社名も、その書類を出した会社だけ）。"""
    rows, names = [], {}
    started = False
    for line in (text or "").splitlines():
        if line.startswith("-----"):
            started = True
            continue
        if not started or line.count("|") != 4:
            continue
        cik, name, form, _filed, fn = line.split("|")
        try:
            c = int(cik)
        except ValueError:
            continue
        if not keep_form(form, keep_forms):
            continue
        acc = fn.rsplit("/", 1)[-1].removesuffix(".txt")
        rows.append({"filed_date": day.isoformat(), "cik": c, "form": form.strip(), "accession": acc, "items": None})
        names.setdefault(c, name.strip())
    return rows, names


def filing_index_url(cik: int, accession: str) -> str:
    return f"{ARCHIVES}/data/{cik}/{accession.replace('-', '')}/{accession}-index.htm"


_ITEM = re.compile(r"Item\s+(\d+\.\d+)")


def items_from_index(html: str) -> str | None:
    """8-K の目次ページ → 項目番号（"2.02,9.01"）。"""
    found = sorted(set(_ITEM.findall(html or "")), key=lambda s: tuple(int(x) for x in s.split(".")))
    return ",".join(found) or None


def xml_doc_from_index(html: str) -> str | None:
    """13D/13G の目次ページ → 生の primary_doc.xml の パス（xsl で整形したものは除く）。"""
    for href in re.findall(r'href="(/Archives/edgar/data/[^"]+\.xml)"', html or ""):
        if "/xsl" not in href:
            return href
    return None


def _tag(x: str, name: str) -> str | None:
    m = re.search(rf"<(?:\w+:)?{name}>([^<]*)</(?:\w+:)?{name}>", x)
    return m.group(1).strip() if m else None


def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _int(v):
    try:
        return int(str(v))
    except (TypeError, ValueError):
        return None


def _mdy(v) -> str | None:
    try:
        return datetime.strptime(str(v), "%m/%d/%Y").date().isoformat()
    except (TypeError, ValueError):
        return None


def parse_13dg(xml: str, meta: dict) -> list[dict]:
    """SCHEDULE 13D/13G の XML → 報告者ごとの行（純関数）。"""
    base = {"filed_date": meta["filed_date"], "accession": meta["accession"], "form": meta["form"],
            "filer_cik": meta["cik"], "issuer_cik": _int(_tag(xml, "issuerCik") or _tag(xml, "issuerCIK")),   # 13G は Cik・13D は CIK
            "issuer_name": _tag(xml, "issuerName"), "issuer_cusip": _tag(xml, "issuerCusipNumber") or _tag(xml, "issuerCUSIP"),
            "security_class": _tag(xml, "securitiesClassTitle"),
            "event_date": _mdy(_tag(xml, "eventDateRequiresFilingThisStatement") or _tag(xml, "dateOfEvent")),
            "rule": _tag(xml, "designateRulePursuantThisScheduleFiled")}
    out = []
    blocks = re.findall(r"<(?:\w+:)?coverPageHeaderReportingPersonDetails>(.*?)</(?:\w+:)?coverPageHeaderReportingPersonDetails>",
                        xml, re.S) or re.findall(r"<(?:\w+:)?reportingPersonInfo>(.*?)</(?:\w+:)?reportingPersonInfo>", xml, re.S)
    for b in blocks:
        name = _tag(b, "reportingPersonName")
        if not name:
            continue
        out.append({**base, "person_name": name, "person_type": _tag(b, "typeOfReportingPerson"),
                    "citizenship": _tag(b, "citizenshipOrOrganization"),
                    "shares": _num(_tag(b, "reportingPersonBeneficiallyOwnedAggregateNumberOfShares")
                                   or _tag(b, "aggregateAmountOwned")),
                    "percent": _num(_tag(b, "classPercent") or _tag(b, "percentOfClass")),
                    "sole_voting": _num(_tag(b, "soleVotingPower")), "shared_voting": _num(_tag(b, "sharedVotingPower")),
                    "sole_dispositive": _num(_tag(b, "soleDispositivePower")),
                    "shared_dispositive": _num(_tag(b, "sharedDispositivePower"))})
    return out


_BLOCK_MARKS = ("threshold", "undeclared automated", "automated tool")


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """その月の n 番目の weekday（n=-1 は最後）。"""
    if n > 0:
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    d = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def us_federal_holidays(year: int) -> set[date]:
    """EDGAR が閉まる米国の連邦の休日（純関数）。土曜の休日は前の金曜、日曜の休日は次の月曜に振り替える。
    臨時の休業（大統領令の休日・国の服喪の日など）はここに無いので SEC_EXTRA_CLOSED_DAYS で足す。"""
    def observed(d: date) -> date:
        return d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d
    fixed = [date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25)]
    out = {observed(d) for d in fixed}
    out |= {_nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3), _nth_weekday(year, 5, 0, -1),
            _nth_weekday(year, 9, 0, 1), _nth_weekday(year, 10, 0, 2), _nth_weekday(year, 11, 3, 4)}
    if date(year + 1, 1, 1).weekday() == 5:   # 翌年の元日が土曜なら、その年の 12/31 が振替の休日
        out.add(date(year, 12, 31))
    return out


def is_closed_day(day: date, extra_closed=()) -> bool:
    """EDGAR が日次の一覧を作らない日か（土日・連邦の休日・臨時の休業）。"""
    return (day.weekday() >= 5 or day in us_federal_holidays(day.year)
            or day.isoformat() in {str(x) for x in (extra_closed or ())})


def index_published(day: date, now: datetime | None = None) -> bool:
    """その日の一覧が公開済みのはずの時刻か。SEC は米東部の夜に作るので、翌日 11:00 UTC（米東部の朝6〜7時）を目安にする。"""
    now = now or datetime.now(timezone.utc)
    return now >= datetime(day.year, day.month, day.day, 11, tzinfo=timezone.utc) + timedelta(days=1)


def index_outcome(day: date, status: int | None, text: str = "", now: datetime | None = None,
                  extra_closed=()) -> str:
    """日次の一覧の応答の読み分け（純関数）。
    ok＝一覧あり／absent＝休業日で一覧が無い／pending＝まだ公開前／missing＝営業日で公開済みのはずなのに無い／error＝取れていない。

    SEC は存在しないファイルに 403（AccessDenied）を返すが、レート超過・User-Agent 拒否も 403 で返る。本文に遮断の文言が
    あれば error。そうでない 403/404 は、休業日なら absent、公開前なら pending、それ以外は missing。
    missing を「一覧なし」として済みにすると、取れていない営業日の区画を空で入れ替えたまま二度と取り直さない。"""
    if status == 200:
        return "ok"
    if status not in (403, 404):
        return "error"
    if status == 403 and any(m in (text or "").lower() for m in _BLOCK_MARKS):
        return "error"
    if is_closed_day(day, extra_closed):
        return "absent"
    return "missing" if index_published(day, now) else "pending"


def company_to_master(text: str) -> str:
    """company.YYYYMMDD.idx（固定幅：会社名・書類の種類・CIK・提出日・ファイル名）→ master と同じ | 区切りの本文（純関数）。

    会社名は60字で切られて列がそろうが、書類の種類は列の幅（12字）より長いと（"SCHEDULE 13G/A" など）CIK の列に
    はみ出して空白なしでくっつく。CIK はファイル名（edgar/data/<CIK>/…）から取り、行の右から提出日・CIK を外して残りを分ける。"""
    out = ["CIK|Company Name|Form Type|Date Filed|File Name", "-" * 80]
    fcol, started = None, False
    for line in (text or "").splitlines():
        if fcol is None:
            if line.startswith("Company Name") and "Form Type" in line:
                fcol = line.index("Form Type")
            continue
        if line.startswith("-----"):
            started = True
            continue
        if not started:
            continue
        parts = line.rsplit(None, 2)
        if len(parts) != 3 or not parts[2].startswith("edgar/data/"):
            continue
        rest, filed, fn = parts
        cik = fn.split("/")[2]
        rest = rest.rstrip()
        if not cik.isdigit() or not rest.endswith(cik):
            continue
        rest = rest[: -len(cik)]
        name, form = rest[:fcol].strip(), rest[fcol:].strip()
        if form:
            out.append(f"{cik}|{name}|{form}|{filed}|{fn}")
    return "\n".join(out) + "\n"


def read_daily_index(get, day: date, now: datetime | None = None, extra_closed=()) -> tuple[str, str | None, str]:
    """日次の一覧を読む（get は URL → 応答 または None）。(outcome, master 形式の本文, 出どころ)。

    outcome は ok／absent／pending／error。master.idx が営業日なのに無いときは company.idx を読む
    （master.idx だけ 403 が返り、company.idx は返る日がある）。どちらも取れなければ error。"""
    r = get(index_url(day))
    if r is None:
        return "error", None, "master"
    o = index_outcome(day, r.status_code, r.text[:2000] if r.status_code != 200 else "", now, extra_closed)
    if o == "ok":
        return "ok", r.text, "master"
    if o != "missing":
        return o, None, "master"
    c = get(index_url(day, "company"))
    if c is not None and c.status_code == 200:
        text = company_to_master(c.text)
        if text.count("\n") > 2:   # 見出し2行だけ＝読めていない（形式が変わった）なら空で済みにしない
            return "ok", text, "company"
    return "error", None, "master"


def too_many_misses(asked: int, missed: int) -> bool:
    """1日分の書類の中身（8-K の項目・13D/G の本文）の取りこぼしが多すぎるか（純関数）。"""
    return missed >= 5 and missed * 5 > asked


def dates_to_run(state: dict, today: date, recent_days: int, floor: date) -> tuple[list[date], list[date]]:
    import edinet_gov_docs
    return edinet_gov_docs.dates_to_run(state, today, recent_days, floor)


# ── BigQuery ─────────────────────────────────────────────────

def ensure_tables(client) -> None:
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery
    for name, schema, part, cluster in ((T_FILINGS, FILING_SCHEMA, "filed_date", ["form", "cik"]),
                                        (T_13DG, DG_SCHEMA, "filed_date", ["issuer_cik"]),
                                        (T_FILERS, FILER_SCHEMA, None, None)):
        ref = f"{client.project}.{DATASET}.{name}"
        try:
            client.get_table(ref)
        except NotFound:
            t = bigquery.Table(ref, schema=[bigquery.SchemaField(n, ty) for n, ty in schema])
            if part:
                t.time_partitioning = bigquery.TimePartitioning(type_=bigquery.TimePartitioningType.DAY, field=part)
            if cluster:
                t.clustering_fields = cluster
            client.create_table(t)


def _load(client, table: str, schema, rows: list[dict], day: date | None) -> None:
    from google.cloud import bigquery
    if day is None and not rows:
        return
    cfg = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        write_disposition=(bigquery.WriteDisposition.WRITE_TRUNCATE if day else bigquery.WriteDisposition.WRITE_APPEND),
        schema=[bigquery.SchemaField(n, t) for n, t in schema])
    ref = f"{client.project}.{DATASET}.{table}" + (f"${day:%Y%m%d}" if day else "")
    client.load_table_from_json(rows, ref, job_config=cfg, location=LOCATION).result()


# ── 本体 ─────────────────────────────────────────────────────

def run(cfg, budget_min: float | None = None, only_dates: list[date] | None = None) -> dict:
    ua = (os.environ.get("SEC_USER_AGENT") or str(getattr(cfg, "SEC_USER_AGENT", "") or "")).strip()
    if not ua:
        return {"skipped": True, "reason": "SEC_USER_AGENT missing"}
    import requests
    import bq_storage
    import state_store
    budget = 60 * float(budget_min if budget_min is not None else getattr(cfg, "SEC_FILINGS_TIME_BUDGET_MIN", 20))
    gap = float(getattr(cfg, "SEC_FILINGS_MIN_INTERVAL_SEC", 0.15))
    floor = date.fromisoformat(str(getattr(cfg, "SEC_FILINGS_BACKFILL_FLOOR", "2016-01-01")))
    keep_forms = tuple(getattr(cfg, "SEC_FILINGS_KEEP_FORMS", ()) or ())
    extra_closed = tuple(getattr(cfg, "SEC_EXTRA_CLOSED_DAYS", ()) or ())
    t0, last = time.monotonic(), 0.0
    session = requests.Session()
    session.headers.update({"User-Agent": ua, "Accept-Encoding": "gzip, deflate"})

    def _get(url):
        nonlocal last
        wait = gap - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        try:
            return session.get(url, timeout=60)
        except Exception:
            return None
        finally:
            last = time.monotonic()

    client = state_store.make_client(cfg)
    ensure_tables(client)
    m = bq_storage.measure(client)
    bq_storage.record(cfg, m)
    mine = sum(m["tables"].get(f"{DATASET}.{t}", 0.0) for t in (T_FILINGS, T_13DG, T_FILERS))
    if not bq_storage.allowed(cfg, m) or mine >= float(getattr(cfg, "SEC_FILINGS_MAX_GB", 0.6)):
        return {"skipped": True, "reason": f"保存量の上限（全体 {m['total_gb']}GB・この取り込み {mine:.2f}GB）"}
    path = Path(getattr(cfg, "DATA_DIR", "stock_data/data")) / "sec_filings_state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    state.setdefault("dates", {})
    known = set(state.get("ciks") or [])
    if only_dates:
        recent, back = list(only_dates), []
    else:
        recent, back = dates_to_run(state, date.today(), int(getattr(cfg, "SEC_FILINGS_RECENT_DAYS", 5)), floor)
    stat = {"days": 0, "filings": 0, "items": 0, "dg_rows": 0, "errors": 0, "budget_out": False, "oldest": None,
            "storage_gb": m["total_gb"], "this_gb": round(mine, 3), "range": None,
            "missing_days": [], "company_index_days": []}
    done_now: list[str] = []
    err_streak = 0
    for day in recent + back:
        if time.monotonic() - t0 > budget:
            stat["budget_out"] = True
            break
        outcome, text, src = read_daily_index(_get, day, extra_closed=extra_closed)
        if outcome == "pending":
            continue   # まだ公開前（直近の日）。記録せず次の回に取り直す
        if outcome == "error":
            stat["errors"] += 1
            stat["missing_days"].append(day.isoformat())
            err_streak += 1
            print(f"    ⚠️ {day}: 営業日なのに日次の一覧（master・company とも）が取れない。この日は記録せず次の回にやり直す")
            if err_streak >= 3:
                print(f"    ⏹️ 一覧が3回続けて取れない（{day}）。SEC に止められているか一覧の置き場が変わった可能性があるので打ち切る")
                break
            continue
        if outcome == "absent":
            err_streak = 0   # 土日・米国の祝日は一覧が無い（403/404）
            _load(client, T_FILINGS, FILING_SCHEMA, [], day)
            state["dates"][day.isoformat()] = {"filings": 0}
            done_now.append(day.isoformat())
            stat["days"] += 1
            continue
        if src == "company":
            stat["company_index_days"].append(day.isoformat())
        rows, names = parse_master(text, day, keep_forms)
        dg_rows, cut = [], False
        asked = missed = 0
        for row in rows:
            if time.monotonic() - t0 > budget:
                cut = True
                break
            if row["form"] in ITEM_FORMS:
                ix = _get(filing_index_url(row["cik"], row["accession"]))
                asked += 1
                if ix is not None and ix.status_code == 200:
                    row["items"] = items_from_index(ix.text)
                    stat["items"] += 1
                else:
                    missed += 1
            elif row["form"].startswith("SCHEDULE 13"):
                ix = _get(filing_index_url(row["cik"], row["accession"]))
                doc = xml_doc_from_index(ix.text) if ix is not None and ix.status_code == 200 else None
                x = _get("https://www.sec.gov" + doc) if doc else None
                asked += 1
                if x is not None and x.status_code == 200:
                    dg_rows += parse_13dg(x.text, row)
                else:
                    missed += 1
        if cut:
            stat["budget_out"] = True
            break   # その日は途中なので記録しない（次の回にやり直す）
        if too_many_misses(asked, missed):
            # 8-K の項目・13D/G の本文が多く取れていない（レート制限など）。済みにすると空欄のまま残るので、記録せず次の回にやり直す
            stat["errors"] += 1
            err_streak += 1
            print(f"    ⚠️ {day}: 書類の中身 {asked}件中 {missed}件が取れない。この日は記録せず次の回にやり直す")
            if err_streak >= 3:
                break
            continue
        err_streak = 0
        _load(client, T_FILINGS, FILING_SCHEMA, rows, day)
        _load(client, T_13DG, DG_SCHEMA, dg_rows, day)
        new = [{"cik": c, "name": n, "first_seen": day.isoformat()} for c, n in names.items() if c not in known]
        _load(client, T_FILERS, FILER_SCHEMA, new, None)
        known.update(x["cik"] for x in new)
        state["dates"][day.isoformat()] = {"filings": len(rows), "dg": len(dg_rows),
                                           "at": datetime.now(timezone.utc).isoformat()[:19]}
        done_now.append(day.isoformat())
        stat["days"] += 1
        stat["filings"] += len(rows)
        stat["dg_rows"] += len(dg_rows)
    done = sorted(state["dates"])
    stat["oldest"] = done[0] if done else None
    stat["range"] = [min(done_now), max(done_now)] if done_now else None   # この回に入れた日（通知が中身を引く範囲）
    state["ciks"] = sorted(known)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    return stat


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget-min", type=float)
    ap.add_argument("--dates", nargs="*")
    a = ap.parse_args(argv)
    import config as cfg
    try:
        from run_headless import apply_env_overrides
        apply_env_overrides(cfg)
    except Exception:
        pass
    st = run(cfg, a.budget_min, [date.fromisoformat(d) for d in a.dates] if a.dates else None)
    if st.get("errors") and st.get("days"):
        # 通知が読む ✅ の行の書式は変えないまま、取れなかった日があることを別の行で知らせる
        print(f"⚠️ sec_filings: 取れなかった日・書類が{st['errors']}件ある（次の回にやり直す）")
    print(f"{'⏩' if st.get('skipped') else '✅'} sec_filings: {json.dumps(st, ensure_ascii=False)}")
    return 1 if st.get("errors") and not st.get("days") else 0


if __name__ == "__main__":
    sys.exit(main())
