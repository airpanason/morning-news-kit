# morning-news-kit

2人のアバターが天気とニュースを読み上げる、縦型の朝刊動画を作るためのキットです。
実際に毎日回している朝刊動画の制作・検収の型を、教材として切り出したものです。

紹介動画（2026-12-29版）: https://www.youtube.com/watch?v=80Hg8SsWTm4

## 考え方

- アバター素材、音声モデル、BGM は各自で用意します。同梱しません
  - アバター: Nano Banana で作る手順を [docs/avatar-nanobanana.md](docs/avatar-nanobanana.md) に書いています
  - 音声: AivisSpeech の導入手順を [docs/voice-aivisspeech.md](docs/voice-aivisspeech.md) に書いています。
    選択肢として irodori-tts 変換層（`src/irodori_shim.py`）もあり、
    手順は [docs/voice-irodori.md](docs/voice-irodori.md) に書いています
  - BGM: 月替わり生成の考え方を [docs/bgm.md](docs/bgm.md) に書いています
- 描画（口パク合成・字幕・スライド）と QA ゲートの型は共通です
- 個人の設定（話者ID、天気地点、禁止地名、チャンネル名）はコードに入れず、
  `config/` の設定ファイルに置きます。実物は .gitignore 対象です

## v1 の範囲

コードとして実装済みのもの:

- スライド生成、描画（口パク合成・字幕）
- text-qa（台本テキストの混入スキャン・表記検査）
- 見出しゲート（`src/check_heading_gate.py`）
- 音量QA（描画時に実行）
- MP4完全性チェック（`src/mp4_integrity.py`）

運用手順（手動）として文書に書いているもの。v1 のコードには含みません:

- 読み確認（`/audio_query` のモーラ連結で実読みを取る手順。
  [docs/voice-aivisspeech.md](docs/voice-aivisspeech.md)）
- 完成フレームの目視確認、字幕の文字数・カバー率の目安確認
  （[docs/qa-gates.md](docs/qa-gates.md)）

含まないもの:

- YouTube アップロードの実装。冪等アップロードの設計は
  [docs/upload-pattern.md](docs/upload-pattern.md) に型として書いています

## 前提

- Python 3.10 以上
- Python パッケージ: `pip install -r requirements.txt`（Pillow / numpy）
- `ffmpeg` と `ffprobe` が PATH にあること（描画と MP4 検証で使います）
- 日本語フォント（Noto Sans CJK など）。スライドと字幕の描画で使います
- 音声合成に AivisSpeech Engine（既定 `http://127.0.0.1:10101`）。
  スライド生成と text-qa だけなら不要です

## クイックスタート

まずサンプル（架空ニュース）で、スライド生成と text-qa が通ることを確認します。
素材が無くてもここまでは実行できます。

```bash
pip install -r requirements.txt
python src/generate_morning_slides.py --job examples/job.example.json
python src/render_local_avatar.py text-qa --job examples/job.example.json
python src/check_heading_gate.py examples/job.example.json
```

自分の朝刊を作る手順は次のとおりです。

1. アバターを作る: [docs/avatar-nanobanana.md](docs/avatar-nanobanana.md)
2. 音声を用意する: [docs/voice-aivisspeech.md](docs/voice-aivisspeech.md)
3. `config/speakers.example.json` を `config/speakers.json` にコピーして話者IDを書く。
   禁止地名・禁止文字列・禁止見出し・テーマ色は `config/kit.example.json` を
   `config/kit.json` にコピーして書き換える（禁止系の既定はすべて空です）。
   その日の天気地点と気温は job.json の `weather_table.rows` に書きます（必須）。
   `config/kit.json` の `weather_places` は、台本を作る時に参照する
   地点リストの控えで、描画には使われません
4. 案件フォルダは `work/<日付>/job.json` のように日付ごとに分けて作る
   （`examples/job.example.json` を直接書き換えない。`work/` は
   .gitignore 対象です）。型は [docs/job-schema.md](docs/job-schema.md)
5. 下記の通しコマンドで、スライド生成から描画まで進める
   （検収の考え方は [docs/qa-gates.md](docs/qa-gates.md)）

通しコマンド（`work/2026-01-01/job.json` の例。話者IDの取得は
[docs/voice-aivisspeech.md](docs/voice-aivisspeech.md)）:

```bash
python src/render_local_avatar.py list-speakers
python src/generate_morning_slides.py --job work/2026-01-01/job.json
python src/check_heading_gate.py work/2026-01-01/job.json
python src/render_local_avatar.py text-qa --job work/2026-01-01/job.json
python src/render_local_avatar.py tts-check --job work/2026-01-01/job.json
python src/render_local_avatar.py render --job work/2026-01-01/job.json
python src/mp4_integrity.py work/2026-01-01/morning-avatar_2026-01-01.mp4
```

- `tts-check` はセリフごとの音声 WAV を案件フォルダ内の
  `work_out/`（例: `work/2026-01-01/work_out/`）に作ります
  （`--work-dir` で変更可）。日付ごとに分かれるため、前日の音声が
  翌日に混ざりません。セリフや話者設定を変えた行は、キャッシュの
  ハッシュ照合で自動的に再合成されます。`render` はその WAV を使って
  MP4 を描画し、音量QAまで実行します
- サンプルなど短い MP4 は、既定の最小サイズ検査に掛かるため
  `python src/mp4_integrity.py --allow-short <mp4>` を使ってください
- 任意の自己検査として `self-qa` サブコマンドもあります
  （[docs/qa-gates.md](docs/qa-gates.md)）

情報源を差し替えれば朝会ブリーフなどにも使えます。
型は [docs/source-adapters.md](docs/source-adapters.md) に書いています。

## 検収の型

60点基準で回します。A指摘（混入・事実誤り・誤読・音量不合格）は0件まで出荷せず、
B指摘（言い回し・間の好み）は次回メモに残して今回打ち返しません。
同じB指摘が2週間以内に再発したら、人の判定へ昇格させます。
実際に踏んだ失敗は [docs/failure-cases.md](docs/failure-cases.md) にまとめています。
用語は [docs/glossary.md](docs/glossary.md) にまとめています。

## サポート方針

約束0で運用しています。Issue への対応はベストエフォートで、
返信や修正の期限は約束しません。教材として読む・真似る用途を想定しています。

## ライセンス

- コード: MIT（[LICENSE](LICENSE)）。`examples/`・
  `config/*.example.json`・`tests/` も MIT です
- 文書（`docs/` 配下）: CC BY 4.0（[docs/LICENSE-docs.md](docs/LICENSE-docs.md)）。
  `LICENSE` の対象からは `docs/` 配下を除外します
- アバター素材・音声モデル・BGM は同梱していないため対象外です。
  各自が用意した素材の利用条件は、その素材の提供元の条件に従ってください

---

Design with Muse
