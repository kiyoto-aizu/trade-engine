# 全体データフロー

本書は、現行のJ-Quantsデータ基盤とF2スイング戦略のデータ経路を示します。旧デイトレード方式の処理フローは対象外です。

```mermaid
flowchart LR
    JQ[J-Quants API] --> Raw[Raw取得記録]
    Raw --> Canonical[Canonical daily / master / calendar]
    Canonical --> Contract[Consumer contract検証]
    Contract --> F2[F2シグナル・状態遷移]
    F2 --> Session[ペーパー / 本番セッション]
    F2 --> Backtest[日足バックテスト]
    Session --> State[ローカル状態・監査記録]
    Backtest --> Results[ローカル実行結果]
    Canonical --> PublicGuard[公開データ境界]
```

F2の判定とバックテストに使うデータ契約は[詳細設計20](../detail_design/20-swing-f2-strategy-design.md)と[J-Quants利用側の契約](../detail_design/19-jquants-consumer-contract.md)を参照してください。F2のバックテストは日足canonicalを入力とし、分足データへの切り替えやYahooへの暗黙のフォールバックを行いません。

J-Quantsの取得・canonical変換・利用側読取は分離されています。canonicalの世代管理と欠損の扱いは[詳細設計16〜19](../detail_design/19-jquants-consumer-contract.md)に従います。公開レポートへ出せる値は[公開レポートの安全境界](./public-report-publication.md)で制限します。

Yahoo Finance由来の分足データはF2のデータフローに含みません。既存の分足取得・保存仕様は[詳細設計04](../detail_design/04-minute-bar-backfill-design.md)を参照してください。

実行状態や取得データはローカルの`data/`配下に保存され、Git管理対象ではありません。個別データの配置と読み書きは各詳細設計を正とします。
