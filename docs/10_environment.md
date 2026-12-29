# 開発・実行環境

## 開発環境
- Python 3.11（初期案）・venv・pytest・ruff．VS Code/Codexで開く．
- Linuxを実行サーバー候補とするが，開発はmacOS/Windowsでもモック可能．
- FFmpeg/ffprobeは分割試験に必要．GPU処理は対応CUDA環境で試験する．

## 実行環境の選定
- gaborへのSFTP接続が可能．
- avogadroのOpen WebUIへの学内ネットワーク/VPN経由の接続が可能．
- Slackへの外向きHTTPS/WSS通信が可能．
- large-v3用GPU・空きVRAMとローカル一時領域がある．
- DBの永続保存，運用時の常時稼働が可能．
実測後にGPUの並列度とバッチサイズを決める．avogadroで別途LLMが動くため実行サーバーで30Bモデルをロードしない．

## 検証順序（許可後）
1. Python・FFmpegのバージョンを確認．
2. GPU，ドライバ，CUDA/CTranslate2の互換性を確認．
3. gaborへのSSH/SFTP疎通（読み取りから開始）．
4. Open WebUI /api/models，短いテストプロンプト（認証情報はログに出さない）．
5. SlackのテストチャンネルでBot操作と投稿を確認．本番チャンネルで試さない．
6. 非機密の短い音声処理を試し，最後に長時間録音を試す．

## 常駐化
開発時はローカル実行．本番はsystemdまたはDocker Compose（GPUコンテナ環境の有無によって選択）．自動起動，DB永続化，非特権ユーザー，ログローテーションを設定する．本ZIPでは未確定環境へのデプロイ設定を固定しない．
