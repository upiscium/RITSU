> **履歴文書（Superseded）:** 2026-10-27 の Core v0.1 初期設計。2026-11-29 の改訂（Epic #18）で現行仕様から外れた。現行仕様ではない。参照: [docs/VISION.md](../VISION.md)

# RITSU Vision / Scope v0.1

Status: **Initial approved direction; implementation pending**
Date: 2026-10-27

## Mission

RITSU（律）は、個人の情報・サービス・Home Lab・将来的な物理デバイスを安全に接続し、ユーザーの都度の指示なしでも、事前に許可された作業を継続する **Autonomous Operations & Capability Hub**。

Discord Bot は操作の主な窓口だが、主体ではない。Scheduler / Events が Discord 不在でも動作する。

## Confirmed principles

1. **SUZKA-independent**: PROJECT-SUZKA は将来、自身の Tool Calling 機能から RITSU の Capability を使う。RITSU の初期完成に SUZKA は不要。
2. **Local control plane**: ジョブ状態、権限、監査、最小限の監視はローカルで保持・実行する。
3. **Cloud-optional intelligence**: 停止許容な情報収集・要約・調査・開発処理には外部 LLM を積極的に使える。機密性・コスト・権限を別途判定する。
4. **Explicit authority**: LLM は作業の提案・説明ができるが、権限の付与や承認の代替はできない。
5. **Independent implementation**: LifeOS は設計・機能・テスト観点を参考にする。コードのコピーや派生実装は避ける。
6. **Integration before duplication**: TSUMGI / TSUZRI / ObsidianAutomation / MUSUBI 等との責務重複を避ける。
7. **Evidence & provenance**: 情報源、取得日時、不確実性、判断、実行結果を追跡できるようにする。

## System boundaries

- **RITSU**: 情報源・操作先への接続、実行制御、スケジュール、権限、承認、監査。
- **TSUMGI**: 推論・計算の外部 Provider。公開済み GA を前提とするが、API 統合は要検証。
- **TSUZRI**: Web 情報の調査パイプライン候補。OpenCode + Codex の利用構成を評価する。
- **OpenCode + Codex**: コーディング主体。情報収集パイプラインへの利用も想定し、実行権限を分ける。
- **KASANE**: 任意の知識検索 Provider。現状は必須依存としない。
- **MUSUBI / KAGARI**: 開発ワークフローと人間承認付き自己改善。
- **PROJECT-SUZKA**: 将来の応答・認知主体。Tool Call 側が RITSU を呼び出す。
- **ObsidianAutomation**: Vault 内の既存タスク・ノート管理の正本ルール。
- **Discord**: ユーザーへの通知・質問・承認画面の一つ。

## v0.1 objective

SUZKA / KASANE なしに起動可能な最小サービスとして、永続ジョブ管理、定時トリガー、Capability 登録、Default-deny 権限、実行履歴と Discord 窓口を段階的に実現する。最初は外部サービスへの変更権限を与えず、読取・報告を中心にする。

## Explicit non-goals for initial version

- SUZKA 内部の学習、記憶、Tool Calling の実装
- 自律的な PR merge や無審査の自己改良
- VM/LXC の自動削除や無条件のホスト更新
- 生活機器の自動操作と購入の自動確定
- KASANE の再開発、TSUZRI の機能全移植
- すべての情報源を単一 DB に移動すること

## Open design decisions

通信トランスポート（HTTP / MCP 等）、Discord 利用範囲、Vault 更新の単一書込経路、クラウドへの送信許可データ、運用用インフラ、モデルのコスト・稼働限界値は各機能の Issue で確定する。
