# RITSU 配置手順（専用VM）

Status: **テストVM（Debian 13）と本番ホストで実施・検証済み**（結果は `docs/ACCEPTANCE.md` の実施記録と、末尾の「実機で分かったこと」）。
まだ確かめていないことは、末尾の「まだ確かめていないこと」に列挙している

運用値（ホスト名・アドレス・ACLタグ・ノード名）はここに書かない。`deploy/` 内の `<...>` を置き換える。
VMの作成・ACL変更・デプロイは、別途Human承認を取ってから実施する（#25）。

## 構成

```text
 LAN ──443(HTTPS)──┐
                   ├─ ローカルTLSプロキシ(127.0.0.1から接続) ─┬─> gateway   127.0.0.1:8080
 tailnet ──8080────┼───────────────(直接, WireGuardで暗号化)──┤   (ritsu-gw)    読み取り専用で状態を読む
         ──8443────┘                                         └─> admin web 127.0.0.1:8443 / tailnet側:8443
                                                                   (ritsu-admin)  状態の唯一の書き手
                                                    unixソケット │
                                                                   v
                                                           docker helper (ritsu-helper)  dockerを動かす唯一のプロセス
```

| ユニット | ユーザー | できること | できないこと |
|---|---|---|---|
| `ritsu-gateway` | `ritsu-gw` | 認証DB・カタログの**読み取り**、アクセスログ、`status.json` の書き込み | docker、`/opt/stacks`、ヘルパーのソケット、状態の書き込み |
| `ritsu-admin-web` | `ritsu-admin` | 状態の書き込み、スタックのファイル編集、ヘルパーへの依頼 | dockerの直接実行、ゲートウェイのログの閲覧 |
| `ritsu-admin-helper` | `ritsu-helper` | 固定動詞で `docker compose` を実行（dockerグループ） | 固定動詞以外、管理対象外のスタック、状態ディレクトリ |

グループ: `ritsu-read`（ゲートウェイと管理Web。認証DB・カタログの読み取り、`status.json`）、
`ritsu-helper`（ヘルパーが読むファイルとソケット。管理Webは所属、ゲートウェイは非所属）。

## 手順

0. **前提パッケージ**（Debian 13）: `apt-get install qemu-guest-agent docker.io docker-compose nftables caddy git curl ca-certificates python3-venv python3-pip`。
   Composeは `docker-compose-v2` ではなく **`docker-compose`**（2.26.x。`docker compose` として使える）。`uv` はDebianに無いので
   `python3 -m venv /opt/uv-venv && /opt/uv-venv/bin/pip install uv==<固定版>` で入れる。`nft` は `/usr/sbin` にある（一般ユーザーのPATHにはない）。
1. **ユーザーとディレクトリ**（`/etc/sysusers.d` が無いイメージがあるため `install -D`）
   ```sh
   install -D -m 0644 deploy/sysusers.d/ritsu.conf /etc/sysusers.d/ritsu.conf && systemd-sysusers
   install -D -m 0644 deploy/tmpfiles.d/ritsu.conf /etc/tmpfiles.d/ritsu.conf && systemd-tmpfiles --create
   ```
   **`/opt/stacks` 自体は 0711 root:root のまま**にする（通過のみ。スタックのディレクトリだけを 2750 にする。`find /opt/stacks -type d -exec chmod` は
   ルートまで変えてしまう）。
2. **コード**（root所有、読み取り専用）
   ```sh
   git clone <repository> /opt/ritsu/releases/<tag> && cd /opt/ritsu/releases/<tag> && git checkout <tag>
   UV_PYTHON_PREFERENCE=only-system uv sync --locked --no-dev   # .venv を作る（システムのPythonを使い、開発用依存は入れない）。サービスユーザーは書き換えられない
   ln -sfn /opt/ritsu/releases/<tag> /opt/ritsu/current
   ```
3. **設定**: `deploy/config/*.example` を `/etc/ritsu/` にコピーして `<...>` を埋める。所有者は
   `gateway.toml` が `root:ritsu-gw`、`admin-web.toml` と `external_servers.toml` が `root:ritsu-admin`、
   `helper.toml` が `root:ritsu-helper`（いずれも 0640）。**秘密値は設定に書かない。**
4. **管理者パスワード**（コマンドラインに載せない）
   `src` はカレントディレクトリから探されるので、**先に `cd /opt/ritsu/current`** する。
   ```sh
   cd /opt/ritsu/current
   read -rs RITSU_PW && printf '%s\n' "$RITSU_PW" | sudo -u ritsu-admin \
     /opt/ritsu/current/.venv/bin/python -m src.admin.web --config /etc/ritsu/admin-web.toml set-password admin; unset RITSU_PW
   ```
5. **ファイアウォール**: `deploy/nftables/ritsu.nft.example` を埋めて `nft -c -f` で検査してから適用。**自分が締め出されないよう、
   適用時に自動解除のタイマーを仕掛ける**（`systemd-run --on-active=300 nft delete table inet ritsu`）。新しいSSH接続で到達を確認してから
   タイマーを止め、`/etc/nftables.conf` に `include` して `systemctl enable nftables`。
6. **TLSプロキシ**: `deploy/proxy/Caddyfile.example`（一例）。証明書は既存の運用（DNS-01）に合わせる（公開DNSの無い受入環境では `tls internal`）。
   プロキシは `127.0.0.1` から接続すること（`trusted_proxies` と一致させる）。
6b. **tailnet への参加**（tailnet 経路を使う場合）: Tailscale 社の公式 apt リポジトリ（Debian 13 の標準にはない。
   `pkgs.tailscale.com/stable/debian trixie`、`signed-by` で鍵を限定）から `tailscale` を入れ、
   `tailscale up --login-server=<Headscale の URL> --hostname=<ホスト名> --accept-dns=false`（**VM の DNS 設定を書き換えない**）。
   表示される登録キーを、Headscale 側の管理者が `headscale nodes register --user <ユーザー> --key <キー>` で承認する。
   参加後、VM の tailnet アドレスを `gateway.toml` / `admin-web.toml` の `allowed_hosts` に加え、`admin-web.toml` の `binds` にも加える。
   ACL は、必要な許可（例: クライアントからゲートウェイのポートだけ。管理 Web のポートは含めない）を、tailnet の管理者が追加する。
6c. **共通のTLS前段（tailnet で複数サービスを公開する場合の構成）**: VM ごとに証明書の仕組みを持たず、tailnet 上の専用ホスト
   （専用LXC。PVEのVMごとバックアップの対象）に、リバースプロキシ（NPM。バージョン固定、`network_mode: host`）を1つ置き、
   ワイルドカード証明書（DNS-01）で終端する。前段の裏のゲートウェイはプレーンHTTPのまま。RITSU側の条件:
   - 前段 → ゲートウェイは **tailnet 経由**（WireGuardで暗号化。LANの平文経由にしない）。
   - `gateway.toml` の `trusted_proxies` に前段の tailnet アドレスを加える（加えないと `X-Forwarded-*` が無視され、
     接続元とHTTPSの判定が崩れる）。公開名を `allowed_hosts` に加える。
   - 前段は `X-Forwarded-For` / `X-Forwarded-Proto` を付ける（NPMは既定）。MCPが誤って止まるため、
     「Block Common Exploits」は使わない。管理画面は tailnet の管理者の端末だけに限り、多要素認証を有効にする。
   - 前段のノードの ACL: クライアント側 → 前段の 443、前段 → ゲートウェイの 8080。
   - 公開名は **ノード名と重ならない名前**にする。
   - このとき 6 の VM 内プロキシは不要（LANの端末も前段経由にするか、VM内プロキシを残すかは運用で決める）。
7. **サービス**: `deploy/systemd/*.service` を `/etc/systemd/system/` へ置き、
   `systemctl enable --now ritsu-admin-helper ritsu-admin-web ritsu-gateway`。
   `systemd-analyze security ritsu-gateway ritsu-admin-web ritsu-admin-helper` の結果を記録する。
8. **管理対象スタック**: `/opt/stacks/<name>/` を `ritsu-admin:ritsu-helper`、ディレクトリ 2750、
   ファイル 0640 で置き、`managed_stacks`（管理Webとヘルパーの両方）に名前を追加する。
   **`ritsu.mcp.*` ラベルの値は固定値にする。** RITSU はラベルを `docker compose config --no-interpolate` で読むため、`${...}`
   （`${PORT:-18100}` など）を書くと、候補が「variables are not expanded」で無効になり、登録できない（KASANE の実機確認で発見）。
   ポートなどを `.env` で変える場合も、ラベルの値は書き換える。

## 管理Webの画面

JavaScript は使わない（サーバー描画のみ）。スタック一覧は**カード**（稼働状況、CPU・RAM）で、クリックで詳細に入る。
詳細は左が compose.yml / .env の編集（上に up / restart / stop / down / update のボタンと稼働状況）、右がログ（新しい行が上。5秒ごとに更新）と、その下に
バージョン（ロールバック）。`down` は確認の画面を挟み、コンテナとネットワークだけを消す（ボリュームとイメージは残す）。
操作はスタックごとの排他ロックを取り、監査ログに記録する。ログ欄は同一オリジンの `iframe` で、この1画面だけ `frame-src 'self'` を許す
（ほかの画面は枠内表示を拒否する）。`.env` の秘密値は、ログを含めて、表示しない。

## 本番ホストの構成（LAN と VPN の2つの前段）

本番は専用VM。ゲートウェイの 8080 は、**2つの前段のアドレスだけ**が受ける（nft の `fronts` セット）:
LAN の端末は LAN の前段（NPM）を、tailnet の端末は tailnet の共通の前段（NPM）を通る。公開名は、それぞれの側の
名前（同じ名前を使うなら分割DNS）。`gateway.toml` の `trusted_proxies` と `allowed_hosts` には、2つの前段のアドレスと
公開名を入れる。

**管理Web**は、LAN の前段と tailnet の前段のどちらからも入れる（2026-12 から。LAN を基本とする運用方針による）。
`deploy/` のサンプルは、同一VMのローカルTLSプロキシ経由の構成を前提にしている。前段が別ホストの本番では、次を足す（値は運用側で置き換える）。
前段では、管理Web用のプロキシホスト（転送先は管理Webの 8443、WebSocket は不要、**「Block Common Exploits」は使わない**）を作る。

```toml
# /etc/ritsu/admin-web.toml
binds = ["127.0.0.1:8443", "<tailnet-side address>:8443", "<LAN-side address>:8443"]
allowed_hosts = ["<admin host name>", "<admin host name on the LAN front>"]
allowed_cidrs = ["<LAN cidr>", "<tailnet cidr>"]
trusted_proxies = ["127.0.0.1/32", "<tailnet front>/32", "<LAN front>/32"]  # X-Forwarded-* は、これらの接続元からだけ採用する
```

```nft
# /etc/nftables.conf: 前段（fronts）だけが 8443 に届く。クライアントのアドレスは X-Forwarded-For で、allowed_cidrs と突き合わせる
set fronts { type ipv4_addr; elements = { <LAN front>, <tailnet front> } }
tcp dport 8443 ip saddr @fronts accept
```

- **許可範囲**: `allowed_cidrs` は、管理Webを使う端末のアドレス範囲にする（前段の 443 は他のクライアントにも届くため、ここで絞る）。
  範囲を広げるほど、compose と `.env` を編集できる画面（事実上のコード実行の入口）に到達できる端末が増える。ログイン（パスワード、
  試行の制限、監査ログ）は、どの範囲でも変わらない。
- **平文の区間**: 前段から管理Webまでの LAN の区間は HTTP（平文）で、ログインのパスワードと Cookie が流れる。前段と VM が同じ
  LAN の信頼できる区間であることが前提。許容できないときは、前段からの区間を暗号化する（既知の制限）。
- **確認**: `curl https://<管理Webの公開名>/login` が 200 になること、許可外の端末が 403（`forbidden`）になること。
  HTTPS 必須のエラーは、文言が `HTTPS is required` で別になる。拒否は監査ログにも出ない。

## 上流にクライアントを伝える（`ritsu.mcp.identity`）

上流が「誰の呼び出しか」を知る必要があるときは、そのスタックの compose に `ritsu.mcp.identity: "header"` を加え、管理画面で
Refresh する（カタログに宣言が入る）。以後、ゲートウェイは `X-Ritsu-Client: <client_id>` を付ける。上流側は、このヘッダを採用する設定を
有効にし、**ゲートウェイのホスト以外から到達できない**ようにしておく（`docs/SECURITY.md`）。付与したかどうかは、アクセスログの `identity`
で分かる。

## 運用の注意

- **稼働中に `systemctl restart nftables` を実行しない。** 停止時に `nft flush ruleset` が走り、Docker が作った NAT と転送のルールも消える
  （コンテナの中から名前解決も外向き通信もできなくなり、ビルドが失敗する）。ルールの更新は `nft -f /etc/nftables.conf`
  または `systemctl reload nftables`。誤って消えたら `systemctl restart docker` で戻る。
- 新しいVM・LXC を作ったら、PVE のバックアップジョブの対象に加える（自動では入らない）。

## バックアップ

VMごと、PVE側で取得する（アプリ側のバックアップ機構は持たない。#25）。
**稼働中のSQLite（認証DB）をVMスナップショットで取る場合は、整合性のあるスナップショット
（ゲストエージェントによる freeze）か、サービス停止中に取ること。** 方式は復旧演習で確認する
（`docs/ACCEPTANCE.md` の E）。カタログは再取得で再構築できる。

## 更新

**依存が変わるとき**（`pyproject.toml` / `uv.lock` が変わる）: 新しいタグを `/opt/ritsu/releases/<tag>` に展開して `uv sync --locked`、
`current` を張り替え、`systemctl restart ritsu-admin-helper ritsu-admin-web ritsu-gateway`（この順）。戻すときは `current` を戻す。

**依存が変わらないとき**（`uv` や `git` が無いホスト）: 現行のリリースを `cp -a` で新しいディレクトリ（名前は短いコミット SHA）に複製し、
変更したファイルだけを `git archive <ref> <paths>` の tar で上書きする。`sha256sum -c` で一致を確認し、`.venv/bin/python` で
`import` を確認してから `ln -sfn` で `current` を張り替える。再起動は、変更したサービスだけでよい（管理Webだけの変更なら
`ritsu-admin-web` のみ）。変更が `pyproject.toml` / `uv.lock` / `deploy/` に及ぶときは使わない。

## 実機で分かったこと（テストVMでの受入確認。2026-12）

- **tailnet の名前解決（Headscale）**: MagicDNS を無効にしても、`base_domain` は**検索ドメインとして配られ**、クライアントは
  その下のノード名をローカルに解決し続ける（公開DNSの同名レコードより優先される）。サービス用の名前と衝突する場合は、
  `base_domain` を実サービスに使わない名前（私的用途に予約された接尾辞など）に変える。変更後は Headscale を再起動し、
  端末は DNS 設定を再取得する。
- **Tailscale 1.106.3 は、この環境（Headscale + 非特権LXC）でWireGuardのデータ通信が通らなかった**（disco の ping は通る。
  ハンドシェイクが完了しない）。1.104.7 に下げると通った。原因は未特定。前段は 1.104.7 に固定（`apt-mark hold`）。
  更新するときは、通信の確認をしてから進める。
- 前段のノードは、タグなしで登録するとユーザー所有になり、タグ付きのルールが効かない。登録後にタグを付け直す。
  タグ付きノードが他ノードへ接続するには、そのタグが送信元のルールが要る。
確認できた前提:
- `docker compose ps --format json` は1行1オブジェクト（NDJSON）で `Service` / `State` / `Health` / `Name` / `ExitCode` を持つ。`images --format json` は配列で、`ID`（完全な `sha256:…`）と `ContainerName` を持つ。実装の想定と一致
- **イメージIDを固定した `image:` はロールバックに使える**。`build:` のサービスでも再ビルドされず、旧イメージで起動する
- 3つのユニットの堅牢化（`ProtectSystem=strict`、`InaccessiblePaths`、`RestrictAddressFamilies`、`SystemCallFilter` 等）と、ヘルパー経由のdocker CLIは両立した
- **再起動しても自動で戻る**（約30秒）: ファイアウォール、tailnet への参加（同じアドレス）、`/run` のディレクトリ、管理 Web の tailnet アドレスへの bind、ゲートウェイの状態ファイル。ゲストエージェントも自動起動する
- **tailnet 経路**: LAN（TLSプロキシ経由）と tailnet（直接HTTP）で、同じクライアントが同じツール一覧・同じ結果・同じ拒否を得る。信頼しない接続元の `X-Forwarded-For` は無視される
- `InaccessiblePaths` の中では、**rootでも** `docker.sock` に接続できない（パスは接続不能なソケット状のノードで覆われるため、`test -S` は真になる）
- 管理Webは `ritsu-helper` グループへchownでき、ゲートウェイは `ritsu-read` 経由で認証DBを読み取り専用で開ける。LANからのHTTPSはローカルTLSプロキシ越しに通る

実機で見つかり、修正した問題:
- 手順の不備: `/etc/sysusers.d` が無い、`docker-compose-v2` というパッケージは無い、`uv` が無い、nftablesの例が構文エラー（集合を匿名集合の中で参照）
- **`RestrictSUIDSGID=yes` は `chmod` でのsetgid設定を拒否する**（EPERM）。ディレクトリのモードにsetgidを含めていたため、編集もアップデートも500になった。特殊ビットを要求しない実装に変更
- **ヘルスチェックの誤判定**: `Health` は、ヘルスチェックの無いコンテナと、起動直後のコンテナの両方で空。最初の1回の観測で成功としていたため、起動直後に落ちるコンテナを「健全」と報告した。**連続した複数回の観測**を要求するよう変更
- 予期しない例外で、画面は汎用の500を返すだけで、ジャーナルに何も出なかった。種類と発生箇所を出力する（メッセージは既定で出さない。`RITSU_LOG_EXCEPTION_MESSAGES=1` で有効）
- カタログ（キャッシュ）を失うと、管理画面からは復旧できなかった。登録済みのサーバに「再構築」を出す
- `/opt/stacks` と `/var/lib/ritsu` が 0755 だと、他のユーザー（ゲートウェイ）に、中のディレクトリの名前が見えた。0711（通過のみ）にした
- 模擬MCPのDockerfileが、`USER nobody` で、権限0640のままコピーされたスクリプトを読めなかった（`COPY --chmod=0644`）
- **起動時の順序**: ゲートウェイが `status=226/NAMESPACE` で1回失敗した（`InaccessiblePaths=` の `/run/ritsu` が、ヘルパーのユニットが作る前で存在しなかった）。`InaccessiblePaths=` の項目は `-` を付けて任意にし、`/run/ritsu` は `tmpfiles` で最初から作り、ヘルパーの `RuntimeDirectoryPreserve=yes`、ゲートウェイのヘルパーの後への順序（依存はしない）、管理 Web の `tailscaled` の後への順序を入れた
- **コンテナが再起動後に戻らなかった**: composeに `restart:` が無かった。MCPサーバのスタックには **`restart: unless-stopped` を付ける**（キットの例に追加）

設計上の限界（要判断。#25 に記録）:
- **アップデートのロールバックはイメージだけを戻す。** 設定（`.env` / compose）が原因の失敗は、イメージを戻しても直らず `rollback_failed` になる。
  復旧は、編集画面のバージョンへのロールバック→アップデート。

## まだ確かめていないこと

- 長時間の運用（セッションの上限、ログのローテーション、メモリ）。本番は稼働中だが、数日分の確認にとどまる
- 異常の通知は RITSU の範囲外（別プロジェクトの責務。#71）。画面とログの確認は、人が見に行く必要がある
- ゲートウェイと前段の冗長化（1台構成）。障害時の復旧は、PVE のバックアップからの復元（復元演習は実施済み）
