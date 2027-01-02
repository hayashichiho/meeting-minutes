# アーキテクチャ

## システム境界
| 構成 | 役割 |
|---|---|
| Web UI | 会議操作と状態表示．既存の SQLite に保存する |
| Slack | 確認用チャンネルへの下書き共有 |
| 実行サーバー（未定） | Web UI，DB，監視，FFmpeg，ASR，LLMクライアント，投稿 |
| gabor | 先生の録音およびシステム出力の保存先のみ |
| Gemini Developer API | 許可された時刻付き文字起こしを要約 |

gabor 接続前は Web から録音を受け付け，確認済みの録音を既存ワーカーで処理し，成果物を実行サーバー内のローカル保管領域に保存できる．

実行サーバーからgaborへSFTP，Gemini Developer APIへHTTPS，SlackへBot APIで接続する．gaborは既存のファイルサービスを使う．

## 推奨設計
- Web UI：ローカル HTTP サーバーから既存の SQLite に会議操作を記録する．
- 監視プロセス：一定間隔でgaborを確認し録音候補を検出．
- ワーカー：ジョブを取得して順次処理．初期はGPUワーカー1つ．
- 状態管理：SQLite（実行サーバーの永続領域）．共有ストレージ越しにDBを操作しない．
- ストレージ：ローカル一時領域とgaborの成果物ディレクトリを分離．
- Slack への投稿はジョブの外向き Web API 呼び出しで行う．

## 処理フロー
1. 開始・切替・終了イベントを永続化．
2. 録音が到着し安定するまで待つ．
3. 対応付けと時刻を検証．
4. 録音を取得・区間分割．
5. 区間ごとにASR．
6. 単語集とテンプレートを用いてLLMで議事録作成．
7. gaborへ保存し，成功を確認する．
8. 確認用チャンネルにのみ自動投稿．
9. 担当者による修正・手動投稿（システム外）．

## モジュール
- `src/meeting_minutes/web/`：会議操作 API と画面．`static/` に HTML・CSS・JavaScript を配置する．[起動手順](../README.md#web-ui-の起動)
- storage/：gabor SFTP，入力監視，成果物
- transcription/：音声分割・Whisper
- llm/：Gemini APIクライアント・分割要約
- pipeline/：ジョブ管理・再開・状態遷移・Slack への下書き投稿（`pipeline/drafts.py`）

実装時はロジックと外部I/Oを分離し，外部アダプタはスタブ化できること．
