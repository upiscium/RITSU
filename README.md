# RITSU（律）

**Autonomous Operations & Capability Hub** — ローカルを制御プレーンとする、個人向けの常駐自動化・ツール連携基盤。

> **Status: Bootstrap / Design only.** KUMIKI/KAGARI の Python 開発環境を初期化した段階です。Scheduler、Tool Hub、Discord Bot、外部サービス連携、Home Lab 制御はまだ実装されていません。

## Purpose

RITSU は、スケジュールや外部イベントをきっかけに情報収集・整理・通知を実行し、将来の外部 Agent（PROJECT-SUZKA を含む）へ安全な Capability を公開します。**SUZKA が未接続でも単独で動作すること**を必須とします。

- Core: Durable Scheduler / Event Intake / Job Execution / Capability Registry / Policy & Approval / Audit
- Surfaces: Discord（通知・依頼・承認）、将来的には Web / Voice / MCP / SUZKA Tool Calling
- Providers: TSUMGI、TSUZRI、OpenCode + Codex、Google Calendar、Nextcloud WebDAV、YouTube、論文データベース等
- Infrastructure: Home Lab のインベントリ・CVE 影響評価・将来的な制約付き保守
- Optional: KASANE（開発停止中であり依存しない）、MUSUBI/KAGARI（安定後）、SUZKA（Tool Calling 完成後）

クラウド LLM は情報収集・推論・コーディングなどの**停止許容な処理**に使えますが、ジョブ状態・認可・監査・Home Lab 監視の基本動作はクラウドに依存させません。

## Design contracts

- [Vision / Scope](docs/VISION.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Security & Authority](docs/SECURITY.md)
- [Roadmap](docs/ROADMAP.md)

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

以後の変更は、`AGENTS.md` と `.automation/INIT.md` の KAGARI ワークフローに従い、Issue と独立した Task worktree を使用します。

## Scope boundaries

- LifeOS は**参考資料のみ**。GPL コードはコピー・移植せず、RITSU の実装は独自に作成する。
- 初期版で外部データや Home Lab に無制限の変更権限を与えない。
- TSUZRI、TSUMGI、ObsidianAutomation の機能を無条件に再実装しない。
- 「調査に失敗した」と「対象が存在しない」を混同しない。
- 仕様案と完成済み実装は区別し、未完成機能を利用可能と表示しない。

## License

BSD 3-Clause. See [LICENSE](LICENSE).
