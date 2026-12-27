# 詳細設計書 04 Yahoo Finance分足データ取得・保存

> 本書は既存のYahoo Finance分足取得経路とParquet保存形式の資料です。F2の入力仕様ではなく、J-Quants分足の取得・保存を定義するものでもありません。
> 明示的な起動は外部APIへ接続する可能性があります。本書の整理だけでは取得処理や定期実行を許可しません。

## 1. 範囲

既存の分足取得entrypointは、取得した`MinuteBar`を銘柄・日付単位のParquetパーティションへ保存します。売買判断、F2のバックテスト、J-Quants日足canonicalの変換は本書の対象外です。

対象となる既存実装:

- `src/entrypoints/run_minute_backfill.py`
- `src/entrypoints/save_daily_minute_bars.py`
- `src/entrypoints/run_index_minute_backfill.py`
- `src/entrypoints/run_midday_minute_backfill_once.py`
- `src/infrastructure/market_data/get_intraday_bars.py`
- `src/infrastructure/persistence/parquet_minute_bar_repository.py`

## 2. データ契約

| 項目 | 形式・場所 | 備考 |
|---|---|---|
| データ源 | Yahoo Finance intraday chart API | J-QuantsのAPI・契約とは別経路 |
| 分足モデル | `src/domain/models.py`の`MinuteBar` | 日時、OHLC、出来高を保持 |
| Parquet保存先 | `data/minute_bars_parquet/symbol=<symbol>/date=<YYYY-MM-DD>/data.parquet` | 出力先は設定で変更可能 |
| リポジトリ | `ParquetMinuteBarRepository` | `append_bar()`は時刻単位で更新、`replace_bars()`はパーティション単位で置換 |

`replace_bars()`は指定パーティション全体を置換するため、保存経路ごとの差分を`replace_bars()`の意味と混同しません。

| 保存経路 | 同時刻の扱い | 保存範囲 |
|---|---|---|
| `MinuteBarBackfillUseCase` | 既存時刻を保持し、新規時刻だけを追加 | 対象銘柄・日付のパーティション全体を新しい集合で置換 |
| `DailyMinuteBarSaveUseCase` / `save_daily_minute_bars` | Yahooの取得足で同時刻を置換し、取得できなかった既存時刻は保持 | 対象銘柄・日付 |
| `IndexMinuteBarSaveUseCase` / `run_index_minute_backfill.py` | Yahooの取得足で同時刻を置換し、取得できなかった既存時刻は保持 | 指数専用の`data/index_minute_bars_parquet/` |
| `MiddayFilteringUseCase` | 対象日の09:00〜09:30だけ既存足を除き、取得足で置換 | 対象銘柄・日付の範囲内 |
| `append_bar()` | 同時刻は既存行を置換する。Yahoo由来の既存時刻は簡易ポーリングで上書きしない例外を持つ | 1件追加または置換 |

指数専用の保存先を分けるのは、株価銘柄の分足パーティションと指数の分足パーティションを混在させず、DuckDB等の既存読取経路を壊さないためです。

対象追加の入口は、`src/entrypoints/save_daily_minute_bars.py`と`src/entrypoints/run_index_minute_backfill.py`です。分足取得・保存は旧方式で停止済みであり、現在のJ-Quants日足入力とは別経路です。

保存形式の詳細は[`data/minute_bars_parquet/用途_Parquet形式の分足データ.md`](../../data/minute_bars_parquet/用途_Parquet形式の分足データ.md)を参照してください。

## 3. 欠損・取得失敗

取得できないデータを推定値や別のデータ源で補完しません。空の取得結果、取得例外、対象日データの欠落は、実際に出来高がなかったことの証明にはなりません。呼出元は取得状態を区別し、入力完全性を確認してから用途に使用してください。

既存パーティションの破損や保存エラーは成功として扱わず、各取得処理の終了状態とログを確認してください。データの削除・再取得・上書きは本書の対象ではありません。

## 4. F2および運用との境界

F2はJ-Quants canonicalの日足データを使用し、分足へ暗黙に切り替えません。F2のデータ源とバックテスト条件は[詳細設計20](./20-swing-f2-strategy-design.md)、J-Quantsのデータ契約は[詳細設計19](./19-jquants-consumer-contract.md)を参照してください。

旧デイトレード方式の定期バックフィル手順は掲載しません。既存entrypointの実行、外部API接続、OSタスクの登録状態は別途承認・確認が必要です。
