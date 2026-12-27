# trade-engine

株式市場データ基盤と、採用済みのF2スイング戦略を扱うリポジトリです。F2の設計・実装状況は[詳細設計20](docs/detail_design/20-swing-f2-strategy-design.md)と[Issue #76](https://github.com/kiyoto-aizu/trade-engine/issues/76)を正とします。

このリポジトリには旧デイトレード方式のコードも残っていますが、現在の戦略・運用手順としては案内しません。この文書整理では、ソースコード、外部API接続、OSタスク、口座設定を変更しません。設計資料やバックテスト結果だけでペーパー運用・実資金運用を開始しないでください。

## 現行の設計資料

- [F2スイング戦略](docs/detail_design/20-swing-f2-strategy-design.md) — 判定、約定模擬、バックテスト、受入条件
- [J-Quants consumer contract](docs/detail_design/19-jquants-consumer-contract.md) — canonicalデータの利用契約と公開境界
- [J-Quants運用オーケストレーション](docs/detail_design/18-jquants-ops-orchestration.md) — 取得処理と運用上の制約
- [市場データフロー](docs/architecture/flow.md)
- [コーディング規約](docs/architecture/coding-guidelines.md)
- [ドキュメント案内](docs/README.md)

## 構成

```text
src/
├── application/       ユースケース
├── config/            環境設定
├── domain/            モデルとビジネスルール
│   └── swing/         F2の純粋な判定・状態遷移
├── entrypoints/       CLI起動処理
└── infrastructure/   市場データ、API、永続化、通知

docs/                  設計・運用・データ契約
references/            外部API仕様
tests/                 自動テスト
```

F2の層構成と依存方向は[コーディング規約](docs/architecture/coding-guidelines.md)に従います。F2の判定ロジックは旧方式から独立させ、実行状態と成果物も別の領域に保存します。

## セットアップ

Python 3.10以上を用意し、仮想環境を作成して依存関係をインストールします。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

環境設定が必要な場合は、ローカルの`.env`または環境変数を使用してください。`.env`、認証情報、実データはコミットしないでください。公開レポートへ有料データや個別の価格系列を出力しないための条件は[公開レポートの安全境界](docs/architecture/public-report-publication.md)を参照してください。

## テスト

外部APIへ接続しない自動テストを実行します。

```powershell
python -m pytest
```

カバレッジ基準や変更対象ごとの確認方法は[コーディング規約](docs/architecture/coding-guidelines.md)を参照してください。
