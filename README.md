# RITSU（律）

**MCP サーバ統合・公開基盤** — 自作 MCP サーバを登録・カタログ化し、認証付きでクライアントへ公開・運用管理する。

> **Status: v0.1.0-rc.1**（設計 revision `v1-2026-11-29`、Epic #18）。ゲートウェイ、レジストリ／カタログ、クライアントとトークン、管理 WebUI、配置キットを実装済みで、専用VMで稼働している。範囲外・既知の制約は、下の「Known limitations」と [docs/ROADMAP.md](docs/ROADMAP.md)。

## Purpose

RITSU の責任は「MCP サーバを安全に統合して公開すること」に限定します。

- 登録された MCP サーバの Capability を登録時に取得してカタログ化する
- サーバ別エンドポイントで公開し、RITSU 発行のトークンで接続させる
- compose / `.env` を管理 WebUI から安全装置付きで編集・アップデートする
- サーバ定義の正本はホスト上のファイルであり、RITSU の DB に複製しない

**RITSU は能動的に何かを開始しません。** 時間駆動・イベント駆動の自律実行は責任範囲外で、別プロジェクトに分離します（RITSU のクライアントの1つとして接続）。Job システムと旧 Policy Gate（承認待ちを含む動的判定）は廃止します。ゲートウェイでのツール単位の allow / deny（未設定は拒否）は実装します。旧設計（Core v0.1）は [docs/history/](docs/history/) に履歴として分離しています。Epic #1 は Epic #18 により supersede されます。

## Not Supported

MCP サーバへの直接接続（バイパス）への対処は **Not Supported** です。RITSU の制御と監査は RITSU 経由のリクエストにのみ適用されます。ネットワークレベルでの迂回防止は Future Work です。

## Known limitations（v0.1.0）

- **迂回の防止**: ゲートウェイを通らない上流への直接接続は防げない（Not Supported）。
- **公開の範囲**: ツールのみ。上流のリソース・プロンプトは公開せず、上流からの要求（サーバー起点）は捨てる。
- **可用性**: ゲートウェイは1台構成（冗長化なし）。障害時は PVE のバックアップから復旧する（復元演習は実施済み）。
- **監視と通知**: 画面とログはあるが、異常を通知する仕組みはない。通知や自律実行は RITSU の範囲外で、別プロジェクトの責務とする（#71）。
- **更新**: RITSU 自体の更新は、リリースのディレクトリを置いて切り替える手動の手順（`docs/DEPLOYMENT.md`）。

## Documents

- [Vision / Scope](docs/VISION.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Security & Authority](docs/SECURITY.md)
- [Roadmap](docs/ROADMAP.md)
- [配置手順](docs/DEPLOYMENT.md) と [受入確認](docs/ACCEPTANCE.md)
- [CI](docs/CI.md)

## Development environment

KUMIKI の `agent-python` テンプレートを採用しています（Python + uv + Nix + Just + Ruff + Mypy + Pytest）。

```sh
cd ~/Documents/Programs/RITSU
direnv allow                 # direnv 使用時のみ
just --list                  # devShell 内
just project::check          # devShell 内のプロジェクト検証
```

direnv を使わない場合:

```sh
nix develop --no-update-lock-file --command just project::check
```

以後の変更では Project に埋め込んだ旧 Agent Core v3 の Task/worktree/Just API は使用しません。KAGARI v0.1.0 は検証済みの不変 Nix パッケージとして外付け導入し、承認済みの範囲で通常の Git Project から独立した no-remote Work Unit を使います。各 Job のモデル実行には新しい foreground TTY の Human Grant が必要で、KAGARI は元の Project のファイル変更・Commit・Push・PR・Merge を自動実施しません。成果物のGit統合は別途検証・承認します。正式なパッケージ契約は [KUMIKI v0.1.0 Release](https://github.com/upiscium/KUMIKI/releases/tag/v0.1.0) を参照してください。

**直接の OpenCode 開発実行は対象外です。** リポジトリに残す `opencode.json` は旧Agent Core v3のワークフロー設定ではなく、既定の `ritsu-no-direct-execution` をツールなしにし、組み込み `build` / `plan` を無効化する最小の保護設定です。`OPENCODE_CONFIG` 等による外部設定の上書きや同一ユーザーの別プロセスをOSレベルで防ぐものではありません。開発実行は検証済みKAGARIの限定Work Unitに限り、正規のTask単位Human承認を得てください。権限境界の詳細は [Security & Authority](docs/SECURITY.md) を参照してください。

## Scope boundaries

- LifeOS は**参考資料のみ**。GPL コードはコピー・移植せず、RITSU の実装は独自に作成する。
- 秘密情報・個人データ・実運用インベントリを文書やリポジトリに含めない。
- 仕様案と完成済み実装は区別し、未完成機能を利用可能と表示しない。

## License

BSD 3-Clause. See [LICENSE](LICENSE).
