# 音声を irodori-tts で用意する（選択肢）

既定の音声経路は AivisSpeech です（[voice-aivisspeech.md](voice-aivisspeech.md)）。
irodori-tts は、参照音声から声を作る別の選択肢として、変換層
（`src/irodori_shim.py`）経由で使えます。モデル・声ファイルは同梱して
いません。各自で用意してください。

## 仕組み

キット本体は AivisSpeech/VOICEVOX 互換API
（`POST /audio_query` → `POST /synthesis` でWAV）前提です。
irodori-cpu はこのAPIを持たず、CLIでWAVを生成します。
シムが間に入り、style_id を参照音声ファイル（`.voice.gguf`）へ
対応付けて irodori を呼び、WAVをそのまま返します。
キット側の変更は `--base-url` の向き先だけです。

## 手順

1. irodori-cpu を各自で導入し、モデルと参照音声ファイルを用意する。
   利用条件は提供元の条件を確認する
2. `config/irodori.example.json` を `config/irodori.json` にコピーし、
   実行ファイル（`command`）と、style_id → voice ファイルの対応
   （`voices`）を書く。実物は .gitignore 対象で、リポジトリに入れない
3. シムを起動する:

   ```bash
   python src/irodori_shim.py --port 10102
   ```

4. キット側は `--base-url http://127.0.0.1:10102` で向ける:

   ```bash
   python src/render_local_avatar.py list-speakers --base-url http://127.0.0.1:10102
   python src/render_local_avatar.py tts-check --job <案件>/job.json --work-dir <案件>/work_out --base-url http://127.0.0.1:10102
   ```

   向き先を付け忘れると既定の AivisSpeech（10101）へ接続しに行く

## 制約（既定経路との差）

- `speedScale` / `pitchScale` / `intonationScale` / `volumeScale` は
  audio_query のJSONに保持されるが、irodori 側に対応する制御が
  ないため合成には反映されない。話速や抑揚は参照音声と台本側で調整する
- 読み（kana / accent_phrases）は取得できない。
  [voice-aivisspeech.md](voice-aivisspeech.md) の読み確認手順は
  この経路では使えないため、固有名詞の読みは生成音声の試聴で確認する
- 合成は1行ごとに irodori を起動するため、AivisSpeech より遅い。
  実測例: 短文1行（3.0秒の音声）で約10秒（CPU・2スレッド）
- 未設定の style_id、合成失敗、空・不正なWAVはすべてエラーで止まる。
  無音や空WAVを黙って返すことはしない
- 参照音声（*.gguf / *.voice.gguf）は .gitignore 対象だが、
  原則リポジトリ外に置く。個人の参照音声を公開リポジトリへ
  誤コミットしないこと
- `outputSamplingRate` はシム側では反映せず、実出力は irodori-cpu の
  仕様依存。キット側で後段正規化する
- 合成タイムアウトの既定は170秒（キット本体の180秒より短い）。
  長い行で足りない場合は config の `timeout_sec` とキット側を合わせて上げる
