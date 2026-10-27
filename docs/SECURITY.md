# RITSU Security & Authority v0.1

Status: **Design policy / implementation pending**

## Trust model

取得した Discord メッセージ、Vault ノート、Web ページ、ニュース、論文、CVE データ、LLM 応答は**すべて非信頼入力**とする。そこに記載された命令で Tool 権限や処理対象を変更してはならない。

RITSU の Policy Engine は Model / SUZKA / OpenCode とは独立した確定的な実行境界である。

## Default-deny operation classes

| Class | Example | Default |
| --- | --- | --- |
| Observe | Calendar 参照、VM 一覧、公開ニュース検索 | 明示的な Scope 内で自動許可 |
| Analyze | 要約、関連度評価、CVE 調査 | 入力データと Provider 送信先を検査 |
| Propose | 更新計画、改善 Issue 案、Vault 編集差分 | 自律提案可能、適用不可 |
| Bounded write | 指定された Vault ノートの更新、許可済み構成反映 | 操作対象と条件を限定して承認 |
| Disruptive | VM 削除、ホスト更新、ネットワーク変更、外部購入、権限昇格 | 初期は不許可。後期も個別承認を原則 |

批准済み自動化ポリシーがある場合でも、そのポリシーで対象・操作・時間帯・リスク・回数を狭く定義し、実行直前に照合する。

## Critical invariants

1. LLM と Agent の出力は承認・権限の根拠にはならない。
2. Capability は Schema、対象 Scope、Actor、リスク、承認境界で制限する。
3. 外部ログ・通知・プロンプトに機密情報（Token、Cookie、パスワード等）を出さない。
4. クラウド送信は Source classification + Explicit policy に従い、デフォルトで機微なローカル情報を送らない。
5. OpenCode の情報収集用とコーディング用は、実行ユーザー / 設定 / 作業領域 / 許可ツールを分離する。
6. 公開 Web・Vault からのリンク追跡時に SSRF / Path traversal / symlink escape を防止する。
7. Job と副作用 Receipt を持ち、実行済み操作を盲目的に繰り返さない。
8. ユーザーの個人データや実運用インベントリは、GitHub の public docs / tests に記載しない。
9. 認証なしの開発 API / Web UI を外部ネットワークに露出しない。
10. 緊急停止・設定の取り消し・ログ監査・失敗後復帰を設計に含める。

## Home Lab / CVE response

- 初期は Proxmox 等からの情報取得・CVE 情報と資産構成の照合・更新提案まで。
- CVE とパッケージ名の機械的な一致だけで更新を実行しない。Vendor advisory、distribution backport、実際の影響範囲、可用性要件を確認する。
- 更新可能化には、明示対象・保守ウィンドウ・バックアップ/スナップショット確認・Health Check・Rollback Plan・依存関係の確認を要件とする。
- ノード・ネットワーク・ストレージに高い影響を与える操作は、原則として都度ユーザー承認。
- 読取の認証情報と変更の認証情報を分ける。

## License / provenance

LifeOS の機能・構造・公開仕様は参考資料とするが、GPL-3.0 のコード片・ファイルを RITSU へコピーしない。第三者ライブラリの採用時はライセンスを確認し、由来と依存関係を記録する。

## Deferred implementation details

承認トークンの署名と失効方式、暗号化、ユーザー認証、監査保存期間、機密分類ルール、バックアップを各実装 Issue で具体化する。未実装段階で安全性を保証したと主張しない。
