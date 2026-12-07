# RITSU Roadmap

Status: **Epic #18 complete in v0.1.0-rc.1** (revision `v1-2026-11-29`). Items below are the record of what was done; what remains is under "Future Work".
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

- [x] #24 管理プレーン（WebUI、スタック管理、アップデート）— 実装済み。AC は CI、テストVM、本番での実機確認で確認済み。画面は、カード一覧、編集とログの分割表示、ライフサイクルの操作（Start / Stop / Restart / Update）、カタログ（Enable/Disable）、クライアント（削除を含む）
- [x] #25 配置・運用基盤 — テストVM（A〜C、tailnet、再起動）と本番ホスト（実MCPとの同等性 D、PVEバックアップからの復元演習 E、LAN と VPN の2つの前段、Muse の ACL）で確認済み
- [x] #26 Muse コネクタ統合（`custom.ritsu`）— 本番で、澪が HTTPS・名前形式・プラットフォームの資格情報（サロゲートの差し替え）で、NetBox と Obsidian の読み取りに接続できることを確認（直通と結果が一致）。失効で拒否（401）、再発行で復旧（クライアント側の作業なし）。旧コネクタ・旧ACLは撤去済み。NetBox の書き込みは、旧経路では有効だったが、初期スコープは読み取りのみとし、必要になった時点で別の承認を取って追加する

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

## Future Work

- 監視と通知（異常に気付く仕組み。RITSU の責任範囲との関係を先に決める）— #71
- ネットワークレベルでの迂回防止（現状は Not Supported）
- 上流のリソース・プロンプトの公開（現状はツールのみ）
- ゲートウェイと前段の冗長化（現状は1台構成）
- RITSU 自体の更新の自動化（現状は手動）
