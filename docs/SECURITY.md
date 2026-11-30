# RITSU Security & Authority v1

Status: **Design policy / implementation pending** (revision `v1-2026-11-29`, Epic #18)
旧 Core v0.1 の Policy / Home Lab 方針は [history/CORE-V0.1-SECURITY.md](history/CORE-V0.1-SECURITY.md)（現行仕様ではない）。

## Trust model

MCP サーバの応答、ツール記述、クライアント入力はすべて非信頼入力として扱う。RITSU は承認待ち（needs_approval）や旧 Policy Gate を持たない。制御は認証と、クライアント×サーバ×ツール単位の allow / deny 規則（2値、未設定は拒否）で行う。

## Not Supported / Future Work

- **Not Supported:** MCP サーバへの直接接続（バイパス）への対処。RITSU の制御と監査は **RITSU 経由のリクエストにのみ**適用される。
- **Future Work:** ネットワークレベルでの迂回防止。

## Critical invariants

1. 登録されていない MCP サーバは公開しない。登録は管理者の明示操作のみ。
2. トークンを持たないクライアントはゲートウェイに接続できない。トークンは失効でき、平文でコード・文書・ログに残さない。
3. 管理プレーンとゲートウェイはプロセスを分離する。docker socket は管理側のみが持つ。
4. 秘密情報（上流トークン、クライアントトークン、`.env` の値）を Git・文書・通常ログ・UI・差分表示に平文で出さない。
5. compose / `.env` の変更は検証に失敗したら適用せず、旧版へロールバックできる。
6. ゲートウェイをインターネットへ公開しない。認証なしの管理 UI を露出しない。
7. 1つの上流サーバの障害を他の公開へ波及させない。
8. 個人データや実運用インベントリを public docs / tests に記載しない。
9. 未実装の段階で安全性を保証したと主張しない。
10. ツール単位の deny は上流へ到達させず、`tools/list` からも除外する。規則未設定は拒否する（#22）。

## 未確定

allow / deny 規則の保存形式と編集手段（#23）、管理 UI の認証方式（#24）は未確定。

## KAGARI v0.1.0への移行とOpenCode境界

- **唯一サポートする開発実行経路:** 公開されたKAGARI v0.1.0の検証済み不変Nixパッケージが生成する、外部の独立・full-history・no-remote Git Work Unit。新しいTaskごとにパッケージ・Project・TaskSpecへ結び付いたローカルforeground-terminal Human Grantを取り直す。旧v3のTask/Grantを再利用しない。
- **非サポート:** RITSUのチェックアウトを直接対象とする非管理OpenCode Agent/Task実行。旧Agent Core v3の`.automation/**`や`.opencode/**`は退役対象だが、それに付随していたOpenCodeの権限制限を無言で消してはならない。
- リポジトリ内の新しい`opencode.json`は**v3とは独立したfail-closed保護設定**とする。既定の`ritsu-no-direct-execution`は編集・Shell・Task・Web・ファイル参照のツールを持たず、既存の`build`と`plan`を無効化する。Rootの`task`・`edit`・`bash`・`external_directory`なども`deny`とする。旧v3のオーケストレーションや実行権限は復活させない。
- KAGARIの正規`prepare-task`はこの`task: deny`を検出すると、別個の`NATIVE_TASK_PERMISSION`承認を要求する。Task準備や`doctor`の成功だけではHuman承認、実モデル実行、Product適用を意味しない。承認を省略・流用しない。
- **保証の限界:** 上記は既定の直接実行を制限するOpenCode構成であり、OSサンドボックス・同一UIDの敵対プロセス封じ込め・`OPENCODE_CONFIG`などの設定上書き・任意のグローバルAgent選択を防ぐものではない。外部のKAGARI GAも`production_activation=false`かつ内側のNativeコンポーネントは`TEST_ONLY_UNQUALIFIED`。一切の実環境Tool使用許可を本設定から推論しない。
- 既存の汚れた旧v3 Task #2 Worktreeと証拠・Git管理記録は、正確なMerge後の別途承認済み退役手順が整うまで維持する。`git worktree remove --force`や手動`.git/worktrees`削除で代用しない。

## License / provenance

LifeOS の機能・構造・公開仕様は参考資料とするが、GPL-3.0 のコード片・ファイルを RITSU へコピーしない。第三者ライブラリの採用時はライセンスを確認し、由来と依存関係を記録する。
