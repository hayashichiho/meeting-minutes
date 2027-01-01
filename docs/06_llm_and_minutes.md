# Gemini API と議事録

## 接続と設定

議事録生成には Gemini Developer API の `generateContent` を使う．HTTPS の API エンドポイントに接続し，API キーを `x-goog-api-key` ヘッダーで送る．`GEMINI_MODEL` にはプロジェクトで利用できる Gemini のテキスト生成モデル ID を指定する．[Gemini API のテキスト生成](https://ai.google.dev/api/generate-content) · [モデル情報](https://ai.google.dev/api/models)

手元の `.env` に次の値を設定する．API キーは Git やログに含めない．

| 変数 | 設定値 |
|---|---|
| `GEMINI_API_KEY` | 利用を承認されたプロジェクトの API キー |
| `GEMINI_MODEL` | 利用するモデル ID．`models/` 付きの形式も受け付ける |
| `GEMINI_CONTEXT_TOKENS` | 設定モデルのコンテキスト長に基づく入力・出力の合計予算 |
| `GEMINI_MAX_OUTPUT_TOKENS` | 要約1回あたりの応答上限 |
| `GEMINI_CHAT_OVERHEAD_TOKENS` | リクエスト形式などに確保する予備枠 |

以前の接続設定が `.env` に残っている場合は，`OPENWEBUI_` で始まる変数と `ALLOW_INSECURE_OPENWEBUI_HTTP` を整理できる．

接続確認ではモデル ID と API キーを使う．コンテキスト関連の3変数は議事録生成時に指定する．タイムアウト・温度・試行上限は `config/settings.toml` の `[llm]` で設定する．一時的な通信エラーと HTTP 408・429・5xx を上限付きで再試行する．

## データの取り扱い

Gemini API に送るのはシステム指示，発言 ID・録音基準の時刻・文字起こし本文，単語集，区間の種別である．会議 ID，出欠・司会などの会議情報，発表者名の設定はローカルでテンプレートに反映する．文字起こしや単語集の本文に氏名や機密情報が含まれることがあるので，実データの処理前に参加者の同意・研究室の方針と，利用するプロジェクトに適用される提供元の条件を確認する．Google の利用条件では，無償サービスに機密情報・個人情報を送信しないよう定めている．[Gemini API のデータ取り扱い条件](https://ai.google.dev/gemini-api/terms)

## Phase 6 の実行

承認済みの環境で，モデル情報を取得してから，固定の短文で生成まで確認する．両コマンドの入力は接続確認用に限定する．

```bash
MEETING_MINUTES_DRY_RUN=false python -m meeting_minutes.llm --connect --check-model
MEETING_MINUTES_DRY_RUN=false python -m meeting_minutes.llm --connect --probe
```

手動の疎通試験では，設定モデルの情報取得と固定短文への応答を確認済み．会議データを用いた下書き生成は別途検証する．

疎通確認後，実データを送れる条件が揃ったら，会議 ID と文字起こしコマンドが表示した版を指定して下書きを生成する．

```bash
MEETING_MINUTES_DRY_RUN=false python -m meeting_minutes.llm \
  <会議ID> --transcript-revision <文字起こしの版> --connect
```

確認済みの会議情報は `--metadata <JSONファイル>` で渡せる．文字列の `meeting_name`，`sender_grade`，`sender_name`，`chair` と，氏名のグループを配列にした `attendees`，`absentees` を受け付ける．Slack に司会者名が登録されていればその名前を使う．未登録の場合は確認済み情報の `chair` を参照し，情報がなければ「要確認」とする．出欠・投稿者も情報がなければ「要確認」とする．テンプレートを編集するときは発表者ブロックの開始・終了マーカーと各項目のプレースホルダーを保持する．

## 生成と保存

- 設定したコンテキスト予算から応答上限と予備枠を引き，UTF-8 バイト数を入力サイズの目安に使って長い発表を分割する．要約は発言順に統合し，テンプレートに反映する．
- 発言内容はデータとして渡し，指示は独立したシステム指示で指定する．推定できない項目には「要確認」，不明な質問者には「質問者不明」を使う．
- 生成の終了理由と JSON の構造・根拠 ID を検証する．空の応答，打ち切り，安全フィルターによる停止は再確認が必要な失敗として扱う．生成内容と根拠の妥当性は担当者が確認する．
- `app.work_dir` 配下の `minutes/<会議ID>/<版>/draft.md` に「AI生成・未確認」を付けて保存する．区間ごとの要約と録音時刻は `parts/`，成果物の指紋は `manifest.json` に保存する．同じ条件での再実行では検証済みの要約を再利用する．
