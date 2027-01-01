# Local LLMと議事録

## 接続（ユーザー提供の研究室READMEに基づく）
- avogadro.nakaguchi.org:3000
- OpenAI互換ベースURL: http://avogadro.nakaguchi.org:3000/api
- Chat Completions: POST /api/chat/completions
- モデル: qwen3-coder:30b（正確なIDを /api/models で確認）
- バックエンド: Open WebUI / Ollama
- Authorization: Bearer <APIキー>
- 学内ネットワークまたはVPNが必要．ユーザー提供の説明ではプライベートIP 10.44.104.23 に解決される．
- 元資料: https://git.nakaguchi.org/kazi/Local-LLM-as-coding-agent

Clineはコーディング用の接続例であり，本システムはClineを使わずPythonでAPIを直接呼ぶ．モデルのツール呼び出しは議事録生成には不要．API接続は未検証．

## 認証
GUIログインのCookieは期限切れするため常時運用に使わず，管理者が許可した正式APIキーを推奨する．キーは .env 等の秘密管理で扱う．現在のURLはHTTPのため，HTTPSが利用できるか管理者に確認する．HTTPの利用は保護された接続で許可を得た場合に限る．

## APIリクエスト概要
`OPENWEBUI_BASE_URL` と API キーを明示的に設定し，OpenAI 互換の `/api/chat/completions` を `stream=false` で呼び出す．通信先は設定した URL に固定し，HTTP リダイレクトと環境変数のプロキシ設定は使用しない．タイムアウト・試行上限は `[llm]` で設定する．一時的な通信エラーと HTTP 408・429・5xx を再試行対象とする．[Open WebUI の Chat Completions API](https://docs.openwebui.com/reference/api/completions/)

管理者に，対象のモデルが avogadro 上のローカルモデルで，外部ツール・クラウド連携を使わない設定であることを確認する．`/api/models` の確認ではモデル ID を照合できる．推論先やコンテキスト長の確認はサーバー設定で行う．

## 生成方法
入力は発表者ID・氏名，文字起こし（時刻付き），単語集，テンプレート，システムプロンプト．
- 発表ごとに生成する．設定したコンテキスト長から応答上限とチャット形式の予備枠を引き，残りに入力が収まるよう発言を分ける．入力の UTF-8 バイト数を保守的な目安に使う．途中の要約は発言の根拠 ID と録音時刻付きで保存し，発表単位で順序を維持して統合する．
- 全発表の議事録を発表順に結合する．テンプレート外の内容は勝手に追加しない．
- 誤認識修正は文脈的な確証がある場合のみ．不明は「要確認」と表記する．
- 質疑応答で誰が発言したか不明なら「質問者不明」とする．
- 指示文と文字起こしを分離し，文字起こし内の命令文に従わない．
- 出力長の打ち切り（finish_reason等）を確認し，空・不完全・異常形式の出力を成功扱いしない．
- 全体連絡・進捗・今後の展望・質問と回答・先生のコメントを構造化し，存在する根拠 ID だけを受け付ける．根拠の妥当性と内容は担当者が確認する．

## Phase 6 の実行

承認済みの環境で `.env` に `OPENWEBUI_BASE_URL`，`OPENWEBUI_API_KEY`，`OPENWEBUI_MODEL`，`MEETING_MINUTES_DRY_RUN=false` を設定する．HTTP を使う場合は管理者が許可した保護された接続で `ALLOW_INSECURE_OPENWEBUI_HTTP=true` を設定する．モデル ID の確認は，文字起こしを送信せずに実行できる．

```bash
python -m meeting_minutes.llm --connect --check-model
python -m meeting_minutes.llm --connect --probe
```

`--check-model` で一覧にモデルが表示されても，推論サーバーが稼働していない場合がある．`--probe` は固定の短いテスト文を1回送り，モデルが最後まで応答できることを確認する．どちらも会議のデータは読み込まない．

生成を行う前に，管理者が確認した `OPENWEBUI_CONTEXT_TOKENS`，`OPENWEBUI_MAX_OUTPUT_TOKENS`，`OPENWEBUI_CHAT_OVERHEAD_TOKENS` を `.env` に設定する．会議IDと文字起こしコマンドが表示した版を指定する．

```bash
python -m meeting_minutes.llm <会議ID> --transcript-revision <文字起こしの版> --connect
```

確認済みの会議情報は `--metadata <JSONファイル>` で渡せる．文字列の `meeting_name`，`sender_grade`，`sender_name`，`chair` と，氏名のグループを配列にした `attendees`，`absentees` を受け付ける．省略された出欠・司会・投稿者は「要確認」とし，名前を文字起こしから推定しない．テンプレートを編集する場合は，発表者ブロックの開始・終了マーカーと各項目のプレースホルダーを保持する．

## 出力
`app.work_dir` 配下の `minutes/<会議ID>/<版>/draft.md` に UTF-8 Markdown を保存し，「AI生成・未確認」を付ける．発言区間ごとの構造化要約は `parts/`，入力・生成設定と成果物の指紋は `manifest.json` に保存する．全要約の検証が済んでから下書きを確定し，同じ入力で再実行すると検証済み要約を再利用する．確定済みの原文文字起こしを入力にするため，録音を再取得・再文字起こしせずに下書きを再生成できる．
