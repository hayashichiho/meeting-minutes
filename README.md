# Zoomゼミ議事録自動生成システム（開発スターター）

Zoomゼミの録音を発表者ごとに分割し，faster-whisper large-v3で文字起こし，Gemini Developer APIで議事録を生成する．gaborに成果物を保存し，Slackの確認用チャンネルへ下書きを自動投稿する．人間が確認・修正した正式版は手動投稿する．

> Phase 7 まで実装済み．録音検出後の分割・文字起こし・下書き生成をジョブとして再開できる．gabor への保存確認後に処理用コピーを片付け，確認用 Slack へ下書きを投稿する．

## アーキテクチャ

```mermaid
flowchart LR
  S[Web UI: 会議・発表者の時刻記録] --> W[実行サーバー: Python]
  G[gabor: 録音の保存先] -->|SFTP取得| W
  W --> A[FFmpeg: 区間分割]
  A --> T[faster-whisper large-v3]
  T -->|時刻付きテキスト| L[Gemini Developer API]
  L --> W
  W -->|成果物保存| G
  W --> D[Slack: 確認用チャンネル]
  D --> H[担当者による確認と修正]
  H --> F[正式チャンネルへ手動投稿]
```

gaborは入出力ファイルの保存先．実行サーバーは未定で，音声処理と文字起こしは実行サーバー上で行う．

## 開発開始

1. ZIPを展開し，このディレクトリをVS Code / Codexで開く．
2. AGENTS.md，docs/01_requirements.md，docs/02_architecture.md，docs/07_implementation_plan.mdを読む．
3. Python 3.11の仮想環境を作る（Linux/macOSの例）．

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
cp .env.example .env
python -m pytest
python -m meeting_minutes
```

リポジトリのルートで `python -m meeting_minutes` を実行すると，`config/settings.toml` と発表者一覧を検証し，設定されたローカルSQLiteファイルを初期化する．設定内の相対パスはリポジトリルートを基準に解決する．会議操作テストには一時DBを使用する．Slack への下書き投稿については [Slack 下書き投稿](docs/03_slack_bot.md) を参照する．

GPU環境でのみ必要に応じて `python -m pip install -e '.[asr]'` を実行する．CUDA，CTranslate2，FFmpegの互換性は実行サーバー選定後に確認する．依存関係の導入にはネットワークが必要．

## Web UI の起動

`.env` に `WEB_UI_PASSWORD` を設定し，リポジトリのルートで起動する．ブラウザーで `http://127.0.0.1:8000/` を開き，設定したパスワードを入力する．

```bash
python -m meeting_minutes.web
```

会議の開始・終了，司会者と発表者の登録，時刻・発表履歴の編集は既存の SQLite に保存する．実行サーバー上で起動し別の端末から確認する場合は，SSH のローカル転送を使い，ブラウザー側も同じポート番号で開く．ポートは `--port` で変更できる．

Web UI の Python コードは `src/meeting_minutes/web/`，HTML・CSS・JavaScript は同パッケージの `static/` にある．`--connect` を指定すると，「議事録」タブで gabor の下書きを読み込み，修正版を保存して確認用 Slack に投稿できる．[設定・テスト投稿・監視手順](docs/03_slack_bot.md) を参照する．

gabor に接続できるまでの録音アップロードは [Web から録音を送る手順](docs/04_storage_and_sync.md#gabor-に接続できるまで-web-から録音を送る) を参照する．

実行サーバーで端末を閉じた後も動かす場合は [Docker Compose での常駐化](docs/10_environment.md#docker-compose-での常駐化) を使う．

## 設定

- .env：認証情報・サーバー・チャンネル・パス（Git管理対象外）
- config/settings.toml：非機密設定
- config/presenters.csv：発表者の一覧設定．Web UI での司会者・発表者の登録は名前を手入力する．
- config/vocabulary.txt：専門用語・人名
- config/minutes_template.md：議事録テンプレート
- config/llm_system_prompt.md：LLMの指示文

録音監視と手動対応付けの起動方法は [gabor保存・録音同期](docs/04_storage_and_sync.md) を参照する．ローカルコピーの時刻検証，分割，文字起こしは [音声分割・文字起こし](docs/05_transcription.md) を参照する．

確定した文字起こしから下書きを生成する手順は [Gemini API と議事録](docs/06_llm_and_minutes.md) を参照する．

録音の取得後にジョブを開始・再開する方法は [テスト・運用](docs/08_testing_operations.md) を参照する．

## CI/CD

GitHub Actions はプッシュと PR で Python 3.11・3.12 のテスト，JavaScript の構文チェックを実行する．PR を `master` にマージすると，テスト通過後に `pyproject.toml` のバージョン（例 `v0.1.0`）を GitHub Releases に自動掲載する．既に配布したバージョンは，次の配布時にバージョンを上げる．[配布手順](docs/08_testing_operations.md#cicd)

## 資料

| ファイル | 内容 |
|---|---|
| docs/01_requirements.md | 要件と受入条件 |
| docs/02_architecture.md | システム構成・運用 |
| docs/03_slack_bot.md | Slack への下書き投稿 |
| docs/04_storage_and_sync.md | gabor監視・ファイル対応付け・時刻同期 |
| docs/05_transcription.md | 分割・文字起こし・単語集 |
| docs/06_llm_and_minutes.md | Gemini API・議事録出力 |
| docs/07_implementation_plan.md | 段階的な開発手順 |
| docs/08_testing_operations.md | テスト・障害対応 |
| docs/09_open_questions.md | 未決定事項 |
| docs/10_environment.md | 実行環境選定・セットアップ |
| docs/11_data_model.md | SQLite・処理状態・データ形式 |

## 開発エージェントへの最初の依頼例

AGENTS.md と docs を読み，未決定事項を確認した上で，docs/07_implementation_plan.md のPhase 1から進めてください．実サービスには接続せず，まずモックとテストで動作を検証してください．
