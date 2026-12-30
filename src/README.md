# src

| ファイル | 状態 |
|---|---|
| `mp4_integrity.py` | 収録済み。テストは `tests/test_mp4_integrity.py` |
| `render_local_avatar.py` | 収録済み（一般化済み）。禁止文字列・禁止地名は `config/kit.json`、話者は `config/speakers.json`、APIキーは環境変数のみ、コスト台帳は環境変数指定時のみ記録 |
| `motion_fx.py` | 収録済み（一般化済み） |
| `jp_font.py` | 共通フォント解決。描画・スライド生成・モーション・text-qa のグリフ検査が同じ太字フォントを使う（バリアブルフォントは Bold 固定・最終候補） |
| `generate_morning_slides.py` | 収録済み（一般化済み）。テーマ色・レイアウト定数は `config/kit.json` の `slide_theme`、天気地点と気温は job の `weather_table.rows` が正で必須。`config/kit.json` の `weather_places` は台本作成時の地点リストの控えで描画には使わない |
| `check_heading_gate.py` | 収録済み（一般化済み）。禁止地名・禁止文字列は `config/kit.json` の `forbidden_places` / `forbidden_strings`（既定は空）、禁止見出し語は `config/kit.json` の `forbidden_headings` で指定する（既定は空）。テストは `tests/test_check_heading_gate.py` |

v1 の収録対象（描画・スライド生成・見出しゲート・MP4完全性チェック）は
すべて一般化済みです。YouTube アップロード実装は v1.1 以降で、
型だけを `docs/upload-pattern.md` に書いています。

収録の条件: 個人固定値がコードに残っていないこと、ダミー job で通し実行できること、
混入スキャン（実名・地名・メール・内部ID）が0件であること。

`examples/job.example.json` は描画側の実スキーマ（`tts.speakers` /
`slides[].dialogue`）に整合済みで、スライド生成と text-qa の両方を通ります。
