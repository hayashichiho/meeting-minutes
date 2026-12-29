# Slack Bot仕様

## 操作
対象チャンネル（設定）に操作パネルを掲示する．参照用のユーザー一覧は config/presenters.csv を使用する．

| 操作 | 動作 |
|---|---|
| Zoom会議開始 | 会議IDを発行．開始時刻を保存．二重開始は不可 |
| 発表者選択 | 下書きの選択値のみ変更．時刻は確定しない |
| 発表者変更 | 選択を確定しイベント時刻を記録．直前の区間を閉じる．初回は最初の発表の開始 |
| Zoom会議終了 | 終了時刻を保存し，最後の発表区間を閉じる |

開始前・終了後の変更は不可．選択中の発表者は確認ボタン押下時の Slack の画面状態から取得する．選択未設定と，現在発表中の発表者への切替は拒否する．他の発表者を挟んだ再登壇は，「発表者変更」の確認ダイアログを通して記録できる．

## 表示
- 会議ID・状態（待機/会議中/録音待ち/処理中/下書き投稿済み/確認待ち/失敗）
- 現在の発表者と開始/切替履歴（既定はJST，パネルには発表履歴の直近15件を表示）
- 会議終了後にgaborへの保存案内
- エラー時は原因の概要と再処理方法．秘密情報は表示しない．

## 受信・永続化
Slack Bolt for Python の Socket Mode を使う．イベントはDB処理の前に ack する．Slack の `action_ts` を UTC の会議時刻として扱い，サーバー受信時刻も保存する．チャンネル，パネルメッセージ，操作ユーザー，操作種別，操作時刻を組み合わせたキーで再送を重複排除する．発表者変更・終了ボタンには対象の会議IDを含め，古いパネルから別の会議への操作を防ぐ．[Slack の操作イベント仕様](https://docs.slack.dev/reference/interaction-payloads/block_actions-payload/)

## 検証と起動

ローカルでは `python -m pytest tests/unit/test_slack_controls.py` を実行する．一時SQLiteとモックSlackクライアントで会議操作を確認できる．

実環境での確認は，ユーザーが承認済みのテストチャンネルで行う．アプリの Socket Mode と Interactivity を有効にし，`connections:write` の App トークンと `chat:write` の Bot トークンを用意する．Bot をテストチャンネルに追加し，`.env` に `SLACK_APP_TOKEN`，`SLACK_BOT_TOKEN`，`SLACK_CONTROL_CHANNEL_ID`，`SLACK_ALLOWED_USER_IDS`（カンマ区切り）を設定する．操作用パネルで使う発表者一覧を設定し，起動時に適用する `app.dry_run` を `false` にする．[Bolt の Socket Mode 設定](https://docs.slack.dev/tools/bolt-python/concepts/socket-mode/) · [Slack の投稿権限](https://docs.slack.dev/reference/methods/chat.postMessage/)

初回にパネルを投稿する場合は `python -m meeting_minutes.slack --connect --publish-panel` を手元で実行する．既存パネルで運用を再開するときは `python -m meeting_minutes.slack --connect` を使う．テストチャンネルで開始→2人の選択と変更→終了を試し，再起動後に「状態を更新」で録音待ちと時刻が表示されることを確認する．

## 仮チャンネル投稿

`SLACK_DRAFT_CHANNEL_ID` には，下書き議事録を自動投稿する確認用チャンネルの ID を設定する．操作パネルを置く先は `SLACK_CONTROL_CHANNEL_ID` で設定する．下書き投稿の実装は Phase 7 を予定している．
- 会議日・会議ID・発表者一覧
- 「AI生成・未確認」表示，修正後手動で正式投稿する案内
- 議事録本文（長文は分割またはファイル添付），gabor上の保存先（権限あるユーザー向け）
- チャンネル投稿のIDを永続化．返答が不明な場合は無条件再投稿せず照合する．
- 正式チャンネルへの自動投稿機能は作らない．

## 操作制限
`SLACK_CONTROL_CHANNEL_ID` で指定した操作チャンネルでは，パネルを利用できる全員が開始・変更・終了を操作できる．修正操作（時刻補正・対応付け・再実行）はMVPでは管理用CLIを候補とする．
