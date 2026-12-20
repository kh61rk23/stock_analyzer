"""sec_filings: 日次の提出一覧・8-K の項目・13D/13G の XML の読み取り（SEC・BigQuery には触らない）。"""
from datetime import date, datetime, timezone

import sec_filings as s

MASTER = """Description:           Daily Index of EDGAR Dissemination Feed by Company Name
CIK|Company Name|Form Type|Date Filed|File Name
--------------------------------------------------------------------------------
1000209|MEDALLION FINANCIAL CORP|8-K|20261021|edgar/data/1000209/0001193125-26-427818.txt
1004989|SPAR Group, Inc.|SCHEDULE 13G|20261021|edgar/data/1004989/0002157290-26-000002.txt
bad|line|x|y|z
"""


def test_parse_master_and_urls():
    rows, names = s.parse_master(MASTER, date(2026, 10, 21))
    assert [r["form"] for r in rows] == ["8-K", "SCHEDULE 13G"]
    assert rows[0] == {"filed_date": "2026-10-21", "cik": 1000209, "form": "8-K",
                       "accession": "0001193125-26-427818", "items": None}
    assert names[1004989] == "SPAR Group, Inc."
    assert s.index_url(date(2026, 10, 21)).endswith("/daily-index/2026/QTR4/master.20261021.idx")
    assert s.filing_index_url(1000209, "0001193125-26-427818").endswith(
        "/data/1000209/000119312526427818/0001193125-26-427818-index.htm")


def test_items_and_xml_link():
    html = "<td>Item 9.01: Financial Statements</td><td>Item 2.02: Results</td><td>Item 2.02</td>"
    assert s.items_from_index(html) == "2.02,9.01"
    assert s.items_from_index("no items") is None
    idx = ('<a href="/Archives/edgar/data/1/2/xslSCHEDULE_13G_X02/primary_doc.xml">x</a>'
           '<a href="/Archives/edgar/data/1/2/primary_doc.xml">y</a>')
    assert s.xml_doc_from_index(idx) == "/Archives/edgar/data/1/2/primary_doc.xml"


def test_parse_13dg_per_reporting_person():
    xml = """<edgarSubmission><formData><coverPageHeader>
      <securitiesClassTitle>Common Stock</securitiesClassTitle>
      <eventDateRequiresFilingThisStatement>05/31/2026</eventDateRequiresFilingThisStatement>
      <issuerInfo><issuerCik>0001004989</issuerCik><issuerName>Test Corp</issuerName>
      <issuerCusipNumber>784933103</issuerCusipNumber></issuerInfo>
      <designateRulePursuantThisScheduleFiled>Rule 13d-1(c)</designateRulePursuantThisScheduleFiled>
    </coverPageHeader>
    <coverPageHeaderReportingPersonDetails><reportingPersonName>Fund A</reportingPersonName>
      <citizenshipOrOrganization>DE</citizenshipOrOrganization><reportingPersonBeneficiallyOwnedNumberOfShares>
      <soleVotingPower>100.00</soleVotingPower><sharedVotingPower>0.00</sharedVotingPower>
      <soleDispositivePower>100.00</soleDispositivePower><sharedDispositivePower>0.00</sharedDispositivePower>
      </reportingPersonBeneficiallyOwnedNumberOfShares>
      <reportingPersonBeneficiallyOwnedAggregateNumberOfShares>1,000.00</reportingPersonBeneficiallyOwnedAggregateNumberOfShares>
      <classPercent>7.5</classPercent><typeOfReportingPerson>IA</typeOfReportingPerson>
    </coverPageHeaderReportingPersonDetails>
    <coverPageHeaderReportingPersonDetails><reportingPersonName>Person B</reportingPersonName>
      <classPercent>5.1</classPercent><typeOfReportingPerson>IN</typeOfReportingPerson>
    </coverPageHeaderReportingPersonDetails></formData></edgarSubmission>"""
    meta = {"filed_date": "2026-10-21", "accession": "A-1", "form": "SCHEDULE 13G", "cik": 2157290}
    rows = s.parse_13dg(xml, meta)
    assert [(r["person_name"], r["percent"], r["person_type"]) for r in rows] == [
        ("Fund A", 7.5, "IA"), ("Person B", 5.1, "IN")]
    a = rows[0]
    assert a["issuer_cik"] == 1004989 and a["issuer_cusip"] == "784933103" and a["event_date"] == "2026-05-31"
    assert a["shares"] == 1000.0 and a["sole_voting"] == 100.0 and a["filer_cik"] == 2157290


def test_13d_issuer_cik_tag_spelling():
    import sec_filings as sf
    xml = "<issuerInfo><issuerCIK>0000320193</issuerCIK><issuerName>Apple Inc.</issuerName></issuerInfo>"
    rows = sf.parse_13dg(xml + "<reportingPersonInfo><reportingPersonName>X</reportingPersonName></reportingPersonInfo>",
                         {"filed_date": "2026-10-20", "accession": "a", "form": "SCHEDULE 13D", "cik": 1})
    assert rows and rows[0]["issuer_cik"] == 320193


AFTER = datetime(2026, 12, 13, tzinfo=timezone.utc)   # どの日の一覧も公開済みのはずの時刻


def test_index_outcome_does_not_mistake_a_block_for_a_holiday():
    mon, sat, thanksgiving = date(2026, 11, 9), date(2026, 11, 7), date(2026, 11, 26)
    assert s.index_outcome(mon, 200) == "ok"
    assert s.index_outcome(sat, 403) == "absent"                       # 土日は一覧が無い
    assert s.index_outcome(thanksgiving, 403, "<Error><Code>AccessDenied</Code>") == "absent"   # 平日の祝日
    assert s.index_outcome(thanksgiving, 404) == "absent"
    assert s.index_outcome(mon, 403, "Request Rate Threshold Exceeded") == "error"
    assert s.index_outcome(mon, 403, "Your Request Originates from an Undeclared Automated Tool") == "error"
    assert s.index_outcome(thanksgiving, 403, "Request Rate Threshold Exceeded") == "error"   # 遮断は祝日でも遮断
    assert s.index_outcome(mon, 500) == "error"
    assert s.index_outcome(mon, None) == "error"


def test_weekday_without_index_is_not_a_holiday():
    # 祝日でない平日に一覧が無い（403/404）のは「一覧なし」ではない。0件で済みにすると、その日の提出が空のまま残る
    tue = date(2026, 12, 8)
    assert s.index_outcome(tue, 403, "<Error><Code>AccessDenied</Code>", now=AFTER) == "missing"
    assert s.index_outcome(tue, 404, now=AFTER) == "missing"
    # まだ公開前（米東部のその日の夜より前）は、取れていないのではなく待つだけ
    assert s.index_outcome(tue, 403, now=datetime(2026, 12, 9, 2, tzinfo=timezone.utc)) == "pending"
    assert s.index_outcome(tue, 403, now=datetime(2026, 12, 9, 11, tzinfo=timezone.utc)) == "missing"
    # 臨時の休業日（設定で足す）は祝日と同じ扱い
    assert s.index_outcome(date(2025, 12, 26), 403, now=AFTER, extra_closed=("2025-12-26",)) == "absent"
    assert s.index_outcome(date(2025, 12, 26), 403, now=AFTER) == "missing"


def test_us_federal_holidays():
    h = s.us_federal_holidays(2026)
    assert h == {date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 5, 25), date(2026, 6, 19),
                 date(2026, 7, 3), date(2026, 9, 7), date(2026, 10, 12), date(2026, 11, 11), date(2026, 11, 26),
                 date(2026, 12, 25)}                                    # 7/4 が土曜なので 7/3（金）に振り替え
    assert date(2027, 12, 31) in s.us_federal_holidays(2027)            # 2028-01-01 が土曜 → 前年の 12/31
    assert date(2023, 1, 2) in s.us_federal_holidays(2023)              # 元日が日曜 → 1/2（月）
    assert not s.is_closed_day(date(2026, 12, 8)) and s.is_closed_day(date(2026, 12, 12))


COMPANY = ("Description:           Daily Index of EDGAR Dissemination Feed by Company Name\n"
           "Last Data Received:    December 8, 2026\n\n"
           + "Company Name".ljust(62) + "Form Type".ljust(12) + "CIK".ljust(12) + "Date Filed".ljust(12) + "File Name\n"
           + "-" * 141 + "\n"
           + "MEDALLION FINANCIAL CORP".ljust(62) + "8-K".ljust(12) + "1000209".ljust(12) + "20261208".ljust(12)
           + "edgar/data/1000209/0001193125-26-427818.txt\n"
           # 書類の種類が列の幅（12字）より長いと、CIK の列に空白なしでくっつく
           + "SPAR GROUP, INC. AND A VERY LONG NAME CUT AT SIXTY CHARACTE".ljust(62) + "SCHEDULE 13G/A" + "1004989".ljust(12)
           + "20261208".ljust(12) + "edgar/data/1004989/0002157290-26-000002.txt\n"
           + "BROKEN LINE WITHOUT FILE\n")


def test_company_index_reads_like_master():
    rows, names = s.parse_master(s.company_to_master(COMPANY), date(2026, 12, 8))
    assert [(r["cik"], r["form"], r["accession"]) for r in rows] == [
        (1000209, "8-K", "0001193125-26-427818"), (1004989, "SCHEDULE 13G/A", "0002157290-26-000002")]
    assert names == {1000209: "MEDALLION FINANCIAL CORP",
                     1004989: "SPAR GROUP, INC. AND A VERY LONG NAME CUT AT SIXTY CHARACTE"}
    assert s.index_url(date(2026, 12, 8), "company").endswith("/daily-index/2026/QTR4/company.20261208.idx")


class _R:
    def __init__(self, status, text=""):
        self.status_code, self.text = status, text


def _getter(table):
    asked = []

    def get(url):
        asked.append(url.rsplit("/", 1)[-1])
        return table.get(url.rsplit("/", 1)[-1].split(".")[0])
    return get, asked


def test_read_daily_index_falls_back_to_company_index():
    tue, denied = date(2026, 12, 8), _R(403, "<Error><Code>AccessDenied</Code></Error>")
    get, asked = _getter({"master": denied, "company": _R(200, COMPANY)})
    outcome, text, src = s.read_daily_index(get, tue, now=AFTER)
    assert (outcome, src) == ("ok", "company") and len(s.parse_master(text, tue)[0]) == 2
    get, _ = _getter({"master": denied, "company": denied})             # 両方無い営業日は済みにしない
    assert s.read_daily_index(get, tue, now=AFTER)[0] == "error"
    get, _ = _getter({"master": denied, "company": _R(200, "garbage")})  # 読めない company は空で済みにしない
    assert s.read_daily_index(get, tue, now=AFTER)[0] == "error"
    get, asked = _getter({"master": denied})                             # 祝日は company を見に行かない
    assert s.read_daily_index(get, date(2026, 11, 26), now=AFTER)[0] == "absent" and asked == ["master.20261126.idx"]
    get, _ = _getter({"master": _R(200, MASTER)})
    assert s.read_daily_index(get, tue, now=AFTER)[:3:2] == ("ok", "master")


def test_too_many_misses_threshold():
    assert not s.too_many_misses(100, 4)      # 少数の欠けは許す
    assert not s.too_many_misses(100, 20)     # 2割ちょうどまでは許す
    assert s.too_many_misses(100, 21)
    assert not s.too_many_misses(3, 3)        # 件数が少ない日は判断しない
