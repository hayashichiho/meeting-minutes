# 音声分割・文字起こし

## 処理
1. ffprobeで長さ・音声ストリーム・取得状態を確認．
2. 確定境界に基づきFFmpegで発表者区間を抽出する．初期案はPCM mono 16 kHz WAV（ASR用）．元音声は保持する．
3. faster-whisper large-v3 で各区間を文字起こしする．モデルはジョブ間で再利用する．
4. 出力セグメントの相対時刻と会議録音基準時刻を両方保存する．
5. 発表者単位のテキストとJSONを保存．発表中の質疑は発表者区間に含めるが，発言者個人が同一とは限らない．

## Phase 4 の検証と分割

ローカルで `ffmpeg` と `ffprobe` を利用できる状態で，Phase 3 が取得済みの録音を指定する．録音が完全に到着し，一時停止やファイル分割がなかったことを担当者が確認してから実行する．

```bash
python -m meeting_minutes.transcription <会議ID> \
  --recording-start 2026-12-29T13:00:05+09:00 --confirm-recording
```

録音開始の絶対時刻の代わりに，`--offset-seconds` で「録音開始時刻 − Slack会議開始時刻」を指定できる．録音が5秒後に始まった場合は `--offset-seconds 5`，5秒前なら `--offset-seconds -5` とする．会議開始と録音開始が同時だと確認できた場合は `--offset-seconds 0` を指定する．

- 取得時のSHA-256を照合し，M4AまたはMP4の音声トラック1本を検証する．動画と音声で開始・終了が異なる場合は，実際の音声範囲に全発表区間が入ることを確認する．複数トラック，音声なし，破損，未確定時刻，範囲外の境界では停止する．[ffprobe のストリーム情報](https://ffmpeg.org/ffprobe.html)
- 元録音を一時PCM WAVにデコードし，FFmpegで発表区間を抽出する．境界は時刻以降の最初のサンプルに揃え，隣接区間で同じ境界を使用する．録音範囲外の境界は切り詰めずにエラーとする．出力はmono PCM 16 bit WAVで，`transcription.sample_rate` の既定は16 kHz．`transcription.include_prelude = true` にすると，録音開始から最初の発表までを `000.wav` に保存する．[FFmpeg の音声トリミング](https://ffmpeg.org/ffmpeg-filters.html#atrim)
- `app.work_dir` 配下の `segments/<会議ID>/` にWAVと `manifest.json` を保存する．マニフェストにはUTCの録音開始時刻，録音基準秒，音声トラック基準のサンプル位置，入出力のSHA-256を記録する．区間一式の検証後に保存先を確定する．同じ録音と設定で再実行した場合は保存済みの分割結果を照合して再利用する．
- デコード中は一時PCMと出力WAVの両方を保存できる空き領域が必要．`transcription.media_timeout_sec` はFFmpegまたはffprobeの1回の呼び出しに適用する．

## Phase 5 の文字起こし

許可済みの実行環境に ASR 依存関係を導入し，CTranslate2 形式の `large-v3` モデル一式を用意する．`config.json`，`model.bin`，`tokenizer.json` が必要で，文字起こし時はローカルのファイルだけを使う．`--model-dir` を省略したときは `large-v3` のローカルキャッシュを参照する．バッチ推論で VAD 後に元音声の時刻へ復元する実装を使うため，faster-whisper 1.2.1 以降が必要．[faster-whisper のセットアップ](https://github.com/SYSTRAN/faster-whisper) · [v1.2.1 の時刻復元処理](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/transcribe.py#L530-L541)

```bash
python -m pip install -e '.[asr]'
python -m meeting_minutes.transcription.transcribe <会議ID> --model-dir /path/to/large-v3
```

faster-whisper 1.2.1 は PyAV 19 で削除された `metadata_errors` 引数を使うため，ASR の依存関係は PyAV 19 未満を選択する．インストール済みの環境で該当エラーが出た場合は，上記のインストールコマンドを再実行する．[faster-whisper の互換性報告](https://github.com/SYSTRAN/faster-whisper/issues/1589)

- SQLite 上で分割結果が確定した会議だけを対象とし，発表履歴，分割マニフェスト，WAV の形式・長さ・SHA-256 を照合する．
- `app.work_dir` 配下の `transcripts/<会議ID>/<版>/` に，区間ごとの `transcript.json` と `transcript.txt` を保存する．入力と設定の指紋が同じ場合は検証済みの区間を再利用し，全区間が揃った時点で会議分の `manifest.json` を確定する．設定や用語集を変えた再実行は別の版に保存される．
- モデルが返した本文はそのまま保存する．発表者名は区間の情報として保持し，区間内の個々の発言者は特定しない．発言が返らなかった区間は空の配列と空のテキストで保存する．
- VAD による無音除去後も，ASR が元の WAV に戻したタイムスタンプを使う．各発言には WAV 内の秒数と録音全体の秒数を保存する．モデルの終端丸めで区間末尾を最大20 msと1サンプル分まで超えた場合は区間末尾に合わせ，元の値を `asr_end_sec` に残す．より大きいずれや順序の異常で処理を停止する．
- 短い非機密音声での動作と速度・VRAMは，利用許可のあるGPU上で確認する．ローカルテストではモデルの推論をモックする．

## モデル設定
- model: large-v3
- device: cuda（CPUフォールバックは明示設定時のみ）
- compute_type: float16（GPUによりint8_float16等を検証）
- batch_size: 4を初期値とし，実測に応じて増減（BatchedInferencePipeline）
- task: transcribe
- language: 自動判定を初期案とする．日英混在では区間ごとの認識や言語切替精度を評価する．翻訳モードに固定しない．
- VAD: 有効を候補とする．無音処理後も元時刻を保持することをテストする．
- 専門用語・人名集から空行，コメント，重複を除き，先頭から `transcription.prompt_max_tokens` の範囲に入る用語を初期プロンプトに渡す．

同一の作業領域では GPU ワーカーを1つに制限する．GPU 推論でメモリ不足になった場合はバッチサイズを半分ずつ1まで下げる．モデル読み込み時のメモリ不足，またはバッチサイズ1でのメモリ不足から CPU へ切り替えるのは `allow_cpu_fallback = true` の場合に限り，CPU 側では `int8` を使う．VAD を無効にした場合は逐次推論を使う．CPU を初めから使う場合は `device = "cpu"` と `compute_type = "int8"` を設定する．

## 文字起こしとLLMの役割
音声→原文文字起こしを保存し，専門語の補正と要約はLLM側で行う．原文は変更しない．発言の捏造や，不確かな固有名詞の強制置換を避ける．

## 出力例
```json
{"presenter_id":"example-a","recording_start_sec":60.0,"segments":[{"start_sec":0.0,"end_sec":5.2,"recording_start_sec":60.0,"recording_end_sec":65.2,"text":"サンプル発言"}]}
```

recording_* は録音先頭からの秒数（UTC絶対時刻ではない）．名称の意味を実装で明確にする．
