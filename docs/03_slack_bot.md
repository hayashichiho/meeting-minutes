# Slack 通知と下書きの確認

## テスト投稿

`.env` に `SLACK_BOT_TOKEN` と `SLACK_DRAFT_CHANNEL_ID` を設定する．既存の Bot に `chat:write` を付け，テスト対象のチャンネルに追加する．[Slack の投稿権限](https://docs.slack.dev/reference/methods/chat.postMessage/)

```bash
MEETING_MINUTES_DRY_RUN=false python -m meeting_minutes.pipeline test-slack --connect
```

指定チャンネルに「議事録システムのテスト投稿です．」が1件届く．このコマンドでは録音・議事録を使わない．

## gabor の更新通知と下書き生成

[gabor の設定](04_storage_and_sync.md) と [議事録処理の設定](08_testing_operations.md#phase-7-の実行と再開) を済ませてから監視を起動する．

```bash
MEETING_MINUTES_DRY_RUN=false python -m meeting_minutes.pipeline watch --connect
```

会議に対応付けられた録音が安定して取得できたとき，確認用 Slack に「gabor の録音フォルダが更新されました．」と通知する．同じ録音への通知は再起動後も重複させない．録音ファイルの名前は `<会議ID>.m4a` または `<会議ID>.mp4` にする．別の名前の場合は，Web の「録音待ち」に表示された会議 ID と実際の名前を `python -m meeting_minutes.storage associate <会議ID> <録音ファイル名>` で対応付ける．

担当者が録音開始時刻と連続性を確認したら，次の例を実際の値に置き換えて登録する．安定して取得できた録音は，監視が登録内容に基づいて自動処理する．

```bash
python -m meeting_minutes.pipeline queue <会議ID> \
  --recording-start '2027-01-02T13:00:00+09:00' --confirm-recording
```

処理が中断・失敗した場合は，既存の `pipeline status` と `pipeline run` で確認・再開する．初回ジョブを作る前に中断した場合は，もう一度 `queue` で登録できる．`slack.auto_post_drafts = false` の場合は，監視通知・自動下書き投稿・Web からの Slack 投稿を無効にする．

## Web で修正して投稿

`.env` に `WEB_UI_PASSWORD` を設定して起動する．ブラウザーのログイン画面ではユーザー名 `review` と設定したパスワードを入力する．別端末から利用する場合は SSH のローカル転送を使う．

```bash
MEETING_MINUTES_DRY_RUN=false python -m meeting_minutes.web --connect
```

「議事録」タブは生成結果を15秒ごとに確認し，新しい下書きを会議一覧に追加する．同じ会議に新版があっても編集中の本文を上書きしない．「修正版を保存」は gabor に新しい版を作り，「確認用 Slack に投稿」はその版を同じ確認用チャンネルへ投稿する．投稿応答の成否が不明な場合は Slack 側で照合する．正式チャンネルへの投稿は担当者が手動で行う．
