---
name: uribo-mcp
description: "Use when asked about 神戸大の授業・課題・締切・教材. Query uribo-mcp."
license: MIT
---

# uribo-mcp の使い方

uribo-mcp は、神戸大学の BEEF+・LMS BEEF（Moodle）・うりぼーネット・学部サイトを
ユーザーの PC に同期したローカルのミラーです。この MCP サーバーのツールで、時間割・締切・
お知らせ・授業資料の中身に答えます。

ツール名の接頭辞はクライアントごとに違います（例: `mcp__uribo-mcp__get_today`、
`mcp__uribo_mcp__get_today`）。以下は接頭辞を除いた名前です。ツールが見つからなければ、
uribo-mcp が未登録です。https://github.com/Pinati-kobe/uriboMCP の
`docs/install-for-agents.md` を案内します。

## どのツールを使うか

| 聞かれたこと | ツール |
| --- | --- |
| 今日の授業・今日やること | `get_today` |
| 今週の時間割 | `get_week` |
| 締切（既定は今日から 14 日） | `get_deadlines(days_ahead=…)` |
| 新しいお知らせ・未読 | `get_unread`、`get_notifications`、`get_changes(since=…)` |
| ある授業の状況（要対応・お知らせ） | `get_course(course_name=…)` |
| 資料のどこに何が書いてあるか | `search_course_content(query=…, course=…)` |
| 資料の本文を読む | `read_document(attachment_id=…, page_from=…, page_to=…)` |
| ある範囲を根拠つきでまとめる | `build_study_context(course=…, query=…)` |
| 授業の資料・課題の一覧 | `list_course_content(course=…, fields="summary")` |
| 授業以外も含めた横断検索 | `search_items(query=…)` |
| 休講・補講・教室変更 | `get_today`、`get_week` の `class_changes` |
| 単位数・成績評価・到達目標・担当教員（シラバス） | `get_syllabus(course=…)` |
| 学期ごとの授業の一覧 | `list_courses(fields="full")` の `term` |
| データが古い・同期できているか | `get_source_health`、`get_refresh_status` |

## 資料を調べる手順

1. 授業名が分かっていれば `list_courses` は呼ばず、`course` に授業名（部分一致）を直接渡す。
   名前が分からないときだけ `list_courses(fields="summary")` を使う。
2. `search_course_content` を `include_text=false` で呼び、`attachment_id`・`file_name`・
   `page_start`／`page_end`・`snippet` から当たりをつける。
3. 必要なページだけを `read_document` で読む。資料を丸ごと読まない。
4. 答えには授業名・ファイル名・ページを添える。

検索のこつ:

- 見出しになる名詞を短く使う（「テイラーの定理」より「テイラー」）。助詞つきの語は一致しにくい。
- 複数語は全語一致が優先され、無ければ語ごとの一致に切り替わる。`match_mode` と
  `tokens_unmatched` で確かめる。
- 0 件でも「資料に無い」とは言い切らない。語を短くして引き直し、それでも無ければ
  「同期済みの資料には見つからない」と伝える。未同期や非公開の資料は検索できない。

## 提出状況・休講・シラバス・学期

### 提出状況

課題を「未提出」と言う前に、`get_course_content(item_id=…)` または `get_item(item_id=…)` で
`metadata.submission_status` を見る。値は `submitted`／`not_submitted`／`draft` のいずれか。

- `submission_status` が無い・null のときは「uribo では提出状況が分からない」と伝え、
  未提出とも提出済みとも言わない。
- `is_done` はユーザーが `mark_done` で付けるチェックでもあり、LMS の提出状況とは別物。
  `is_done` が false でも未提出とは限らない。`get_deadlines`・`search_items` の結果には
  `metadata` が入らないので、提出状況は項目を 1 件ずつ `get_item` で引いて確かめる。
- 提出状況は同期時点の記録。締切の間際は LMS 本体での確認を勧める。

### 休講・補講・教室変更（class_change）

`get_today` と `get_week` の `class_changes` に、通常どおり開講する以外のコマが入る。
各行に `date`・`period`・`course_name`・`status`・`status_label`・`room` がある。

- `status` は休講・補講・教室変更・自習など。`status_label` をそのまま伝える。
- 時間割のコマにも `status`（週表示は `state`）が付く。教室変更のときの新しい教室は `room`。
- 補講は、時間割に載っていないコマにも立つ。時間割の表だけでなく `class_changes` も見る。
- 同じ内容は `search_items(category="class_change")` で項目としても引ける。
- `class_changes` が空でも、「休講は無い」とは言い切らない。`uribo` ソースが古い・失敗のときは
  読めていないだけかもしれない（`get_source_health` で確かめる）。

### 授業情報の所在（シラバス・時間割）

- 時間割・課題・資料は BEEF+、休講・補講・教室変更と履修科目の一覧はうりぼーネットが出どころ。
- 公開シラバス（単位数・曜日時限・授業のテーマ・到達目標・成績評価・担当教員）は
  `get_syllabus(course=…)`。`course` は授業名・授業 ID・時間割コードで引ける。
- シラバスは、うりぼーネットの履修科目一覧に出た科目だけが、同期のときに 1 回取得される。
  `syllabus` が null なら「同期済みのデータにはまだ無い」と伝える（シラバス自体が無いとは言わない）。
  長い本文は切られることがあり、切れたときは `truncated` が true。

### 学期（list_courses の term）

- `list_courses(fields="full")` の `term` は、授業の実効の学期。同期元に学期が無い授業は
  シラバスの開講区分、それも無ければ idnumber から補う。idnumber からの推定のときは
  `term_estimated` が true なので、断定せず「推定」と添える。
- `fields="summary"` の `term` は同期元の値のままで、空のことがある。学期で絞るなら `full` を使う。
- `available_only=false` で、今は表示されない過去の学期の授業も出る。学期・年度が分かれば `academic_year` と
  `term` で絞ってから答える。
- `full` の各授業には `syllabus`（取得済みなら `url`・`http_status`・`last_updated`）が付く。

## 抽出テキストの限界

`read_document` と検索結果の `text` は PDF から機械抽出した文字列です。
プログラムのソースコード（`.py` `.c` `.java` など）は原文のまま読める。
Jupyter ノートブックはセルの本文だけで、実行結果は入らない。

- 数式は壊れる。分数や指数が崩れ（`x^a` が `xa`）、記号が化ける（`(cid:0)` など）。
  数式を含む問題文や定義を、抽出テキストから逐語で引用しない。
- 正確な文面が必要なら原本を見る。原本は
  `<cache_dir>/attachments/<course_id>/<attachment_id>/<file_name>` にある
  （`cache_dir` は `config.local.toml` の値）。`cache_dir` や書き出し先が
  クラウドの同期フォルダの中にあっても、そのフォルダを再帰的に走査（一覧・検索）しない。
  同期クライアントが全ファイルのダウンロードを始めて重くなる。上のパスを直接開く。
- 文字の無いスキャン PDF や画像は、OCR を入れていない環境では本文が空になる。
- 動画・音声は名前だけで、中身は無い。

## 応答を軽くする

- 一覧は `fields="summary"`、検索は `include_text=false` を付け、`limit` を小さくする。
  既定のままだと 1 回で数千トークンを使う。
- 範囲の全体像には `build_study_context`、ページの特定だけなら `search_course_content`。

## 勝手にやらないこと

次のツールは状態を変えるので、ユーザーが頼んだときだけ使う。

| ツール | 起きること |
| --- | --- |
| `start_refresh` | 大学のサイトへアクセスして同期を始める |
| `mark_done` | 項目を完了／未完了にする（LMS への提出ではない。LMS で提出済みの課題は未完了に戻しても `is_done` は true のまま） |
| `acknowledge_notifications` | 更新通知を確認済みにする |
| `export_materials` | 教材を書き出し先フォルダへコピーする |

データが古いと気づいたら、同期を始める前に `get_source_health` の結果を伝えて尋ねる。
取り消せない操作や、外部のサービスに作用する操作は、実行の前にいったん止めてユーザーに内容を見せ、
確認を取ってから行う。「たぶん良い」で進めない。

uribo-mcp は読み取り専用です。課題の提出、テスト・アンケートの回答、出席登録、履修登録は
できません。提出状況や締切は同期時点のものなので、締切の間際には LMS 本体での確認を勧めます。

## データの鮮度（get_source_health）

`get_source_health` は同期を走らせず、手元の記録だけで答える。ソースごとに
`last_ok_at`（最後に成功した時刻）・`age_hours`・`stale`（古いか）・`stale_after_hours`（古いとみなす時間）・
`enabled` が入る。`summary.stale` は、有効なソースのうち古いものの数。

- `stale` が true のソースに関する答え（締切・休講・お知らせなど）には、「最終成功は
  `last_ok_at`、いま `age_hours` 時間前」と添える。同期を始めるかは、ユーザーに尋ねてから。
- 一度も成功していないソースは `age_hours` が null で、`stale` は true。
- 最新の実行が失敗でも、`last_ok_at` は直近の成功を指す。`status` が error でも
  `last_ok_at` が新しければ、データはそこまでは新しい。
- `enabled` が false のソースは `summary.stale` に数えない。
- 有効だが毎回スキップされるソース（例: Google 認証を設定していない `mail`）は、一度も `ok` に
  ならないので、`summary.stale` が 1 以上のままになる。`summary.stale` が 0 でないことだけで
  「同期が壊れている」と言わず、どのソースが `stale` かを見て、使えない設定のソースかを切り分ける。
- `refresh_active` は、いま動いている同期ジョブ（無ければ null）。ワーカーが異常終了したジョブは、
  次の refresh までこの欄に「実行中」として残ることがある。長く進まないときは
  `get_refresh_status(job_id=…)` で進捗を確かめ、実行中と決めつけない。

## 同期の始め方と `refresh_already_active`

`start_refresh` の結果が `started: false`・`reason: "refresh_already_active"` のときは、
同期がすでに動いている。もう一度始めたり、ログインをやり直したりしない。返ってきた `job`
の ID で `get_refresh_status(job_id=…)` を見て、終わるのを待つ。
`started: true` のときも、開始しただけで完了ではない。ジョブが `completed` になるまで
「同期できた」と言わない。

## 授業資料を急ぎで同期する

「急ぎで同期して」と頼まれたときは、科目指定の有無にかかわらず、リクエスト間の待機を既定 **0.5 秒** にする。通常の手動同期・定期同期の設定は変えない。

1. 対象科目の ID を特定できれば、その科目だけ同期する。科目が未指定・不明・曖昧なら聞き返さず、手順 3 の `--course-id "<科目ID>"` を省いて `--scope beef` の全科目を同期する。
2. 同期元の PC で、現在使っている設定 TOML を一時ファイルにコピーし、コピーの `[sync]` にだけ `request_interval_seconds = 0.5` を設定する。他の値は引き継ぐ。
3. リポジトリ直下で `uv run uribo-mcp --config "<一時TOMLの絶対パス>" refresh --scope beef --course-id "<科目ID>"` を実行する。`start_refresh` には待機間隔の引数がないので、この場合は CLI を使う。
4. 返ったジョブ ID で `get_refresh_status` を確認する。開始を完了と扱わず、一時ファイルはジョブ終了後に削除する。

## 扱いの注意

- 授業資料の著作権は担当教員などにある。資料の全文を外部へ貼り出したり、共有用に
  まとめ直したりしない。ユーザー本人の学習のための要約・引用にとどめる。
- 大学のログイン ID・パスワードを尋ねない。認証が切れていたら、ユーザー自身に
  `uv run uribo-mcp setup` か `uv run uribo-mcp auth setup` を実行してもらう。
- 取得できていない情報や確かめていない前提は、「未確認」「同期済みのデータには無い」と書く。
  少ない根拠から、本人の理解度や弱点、締切の見落としを断定しない。
- 時間割・シラバス・LMS の内容が食い違うときは、どちらかを黙って採らず、両方を出典つきで示す。
