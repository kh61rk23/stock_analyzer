# stock_analyzer — AIエージェント保守手順書（AGENT-1）

このリポジトリで Claude Code 等のAIエージェントが作業する際の標準手順。
構成管理資料の正本は `../02_Configuration_Management/`（フォルダの案内は `00_README.md`）。
- 設計書: `01_設計書/`（SPEC_core.md / SPEC_db_schema.md / SPEC_investment_dept.md / 詳細設計書.md / 俯瞰図.md / UML_シーケンス図集.md）
- 台帳: `02_台帳・リファレンス/`（MODULE_INDEX.md / CONFIG_REFERENCE.md / MODULE_DISCOVERY_GUIDE.md）
- 運用手順: `03_運用手順/` ／ 進捗: `04_進捗管理/`（TODO_LIST.md / MAINTENANCE_PACKET.md）
- 提案・検証記録: `05_提案・検証記録/` ／ BI: `06_BI基盤/` ／ BQスナップショット: `07_DBスキーマ/`
- 認証情報: `09_認証情報_同期対象外/`（git に入れない） ／ 旧資料・退避: `99_old/`（退避は `99_old/bk/`）
- CHANGELOG は 2026-09-26 に凍結（`04_進捗管理/CHANGELOG_凍結_20260926.md`）。変更履歴は board の開発ログ台帳へ移設。
- 構成管理資料は**公開しないため repo（git）に無い**。置き場は BigQuery の `private.state_files`（`state_store.py`）。
  Mac の作業コピーの `構成管理資料/` は 02 の写し（git 管理外・直接編集しない。手順5で BQ へ保存する）。
  投資部の部則（`investment_dept/`）も同じく git に無く、BQ に置く。審議スキル（invest-*）の正本は Claude にアップロードした投資部プラグイン（kenta-b-investment）。

### クラウドの開発セッション（Mac の 02 が無い環境）で資料を読む・直す

- 読む: `python3 state_store.py restore --prefix 構成管理資料/ --force`（BQ 認証が要る。環境変数 `BQ_CREDENTIALS`。
  依存は `python3 -m pip install -q --ignore-installed packaging -r requirements-invest.txt`）。
  repo 直下に `構成管理資料/` ができる（.gitignore 済み。commit しない）。部則は `--prefix investment_dept/`
- 直したら戻す: `python3 state_store.py save --paths 構成管理資料/ --source cloud-docs --no-baseline --force`
  （手元に無い資料は BQ で削除扱いになる。必ず restore してから直すこと。手元に1件も無ければ save は止まる）
- 正本は Mac の 02。Mac 側の `tools/sync_config_docs.py --apply` が 02 から上書き保存するので、クラウドで直した資料は
  そのままだと次の同期で 02 の版に戻る。**最後の報告に「直した資料の一覧」（パスと要点）を書く**。利用者（または Mac 側の
  セッション）が `restore` で取り出して 02 に取り込む

## 絶対禁止

- **`../stock_analyzer-main_bk` を変更しない**（バックアップ。読むのは可）
- APIキー・トークンのコード内ハードコード（`os.getenv()` + GitHub Secrets 経由のみ）
※資料に記載は可とする。
- 認証情報ファイル（`*_key.json`・`*pass.json`・`O-auth*`・`client_secret*`・`GITHUB_SECRETS_LEDGER.md`）を git 管理下（01_System 配下を含む）に置かない。置き場は `../02_Configuration_Management/09_認証情報_同期対象外/` に限る。同期は `tools/sync_config_docs.py` の除外リストを必ず通すこと
- `git add -A`・`git commit -a` で commit しない（対象ファイルを明示して add する）。Mac の作業コピーの `stock_data/` は
  obsidian_sync が同期用 clone から写したミラーで、Actions の最新より古いことがある。まとめて commit すると状態ファイルを巻き戻す
- config.py のモジュールレベル重複定義（Pythonは後勝ち上書きで黙って壊れる。
  2026-06 に LEADING_INDICATOR_RULES 三重定義で先行指標7本が無効化されていた実害事例）

## セッション開始時（改修着手前に必ず）

```bash
python3 maintenance_packet.py   # 全監査+台帳+直近変更を MAINTENANCE_PACKET.md に集約
```
総合判定が ❌ なら、依頼内容より先に監査NGの修復を提案すること。

## コメントの書き方（2026-10-07 利用者方針）

- コードのコメントには「今どう動くか」と「なぜそうしているか（知らずに直すと壊れる理由）」だけを書く。
- 日付・「旧実装は〜だった」・バッチ/Wave番号・誰の指示か、といった**経緯は書かない**。経緯は
  開発ログ（`devlog.py add`）とコミットメッセージに書く。過去分は G-dev `41_stock_analyzer_コード内修正履歴.md` に移設済み。
- コメントだけを直したときは `python3 tools/history_comments.py same-code <rev>` でコード（AST）が変わっていないことを確かめる。

## 役割分担（2026-10-08 利用者方針）

複数タスクにまたがる開発は役割を分け、上位モデルから下位へ移譲する。
- 構想（仕様・判断）: Opus 5.5 ／ 実装: Sonnet 5.5
- レビュー: 機械的検査＝Haiku 5.5（テスト・監査・構文・AST比較）→ 論理レビュー＝Sonnet 5.5（仕様との突き合わせ・中身の誤り）
- 最終確認: Opus 5.5（実データでの確認、スコア・取り込み・外部API規約に関わる判断）
- Haiku は量が多く判断の軽い作業にも使う: Actions ログの一次仕分け、広い grep、定型の文書更新（MODULE_INDEX・開発ログ・案件台帳）。
- Workflow では agent の model に 'sonnet' / 'haiku' を指定し、1エージェントの担当は小さく切る（長いと止まる）。

## 改修ループ（診断 → 修正 → 監査 → ドキュメント同期）

| 変更対象 | 変更後に必ず実行 |
|---|---|
| config.py | `python3 config_audit.py`（CRITICAL=exit 1） |
| stock_analyzer_main.py | `python3 pipeline_registry_gen.py`（registry再生成）→ `--audit` |
| results["新キー"] の追加 | results_schema.py の SCHEMA に追記 → `python3 results_schema.py --audit` |
| 純粋ロジック（計算・分類・パース） | tests/ にテスト追加 → `python3 -m pytest tests/ -q` |
| 任意の .py | `python3 -m py_compile <file>` + pyflakes（未定義名0を維持） |

完了時:
1. `python3 -m pytest tests/ -q` 全通過を確認
2. 開発ログ台帳に記録（2026-09-26〜。CHANGELOG.md は凍結）:
   `python3 ~/Documents/Obsidian_Local/Vault2_ClaudeCode_Local/board/devlog.py add --project stock_analyzer --kind 修正 --title "…" --detail "…" --files a.py --commit abc1234`
   （board「システム › 開発」/dev で全プロジェクト横断に見られる）
3. **構成管理資料を必ず更新する**（2026-10-03 利用者指示：改修のたびに更新。正本は `../02_Configuration_Management/`。BigQuery へは手順5で保存する）
   - `../02_Configuration_Management/02_台帳・リファレンス/MODULE_INDEX.md`：追加・変更したモジュールとワークフローの行
   - `../02_Configuration_Management/01_設計書/SPEC_db_schema.md`：テーブル・列・書き手・実測行数（§0-1）を変えたら必ず（更新前は `99_old/bk/設計書/` に退避）
   - `../02_Configuration_Management/02_台帳・リファレンス/CONFIG_REFERENCE.md`：`python3 config_reference_gen.py` で再生成（手編集しない）
   - `../02_Configuration_Management/07_DBスキーマ/bq_all_schemas_<日付>.json`：BQの表・列を変えたら取り直す
   - `../02_Configuration_Management/01_設計書/SPEC_core.md`：処理の流れ・構造を変えたら
   - `../02_Configuration_Management/06_BI基盤/`：BI のマート・テンプレを変えたら（TEMPLATE_CATALOG.md は `python3 bi/tools/gen_template_catalog.py` で再生成）
   - 残タスクは board のタスク（`Vault2_ClaudeCode_Local/board/tasks/`・department G-dev・`board/ui/srv/tasks_data.py` の `create_task`）だけに書く。
     `04_進捗管理/TODO_LIST.md` は完了・中止の要約と決定済み事項だけを持ち、残タスクを書かない（二重管理で更新漏れが出るため）。
     調査・提案のレポートは `05_提案・検証記録/` に置く
4. **開発ダッシュボードを更新する**：board の G-dev `10_案件台帳.md` の stock_analyzer 行
   （概要・現在地／次アクション）を最新にする（開発ログ＝/dev の明細と、台帳＝現在地の両方）
5. **構成管理資料を BigQuery へ保存する**（改修のたびに最新版を保存。資料は公開しないため git には入れない）
   - `python3 tools/sync_config_docs.py` で dry-run の内容を確認してから `python3 tools/sync_config_docs.py --apply` を実行する
   - 02 → `構成管理資料/`（作業コピー内・git 管理外）へ写し、`state_store.save_scoped` で BQ の `private.state_files` へ保存する
     （load job だけ・無料）。commit・push はしない。BQ 認証は `GOOGLE_APPLICATION_CREDENTIALS` 等（run_apps.sh と同じ鍵）
   - 02 側でファイルを移動・改名・削除したときは `--prune` を付ける（02 に無い `構成管理資料/` のファイルを消し、BQ に削除の印を付ける。
     dry-run で「削除予定」を確認してから）。`--prune` なしでは BQ の資料は消えない
   - 認証情報らしいファイルは同期しない（除外は tools/sync_config_docs.py の EXCLUDE_NAME_PATTERNS と EXCLUDE_DIRS）。秘密情報を検出したら何もコピーせず中止する
   - 中止（exit 1・2）や「BQ に保存できなかった」（exit 7）は表示された理由を利用者に報告する。除外リストの書き換えで通さない
   - `構成管理資料/`・`investment_dept/`・`.claude/skills/invest-*` は config の `STATE_STORE_PATHS` に入れない
     （Actions の save が「手元に無い」を削除と見なして BQ の資料を消すため）

## このシステムの構造（30秒）

- エントリ: GitHub Actions。取得（fetch_jp_filings.yml・08:17 JST・EdinetDB の 08:00 更新の後）が終わると daily_run.yml が
  連鎖して起動する（workflow_run）。定時 cron "17 0 * * 1-6"（09:17 JST）と予備（13:17 の1回）は保険
  → run_headless.py → stock_analyzer_main.run_all_tasks()（月曜は自動で weekly モード）
  ※ 日曜は市場が動かないため停止。public リポジトリなので Actions の分数に上限は無い。
    gate ジョブ（tools/run_gate.py）が「今日（JST）分析ジョブが実行中・成功の回がある／取得が実行中／日曜」なら見送る。
    gate が見送った回も workflow は success で終わるので、数えるのは本処理ジョブの結論。
    月曜の weekly 判定・「今日」は日本時間（連鎖で起動すると UTC では前日のことがあるため）。
    GitHub の定時実行は実測で1〜4時間遅れたり捨てられたりする（:17 にずらしても起きる）。
- 設定SSOT: config.py（BLOCK 0〜63・他moduleをimportしない）
- パイプライン宣言: pipeline_registry.json（108ステージ・AST自動生成・手動編集禁止）
- データ契約: results_schema.py（150キー）
- 日本株スクリーナー: 全上場の一次採点（screener_universe.py・既存の評価部品を全上場に当てる・時価総額で足切りしない）→ 上位だけ二次評価（stock_screener.py）
- 米国株スクリーナー: 同じ形。全上場の一次採点（us_screener_universe.py・観点は日本と揃える）→ 上位200社だけ二次評価（us_stock_screener.py）
- 投資審議: 日次で審議キューを BQ invest.deliberation_queue へ（deliberation_queue.py）→ Claude Code クラウド定時実行（隔週）が投資部プラグインの invest-dept スキル（クラウド審議モード）で4エージェント審議し invest.deliberations へ登録。
  審議スキルの正本は Claude にアップロードした投資部プラグイン（kenta-b-investment）。routine はアカウントのプラグインとして自動で読み込む（BQ のスキル複製は 2026-12-03 から同期しない。残っている古い版は読まない）。
  部則の正本は vault の B-investment。git には入れず、obsidian_sync rules → tools/sync_invest_rules.py が BQ `private.state_files` へ保存する。
  routine は最初に `python3 state_store.py restore --prefix investment_dept/ --force` で部則を取り出して読む（取り出した写しは直接編集しない）
- 観測性: module_ledger.py（実行台帳・連続失敗アラート・配線漏れ検出）
- 投資部連携: agent_packet_exporter.py → Obsidian vault（B-investment）
- ローカル同期: obsidian_sync.py（GitHub→Mac→iCloud vault / launchd は setup/ 参照）

## 過去の重大バグのパターン（再発検知の勘所）

1. **サイレント失敗**: try/except が握り潰す → 実行台帳の「記録なし」「連続失敗」を見る
2. **幻のAPI**: 呼び出し側が期待する関数が未実装（ImportError/AttributeError が握り潰される）
   → 動的ロード属性契約の検査（pipeline監査が検出）
3. **producer/consumerキー不整合**: results の書き手と読み手でキー名が違う
   → results_schema --audit が検出
4. **到達不能コード**: return の後ろに処理が残る → AST検査
5. **mode名をモジュールキーとして渡す**: `_in_mode("weekly")` はモード名であり
   DAILY/WEEKLY_MODULES のどちらにも無いため**常に False**。そのブロックは
   一度も実行されない（2026-09 に求人票/役員転職/施設着工の3件が該当し、
   対応する BQ テーブルが作成以来ずっと0行だった）
   → `tests/test_bq_wiring.py` が機械検査する。2026-10 に `_in_mode("all")` でも同じ事故
     （13F が導入以来未実行・us.institutional_positions 0行）。現在は「_in_mode に渡すキーは
     DAILY/WEEKLY_MODULES に登録済みか、廃止済みリストにあること」まで検査している
6. **外部APIの間隔なし連打**: 送信間隔を空けずGETを連発すると429を誘発し、
   その再試行が日次予算を食い潰して全件失敗する。さらに予算切れパスで
   `last_error` を立て忘れると呼び出し側の打ち切りが発火せず空振り周回する
   （2026-09 に edinetdb 0/11・fudosandb 0/45 の実害）
7. **yfinance の MultiIndex 逆参照**: `group_by="ticker"` の DataFrame は
   level0=ticker。`data["Close"][ticker]` は KeyError になり except で
   全銘柄が黙って捨てられる。正しくは `data[ticker]["Close"]`
8. **インデント1段による自己上書き**: `else:` を伴わない後始末行が
   成功側ブロックの末尾に紛れ込み、直前に入れた値を毎回潰す。
   集計値（signal_score 等）は先に算出済みのため**表向きは正常に見え**、
   その内訳を読む側だけが全滅する。2026-09 に signal_aggregator の
   `components[cat] = None` が該当し、初版から5ヶ月半のあいだ
   ml_meta が0行・地政学アラートが未発火だった
   → 「集計値は出ているのに内訳が空」を疑う。
     `tests/test_signal_components_survive.py` が機械検査する
9. **監視側が実態からずれて常時アラート**: 鮮度・SLA・死活の監視が
   産出側のパス／キー／更新周期とずれると、毎日アラートが出続けて
   誰も見なくなる（オオカミ少年化）。2026-09 に cache_freshness が
   71日連続 alert（パス3件・時刻キー1件・半減期1件のズレ）
   → 監視項目を足すときは**産出側の実ファイルを1度は開いて確認**する。
     「未生成」と「陳腐化」は別状態として扱うこと
10. **文字列で組み立てたSQLの構文エラー＋失敗の格下げ**: f文字列でMERGE文を組む箇所で
   `STRUCT<` の `<` が抜け（JSON列には文字列リテラルを渡し）、全件が構文エラーだった。
   しかも呼び出し側が「書けなかった」を warn 扱いにして終了コード0を返し、月次台帳は毎月
   success。geopolitics.company_country_exposure / country_profile が導入以来0行（2026-10-03 発覚）
   → SQL生成関数を足したら **BQ MCP の dryRun で構文と型を一度通す**。
     「抽出できたのに書けなかった」は失敗として返す

## データが入らない系の調査手順（BQ実データ起点）

「DBに入るはずのデータが入っていない」を疑うときの定石。
詳細な手順と判断基準は skill `stock-analyzer-refit` に記載。

1. **BQの実測から入る**（推測から入らない）。MCPコネクタで各データセットの
   `__TABLES__` を引き、行数と最終更新日を一覧化する。メタデータ参照なので
   `totalBytesBilled=0`＝**課金されない**。
   ```sql
   SELECT table_id, row_count, DATE(TIMESTAMP_MILLIS(last_modified_time))
   FROM `<project>.<dataset>.__TABLES__` ORDER BY row_count
   ```
   ※ プロジェクトは `stock-analyzer-edinet`。MCPのクエリでは
     テーブル参照のバッククォートを外す（付けると引数が届かないことがある）
2. 0行テーブルごとに、コード側に**書き込み処理があるか**を grep で分類する。
   - 書き込み処理あり → **配線漏れ**（要修正）
   - `edinet_bq_schema.py` にDDLがあるだけ → 予約テーブル（対応不要）
   - `_p1` など後継テーブルが稼働中 → 旧テーブル（対応不要）
3. 配線漏れは producer 側を疑う。**consumer だけ実装済み**というパターンが多い
   （例: `base_agent.get_policy_support_bonus()` は配線済みなのに
   `run_nedo_selection_scraper()` がどこからも呼ばれていなかった）
4. **出力ファイルと永続化データの項目差分**を突き合わせる。md/json に出ている
   のにDBにもJSONにも残らない項目は、その日を過ぎると永久に失われる
   （2026-09 の銘柄md調査では14項目が該当。DB移管提案の決め手になった）

## 課金ガード（Google Cloud）

**大原則: BigQuery は「1日のクエリ量の上限」と「本数」の両方で止まる。**
上限は QueryUsagePerDay 30.7GiB/日（16:00 JST に戻る）・無料枠は 1TiB/月。普段の日は 5〜10GiB。
BQ は**参照テーブル1つにつき最低10MB**を課金するので本数も効き、本文などの大きな表（数GB）は
1回のまとめ読みでも 0.4GB 前後を読む。上限を使い切ると翌日16時まで取得・分析・メールが止まる。

### 開発時のクエリのルール（2026-10-30 利用者指示）
- **確かめるためのクエリも数える**。件数・更新時刻は `get_table` のメタデータ、使用量は INFORMATION_SCHEMA・
  `list_jobs`、表の形は `list_rows` で見る（どれも無料）。SELECT で数えに行かない。
- **新しい SQL は dryRun でバイト数を見てから**流す。見込みより大きければ絞り込み（パーティション・日付の範囲）を直す。
  集計したビューの上からの絞り込みは効かないので、日付で絞るなら表関数にする。
- **大きな表のまとめ読みは1回だけ**にして手元（scratchpad）に保存し、試算はそこで繰り返す。
- **毎日の処理に足すクエリは、1回あたりの量×回数を見積もってから**入れる。会社ごとの MERGE・INSERT はまとめて1本にする。
- **試しは成功するまとめ読みで**。失敗したら1件ずつ引く予備の経路には落とさず止める。裏に回した実行は放置しない。
- 同じ処理を1日に何度も起動しない（予備の起動は、その日に済んでいれば BQ を読まずに抜ける）。

実測での確認方法（**INFORMATION_SCHEMA は課金されない**）:

```sql
-- 日別の課金バイトとクエリ本数
SELECT DATE(creation_time) d, COUNT(*) jobs,
       ROUND(SUM(total_bytes_billed)/POW(1024,3), 3) gb_billed,
       ROUND(SUM(total_bytes_processed)/POW(1024,3), 3) gb_processed
FROM `region-asia-northeast1`.INFORMATION_SCHEMA.JOBS_BY_PROJECT
WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
  AND job_type = 'QUERY'
GROUP BY d ORDER BY d DESC
```

`gb_billed` が `gb_processed` を大きく上回っていたら10MB下限が支配的、
すなわち**N+1が残っている**サイン（2026-09-10 時点で 6.9GB vs 3.0GB だった）。
本数の内訳は同じテーブルを `GROUP BY query の先頭130文字` で集計する。
※ `ontology` と `us` データセットは location=US のため
  `region-us`.INFORMATION_SCHEMA を別途見る。

- `BQ_MAX_BYTES_BILLED`（既定10GB/クエリ）が全クエリに効く。
  これは**事故を止めるだけ**で、本数由来の費用には効かない
- **ループ内でBQを引かない**。銘柄・業種ごとに引くと本数がそのまま費用になる。
  集約済みの入口（2026-09）:
  - `get_tickers_by_sector_bulk()` — 業種ticker 33本 → 1本
  - `prefetch_real_estate_holdings()` — 保有不動産 85本 → 1本
  - `prefetch_latest_financials()` — 最新期財務 85本 → 1本
  - `prefetch_company_analysis_bundles()` — 業種分析バンドル 33本 → 1本
  - `geo_signal.prefetch_exposures()` — 権益 85本 → 1本
  先読みの起点は `base_agent.resolve_sector_tickers()` の業種ticker一括解決
  直後。1実行で触る銘柄が全部確定する唯一の場所なので、銘柄別のBQ参照を
  足すときはここに先読みを追加する。**該当行が無い銘柄も空で埋めること**
  （埋めないとキャッシュミスで個別クエリに逆戻りする）
- Google CSE: 無料枠100件/日。超過分は課金されるため
  `B5_PAID_MEDIA_SEARCHER_CSE_CALL_LIMIT`（既定90）で打ち切る
