# YouTube Transcript MCP Server

> [!NOTE]
> このプロジェクトは初学者によりバイブコーディングされています。

YouTube の URL または動画 ID から、字幕・メタデータを取得する MCP サーバーです。
Claude Desktop / OpenAI Codex などから、動画の要約、翻訳、ノート化、内容確認に使えます。

## 主な機能

- YouTube URL / 11 文字の動画 ID に対応
- 手動字幕を優先し、なければ自動生成字幕にフォールバック
- 自動生成字幕は、吹き替えではなく動画の元の言語を優先（自動選択）、時刻の付与は任意指定
- Markdown 形式で字幕を出力
- タイトル、投稿者、投稿日などのメタデータも取得
- Gemini に動画を直接見せて質問（任意。Gemini API の料金がかかります）
- ローカルキャッシュに対応（stdio 接続）

## 提供ツール

| ツール | 用途 |
| --- | --- |
| `youtube_get_transcript` | 字幕を取得し、Markdown 形式で返す |
| `youtube_get_video_info` | 動画メタデータのみを JSON で返す |
| `youtube_get_frame` | 指定時刻のフレームを 1 枚、画像で返す |
| `youtube_ask` | Gemini が動画を見て、質問への答えか概略を返す（有料） |

## セットアップ

### 前提

- Python 3.11 以上（開発には 3.14 を使用。`uv` が自動で用意します）
- [uv](https://docs.astral.sh/uv/) が利用できること

### インストール

```bash
cd yt-transcript-mcp
uv sync
```

これだけで `yt-dlp` を含む依存が揃います。システムに `yt-dlp` を別途インストールする必要はありません（サーバーは自分を動かしている Python から `yt-dlp` を呼ぶので、PATH 上の `yt-dlp` は使いません）。

> [!IMPORTANT]
> `yt-dlp` は YouTube 側の仕様変更に追従し続けることで動いているツールです。`uv.lock` に固定したまま放置するといずれメタデータ取得が壊れます。壊れたら（あるいは定期的に）次を実行してください。
>
> ```bash
> uv lock --upgrade-package yt-dlp && uv sync
> ```

## クライアント設定

### Claude Desktop

`~/.claude/claude_desktop_config.json` に追加します。

```json
{
  "mcpServers": {
    "yt-transcript-mcp": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/path/to/yt-transcript-mcp",
        "python",
        "server.py"
      ]
    }
  }
}
```

### OpenAI Codex

`~/.codex/config.toml` に追加します。

```toml
[mcp_servers.yt-transcript-mcp]
command = "uv"
args = ["run", "--directory", "/path/to/yt-transcript-mcp", "python", "server.py"]
```

## Gemini API キーの設定（任意）

`youtube_ask` を使うときだけ必要です。ほかの 3 ツールは、この設定がなくても使えます。

`gemini_key.py` が、環境変数 `GEMINI_API_KEY`、macOS のキーチェーンの順にキーを探します。
macOS では、キーを平文のファイルに残さないキーチェーンを使ってください。macOS 以外では環境変数だけが使えます。

### 1. 作成

[Google AI Studio](https://aistudio.google.com/api-keys) でキーを作り、コピーします。
作成直後のキーは、有効になるまで最大 1 分ほど 401 エラーになることがあります（[公式資料](https://ai.google.dev/gemini-api/docs/api-key)）。

### 2. 登録

<!-- Keep keychain service/account names (-s yt-ask -a GEMINI_API_KEY) in sync with gemini_key.py and scripts/verify_gemini_security.sh. -->

```bash
security add-generic-password -s yt-ask -a GEMINI_API_KEY -T "" -w
```

`password data for new item:` と `retype password for new item:` の 2 回、キーを貼り付けて Enter を押します。入力は画面に出ません。
`-w` は必ず最後に置き、後ろに何も書かないでください。後ろに書いた値はパスワードとして扱われ、コマンド履歴に残ります。
`-T ""` は、確認なしで読めるアプリを「なし」にする指定です。

### 3. 確認

項目があるかどうかを確認します。キーの値は表示されません。

```bash
security find-generic-password -s yt-ask -a GEMINI_API_KEY
```

`gemini_key.py` から読めるかどうかを、文字数だけ表示して確認します。

```bash
env -u GEMINI_API_KEY uv run python -c "import gemini_key; print(len(gemini_key.get_gemini_api_key()))"
```

macOS の確認画面が出たら、Mac のログインパスワードを入力して「許可」を選びます。
「常に許可」を選ぶと、次から確認なしで読める状態になります。
作成したキーの文字数と一致すれば成功です。対話入力は 128 文字までで、超えた分は警告なしに捨てられます。

### 4. 更新

下の「削除」のコマンドで今の項目を消し、「登録」からやり直します。
動いている MCP サーバーは古いキーを保持しているので、再起動してください。
新しいキーを確認できたら、古いキーを Google AI Studio で削除してください。

### 5. 削除

```bash
security delete-generic-password -s yt-ask -a GEMINI_API_KEY
```

消えるのはキーチェーンの項目だけで、キー自体は有効なままです。使わないキーは Google AI Studio でも削除してください。

### キーチェーンで守れる範囲

キーチェーンに入れると、設定ファイル、git、コマンド履歴に平文のキーが残りません。
上の手順で登録したキーは、読むたびに macOS が確認画面を出し、許可しない限りプログラムに渡りません。

- 「常に許可」を選んだときや、`-T ""` を付けずに登録したときは、キーチェーンのロックが解除されている間、どのプログラムも `security` を呼び出せば、通常は確認なしでキーを読めます。
- `youtube_ask` を使っていないのに確認画面が出たら、「拒否」を選んでください。
- 登録時に `-A` を付けないでください。`security` を経由しないアプリも含め、すべてのアプリが確認なしで読めるようになります。
- 環境変数で渡したキーは、そこから起動した子プロセスにも渡ります。MCP クライアントの設定ファイルの `env` に書くと、平文で残ります。
- 漏れた疑いがあるときは、Google AI Studio でキーを削除し、新しいキーに更新してください。
- キーは最初に使うときに 1 回だけ読み、サーバーが動いている間はメモリに保持します。確認画面で許可すると、そのサーバーを止めるまで、エージェントは確認なしで有料の質問を送れます（1 日の上限は働きます）。

## 使い方

MCP クライアントで YouTube URL を含む依頼をします。

```text
この動画を要約して: https://www.youtube.com/watch?v=xxxxx
```

### `youtube_get_transcript`

| パラメータ | デフォルト | 説明 |
| --- | --- | --- |
| `url` | 必須 | YouTube URL または 11 文字の動画 ID |
| `include_timestamps` | `false` | `true` にすると各行に `[MM:SS]` を付ける |
| `start` / `end` | なし | この範囲の字幕だけを返す。秒、`MM:SS`、`HH:MM:SS` で指定し、片方だけでもよい |

字幕は次の順で自動選択します。

1. `ja` / `en` / `ko` の手動字幕（この順）
2. 動画の元の言語の字幕（その言語の自動生成字幕がある場合。同じ言語の手動字幕があれば手動を優先）
3. `ja` / `en` / `ko` の自動生成字幕（この順）
4. そのほかの利用可能な字幕

YouTube は吹き替え音声にも自動生成字幕を付けるため、元の言語を見ずに選ぶと、英語の動画で日本語吹き替えの書き起こしが返ります。元の言語は `yt-dlp` のメタデータから取得し、`Original language` に出力します。取得できない場合は 2 を飛ばします。

メタデータ（タイトル・投稿者など）は常に付与されます。

時刻は、インライン出力ではデフォルト OFF（`include_timestamps=true` で ON）ですが、書き出される `.md` ファイルは常に `[MM:SS]` 付きです。

出力例:

```markdown
# 動画タイトル

- Author: チャンネル名
- URL: https://www.youtube.com/watch?v=xxxxx
- Video ID: xxxxx
- Transcript language: ja
- Transcript source: auto-generated
- Original language: ja
- Upload date: 2025-01-15
- Duration: 12m30s
- Transcript file: /abs/path/.transcript_cache/xxxxx/video.md

## Chapters

- [00:00] イントロ
- [01:07] 本編

## Transcript

こんにちは、今日は...
```

`## Chapters` は動画にチャプターが設定されているときだけ出ます。

`Transcript file` は、動画情報と時刻付き全文（`[MM:SS] テキスト`）をまとめた `video.md` の絶対パスです。stdio 接続でクライアントとサーバーが同一マシンにいる前提で、続きの確認・特定語の検索・区間の抜き出しは、このファイルに対してクライアント側の `Read` / `Grep` を使えば専用ツールなしで完結します（`Grep` の結果に `[MM:SS]` が含まれるので、そのまま `youtube_get_frame` の `timestamp` に渡せます）。

出力が 20,000 文字を超える動画では、動画情報と字幕の冒頭だけを返し、残りを打ち切ります。
末尾の注記に、続きを取得するための `start`（範囲を指定したときは `end` も）の値が出ます。全文は `video.md` にもあります。
`start` / `end` を指定したときは、動画の説明とチャプターを省きます。
説明とチャプターだけで上限に達する動画でも、この 2 つを省いて字幕を返します。

### `youtube_get_frame`

字幕だけでは分からない場面（スライド、画面上のコード、図表、字幕なしのデモ）で使います。

| パラメータ | デフォルト | 説明 |
| --- | --- | --- |
| `url` | 必須 | YouTube URL または 11 文字の動画 ID |
| `timestamp` | 必須 | 秒（`90`）、`MM:SS`（`01:30`）、`HH:MM:SS`（`00:01:30`） |

`youtube_get_transcript` に `include_timestamps=true` を渡すと各行に `[MM:SS]` が付くので、
その値をそのまま `timestamp` に渡せます。

動画全体はダウンロードしません。`yt-dlp` でストリーム URL を解決し、`ffmpeg` が HTTP range で
必要な範囲だけ読んで 1 フレームを JPEG で取得します。1 枚あたり約 7〜12 秒かかり、その大半は
`yt-dlp` による URL 解決です（11 分の動画で 12 回計測）。
続けて頼まれたフレームは、4 枚まで同時に取得します。YouTube に負担をかけすぎないよう、それ以上は順番を待ちます。
解像度は 720p 上限です（360p では画面上のコードが判読できず、720p なら本用途には十分なため）。

ストリーム URL は、まず `yt-dlp` の標準のクライアントで解決します。YouTube の変更に合わせて `yt-dlp` 側が
選び直すためで、2026-12-22 の確認では 720p を取得できたのはこれだけでした（動画 6 本、18 回すべて成功）。
ただし、過去には標準のクライアントが 403 で使えなくなったことがあります。その場合は `web_embedded`、
`tv_simply` の順で解決し直します。この 2 つは 360p しか返さないことがあります。
発行直後の URL は 1 秒ほど 403 を返すことがあるため、403 のときは同じ URL を 1 秒おきに最大 3 回試します。

取得した JPEG は `.transcript_cache/{video_id}/frames/00h01m30s.jpg` のように時刻を名前にして保存し、画像とあわせて
その絶対パス（`Frame saved to: ...`）を返します。`90` と `01:30` のように書き方が違っても、同じ時刻なら同じファイルです。同じ時刻の再取得はディスクから返るので、
コストの高い `yt-dlp` 解決 + `ffmpeg` デコードをスキップします。パスがあるので、クライアント側で
アセットとしてコピー・埋め込み・参照もできます。

> [!NOTE]
> 画像はクライアント UI 上では折りたたまれて表示さることがありますが、モデルには渡っています。

### `youtube_get_video_info`

動画の概要だけ確認したい場合に使います。

```json
{
  "video_id": "xxxxx",
  "title": "動画タイトル",
  "author": "チャンネル名",
  "channel_url": "https://www.youtube.com/...",
  "upload_date": "20250115",
  "duration_seconds": 750,
  "description": "動画の説明文...",
  "chapters": [{ "start_time": 0, "end_time": 67, "title": "イントロ" }],
  "view_count": 12345,
  "fetched_at": "2026-12-26T10:00:00+09:00"
}
```

`chapters` はチャプター未設定の動画では `[]` です。`start_time` は秒なので、`youtube_get_frame`
の `timestamp` にそのまま渡せます。

取得から 7 日以内なら保存済みの情報を返します。いつの情報かは `fetched_at` で分かります。
7 日を過ぎると取り直します。取り直しに失敗したら、保存済みの情報を返します。

保存済みの情報がなく、`yt-dlp` が使えない場合や取得に失敗した場合は、`metadata_error` に理由が入ります。
失敗は保存しないので、次に呼ぶとまた取得を試みます。

### `youtube_ask`

Gemini が動画の映像と音声を直接見て答えます。字幕とフレームだけでは分からないこと（動きや、フレームの間で見落とす画面上の文字など）を調べるときに使います。
先に [Gemini API キーの設定](#gemini-api-キーの設定任意) をしてください。

| パラメータ | デフォルト | 説明 |
| --- | --- | --- |
| `url` | 必須 | YouTube URL または 11 文字の動画 ID |
| `question` | なし | 質問。省略すると動画の概略を作る |
| `start` / `end` | なし | この範囲だけを見せて質問する。両方の指定が必要で、10 分まで |

- 答えには数秒から数分かかります。45 秒待っても終わらないときは、同じ引数でもう一度呼ぶよう案内します。もう一度呼んでも、送り直しや二重の課金はしません
- 使うモデルは `gemini-helium` です。失敗か空の答えを返したときだけ `gemini-4-hydrogen` で試します
- 答えは保存し、同じ質問には保存済みの答えを返します。文面か範囲が違えば別の質問です。作り直すときは、答えの末尾に出る `.md` を削除してください

> [!WARNING]
> 質問の文と動画の URL は Google に送られます。個人情報や秘密の情報を質問に書かないでください。質問は 2,000 文字までで、API キーが含まれている場合は送信前に拒否します。

#### 料金

Gemini API の料金がかかります。2026 年 12 月に試したときの計算値は、次のとおりです。

| 使い方 | 1 回の費用 |
| --- | --- |
| 10 秒の範囲への質問 | 約 0.01 ドル |
| 動画全体への質問 | 約 0.01〜0.11 ドル |
| 概略 | 約 0.06〜0.21 ドル |

使いすぎを防ぐため、1 日の費用の計算値が 1 ドルに達すると、日付が変わるまで新しい質問を送りません。
この 1 日の上限を変えるには、このリポジトリの直下（`server.py` と同じ場所）に `config.toml` を作り、金額をドルで書きます。`0` にすると何も送りません。

```toml
daily_limit_usd = 3
```

- `config.toml` は git の管理対象外です。質問を送るたびに読むので、変えたあとの再起動は要りません。どの MCP クライアントから使っても、同じ上限になります
- 書けるのは `daily_limit_usd` だけです。書き間違いがあると、直すまで新しい質問を送りません。API キーは書かないでください
- 環境変数 `GEMINI_DAILY_LIMIT_USD` でも変えられます。環境変数があるときはそちらを使い、`config.toml` は読みません。書き間違いも調べません
- 費用はトークン数と単価から計算した目安で、請求額とは違うことがあります。記録は保存先の `gemini_costs.jsonl` にあります
- 答えを受け取るまでは 1 件 0.25 ドルとして数えます。上限の直前に送った質問の分だけ、上限を超えることがあります
- Google 側の月の上限に達すると、別のモデルでは試さずに止まります。上限はプロジェクトごとに、[AI Studio の Spend](https://aistudio.google.com/spend) で確認、変更できます。金額はアカウントの通貨です（円の表示なら `10` は 10 円）

端末から試すには、次を実行します。ツールと同じ保存先と上限を使い、料金もかかります。

```bash
uv run python scripts/ask.py jVBlkOF8sHk "62:03 に映っている見出しは？" --start 62:00 --end 62:10
```

これまでの費用は、次で集計できます。記録を読むだけなので、料金はかかりません。

```bash
uv run python scripts/costs.py
```

質問の種類別、日付別、動画別に、次の列を表示します。費用の単位はドルです。

| 列 | 内容 |
| --- | --- |
| 件数 | Gemini に送った回数。別のモデルで試し直すと 2 件になる。料金がかからなかったものは除く |
| 費用 / 平均 | 費用の合計と、1 件あたりの平均 |
| 入力 / 答え / 思考 | 費用の内訳。思考は、Gemini が答える前に考えた分で、答えと同じ単価 |
| 内訳なし | 内訳を記録する前の質問と、まだ費用が決まっていない質問（仮の 0.25 ドル）の費用 |
| 範囲 | 範囲を指定した質問の、範囲の長さの平均 |
| 時間 | 送ってから答えを受け取るまでの時間の中央値。呼び直したときにもう答えができていたものは、いつできたか分からないので除く |

記録に質問の文は残しません。

## キャッシュ

取得したものは、動画ごとのフォルダに保存します。デフォルトの保存先は `yt-transcript-mcp/.transcript_cache/` です。

```text
.transcript_cache/
└── {video_id}/
    ├── video.md          # エージェントが読むファイル。動画情報と時刻付き全文
    ├── transcript.json   # サーバーが使う字幕。180 日で取り直す
    ├── metadata.json     # サーバーが使う動画情報。7 日で取り直す
    ├── overview.md       # youtube_ask の概略
    ├── answers/          # youtube_ask の答え。質問ごとに 1 ファイル。期限なし
    └── frames/
        └── 00h01m30s.jpg # 01:30 のフレーム。小数の秒は 00h00m01s300.jpg
```

- エージェントには `video.md` を読ませてください。`Read` / `Grep` で扱いやすく、字幕を取得するたびに書き直されます
- 元の言語が分からないまま保存した吹き替えの字幕は、次に使うときに 1 回だけ取り直します。取り直しに失敗したら保存済みの字幕を返します
- 保存先変更: `CACHE_DIR=/path/to/cache`

例:

```bash
CACHE_DIR=/tmp/yt-transcript-cache uv run python server.py
```

## トラブルシューティング

### 字幕が取れない

- 動画に字幕がない可能性があります
- 優先する言語の字幕がなければ、利用可能な字幕に自動フォールバックします
- プライベート動画、年齢制限動画、地域制限動画は取得できない場合があります

### メタデータが `Unknown` になる

- `youtube_get_video_info` の JSON に `metadata_error` がある場合は、`type` と `stderr` を確認してください
- `type` が `yt_dlp_not_found` なら依存が入っていません。`uv sync` を実行してください
- それ以外（`yt_dlp_failed` など）で `stderr` が YouTube の仕様変更を示している場合は、`yt-dlp` が古い可能性があります。`uv lock --upgrade-package yt-dlp && uv sync` で更新してください
- YouTube 側の制限や一時的な取得失敗でも `Unknown` になることがあります

### フレームが取れない

- エラーに `Requested format is not available` とある場合は、`yt-dlp` が JavaScript チャレンジを解けていません。`uv sync` を実行し、`yt-dlp-ejs` と deno が venv に入っているか確認してください
- `403 Forbidden` が再試行後も続く場合は、YouTube 側の仕様変更の可能性があります。`uv lock --upgrade-package yt-dlp && uv sync` で更新してください

### 出力が長すぎる

- 1 回の出力は 20,000 文字までです。超えた分は打ち切られ、末尾に注記が付きます
- 続きは、注記にある `start` を指定するか、`Transcript file` の `video.md` を `Read` / `Grep` すれば読めます

## 開発

```bash
uv sync --dev
uv run pre-commit install
uv run python -m unittest discover -s tests
uv run ruff format . && uv run ruff check --fix . && uv run mypy .
```

| コマンド | 内容 |
| --- | --- |
| `uv run pre-commit install` | コミット前フック（`ruff`・`mypy`・シークレット検知・シェルスクリプト構文・オフラインテスト）を有効化（初回のみ） |
| `uv run python -m unittest discover -s tests` | オフライン単体テストを実行 |
| `uv run python scripts/check_secrets.py` | 追跡ファイルへの API キー・秘密鍵・`.env` の混入を検査 |
| `scripts/verify_gemini_security.sh` | macOS 実機のキーチェーン確認画面（`-T ""`）と Google AI Studio 側制限を対話確認 |
| `uv run python scripts/smoke_live.py [URL]` | 実動画で `youtube_ask` 以外の 3 ツールをローカル手動検証（`yt-dlp` 更新時など。CI では未実行） |
| `uv run python scripts/ask.py URL [質問]` | `youtube_ask` を端末から実行（有料。`google-genai` 更新時の確認にも使う） |
| `uv run python scripts/costs.py` | `youtube_ask` の費用と内訳を集計（無料） |
| `uv run ruff format .` | Ruff でフォーマット |
| `uv run ruff check --fix .` | Ruff の lint を `--fix` 付きで実行 |
| `uv run mypy .` | mypy を実行 |
| `uv lock --upgrade-package yt-dlp && uv sync` | `yt-dlp` を最新に更新して lock を書き換える |

### 依存の方針

**すべて uv に一本化し、システムへの別途インストールを前提にしない。** 他者の環境へ移したときに「私の環境では動く」を起こさないための方針です。

- **`youtube-transcript-api`** — 純粋な Python 依存。`uv.lock` で固定。
- **`yt-dlp`** — 必須依存。システム版（brew など）があってもそちらは使いません（`python -m yt_dlp` として呼びます）。ただし YouTube の変更に追従し続けることで動くツールなので、**固定しっぱなしにしないこと**が重要です（`uv lock --upgrade-package yt-dlp && uv sync`）。ここだけは「固定＝安全」が成り立ちません。`yt-dlp[default,deno]` と指定しているため、JavaScript チャレンジを解くスクリプト `yt-dlp-ejs` と、それを実行する deno（Deno 公式が PyPI で配布するバイナリ）も入ります。どちらもフレーム取得に必要です。`yt-dlp` は `yt-dlp-ejs` の版を完全一致で指定しているので、名前で直接指定せず `[default]` 経由で入れています。`[default]` からは brotli、certifi、mutagen、pycryptodomex、requests、urllib3、websockets も入ります。
- **`imageio-ffmpeg`** — `youtube_get_frame` のフレーム抽出に使用。静的バイナリを同梱しており、brew なしで uv 管理下に置けます。ffmpeg 単体のみで `ffprobe` は付きませんが、フレーム抽出は ffmpeg だけで完結するため問題ありません。

- **`google-genai`** — `youtube_ask` が使う Google 公式の SDK。失敗時に SDK が自動で送り直す機能は、二重の課金を避けるため切っています。

### ツール description は短く保つ

MCP クライアントはツール発見時に `description` と引数スキーマをそのまま会話コンテキストへ流し込みます。
説明が長いほど有効コンテキストを圧迫するため、`@mcp.tool(description=...)` には「何を返すか」と「引数の意味」だけを書き、
仕様の詳細（出力例、打ち切り、フォールバック順など）はこの README 側に置いてください。

## 今後の拡張案

- [ ] 字幕がない動画向けの Whisper 連携
- [ ] プレイリスト URL の一括処理
- [ ] キャッシュの明示的な削除・更新オプション
