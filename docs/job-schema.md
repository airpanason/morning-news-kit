# job.json の型

1号分の台本と構成を1ファイルにまとめたものが job.json です。
スライド生成（`src/generate_morning_slides.py`）と描画
（`src/render_local_avatar.py`）は、同じ job.json を読みます。
サンプルは `examples/job.example.json`（架空のニュース）を見てください。
サンプルはそのまま次の2コマンドを通ります。

```bash
python src/generate_morning_slides.py --job examples/job.example.json
python src/render_local_avatar.py text-qa --job examples/job.example.json
```

## 全体の項目

| キー | 内容 |
|---|---|
| `video_name` | 出力MP4の名前。`morning-avatar` を含むと朝刊向け検査（下記）が有効になる |
| `date` / `edition` | 日付と版（morning / evening）。重複公開防止のキーにも使う |
| `theme` | 朝刊は `"light"` 必須（ライトグリッド背景） |
| `youtube_title` | 任意。タイトルに「朝刊」を含む場合も朝刊向け検査が有効になる |
| `avan` | 冒頭の挨拶。`opening_speaker` と `opening_text` は必須。`title` / `subtitle` / `tag` / `topics` は任意 |
| `tts.speakers` | char1（進行役）/ char2（問い返し役）。`style_id` は 0 でよい（実値は `config/speakers.json` が上書きする） |
| `tts.base_url` | AivisSpeech Engine のURL。既定は `http://127.0.0.1:10101` |
| `bgm` | `file`（または `paths`）と `volume` / `target_db` |
| `slides` | スライドの列。空だと text-qa が不合格になる |

## slides[] の項目

| キー | 内容 |
|---|---|
| `tag` | 左上のラベル。32文字以内、括弧の対応が取れていること |
| `badge` | 任意。右上の小さいラベル |
| `title` | 見出し。必須 |
| `accent` | `"#RRGGBB"` または `[r, g, b]`。省略時はテーマのアクセント色を順に使う |
| `image_path` | 生成PNGの置き場所（job.json からの相対）。省略時は `slides/slide_NN.png` |
| `source` | 出典表示。全スライドで必須（朝会ブリーフ等でも）。出典が無いスライドを許す場合だけ、そのスライドに `"require_source": false` を書く |
| `weather_table` | 天気スライド用。下記参照 |
| `sections` | ニュース等の節の列。節ごとに `title` / `bullets` / `accent` |
| `bullets` | `sections` を省略した場合の箇条書き |
| `callout` | 任意。カード下の強調ボックス |
| `dialogue` | セリフの列。下記参照 |

### weather_table

| キー | 内容 |
|---|---|
| `columns` | 時間帯。朝刊は `["午前", "正午", "午後", "夜"]` の4区分 |
| `sub_headers` | 各区分の補足ラベル |
| `rows[]` | `region`（地点名）と `cells`（区分ごとの `{weather, temp}`）。**必須**で、気温も必須です。省略すると text-qa が不合格になります。その日の地点と気温はここに書きます。`config/kit.json` の `weather_places` は台本作成時に参照する地点リストの控えで、描画には使われません |
| `legend` | 凡例。`{kind, label}` の列。表示は最大3件までです。表に実際に登場する天気に合わせてください |
| `memo_title` / `memo_bullets` | 表の下のメモ |

### dialogue[]

| キー | 内容 |
|---|---|
| `speaker` | `char1` / `char2` |
| `text` | 読み上げ用テキスト。誤読対策のかな表記はここだけに書く |
| `subtitle` | 表示字幕。1行28〜34文字目安。元の表記を保つ |

## 朝刊向け検査（text-qa）

`video_name` に `morning-avatar` を含む、またはタイトル・タグに「朝刊」を
含む job では、次が必須になります。

- `theme` が `"light"`
- 1枚目に4区分（午前／正午／午後／夜）の `weather_table` があり、全セルに気温がある
- 全スライドに `source` がある（朝刊以外も同じ。除外はスライドごとの
  `"require_source": false` のみ）
- `avan.opening_text` がある
- 生成済みPNGがある場合は、背景の明るさ・上部余白・字幕帯の空きも検査する

禁止地名・禁止文字列・禁止パターンは `config/kit.json` の
`forbidden_places` / `forbidden_strings` / `forbidden_patterns` で
指定します（既定はすべて空）。見出しゲートの禁止見出しは
`forbidden_headings` で指定します（既定は空）。

## 情報源アダプタとの関係

job.json は「台本の完成形」で、情報源アダプタの出力ではありません。
流れは次のとおりです。

1. 情報源アダプタが、ブリーフ項目の共通形（見出し・要点・出典・時刻）を出す
   （[source-adapters.md](source-adapters.md)）
2. 選定基準で絞り、台本として `slides[].dialogue` と
   `slides[].sections` / `weather_table` に割り付ける
3. 出典は `slides[].source` に残す。出典のない項目は台本に入れない
4. text-qa を通してから音声合成と描画に進む

つまり、アダプタを差し替えても job.json の型と QA ゲートは共通です。
朝会ブリーフなら、情報源と選定基準だけを差し替えて、
同じ `slides` 構成で台本を作ります。

## 約束ごと

- `text` と `subtitle` を分ける。字幕は元の表記を保つ
- 出典のない節は作らない。出典の形が機械検査の対象になる
- 話者の口調は役割で固定する。進行役は丁寧語で構造を担当し、
  問い返し役は自然なタメ口で聞き手に回る。上下関係のラベルは表に出さない
