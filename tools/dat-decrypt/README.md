# dat-decrypt

公式 FW の nasne が HDD に保存した録画本体 (`.dat`) を、PC だけで復号して TS にするツール。
HDD を PC につなぎ (p3 区画を読み取り専用でマウント)、録画の `000.dat`, `001.dat` ... を渡す。
nasne 本体・DTCP-IP・チップのオラクルは使わない。仕組みは [docs/58](../../docs/58_dat_key_derivation_and_pc_decrypt.md)。

## 使い方

```bash
python3 -m venv .venv && source .venv/bin/activate && python -m pip install cryptography
python tools/dat-decrypt/nasne_dat_decrypt.py --dtcp-id <DTCP機器ID 16進10桁> 000.dat [001.dat ...] -o out.ts
```

- `--dtcp-id`: 基板裏面の `DTCP` シールの値 (5 バイト = 16 進 10 桁。筐体の底面のラベルではない。場所は [下記](#dtcp-機器-id-のシールの場所))。録画した個体のものを使う。**個体を特定する値なので共有しない。**
- 複数ファイルは渡した順に連結する。
- ファイルごとの鍵バイトは自動判別する。復号できない (同期しない) ときはエラーで止まり、機器 ID が違う録画だと分かる。
- 既定の出力は 188 バイト TS。タイムスタンプ付きの 192 バイト単位で欲しいときは `--keep-timestamp`。
- 原本の `.dat` は読み取るだけで書き換えない。

## DTCP 機器 ID のシールの場所

機器 ID は、筐体の外側のラベルではなく、**基板に直接貼られたシール**に印字されている。筐体を開けて、基板の裏面を見る。

- **場所**: 基板の**裏面** (B-CAS カードスロットの黒いカバーと、アンテナ端子が見える側) の、**前面側の辺** (アンテナ端子と反対側の辺。反対の面には PWR LED などの表示部がある)。裏面を上にして、アンテナ端子を左にして置くと、右の辺になる。
- 縦長のシールが **2 枚、上下に並んで**貼られている。**上側 (PWR LED に近い側) が `DTCP`**。下側は `STBID` のシールで、機器 ID ではない。取り違えないこと。
- `DTCP` に続く **16 進 10 桁**が機器 ID。
- 筐体の底面のラベルは別のもので、DTCP の値は載っていない。
- 基板を出したくないとき、シールが読めないときは、HDD の `00110022.dlm` から取り出せる (次の節)。

## 機器 ID を 00110022.dlm から取り出す (dtcp_id_from_dlm.py)

復号には、本体の DTCP 機器 ID (16 進 10 桁。基板裏面の `DTCP` シールの値。筐体の底面のラベルではない) が要る。シールが読めないときは、内蔵 HDD の sys1 (p1) の直下にある `00110022.dlm` (HDD と本体の紐付けファイル。148 バイト) から取り出せる。先頭 5 バイトが機器 ID である。

```bash
python3 tools/dat-decrypt/dtcp_id_from_dlm.py /path/to/00110022.dlm          # 表示 (ファイルの代わりに、あるディレクトリでもよい)
python3 tools/dat-decrypt/dtcp_id_from_dlm.py /path/to/00110022.dlm -q       # 10 桁だけを出力
python3 tools/dat-decrypt/dtcp_id_from_dlm.py /path/to/00110022.dlm -o id.txt   # ファイルに保存 (所有者のみ読める権限。--dtcp-id-file 用)
```

- .dlm の暗号は姉妹リポジトリの `scripts/dlm_mng.py` と `dlm_crypto.py` が持つ。このツールは鍵を持たず、`--nasne-scripts DIR` / 環境変数 `NASNE_SCRIPTS` / 隣の `../SonyNasne-debian/scripts` から読み込む。
- CRC が合わない / 148 バイトでないファイルは、ID を出さずに断る。
- 機器 ID は個体を特定する値で、知っていれば誰でもその個体の録画を復号できる。表示・保存の扱いに注意し、共有・コミットしない。

## GUI で復号する (decrypt_gui.py)

dtcpip-rescue の GUI と同じ使い方で、HDD の録画を選んで復号する。DTCP-IP も本体も使わない。

```bash
python3 -m venv .venv && source .venv/bin/activate && python -m pip install cryptography
python tools/dat-decrypt/decrypt_gui.py
```

1. 内蔵 HDD (データ区画) と外付けのマウント先を選ぶ (「自動検出」もある)。Linux では `python3-tk` が別途要ることがある。
2. 基板裏面のシールの DTCP 機器 ID を入れる (伏せ字。「この PC に保存」を選んだときだけ `data/dtcp_id.txt` に書く)。シールが読めないときは **「dlm から読み込む」** ボタンで `00110022.dlm` から取り込める: 内蔵 HDD が指定されていれば、同じディスクの sys1 (p1) がマウントされている限り自動で読む。外付けだけのとき、または sys1 が見つからないときは、ファイル選択で `00110022.dlm` を選ぶ (Linux 以外では常に選ぶ)。
3. **出力先 (動画を置く場所) を選ぶ。**
4. 「録画一覧を読む」→ 録画を選ぶ → 「選択した録画を復号」。

- **出力先に、復号した動画 (`<content_id>-<タイトル>.ts`) と、同名の録画情報 JSON (`….ts.json`) を並べて置く。** 動画を移すときは 2 つを一緒に動かす。
- **復号元のディスクには書き込まない** (元のディスクは保全対象)。出力先が復号元のディスク上なら断る。
- 出力先の既定は `tools/dat-decrypt/out/` (git 管理外)。dtcpip-rescue の `out/` を指定すれば、DTCP-IP 経由の救出物 (復号した TS はバイト単位で同じ) と同じ場所に並ぶ。救出ツールの `manifest.json` にも載せたいときだけ「manifest にも記録する」を選ぶ (既定では作らない)。
- 画質 (原本 / モバイル)、番組情報を読める TS への変換 (`ts_fix`)、中止ボタンがある。**「原本」は録画した画質** (DR の録画なら DR、3倍の録画なら 3倍) で、一覧の「画質」の列で見分けられる。
- 状態が「ファイル不足」「本体ファイルが無い」の録画は、録画 DB に載っている大きさと、ディスク上の本体ファイルの合計が合わない。「詳細」ボタン (行のダブルクリックでも可) で内訳が出る。復号は既定で断る。「本体ファイルが無い (録画フォルダごと無い)」は、DB の索引にだけ録画が残っていて、ディスクには本体が無い状態で、そのディスクから取り出せるものは無い。見つかったファイルだけでよいときは「本体ファイルが足りなくても、見つかった分だけ復号する」を選ぶ (CLI は `--allow-incomplete`。足りない部分は抜ける)。意味と原因は [docs/61](../../docs/61_3x_quality_and_file_mismatch.md)。
- 録画 DB の復号には、下の `nasne_list_recordings.py` と同じく姉妹リポジトリの `scripts/` が要る。
- 同じ処理は CLI でも使える: `python3 tools/dat-decrypt/nasne_export.py --external <マウント先> --dtcp-id-file <ID を書いたファイル> --content-id <ID> --out-dir <出力先>` (`--content-id` を省くと一覧を表示)。
- 仕組みと検証は [docs/60](../../docs/60_pc_decrypt_gui_and_sidecar_json.md)。

## 録画の一覧を JSON で取り出す (nasne_list_recordings.py)

HDD の録画 DB から、番組名・局名・日時・ジャンル・長さ・サイズ・残コピー数・本体ファイルの一覧を JSON にする。
`tools/dtcpip-rescue` の `list_recordings.py` (DTCP-IP 経由) と同じ形で、**機器 ID も本体も要らない**。標準ライブラリだけで動く。

```bash
python3 tools/dat-decrypt/nasne_list_recordings.py --internal <内蔵 HDD のp3のマウント先> --external <外付けのマウント先> -o list.json
```

- `--internal` と `--external` は、どちらか片方でもよい (`00000015/` を含むディレクトリを渡す)。内蔵 / 外付けで本体が見るパスが違うので、取り違えない。
- 録画 DB の暗号は、姉妹リポジトリ SonyNasne-debian の `scripts/` (`nasne_db.py` と `dlm_crypto.py`) で復号する。隣にチェックアウトがあれば自動で見つかる。別の場所なら `--nasne-scripts DIR` か環境変数 `NASNE_SCRIPTS`。
- 既定では正常に録画が終わったものだけを出す。録画中・中断・失敗も見るには `--all`、1 件だけなら `--content-id <ID>`。
- `--diagnose` を付けると、JSON の代わりに、本体ファイルが録画 DB の記録と合わない録画の診断を出す (「ファイル不足」の原因の切り分け用。**タイトルは出さない**ので、そのまま相談に貼れる。`--show-title` で出せる)。録画した画質 (DR / 3倍) の内訳も出る。
- 出力の `recordings[].resources[].files[].path` が、画質ごとの本体ファイル (録画の先頭から順)。これを `nasne_dat_decrypt.py` へその順に渡すと復号できる。
- 内蔵 HDD (XFS) は `ro,norecovery` で読み取り専用にマウントする。原本は書き換えない。Linux では `00000015/` の下が root 専用になっていることがあり、その場合は録画が一覧に出ず、「読む権限が無いフォルダがある」という警告が出る (管理者権限で実行する。出力先は復号元のディスクの外にする)。
- 外字は、確認できた 2 文字だけ変換する (他は `unmapped_private_use` に出る)。項目の対応と限界は [docs/59](../../docs/59_hdd_recording_db_and_listing.md)。

## 状態

内蔵 HDD の録画 4 件 (8 ファイル) と、外付け (ディスク全体 FAT32) の録画 4 件 (10 ファイル。2GiB を超えて 3 ファイルに分割された約 60 分の録画を含む) を全編復号し、全パケットの TS 同期と、抜き取りでの全編デコードを確認済み。
未検証と既知の限界は [docs/58](../../docs/58_dat_key_derivation_and_pc_decrypt.md) §4 にある (機器 ID は利用者が用意する、DTCP-IP の経路は扱わない、など)。
録画の一覧 (`nasne_list_recordings.py`) は、別の個体のバックアップの録画 2 件を DTCP-IP 経由の列挙結果と照合して一致を確認し、内蔵 HDD と外付け SSD で動作を確認済み ([docs/59](../../docs/59_hdd_recording_db_and_listing.md) §4)。
GUI と CLI の書き出し (`decrypt_gui.py` / `nasne_export.py`) は、復号結果が DTCP-IP 救出物と SHA-256 一致することを、別個体のバックアップの録画 2 件と、同じ個体の実機から DTCP-IP で取り出した録画 2 件 (うち 6.3GB・3 ファイル) で確認し、GUI の一覧・復号・出力先の指定・元ディスクへの書き込みの拒否・機器 ID の取り違えを外付け SSD の録画で確認済み ([docs/60](../../docs/60_pc_decrypt_gui_and_sidecar_json.md) §2・§4)。`dtcp_id_from_dlm.py` は、11.138 の `00110022.dlm` で、取り出した ID がその個体の外付け SSD の録画を復号できる値であることを確認済み。GUI の「dlm から読み込む」は、実機の内蔵 HDD (データ区画をマウント、sys1 は別区画としてマウント済み) で sys1 からの自動読み込み、外付けのみ・sys1 が見つからない場合の選択、キャンセル、壊れた .dlm の拒否を確認済み。Windows は、第三者から「外付け HDD の録画を一覧 → 復号できた」報告がある (当方では未再現。内蔵 HDD の指定・自動検出・dlm ボタンは未確認。[docs/60](../../docs/60_pc_decrypt_gui_and_sidecar_json.md) §4.1)。macOS は未確認。
