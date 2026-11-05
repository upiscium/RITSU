# RITSU（律）

**Autonomous Operations & Capability Hub** — ローカルを制御プレーンとする、個人向けの常駐自動化・ツール連携基盤。

> **Status: Core v0.1 in development.** Capability Registry / Tool Contract のオフライン実装は作業中です。Scheduler、Policy Gate、Discord Bot、外部サービス連携、Home Lab 制御はまだ利用できません。旧 Agent Core v3 は Project から退役させ、KAGARI v0.1.0 の外付け限定 Work Unit プロファイルを採用します。

## Purpose

RITSU は、スケジュールや外部イベントをきっかけに情報収集・整理・通知を実行し、将来の外部 Agent（PROJECT-SUZKA を含む）へ安全な Capability を公開します。**SUZKA が未接続でも単独で動作すること**を必須とします。

- Core: Durable Scheduler / Event Intake / Job Execution / Capability Registry / Policy & Approval / Audit
- Surfaces: Discord（通知・依頼・承認）、将来的には Web / Voice / MCP / SUZKA Tool Calling
- Providers: TSUMGI、TSUZRI、OpenCode + Codex、Google Calendar、Nextcloud WebDAV、YouTube、論文データベース等
- Infrastructure: Home Lab のインベントリ・CVE 影響評価・将来的な制約付き保守
- Optional: KASANE（開発停止中であり依存しない）、MUSUBI/KAGARI（安定後）、SUZKA（Tool Calling 完成後）

クラウド LLM は情報収集・推論・コーディングなどの**停止許容な処理**に使えますが、ジョブ状態・認可・監査・Home Lab 監視の基本動作はクラウドに依存させません。

## Design contracts

### Offline Capability Registry

`src.capability_registry` provides explicit in-memory declarations only. Registry
operations never invoke a provider, resolve a URL, open a path, or execute a
command. Every definition has a stable ID and semantic version (versions coexist),
provider, description, operation, effect, resource and permission scopes, and
input/output object schemas. Duplicate ID/version pairs fail with
`DUPLICATE_CAPABILITY`; lookup, deterministic listing, and per-version disable
are explicit operations. Disabled definitions remain discoverable in `list`,
but `lookup`, `validate_call`, and `validate_output` reject them with `DISABLED`.
`validate_call` validates arguments only; `validate_output(id, version, value,
provenance_ref=None)` independently validates supplied output data and returns a
serializable success/error envelope. Neither API invokes a provider or executes
anything. Provenance is an optional reference string, not evidence of trust.

The deliberately supported schema subset is fail-closed: object schemas with
`properties`, `required`, and explicit `additionalProperties: false`; primitive
string, integer, number, and boolean values; recursively nested objects and
arrays; and optional nonempty, type-correct, unique `enum` lists. Schemas reject
unknown keywords at every depth, references (`$ref`/`$dynamicRef` included),
non-JSON values, and excessive nesting. Identity, effect, scope, and metadata
are checked at declaration time. Failures use `RegistryError.code` or a
`CapabilityResult.error_code` (including `NOT_FOUND`, `DISABLED`,
`INVALID_SCHEMA`, `INVALID_INPUT`, and `INVALID_VALUE`). These checks validate
declared shape only: they are not authorization, sanitization, URL/path policy,
or provider execution. For example, a declared string containing a URL is just
data; an undeclared `url`, `command`, or `path` property is rejected.

```python
result = registry.validate_output("inventory.inspect", "1.0.0", {"count": 4}, "record:42")
if result.ok:
    print(result.to_json())
```

Envelope serialization rejects non-finite or non-JSON-safe data deterministically;
success requires no error code and failure requires one. No schema or result
content is interpreted as permission to perform an operation. Successful output
results retain a detached, recursively immutable snapshot; `to_json()` serializes
that snapshot as ordinary JSON data.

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

以後の変更では Project に埋め込んだ旧 Agent Core v3 の Task/worktree/Just API は使用しません。KAGARI v0.1.0 は検証済みの不変 Nix パッケージとして外付け導入し、承認済みの範囲で通常の Git Project から独立した no-remote Work Unit を使います。各 Job のモデル実行には新しい foreground TTY の Human Grant が必要で、KAGARI は元の Project のファイル変更・Commit・Push・PR・Merge を自動実施しません。成果物のGit統合は別途検証・承認します。正式なパッケージ契約は [KUMIKI v0.1.0 Release](https://github.com/upiscium/KUMIKI/releases/tag/v0.1.0) を参照してください。

**直接の OpenCode 開発実行は対象外です。** リポジトリに残す `opencode.json` は旧Agent Core v3のワークフロー設定ではなく、既定の `ritsu-no-direct-execution` をツールなしにし、組み込み `build` / `plan` を無効化する最小の保護設定です。`OPENCODE_CONFIG` 等による外部設定の上書きや同一ユーザーの別プロセスをOSレベルで防ぐものではありません。開発実行は検証済みKAGARIの限定Work Unitに限り、正規のTask単位Human承認を得てください。権限境界の詳細は [Security & Authority](docs/SECURITY.md) を参照してください。

## Scope boundaries

- LifeOS は**参考資料のみ**。GPL コードはコピー・移植せず、RITSU の実装は独自に作成する。
- 初期版で外部データや Home Lab に無制限の変更権限を与えない。
- TSUZRI、TSUMGI、ObsidianAutomation の機能を無条件に再実装しない。
- 「調査に失敗した」と「対象が存在しない」を混同しない。
- 仕様案と完成済み実装は区別し、未完成機能を利用可能と表示しない。

## License

BSD 3-Clause. See [LICENSE](LICENSE).
