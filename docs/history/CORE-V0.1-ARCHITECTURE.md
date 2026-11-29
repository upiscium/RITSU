> **履歴文書（Superseded）:** 2026-10-27 の Core v0.1 初期設計。2026-11-29 の改訂（Epic #18）で現行仕様から外れた。現行仕様ではない。参照: [docs/ARCHITECTURE.md](../ARCHITECTURE.md)

# RITSU Architecture v0.1 (Target Design)

Status: **Proposed design, not implemented**
Date: 2026-10-27

## Logical layers

```text
Timer / Poll / Webhook / Discord / Future SUZKA Tool Client
                         |
                   Event Intake
                         |
             Scheduler & Durable Jobs
                         |
         Capability Registry + Policy Gate
                         |
                   Job Executor
                         |
        +----------------+----------------+
        |                |                |
    Read Adapters   AI/Research       Action Adapters
    Calendar        TSUMGI            Vault updates
    WebDAV          TSUZRI            Proxmox
    Inventory       OpenCode          future IoT
        |                |                |
        +----------------+----------------+
                         |
             Evidence & Audit Store
                         |
                  Discord / API
```

**RITSU Core は SUZKA や Discord に依存して起動してはいけない。** 対話・推論 Provider の障害はジョブ単位で隔離し、Scheduler の状態を失わせない。

## Core capabilities (future contracts)

1. `EventSource`: source ID、取得時刻、event ID、payload schema、観測元の区分を付与する。
2. `JobManager`: 定時 / 手動 / イベント起点のジョブを永続化。キュー、lease、再試行・停止・期限を扱う。
3. `CapabilityRegistry`: 説明、入力/出力 schema、対象 Resource、効果分類、権限 Scope、Provider を登録する。
4. `PolicyGate`: Actor、Scope、対象、アクション、期限、承認・停止条件を **実行直前** に判定する。
5. `Executor`: 許可された Capability を実行し、Receipt を永続化する。
6. `EvidenceStore`: 外部取得情報の出典・取得日時・正本参照・不確実性を記録する。
7. `NotificationSurface`: Discord 等への通知。配送失敗でジョブが二重実行されないようにする。

## Job lifecycle

```text
pending -> eligible -> running -> succeeded
             |           +-----> retry_wait -> eligible
             |           +-----> failed
             +-----------------> blocked (policy/approval)
             +-----------------> cancelled
```

- Job key、trigger ID、投稿先で重複起動を検出する。
- 外部へ副作用を伴う操作は、再試行前に Receipt や対象側の状態で既適用を照合する。
- 成否不明の操作を盲目的に再送しない。bounded retry と operator-visible unknown を持つ。
- 外部 Provider の応答が失われても、局所的な Job 状態を破損しない。
- 時間・操作数・トークン量などの Budget をジョブに関連づける。

## Model / service routing

- **Deterministic Core**: Scheduler、期限計算、ACL、対象 ID、操作承認、重複排除は LLM に委譲しない。
- **AI Providers**: TSUMGI をローカル第一候補とし、OpenCode / Codex を別アダプターとする。
- **Cloud-bound jobs**: タイムアウト・レート上限・コスト上限を設定し、停止時は deferred / degraded とする。
- **Information pipeline**: TSUZRI はサービスとして呼び出す。未実装の OpenCode 連携は別 Issue。
- **Research / papers**: 出典・公開時刻・文書種別を保存し、取得できた範囲だけ要約する。
- **Knowledge**: KASANE は将来の任意 Connector。初期版の永続化の前提にしない。

## Authority and knowledge ownership

| Domain | System of record |
| --- | --- |
| Calendar events | Calendar source |
| Vault notes / Tasks | Obsidian / ObsidianAutomation-defined rules |
| News / papers | Published source + fetched receipt |
| Job / Approval / Audit | RITSU local persistent state |
| Knowledge capsules | Optional KASANE |
| Persona / episodic memory | Future SUZKA |

KASANE・SUZKA・RITSU の状態を同一 DB へ統合することは目標ではない。出典参照・有効時点・権限情報を Connector 境界で保持する。

## Deployment intent

初期は Linux の単一サービス + SQLite による構成を想定。Python/FastAPI は候補だが、API の公開は最低限にする。専用の権限の低いサービスアカウントで実行し、Home Lab 制御トークンと読取トークンは分離する。
