# RITSU Roadmap

Status: **Planning, not a release commitment** (revision `v1-2026-11-29`, Epic #18)
旧 Core v0.1 ロードマップは [history/CORE-V0.1-ROADMAP.md](history/CORE-V0.1-ROADMAP.md)（現行ではない）。

各項目の実装は、Issue ごとの Task 契約と Human 承認に従う。本ロードマップは一括実装の権限を与えない。

## Phase 0 — 改訂の確定

- [x] #19 設計文書の改訂（本文書群）
- [x] #20 Core 系部品の退役と、別プロジェクトへの移管パッケージ

## Phase 1 — Gateway

- [x] #21 MCP Server Registry / Catalog
- [x] #22 MCP Gateway 公開層
- [x] #23 クライアントアカウント・トークンと静的割当

## Phase 2 — 管理プレーンと運用

- [ ] #24 管理プレーン（WebUI、スタック管理、アップデート）— 実装済み。AC は CI とテストVMでの実機確認で確認済み。Close の承認待ち
- [ ] #25 配置・運用基盤 — テストVMでの受入確認（`docs/ACCEPTANCE.md` の A〜C、tailnet 経路、再起動）は実施済み。残り: 実MCPとの同等性（D）、PVEバックアップからの復旧演習（E）、Muse 用の ACL の確認
- [ ] #26 Muse コネクタ統合（`custom.ritsu`）— RITSU 側の接続仕様と初期スコープ（読み取りのみ）は #26 に記録済み。実接続は、実E2Eを通せる状態にした後

## Phase 3 — 細粒度化

- 時期・内容は未定。Phase 1〜2 の運用結果を見て決める。

## Feature-level acceptance (Epic #18)

確認状況は、CI のテストと、テストVMでの実機確認（`docs/ACCEPTANCE.md` の実施記録）による。

- **AC-MCP-01:** 未登録サーバは公開されない。登録は管理者の明示操作のみ。 — 確認済み（C1・C4・C8）
- **AC-MCP-02:** トークンなしは接続不可。トークンは失効でき、平文で残らない。 — 確認済み（C5・C7）
- **AC-MCP-03:** 1つの上流障害が他のサーバに影響しない。 — 確認済み（C9）
- **AC-MCP-04:** `.env` / compose 編集で秘密値が平文で残らず、検証失敗時は適用されず、ロールバックできる。 — 確認済み（B2・B3・B4・B6・B6b）
- **AC-MCP-05:** 「RITSU 経由でしかアクセスできない」と読める保証表現がない。 — 文書は `README.md` と `docs/SECURITY.md` で Not Supported と明記。リポジトリ内の文言を検索して確認済み
- **AC-MCP-06:** Core 系部品の処分が完了し、残置は理由と範囲が文書化されている。 — 完了（#20、移管パッケージはHash検証済み、`archive/core-v0.1-pre-retirement` タグ）
