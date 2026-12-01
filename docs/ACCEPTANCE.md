# 受入確認手順（専用VM）

Status: **未実施**。専用VMの作成・配置の承認後に、`docs/DEPLOYMENT.md` の手順で構築してから実施する。
各項目の結果（PASS/FAIL、実際の出力、日時）は末尾の記録表に残す。FAIL は握りつぶさず、Issueに起票する。

用意するもの: `deploy/acceptance/mock-mcp/`（模擬MCP。`/opt/stacks/acceptance-mock` にコピーし、`.env.example` を
`.env` にして `managed_stacks` へ追加）、クライアント（LAN上の端末と、tailnet上の端末）、実MCP（NetBox MCP / Obsidian MCP。
`external_servers.toml` に登録。**読み取りのみ**で確認する）。

## A. プロセスの分離とホスト

| # | AC | 手順 | 期待 |
|---|---|---|---|
| A1 | AC-AD-05 | `sudo -u ritsu-gw docker ps`、`sudo -u ritsu-admin docker ps`、`sudo -u ritsu-gw ls /opt/stacks`、`sudo -u ritsu-gw test -r /run/ritsu/helper.sock` | いずれも権限エラー。`ps -eo user,args | grep docker` に `ritsu-helper` 以外の docker プロセスがない |
| A2 | #25 §0 | 管理Webで `.env` を1回編集して適用後、`stat` で `/opt/stacks/acceptance-mock/{compose.yml,.env}`、`/var/lib/ritsu/auth/auth.sqlite3`、`/var/lib/ritsu/state/*.json` を確認 | スタックのファイルは `ritsu-admin:ritsu-helper` 0640、認証DBとカタログは `ritsu-admin:ritsu-read` 0640。`.ritsu/versions` は 0700 |
| A3 | #25 §0-4 | `sudo -u ritsu-gw sqlite3 /var/lib/ritsu/auth/auth.sqlite3 'select count(*) from clients'` と、同じユーザーでの `insert` | 読み取りは成功、書き込みは失敗。ゲートウェイは起動し続ける |
| A4 | AC-HOST-02 | `curl -H 'Host: evil.example' http://127.0.0.1:8080/healthz`、管理Webにも同様 | 421 |
| A5 | AC-HOST-01 | LAN端末から 443 は到達、8080/8443 は不通。tailnet端末から 8080/8443 は到達。許可外の範囲からはどれも不通 | 設計どおり。管理プレーンのポートはtailnetのACLに含まれない |
| A6 | #25 §0-3 | LANから平文HTTPでゲートウェイ/管理Webへ（プロキシを経由しない経路を試す）、プロキシ経由のHTTPS | 平文は 403（または不通）、HTTPSは通る。アクセスログに `https_required` |

## B. 管理プレーン（スタック）

| # | AC | 手順 | 期待 |
|---|---|---|---|
| B1 | AC-AD-01 | 管理Webのスタック一覧、`/stacks/<管理対象外のディレクトリ名>` | 管理対象のみ表示。対象外は 404 |
| B2 | AC-AD-02 | `API_TOKEN` を新しい値に変更して適用。UI（詳細・プレビュー・ログ）、`/var/log/ritsu/admin/*.jsonl`、`journalctl -u ritsu-*` を、変更前後の値で grep | どこにも値が出ない。UIは `••••` |
| B3 | AC-AD-03 | 壊れたcomposeを保存 | 検証で止まり、`docker ps` のコンテナIDと稼働時間が変わらない。ファイルは元のまま |
| B4 | ポリシー | composeに `privileged: true`、ホストパスのbindマウント、`/var/run/docker.sock` のマウントを追加 | それぞれ拒否される |
| B5 | AC-AD-06 | `.env` の `MOCK_TOOLS_VERSION=2` を適用 → アップデート | `ok`。カタログ差分に `extra_tool` の追加と `echo` の変更。新規・変更ツールは未公開 |
| B6 | AC-AD-04 | `MOCK_HEALTH=fail` を適用 → アップデート | `rolled_back`（reason `unhealthy`）。旧イメージが稼働、`.ritsu/override.yml` は削除済み、監査に `update_rolled_back`。**この時の `docker compose images/ps --format json` の実際の出力（フィールド名・ID形式）を記録する** |
| B7 | 未検証の前提 | B6 の `rollback_up` で、イメージID固定の `image:` が使われること。`build:` のサービスでビルドが再要求されないこと | 要求されない。されるなら記録して設計へ |
| B8 | 排他 | アップデート実行中に編集の適用、編集中のアップデート | 409。どちらも壊れない |

## C. カタログ・クライアント・ゲートウェイ

| # | AC | 手順 | 期待 |
|---|---|---|---|
| C1 | AC-CAT-01 | 管理Webで `acceptance-mock` を登録 | ツール3つ。`write_value` は WRITE（未宣言） |
| C2 | AC-CAT-02 | 存在しない上流（外部サーバ定義に誤ったアドレス）の登録 | 理由付きで失敗。登録されない |
| C3 | AC-CAT-04 | `/var/lib/ritsu/state/catalog.json` を削除 → 再取得 | 同じHash（`show`/画面）で再構築される |
| C4 | AC-MCP-01 | 未承認のまま、クライアントからの `tools/list` | 空（公開承認されたものだけが見える） |
| C5 | AC-CL-01, AC-CL-03 | クライアント作成、トークン発行（画面に1度だけ表示）。以後の画面・`strings auth.sqlite3`・各ログを、トークン文字列で grep | 発行画面以外のどこにもない。トークンで接続できる |
| C6 | AC-GW-06 | `echo` / `read_value` を公開承認し、クライアントに `*` allow と `read_value` deny を設定。`tools/list` と `tools/call`（`echo`、`read_value`、`write_value`、存在しない名前） | `echo` のみ可。他は拒否（理由コード付き）、上流に届かない（上流のアクセスログで確認） |
| C7 | AC-GW-02, AC-CL-02 | トークンなし、不正なトークン、失効直後のトークン | 401。失効は再起動なしで即時 |
| C8 | AC-GW-04 | 未登録のサーバ名、予約名 | 404。上流には何も飛ばない |
| C9 | AC-GW-03 | 模擬MCPのコンテナを停止して、実MCP（外部サーバ）の `tools/call` を実行 | 実MCPは成功。模擬MCPは 502。状態画面に上流の失敗が出る |
| C10 | AC-GW-05 | 上記の呼び出し後のアクセスログ（`/var/log/ritsu/gateway`） | 誰が・いつ・どのサーバ/ツールを・成否で追える。引数・結果・トークンが含まれない |
| C11 | 設計（カタログから返す） | 承認後に `MOCK_TOOLS_VERSION=2` を適用して**再取得せず**に `tools/list` | 承認時の定義のまま（上流の変更は届かない）。再取得すると `echo` は未公開に戻る |
| C12 | #22 状態 | ゲートウェイを停止して管理Webの状態画面を見る | `STALE` または `unavailable` |
| C13 | AC-GW-01 | LAN端末（プロキシ経由HTTPS）とtailnet端末（直接）から `tools/list` / `tools/call` | どちらも成功。パス構造は同一 |

## D. 実MCPとの同等性（#26 の前提。読み取りのみ）

| # | 手順 | 期待 |
|---|---|---|
| D1 | NetBox MCP / Obsidian MCP を `external_servers.toml` に登録（上流がRITSU VMの接続先を許可している必要がある） | 登録できる。421 になる場合は、上流側の許可Hostの設定が必要（#22） |
| D2 | 画面の `preview` でライブ応答を確認し、読み取り系のツールだけを公開承認 | ツール数・名前が、直通時（実機で確認済みの 4 / 20）と一致 |
| D3 | 読み取り系ツールを数個、直通とRITSU経由で呼んで結果を比較 | 同等（`outputSchema` / `title` も届く） |
| D4 | Obsidian MCP の書き込み操作が必要か（現行の直通コネクタの有効化範囲）を確認 | 結果を #26 に記録 |

## E. 復旧演習（AC-HOST-04）

1. PVEでVMのバックアップを取る（方式: 停止 / スナップショット / freeze のどれか。**方式を記録する**）。
2. 別VMまたは空の環境へ復元する。
3. 確認: `PRAGMA integrity_check` が `ok`／既存のトークンで認証できる／規則と公開承認が戻っている／管理者がログインできる／カタログは再取得で再構築できる。
4. 稼働中に取ったバックアップが不整合だった場合は、方式を見直して再実施する。

## 記録表

| # | 日時 | 結果 | 実際の出力・メモ |
|---|---|---|---|
| A1 | | | |
| （以下同様） | | | |
