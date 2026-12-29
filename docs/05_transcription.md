# 音声分割・文字起こし

## 処理
1. ffprobeで長さ・音声ストリーム・取得状態を確認．
2. 確定境界に基づきFFmpegで発表者区間を抽出する．初期案はPCM mono 16 kHz WAV（ASR用）．元音声は保持する．
3. faster-whisper large-v3 で各区間を文字起こしする．モデルはジョブ間で再利用する．
4. 出力セグメントの相対時刻と会議録音基準時刻を両方保存する．
5. 発表者単位のテキストとJSONを保存．発表中の質疑は発表者区間に含めるが，発言者個人が同一とは限らない．

## モデル設定案
- model: large-v3
- device: cuda（CPUフォールバックは明示設定時のみ）
- compute_type: float16（GPUによりint8_float16等を検証）
- batch_size: 4を初期値とし，実測に応じて増減（BatchedInferencePipeline）
- task: transcribe
- language: 自動判定を初期案とする．日英混在では区間ごとの認識や言語切替精度を評価する．翻訳モードに固定しない．
- VAD: 有効を候補とする．無音処理後も元時刻を保持することをテストする．
- 初期プロンプトに単語集を渡す（長さを制限し，必要な語を選択）．登録語の正確な認識を保証するものではない．

GPU条件・実装バージョンごとのAPI互換性は導入時に検証．VRAM/時間を実測し，OOM時はバッチ縮小等で再試行する．複数GPU並列は後から検討する．

## 文字起こしとLLMの役割
音声→原文文字起こしを保存し，専門語の補正と要約はLLM側で行う．原文は変更しない．発言の捏造や，不確かな固有名詞の強制置換を避ける．

## 出力例
```json
{"presenter_id":"example-a","recording_start_sec":60.0,"segments":[{"start_sec":0.0,"end_sec":5.2,"recording_start_sec":60.0,"recording_end_sec":65.2,"text":"サンプル発言"}]}
```

recording_* は録音先頭からの秒数（UTC絶対時刻ではない）．名称の意味を実装で明確にする．
