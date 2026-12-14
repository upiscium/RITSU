# RITSU Vision / Scope v1

Status: **Direction of record; implemented (v0.1.0 GA; current v0.1.1)** (revision `v1-2026-11-29`, Epic #18)
Date: 2026-11-29

旧設計（Core v0.1、自律実行基盤）は [history/](history/) に分離した。Epic #1 は Epic #18 により supersede される（扱いの確定は #19 / #20）。

## Mission

RITSU（律）は、**MCP サーバを安全に統合して公開する基盤**である。自作 MCP サーバ（NetBox MCP、Obsidian Gateway MCP 等）を登録・一覧化し、クライアントへ認証付きで公開し、運用管理する。

## 責任範囲

- MCP サーバの明示的な登録と、登録時の Capability 取得（カタログ化）
- サーバ別エンドポイントでの公開（ゲートウェイ）
- クライアントアカウント・トークンによる認証と、静的な公開構成
- compose / `.env` の管理 WebUI とアップデート手順
- 専用 VM への配置と運用

## 責任範囲に含まれないもの

- **RITSU は能動的に何かを開始しない。** 時間駆動・イベント駆動の自律実行は含めない。Job システムは廃止する。自律実行は別プロジェクト（定期実行用レジストリサーバ）として分離し、RITSU の1クライアントとして接続する。
- `needs_approval`（承認待ち）と旧 Policy Gate。廃止する。ツール単位の allow / deny（2値、未設定は拒否）はゲートウェイで実装する（2026-11-30決定、#22）。規則の保存形式は未確定（#23）。
- **Not Supported:** MCP サーバへの直接接続（バイパス）への対処。ネットワークレベルの迂回防止は Future Work。

## Principles

1. **File is the source of truth:** サーバ定義の正本はホスト上のファイル（compose / `.env` / labels）。RITSU の DB に定義を複製しない。カタログは再構築可能な取得スナップショット。
2. **Explicit registration:** 登録は管理者の明示操作のみ。未登録のサーバは公開されない。
3. **Failure isolation:** 1つの上流サーバの障害が他の公開に影響しない。
4. **Local-first:** 内部ネットワーク前提。ゲートウェイをインターネットへ公開しない。
5. **Independent implementation:** LifeOS は参考資料のみ。GPL コードはコピーしない。

## Clients

澪、SUZKA、Opencode 経由のローカル LLM、ローカル実行の Claude Code 等。いずれも RITSU 発行のトークンで接続する。

## Open design decisions

静的割当の具体形（#23）、管理 UI の認証方式（#24）、配置詳細（#25）、Muse コネクタ移行（#26）は各 Issue で確定する。確定前に決まったものとして扱わない。
