# RITSU Roadmap

Status: **Planning, not a release commitment** (revision `v1-2026-11-29`, Epic #18)
旧 Core v0.1 ロードマップは [history/CORE-V0.1-ROADMAP.md](history/CORE-V0.1-ROADMAP.md)（現行ではない）。

各項目の実装は、Issue ごとの Task 契約と Human 承認に従う。本ロードマップは一括実装の権限を与えない。

## Phase 0 — 改訂の確定

- [ ] #19 設計文書の改訂（本文書群）
- [ ] #20 Core 系部品の退役と、別プロジェクトへの移管パッケージ

## Phase 1 — Gateway

- [ ] #21 MCP Server Registry / Catalog
- [ ] #22 MCP Gateway 公開層
- [ ] #23 クライアントアカウント・トークンと静的割当

## Phase 2 — 管理プレーンと運用

- [ ] #24 管理プレーン（WebUI、スタック管理、アップデート）
- [ ] #25 配置・運用基盤
- [ ] #26 Muse コネクタ統合（`custom.ritsu`）

## Phase 3 — 細粒度化

- 時期・内容は未定。Phase 1〜2 の運用結果を見て決める。

## Feature-level acceptance (Epic #18)

- **AC-MCP-01:** 未登録サーバは公開されない。登録は管理者の明示操作のみ。
- **AC-MCP-02:** トークンなしは接続不可。トークンは失効でき、平文で残らない。
- **AC-MCP-03:** 1つの上流障害が他のサーバに影響しない。
- **AC-MCP-04:** `.env` / compose 編集で秘密値が平文で残らず、検証失敗時は適用されず、ロールバックできる。
- **AC-MCP-05:** 「RITSU 経由でしかアクセスできない」と読める保証表現がない。
- **AC-MCP-06:** Core 系部品の処分が完了し、残置は理由と範囲が文書化されている。
