# 受入確認手順（専用VM）

Status: **A〜E をすべて実施済み。** A・B・C はテストVM（Debian 13、2026-12-01）、tailnet 側（A5・C13）と再起動もテストVM。D（実MCP との同等性）と E（復旧演習）は本番ホスト（2026-12-04〜05。結果は D と E の実施記録）。
各項目の結果は末尾の記録に残す。FAIL は握りつぶさず、原因と対処を書く。

用意するもの: `deploy/acceptance/mock-mcp/`（模擬MCP。`/opt/stacks/acceptance-mock` にコピーし、`.env.example` を
`.env` にして `managed_stacks` へ追加）、クライアント（LAN上の端末と、tailnet上の端末）、実MCP（NetBox MCP / Obsidian MCP。
`external_servers.toml` に登録。**読み取りのみ**で確認する）。

## A. プロセスの分離とホスト

| # | AC | 手順 | 期待 |
|---|---|---|---|
| A1 | AC-AD-05 | `sudo -u ritsu-gw docker ps`、`sudo -u ritsu-admin docker ps`、`sudo -u ritsu-gw ls /opt/stacks`、`sudo -u ritsu-gw test -r /run/ritsu/helper.sock`。さらに**ユニットのサンドボックスの中**（`nsenter --target $(systemctl show -p MainPID --value <unit>) --mount ...`）で、ヘルパーから `/var/lib/ritsu`、ゲートウェイから `/opt/stacks` と `/var/lib/ritsu/admin`、管理Webから `/var/log/ritsu/gateway` が見えないこと、**rootでも** `docker.sock` に接続できないこと（`sudo` で試すのはサンドボックスの外なので、効果の確認にならない。`InaccessiblePaths` は接続不能なソケット状のノードで覆うため `test -S` は真になる） | いずれも権限エラー／接続拒否。`ps -eo user,args | grep docker` に `ritsu-helper` 以外の docker プロセスがない |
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
| B6 | AC-AD-04 | **新しいイメージが壊れている**状況を作る（スタックの `server.py` の `/health` を常に500にして、アップデートでビルドさせる。`.env` ではなくイメージが原因であること） → アップデート | `rolled_back`（reason `unhealthy`）。**旧イメージIDで**稼働・健全、`.ritsu/override.yml` は削除済み、監査に `update_rolled_back` |
| B6b | 設計の限界 | `MOCK_HEALTH=fail`（**設定**が原因）を適用 → アップデート | `rollback_failed`（イメージを戻しても `.env` が壊れたまま）。復旧は、編集画面で以前のバージョンへロールバック → アップデート |
| B7 | 前提の確認 | B6 のロールバックで、イメージID固定の `image:` が使われること。`build:` のサービスで再ビルドされないこと。`docker compose ps/images --format json` のフィールド | 使われる／再ビルドされない。フィールドは `Service` `State` `Health` `Name` `ExitCode`、`ID`（完全な sha256）`ContainerName` |
| B8 | 排他 | アップデート実行中に編集の適用、編集中のアップデート | 409。どちらも壊れない |

## C. カタログ・クライアント・ゲートウェイ

| # | AC | 手順 | 期待 |
|---|---|---|---|
| C1 | AC-CAT-01 | 管理Webで `acceptance-mock` を登録 | ツール3つ。`write_value` は WRITE（未宣言） |
| C2 | AC-CAT-02 | 存在しない上流（外部サーバ定義に誤ったアドレス）の登録 | 理由付きで失敗。登録されない |
| C3 | AC-CAT-04 | `/var/lib/ritsu/state/catalog.json` を削除 → 管理画面で「Rebuild」（再取得） | 同じ内容Hashで再構築され、承認済みのクライアントは再承認なしで復旧する（承認は認証DBにあり、Hashで照合）。削除中はゲートウェイが当該サーバを404にする |
| C4 | AC-MCP-01 | 未承認のまま、クライアントからの `tools/list` | 空（公開承認されたものだけが見える） |
| C5 | AC-CL-01, AC-CL-03 | クライアント作成、トークン発行（画面に1度だけ表示）。以後の画面・`strings auth.sqlite3`・各ログを、トークン文字列で grep | 発行画面以外のどこにもない。トークンで接続できる |
| C6 | AC-GW-06 | `echo` / `read_value` を公開承認し、クライアントに `*` allow と `read_value` deny を設定。`tools/list` と `tools/call`（`echo`、`read_value`、`write_value`、存在しない名前） | `echo` のみ可。他は拒否（理由コード付き）、上流に届かない（上流のアクセスログで確認） |
| C7 | AC-GW-02, AC-CL-02 | トークンなし、不正なトークン、失効直後のトークン | 401。失効は再起動なしで即時 |
| C8 | AC-GW-04 | 未登録のサーバ名、予約名 | 404。上流には何も飛ばない |
| C9 | AC-GW-03 | 一方の模擬MCPのコンテナを停止して、もう一方（外部サーバとして登録した第2の模擬MCP）の `tools/call` を実行。停止中の上流に対して**拒否される呼び出し**も実行 | もう一方は成功。停止した方は 502。拒否される呼び出しは、規則による拒否（-32001）で、502にならない（上流へ接続しにいっていない）。状態画面に上流の失敗が出る |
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

### D の実施記録（本番の上流MCP、2026-12-04〜05）

本番の NetBox MCP / Obsidian MCP を、RITSU の本番ホストの管理対象スタックとして載せ（上流の最新版）、**読み取りだけ**で確認した。
使い捨てのクライアント（ツールごとに名前を指定した allow ルール、有効期限つきトークン）を使い、確認後にトークンを失効、クライアントを無効にした。
本番の資格情報とデータは、表示していない（バイト数・ハッシュ・状態行だけで比較）。

| # | 結果 |
|---|---|
| D1 | 登録できた（NetBox 20 / Obsidian 8 ツール。宣言どおりに分類） |
| D2 | 読み取りの 12 / 4 だけを公開。書き込みの 8 / 4 は公開しない（誤って全件を承認した分は、取り消した）。ツール名は、直通の側に全て存在し、入力スキーマは 12/12・4/4 で同一 |
| D3 | **Obsidian**: `list_notes` は完全に同一、`search_notes` はインデックスの構築時刻を除いて同一、`index_status` は構築時刻と、新しい版が加えた書き込み設定の表示行だけが違う。**NetBox**: `list_devices` / `list_ip_addresses` / `list_prefixes` / `list_virtual_machines` / `list_services` は完全に同一。`netbox_status` は `mcp_write_enabled` だけが違う（下記）。`outputSchema` / `title` / アノテーション（読み取り専用の宣言）は RITSU 経由で届く（直通の旧版にはアノテーションがない） |
| D4 | **Obsidian の書き込みは、旧経路でも無効**。**NetBox の書き込みは、旧経路で有効**（`mcp_write_enabled` が真）だった。RITSU 側は読み取りのみ（初期スコープ）。書き込みは、必要になった時点で、書き込み用トークンの設定・書き込みツールの承認・クライアントのルールを、別の承認を取って追加する |

前段の2つの名前（LAN側・VPN側）のどちらでも、同じ結果（14/14）だった。

## E. 復旧演習（AC-HOST-04）

1. PVEでVMのバックアップを取る（方式: 停止 / スナップショット / freeze のどれか。**方式を記録する**）。
2. 別VMまたは空の環境へ復元する。
3. 確認: `PRAGMA integrity_check` が `ok`／既存のトークンで認証できる／規則と公開承認が戻っている／管理者がログインできる／カタログは再取得で再構築できる。
4. 稼働中に取ったバックアップが不整合だった場合は、方式を見直して再実施する。

## 実施記録（テストVM、2026-12-01。ビルドは `main` + 本PRの修正）

構成: Debian 13、2 vCPU / 4GB、`docs/DEPLOYMENT.md` の手順（`deploy/` のキット）。LAN上の端末から、ローカルTLSプロキシ経由（証明書は
プロキシ自身のCAで**検証**）で管理Webとゲートウェイを操作。模擬MCPが2つ（1つはスタック、もう1つは外部サーバとして登録）。

| 区分 | 結果 | 備考 |
|---|---|---|
| A（分離・ホスト） | 30/30 | A1 の `docker.sock` の確認は、最初は検査の設計の誤りで失敗（ソケット状のノードなので `test -S` は真）。「接続できるか」で確認し直して合格（root でも接続拒否、サンドボックス外のrootは接続できる対照つき）。**`/opt/stacks` が 0755 だと `ritsu-gw` にスタックの名前が見えた**（中身は 2750 で守られている）ため、0711（通過のみ）に変更して合格。A4 の許可外Hostは、プロキシ経由では証明書が無くTLSの段階で拒否された（HTTP 421より強い拒否） |
| B1〜B4（一覧・秘密・検証・ポリシー） | 20/20 | 実際の `docker compose config` でポリシー違反（privileged / スタック外bind / docker.sock / host network / cap_add）を拒否。秘密値はUI・監査・ジャーナルのどこにも無い |
| B5〜B8（更新・ロールバック・排他） | 17/19 | 失敗の2件は検査の誤り: B5「イメージIDが変わる」は環境変数だけの変更では変わらない（更新自体は成功し、カタログ差分で反映を確認）。B6「監査」は、ワイルドカードを一般ユーザーが展開できなかった（直接確認し、`update_*` の各イベントを操作者付きで確認） |
| C1〜C6（登録・承認・トークン・規則） | 22/22 | 承認前は何も見えず、承認＋許可規則で初めて見える。deny優先。トークンはDB・状態・ログ・ジャーナルのどこにも無い |
| C7〜C10（失効・404・アクセスログ・障害分離） | 25/25 | 失効は同じセッションでも即時。アクセスログに引数・トークンなし |
| C11・C3・C12 | 6/7 | **C3 の管理画面での再構築は失敗（修正済み）**: カタログ削除後、UIから戻せなかった。ライブラリでの再構築は、同一Hashで成功し、クライアントは再承認なしで復旧 |
| tailnet側（A5・C13） | 18/18 | VMを tailnet に参加させた（Headscale 側の承認は管理者が実施）。tailnet 上の端末から、8080/8443/443 に届き、22/80 は届かない。LAN（プロキシ経由HTTPS）と tailnet（直接HTTP）で、ツール一覧・呼び出し結果・拒否が同一。許可外のHostは421、トークンなしは401、偽装した `X-Forwarded-For` は無視 |
| 再起動 | 合格（修正あり） | 約30秒で戻り、ファイアウォール・tailnet・`/run`・管理Webのtailnet bind・状態ファイルは自動で復旧。**ゲートウェイが `226/NAMESPACE` で1回失敗**（`/run/ritsu` が未作成。修正済み）。**コンテナは戻らなかった**（`restart:` が無かった。修正済み） |
| D・E | 実施済み（本番ホスト） | 下の「D の実施記録」「E の実施記録」。Muse 用の ACL と本番の接続も、#26 で確認済み |

実施中に見つかり、修正した問題は `docs/DEPLOYMENT.md` の「実機で分かったこと」に列挙している。

### E の実施記録（本番ホスト、2026-12-04）

本番ホスト（専用VM）を、PVE の定期ジョブ（スナップショット方式、zstd、ゲストエージェントあり）で PBS に取り、
**別の VMID に、ネットワークアダプタなしで復元**した（IP の重複と、本番の上流への接続を避けるため）。確認後に削除した。
本番のVMとバックアップのデータには触れていない。

| 項目 | 結果 |
|---|---|
| 取得 | 定期ジョブ（`*/3:00`）で取得。**ジョブの対象に入れ忘れていた**（対象外だとバックアップは存在しない。下記） |
| 復元 | 64 GB のディスクで約 26 秒。起動からゲストエージェントの応答まで約 60 秒 |
| サービス | ゲートウェイ・管理Web・ヘルパー・Docker・nftables が起動。`healthz` 正常。スタック2つのコンテナも起動 |
| 認証DB | `PRAGMA integrity_check` が `ok`、外部キー違反なし。クライアント、公開承認、ルール、トークンのメタデータが残っている |
| カタログ・設定 | カタログ（20 / 8 ツール）、登録、`/etc/ritsu`、スタックの `.env`（キー名のみ確認）、管理者アカウント、監査ログが残っている |

**抜けとして見つかったこと**: 新しく作ったVM・LXC は、PVE のバックアップジョブの対象に**自動では入らない**。作成したら、
ジョブの対象に加え、最初のバックアップが PBS に載ったことを確認する。PBS の保持設定が `keep-all` のままだと増え続ける。

## 実MCP（上流）での E2E — 模擬バックエンド（2026-12-02）

`deploy/acceptance/e2e/`（`prepare.sh` と参照クライアント `client.py`）で、上流の NetboxMCP / ObsidianMCP を管理対象スタックとして
載せ、同じ compose プロジェクト内の模擬 NetBox / 模擬 WebDAV を背後に置いて通した。本番の NetBox・vault と認証情報は使っていない。

| 項目 | 結果 |
|---|---|
| 登録 | NetBox 20 ツール（読み取り12・書き込み8）、Obsidian 8 ツール（読み取り4・書き込み4）。宣言どおりに分類 |
| 公開 | 読み取りのみ承認（12 + 4）。クライアントに allow ルール（`*`）を付けても、書き込みは `unpublished` で拒否 |
| LAN（HTTPS・証明書検証あり） | 15/15 |
| tailnet 直接（HTTP） | 15/15 |
| アクセスログ | 接続元とスキームが経路ごとに記録される（LAN は https 真、tailnet は偽） |
| 上流の指摘 | スタックのファイルは 0640 のため、`COPY server.py` だと `USER app` が読めない。`COPY --chmod=0644` が必要（`prepare.sh` は補う） |

### 共通のTLS前段（NPM）経由（2026-12-03）

前段（専用LXC、NPM、ワイルドカード証明書）を経由して、名前形式のHTTPSで同じ参照クライアントを通した。

| 項目 | 結果 |
|---|---|
| 名前形式のHTTPS（証明書検証あり） | 15/15 |
| アクセスログ | 接続元は実際のクライアント、`https` は真（前段を信頼プロキシとして扱う） |
| 名前解決 | `base_domain` を変更するまで、ノード名が公開DNSの同名レコードを上書きした（「実機で分かったこと」参照） |
| 前段のTailscale | 1.106.3 ではデータ通信が通らず、1.104.7 で解消 |
