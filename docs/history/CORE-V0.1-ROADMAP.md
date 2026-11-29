> **履歴文書（Superseded）:** 2026-10-27 の Core v0.1 初期設計。2026-11-29 の改訂（Epic #18）で現行仕様から外れた。現行仕様ではない。参照: [docs/ROADMAP.md](../ROADMAP.md)

# RITSU Roadmap

Status: **Planning, not a release commitment**
Date: 2026-10-27

## Foundation / bootstrap

- [x] Adam の `~/Documents/Programs/RITSU` に新規作業領域を確保
- [x] KUMIKI `agent-python` を展開して初回 bootstrap
- [x] 独立した Git 作業ツリーを初期化
- [x] GitHub の private repository を作成し、origin に登録
- [ ] KUMIKI の repository policy を適用・検証
- [ ] 最初の Epic と分離された実装 Issue を確定

## Phase 1 — Local autonomous core

**Goal:** SUZKA と外部 LLM がなくても、Job を安全に定期実行し、結果を追跡できる。

- [ ] Durable jobs, scheduler, bounded retries, idempotent receipts
- [ ] Capability registry + tool schemas + policy gate (default deny)
- [ ] Audit events / failure classification / health checks
- [ ] Discord read-only command and notification surface
- [ ] モック Adapter を用いた E2E: 再起動後に二重実行なし

## Phase 2 — Information and morning brief

- [ ] Google Calendar / Nextcloud WebDAV から限定読取
- [ ] 日付・期限、部分失敗、元データの出典検証
- [ ] TSUMGI Provider と cloud-optional routing
- [ ] TSUZRI + OpenCode / Codex 情報収集の接続評価
- [ ] News / YouTube / paper ingestion のアダプター
- [ ] Discord への定時報告と追跡可能なリンク

## Phase 3 — Context and bounded action

- [ ] ユーザーからの追加検索・関連情報照合
- [ ] ObsidianAutomation と競合しない Vault 更新契約
- [ ] 外部送信データの分類・レビュー
- [ ] KASANE（利用可能になった場合のみ）連携
- [ ] MUSUBI/KAGARI による自己改善提案・レビュー付き PR

## Phase 4 — Home Lab and CVE

- [ ] Proxmox / VM / LXC / OS / Service inventory
- [ ] CISA KEV / NVD / Vendor advisory 収集
- [ ] Asset と脆弱性の影響評価、誤検知検証
- [ ] Vault への構成インベントリ反映
- [ ] 人間承認付き更新計画 → 操作・検証・Rollback

## Phase 5+ — SUZKA / Physical world

- [ ] SUZKA 自身の Tool Calling から RITSU Capability API に接続
- [ ] スコープ限定の操作権限と人間承認の継承
- [ ] Home Assistant / センサー / 空調 / 消耗品管理
- [ ] 事故防止・自動制御停止・外部依存障害からの復帰

## Initial acceptance criteria candidates

- **AC-CORE-01:** SUZKA / TSUMGI / OpenCode / Discord が使えなくても Scheduler の永続状態が失われない。
- **AC-CORE-02:** 未登録または未承認の Capability 実行は副作用なしに拒否される。
- **AC-CORE-03:** 再起動・再試行・APIタイムアウトでジョブまたは通知が盲目的に二重実行されない。
- **AC-CORE-04:** 成功、失敗、データなし、取得失敗を区別し、出典が辿れる。
- **AC-CORE-05:** 既存サービスの資格情報を共有せず、権限別の Connector 契約で統合する。

各 AC は実装 Issue の対象と証拠・測定方法を決めたうえで固定する。ロードマップは全フェーズの一括実装権限を与えない。
