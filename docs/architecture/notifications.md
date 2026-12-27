# Slack通知

共通のSlack送信処理は[`src/infrastructure/notification/slack_notify.py`](../../src/infrastructure/notification/slack_notify.py)にあります。送信先は環境設定から取得し、Webhook値や認証情報をソース・ログ・公開文書に記載しません。

| チャンネル | 用途 |
|---|---|
| `daily` | 定型運用結果 |
| `analysis` | 取込・分析結果 |
| `critical` | 停止や要確認の通知 |

送信に失敗した場合は共通処理が記録し、通知自体を業務処理の成功条件にしません。例外処理と呼出元への伝播は各entrypoint・use caseの実装に従います。

J-Quants取込の通知は[詳細設計18](../detail_design/18-jquants-ops-orchestration.md)、F2の通知項目と秘匿条件は[詳細設計20](../detail_design/20-swing-f2-strategy-design.md)を参照してください。F2の通知に銘柄コード、個別価格、具体的な資金情報を含めません。

旧デイトレード方式の通知文・スケジュール・取引結果は本書の対象外です。共通通知処理の存在を、旧方式の運用再開やF2の運用許可と解釈しないでください。
