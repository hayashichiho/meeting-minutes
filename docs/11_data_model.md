# データモデル（設計案）

## SQLite
| テーブル | 主な属性 |
|---|---|
| meetings | id, channel_id, status, started_at_utc, ended_at_utc, recording_start_at_utc, offset_source |
| meeting_events | slack_event_key, meeting_id, kind, event_at_utc, received_at_utc, presenter_id, presenter_name_snapshot, value_text |
| recording_assignments | meeting_id, file_name |
| recordings | id, meeting_id, remote_path, size_bytes, mtime_ns, sha256, local_path, duration_sec, status |
| jobs | meeting_id, stage, inputs_json, results_json, attempts, last_error, updated_at |
| slack_posts | meeting_id, channel_id, message_ts, state |

Phase 1 では `meetings` と `meeting_events` を作成する．開始・発表者変更・終了を同じイベント台帳に保存し，操作種別をまたいでイベントキーを一意にする．受信時刻は初回の値を保持する．同じ操作の再送には元の会議IDを返す．進行中の会議を1件に制限し，状態更新とイベント記録を同一トランザクションで確定する．

司会者名，手動で設定した会議の開始・終了時刻，発表の追加・修正・削除は操作時刻とともに `meeting_events.value_text` に保存する．会議時刻の修正は `meetings.started_at_utc` と `meetings.ended_at_utc` に反映する．発表の更新は安定した履歴 ID で元の操作と対応付ける．上書き前の操作を台帳に保持し，操作画面の更新競合はイベントのリビジョンで検出する．既存DBの列は起動時に追加する．

発表区間は発表者変更イベントと手動修正を適用した後に時刻順に導出し，次の発表の開始，または会議終了を区間の終端とする．初回発表までの時間は発表区間に含めない．発表者を確定せず会議を終了した場合は空の区間一覧を保持する．時刻はUTCで保存し，録音開始との対応は録音処理の段階で検証する．ジョブ段階と成果物版の一意制約は各機能の実装時に定める．

Phase 3 では手動対応付けとローカルコピーを記録する．録音テーブルでは会議ID，元パス，SHA-256 をそれぞれ一意とする．同じ版を再検出しても行は追加しない．コピー確定時点では録音が `PENDING_MEDIA_VALIDATION`，会議が `WAITING_RECORDING` の状態にある．

Phase 4 ではローカルコピーのSHA-256を照合し，全分割結果の確定後に録音を `SPLIT_READY` に更新する．会議の `recording_start_at_utc` と `offset_source`，録音の `duration_sec` を同じトランザクションで保存する．分割後の会議はジョブ連携まで `WAITING_RECORDING` のままとし，取得監視では `SPLIT_READY` の録音を再取得しない．

Phase 5 は会議分の文字起こしマニフェストでローカル完了を示す．版の識別には分割マニフェスト，モデルファイル，推論設定，単語集の指紋を使う．各区間のチェックポイントに WAV と JSON・テキストの SHA-256 を持ち，中断時は照合済み区間から再開する．会議・録音のDB状態はジョブ統合の段階で進める．

Phase 6 は議事録の版ごとに確定した `draft.md` と `manifest.json` を保存する．版の識別には文字起こしマニフェスト，テンプレート・指示文・単語集，会議情報と LLM 設定の指紋を使う．各小区間の `parts/*.json` には入力の指紋，要約，根拠となる発言 ID と録音時刻を保持する．

Phase 7 の `inputs_json` は録音の指紋，確認済みの録音開始時刻と根拠，作業領域・保存先・確認用チャンネルを保持する．`results_json` に文字起こし・議事録の版，gaborの保存先と成果物の SHA-256 を順に記録する．片付け後の録音は `ARCHIVED` で示す．

## 会議状態
IDLE（UI待機）→ IN_PROGRESS → WAITING_RECORDING → PROCESSING → DRAFT_POSTED

確認用 Slack への自動投稿が無効の場合は，gabor 保存と片付けの完了後に `STORED` へ遷移する．

異常は NEEDS_REVIEW または FAILED に遷移．担当者の確認と再処理で対象段階から再開．会議終了前に録音が来た場合は録音候補として保留する．公開済み（正式版）の自動遷移は設けない．

## ジョブ段階
安定検出・取得は録音監視が行う．取得後のジョブは `SPLIT` → `TRANSCRIBE` → `GENERATE` → `STORE` → `CLEANUP` → `POST` → `DONE` の順に進む．`SPLIT` で音声と境界も検証する．ワーカー全体の実行ロックにはジョブ台帳とは別の SQLite ファイルを使い，各段階の完了を台帳に記録する．

Slack API 呼び出し前に `slack_posts.state` を `SENDING` として保存する．投稿応答を検証できた場合は `POSTED` とメッセージ時刻をジョブ完了と同時に確定する．`SENDING` が残る場合は担当者が確認用チャンネルで照合する．

## metadata.json
会議ID，時刻，発表者区間，録音情報，オフセット根拠，ソフトウェア・モデル設定，単語集・テンプレートのハッシュ，成果物一覧，注意事項を記録する．認証情報は含めない．
