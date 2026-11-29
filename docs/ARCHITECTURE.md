# RITSU Architecture v1 (Target Design)

Status: **Proposed design, not implemented** (revision `v1-2026-11-29`, Epic #18)
旧 Core v0.1 設計は [history/CORE-V0.1-ARCHITECTURE.md](history/CORE-V0.1-ARCHITECTURE.md)（現行仕様ではない）。

## Planes

```text
Clients (澪 / SUZKA / Opencode / Claude Code ...)
        | token
        v
  Gateway (data plane)  https://<host>/<server>/<endpoint>/
        |  per-server routing, failure isolation
        v
  Registered MCP servers (compose stacks on the host)

  Admin plane (WebUI)  --  compose / .env edit, update, register
        ^ only this plane may hold the docker socket
```

- **Gateway（データプレーン）:** 登録済みサーバだけをサーバ別エンドポイントで公開する。トークン認証。上流障害は当該サーバに閉じる。
- **管理プレーン:** 登録、compose / `.env` 編集、アップデート。compose 編集は事実上のコード実行入口のため、Gateway とは**別プロセス**とし、docker socket は管理側のみが持つ。

## Components (planned)

1. **Registry / Catalog (#21):** 管理者の明示操作で登録。登録時に `initialize` / `tools/list` 等を MCP プロトコルで取得し一覧化。カタログは再構築可能なスナップショットで、定義の正本ではない。
2. **Gateway (#22):** サーバ別エンドポイントでの公開。
3. **Client accounts & tokens (#23):** トークン発行・失効。クライアントごとの静的な割当。**割当の具体形は未確定。**
4. **Admin plane (#24):** WebUI。秘密値をマスクした差分表示、検証、旧版へのロールバック。
5. **Deployment (#25):** 専用 VM、tailnet、受付と Host 許可、バックアップ。
6. **Muse connector (#26):** `custom.ritsu` 単一コネクタへ並行移行。

## Source of truth

| Domain | System of record |
| --- | --- |
| Server definition | ホスト上の compose / `.env` / labels |
| Capability catalog | 取得スナップショット（再構築可能なキャッシュ） |
| Client tokens | RITSU（平文で保存・記録しない） |

## Existing code

`src/` の Capability Registry、Scheduler、Job Engine 等は旧設計の実装であり、現行アーキテクチャの構成要素ではない。処分は #20 で行う（保全してから退役）。それまでは現状のまま残る。
