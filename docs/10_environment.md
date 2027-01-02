# 開発・実行環境

## 開発環境
- Python 3.11（初期案）・venv・pytest・ruff．VS Code/Codexで開く．
- Linuxを実行サーバー候補とするが，開発はmacOS/Windowsでもモック可能．
- FFmpeg/ffprobeは分割試験に必要．GPU処理は対応CUDA環境で試験する．

## 実行環境の選定
- gaborへのSFTP接続が可能．
- Gemini Developer APIへの外向きHTTPS通信が可能．
- Slackへの外向きHTTPS/WSS通信が可能．
- large-v3用GPU・空きVRAMとローカル一時領域がある．
- DBの永続保存，運用時の常時稼働が可能．

GPUの並列度とバッチサイズは文字起こしの実測に基づいて決める．

## 検証順序（許可後）
1. Python・FFmpegのバージョンを確認．
2. GPU，ドライバ，CUDA/CTranslate2の互換性を確認．
3. gaborへのSSH/SFTP疎通（読み取りから開始）．
4. Gemini APIのモデル情報取得と，固定の短いテスト文による応答確認．[実行手順](06_llm_and_minutes.md)
5. Web UI の会議操作と，Slack のテストチャンネルへの投稿を確認．本番チャンネルで試さない．
6. 非機密の短い音声処理を試し，最後に長時間録音を試す．

## Docker Compose での常駐化

リポジトリを置いた実行サーバーで `.env` に `WEB_UI_PASSWORD` を設定し，次を実行する．`config/` と `.env` はコンテナから読み取り専用で参照する．既存の SQLite・録音・成果物を引き継ぐため，`var/` はホスト上と同じ絶対パスにマウントし，ホストの実行ユーザーで書き込む．

```bash
export MEETING_MINUTES_ROOT="$(pwd -P)"
export MEETING_MINUTES_UID="$(id -u)" MEETING_MINUTES_GID="$(id -g)"
docker compose --env-file /dev/null up -d --build --wait
```

`docker compose --env-file /dev/null ps` が `healthy` になったら，実行サーバーの `http://127.0.0.1:8000/` を開く．手元の PC からは SSH のローカル転送を使う．ポートを変える場合は `MEETING_MINUTES_PORT` を設定し，転送元と転送先に同じ番号を使う．Web は端末を閉じても継続し，Docker の再起動後にも立ち上がる．[Docker の再起動ポリシー](https://docs.docker.com/engine/containers/start-containers-automatically/)

### 自動議事録生成を有効にする

Web からアップロードした録音を自動生成する場合は，Gemini の利用設定と確認用 Slack の設定を済ませてから，処理用の Compose 設定を追加する．NVIDIA Container Toolkit を設定した GPU サーバーでは GPU 用の設定も追加する．GPU イメージには CTranslate2 用の CUDA 12・cuDNN 9 ライブラリが入る．[Docker Compose の GPU 設定](https://docs.docker.com/compose/how-tos/gpu-support) · [faster-whisper の GPU 要件](https://github.com/SYSTRAN/faster-whisper#gpu)

```bash
docker compose --env-file /dev/null \
  -f compose.yaml -f compose.processing.yaml -f compose.gpu.yaml \
  up -d --build --wait
```

CPU で処理する場合は `config/settings.toml` の `transcription.device` を `"cpu"`，`compute_type` を `"int8"` に設定し，GPU 用ファイルを付けずに起動する．生成処理は確認済みの録音を対象とし，成果物は既存の `var/work/local-archive/` に保存する．

### 更新と停止

- 更新は，新しいコードを取得した後に起動時と同じ Compose コマンドを実行する．
- ログは `docker compose --env-file /dev/null logs --tail=50 web` で確認する．
- 停止は `docker compose --env-file /dev/null stop` を使う．ホストの `var/` はそのまま残る．

### 学内の別の PC から開く

利用者のネットワーク範囲だけを許可して，Caddy の HTTPS を追加する．次は `archimedes` の研究室側アドレスと，同じ IPv4 サブネットに限定する例．これより広い学内ネットワークへの共有範囲は管理者と確認する．

```bash
export MEETING_MINUTES_ROOT="$(pwd -P)"
export MEETING_MINUTES_UID="$(id -u)" MEETING_MINUTES_GID="$(id -g)"
export MEETING_MINUTES_CAMPUS_IP=192.168.23.15
export MEETING_MINUTES_CAMPUS_CIDRS=192.168.23.0/24
docker compose --env-file /dev/null -f compose.yaml -f compose.campus.yaml up -d --build --wait
```

接続先は `https://192.168.23.15:8443/`．Caddy の内部 CA を利用するため，利用者の PC では信頼できる経路で受け取った CA の公開証明書を信頼ストアに登録する．公開証明書の取得手順は以下のとおり．公開証明書だけを共有し，秘密鍵はコンテナの永続データに保管する．管理対象の PC では，機関が承認した証明書の手順に従う．[Caddy の内部 HTTPS](https://caddyserver.com/docs/automatic-https#local-https)

学内共有を続けたまま Web 単体を再起動する場合も，Web が学内の接続先を受け付けるように `.env` に `MEETING_MINUTES_HTTPS_ORIGIN=https://192.168.23.15:8443` を設定する．

```bash
docker compose --env-file /dev/null -f compose.yaml -f compose.campus.yaml \
  exec -T campus cat /data/caddy/pki/authorities/local/root.crt > var/meeting-minutes-campus-ca.crt
openssl x509 -in var/meeting-minutes-campus-ca.crt -noout -fingerprint -sha256
```

学内向け HTTPS を停止するときは，同じ環境変数を設定したターミナルで以下を実行する．

```bash
docker compose --env-file /dev/null -f compose.yaml -f compose.campus.yaml stop campus
```
