# ドキュメント案内

## 資料の場所

| フォルダ | 内容 |
|---|---|
| [`architecture/`](./architecture/) | 構成、データフロー、スケジュール、通知、コーディング規約 |
| [`detail_design/`](./detail_design/) | J-Quants基盤、共有市場データ、F2の詳細設計 |
| [`reference/`](./reference/) | ソース上の設定項目などの生成参照資料。旧設定が含まれる場合があります |
| [`adr/`](./adr/) | 現行設計に関係する設計判断 |
| [`tasks/`](./tasks/) | GitHub Issueで管理しない独立タスク記録 |
| [`reviews/`](./reviews/) | J-Quants基盤などのレビュー・検証記録 |
| [`prompts/`](./prompts/) | J-Quants等の現行資料に使う調査・実装プロンプトとrunbook |

## 現行の設計

- [F2スイング戦略](./detail_design/20-swing-f2-strategy-design.md) — 戦略判定、状態遷移、日足約定模擬、バックテスト
- [J-Quants利用側の契約](./detail_design/19-jquants-consumer-contract.md) — canonical schema、欠損の扱い、公開境界
- [J-Quants運用オーケストレーション](./detail_design/18-jquants-ops-orchestration.md)
- [J-Quants指定日取得・canonical Parquet](./detail_design/17-jquants-single-day-ingestion.md)
- [J-Quants raw・取得台帳](./detail_design/16-jquants-raw-ledger.md)
- [J-Quants V2クライアント](./detail_design/15-jquants-v2-client.md)
- [共有分足データ取得・保存](./detail_design/04-minute-bar-backfill-design.md) — F2の入力仕様ではありません
- [市場指標分析](./detail_design/10-market-analysis-design.md)

F2は実装・受入の途中です。バックテストの実行結果は人間の確認前に採用根拠や運用判断として扱わず、詳細設計20に定めた受入条件を確認してください。

## architecture資料

- [全体データフロー](./architecture/flow.md)
- [実行スケジュール](./architecture/schedule.md)
- [Slack通知](./architecture/notifications.md)
- [公開レポートの安全境界](./architecture/public-report-publication.md)
- [コーディング規約](./architecture/coding-guidelines.md)
- [レビュー基準](./review-criteria.md)

## 運用ルール

- 仕様変更時は、対応する詳細設計とこの案内を同時に更新してください。
- 詳細設計書は[共通ひな形](./detail_design/_template.md)の構成に従ってください。
- 旧デイトレード方式の設計・手順は現行仕様として参照しません。旧方式のソースやOSタスクを変更・再有効化する場合は、別途承認を得てください。
