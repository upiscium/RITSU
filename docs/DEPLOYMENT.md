# RITSU 配置手順（専用VM）

Status: **未実施・未検証**（このリポジトリ内の `deploy/` は、専用VMの受入環境で初めて実行される。
書かれている前提のうち実機で確かめていないものは、末尾の「未検証の前提」に列挙している）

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

1. **ユーザーとディレクトリ**
   ```sh
   install -m 0644 deploy/sysusers.d/ritsu.conf /etc/sysusers.d/ && systemd-sysusers
   install -m 0644 deploy/tmpfiles.d/ritsu.conf /etc/tmpfiles.d/ && systemd-tmpfiles --create
   ```
2. **コード**（root所有、読み取り専用）
   ```sh
   git clone <repository> /opt/ritsu/releases/<tag> && cd /opt/ritsu/releases/<tag> && git checkout <tag>
   uv sync --locked          # .venv を作る。サービスユーザーは書き換えられない
   ln -sfn /opt/ritsu/releases/<tag> /opt/ritsu/current
   ```
3. **設定**: `deploy/config/*.example` を `/etc/ritsu/` にコピーして `<...>` を埋める。所有者は
   `gateway.toml` が `root:ritsu-gw`、`admin-web.toml` と `external_servers.toml` が `root:ritsu-admin`、
   `helper.toml` が `root:ritsu-helper`（いずれも 0640）。**秘密値は設定に書かない。**
4. **管理者パスワード**（コマンドラインに載せない）
   ```sh
   read -rs RITSU_PW && printf '%s\n' "$RITSU_PW" | sudo -u ritsu-admin \
     /opt/ritsu/current/.venv/bin/python -m src.admin.web --config /etc/ritsu/admin-web.toml set-password admin; unset RITSU_PW
   ```
5. **ファイアウォール**: `deploy/nftables/ritsu.nft.example` を埋めて `nft -c -f` で検査してから適用。
6. **TLSプロキシ**: `deploy/proxy/Caddyfile.example`（一例）。証明書は既存の運用（DNS-01）に合わせる。
   プロキシは `127.0.0.1` から接続すること（`trusted_proxies` と一致させる）。
7. **サービス**: `deploy/systemd/*.service` を `/etc/systemd/system/` へ置き、
   `systemctl enable --now ritsu-admin-helper ritsu-admin-web ritsu-gateway`。
   `systemd-analyze security ritsu-gateway ritsu-admin-web ritsu-admin-helper` の結果を記録する。
8. **管理対象スタック**: `/opt/stacks/<name>/` を `ritsu-admin:ritsu-helper`、ディレクトリ 2750、
   ファイル 0640 で置き、`managed_stacks`（管理Webとヘルパーの両方）に名前を追加する。

## バックアップ

VMごと、PVE側で取得する（アプリ側のバックアップ機構は持たない。#25）。
**稼働中のSQLite（認証DB）をVMスナップショットで取る場合は、整合性のあるスナップショット
（ゲストエージェントによる freeze）か、サービス停止中に取ること。** 方式は復旧演習で確認する
（`docs/ACCEPTANCE.md` の E）。カタログは再取得で再構築できる。

## 更新

新しいタグを `/opt/ritsu/releases/<tag>` に展開して `uv sync --locked`、`current` を張り替え、
`systemctl restart ritsu-admin-helper ritsu-admin-web ritsu-gateway`（この順）。戻すときは `current` を戻す。

## 未検証の前提（受入環境で確認する）

- 3つのユニットの堅牢化オプション（`ProtectSystem=strict`、`InaccessiblePaths`、`RestrictAddressFamilies`、
  `SystemCallFilter` 等）の組み合わせでdocker CLIが動くこと。動かない場合は、緩める箇所と理由を記録する
- `docker compose images / ps --format json` のフィールド名（`ContainerName`、`ID`、`Service`、`Name`、`Health`）と、
  イメージIDを固定した `image:` が実際にロールバックに使えること、`build:` のサービスでの挙動
- 管理Webが `ritsu-helper` グループで chown できること（`m ritsu-admin ritsu-helper`）、
  ゲートウェイが `ritsu-read` 経由で認証DBを読み取り専用で開けること、setgidディレクトリの継承
- ローカルTLSプロキシ経由で、LANからのHTTPSが `X-Forwarded-*` を信頼する設定で通ること
- 上流（NetBox MCP / Obsidian MCP）が、RITSU VMからの接続先を許可していること（Host検証。#22）
