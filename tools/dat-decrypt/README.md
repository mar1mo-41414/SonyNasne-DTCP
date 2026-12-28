# dat-decrypt

公式 FW の nasne が HDD に保存した録画本体 (`.dat`) を、PC だけで復号して TS にするツール。
HDD を PC につなぎ (p3 区画を読み取り専用でマウント)、録画の `000.dat`, `001.dat` ... を渡す。
nasne 本体・DTCP-IP・チップのオラクルは使わない。仕組みは [docs/58](../../docs/58_dat_key_derivation_and_pc_decrypt.md)。

## 使い方

```bash
python3 -m venv .venv && source .venv/bin/activate && python -m pip install cryptography
python tools/dat-decrypt/nasne_dat_decrypt.py --dtcp-id <DTCP機器ID 16進10桁> 000.dat [001.dat ...] -o out.ts
```

- `--dtcp-id`: 本体裏面の `DTCP` ラベルの値 (5 バイト = 16 進 10 桁)。録画した個体のものを使う。**個体を特定する値なので共有しない。**
- 複数ファイルは渡した順に連結する。
- ファイルごとの鍵バイトは自動判別する。復号できない (同期しない) ときはエラーで止まり、機器 ID が違う録画だと分かる。
- 既定の出力は 188 バイト TS。タイムスタンプ付きの 192 バイト単位で欲しいときは `--keep-timestamp`。
- 原本の `.dat` は読み取るだけで書き換えない。

## 録画の一覧を JSON で取り出す (nasne_list_recordings.py)

HDD の録画 DB から、番組名・局名・日時・ジャンル・長さ・サイズ・残コピー数・本体ファイルの一覧を JSON にする。
`tools/dtcpip-rescue` の `list_recordings.py` (DTCP-IP 経由) と同じ形で、**機器 ID も本体も要らない**。標準ライブラリだけで動く。

```bash
python3 tools/dat-decrypt/nasne_list_recordings.py --internal <内蔵 HDD のp3のマウント先> --external <外付けのマウント先> -o list.json
```

- `--internal` と `--external` は、どちらか片方でもよい (`00000015/` を含むディレクトリを渡す)。内蔵 / 外付けで本体が見るパスが違うので、取り違えない。
- 録画 DB の暗号は、姉妹リポジトリ SonyNasne-debian の `scripts/` (`nasne_db.py` と `dlm_crypto.py`) で復号する。隣にチェックアウトがあれば自動で見つかる。別の場所なら `--nasne-scripts DIR` か環境変数 `NASNE_SCRIPTS`。
- 既定では正常に録画が終わったものだけを出す。録画中・中断・失敗も見るには `--all`、1 件だけなら `--content-id <ID>`。
- 出力の `recordings[].resources[].files[].path` が、画質ごとの本体ファイル (録画の先頭から順)。これを `nasne_dat_decrypt.py` へその順に渡すと復号できる。
- 内蔵 HDD (XFS) は `ro,norecovery` で読み取り専用にマウントする。原本は書き換えない。
- 外字は、確認できた 2 文字だけ変換する (他は `unmapped_private_use` に出る)。項目の対応と限界は [docs/59](../../docs/59_hdd_recording_db_and_listing.md)。

## 状態

内蔵 HDD の録画 4 件 (8 ファイル) と、外付け (ディスク全体 FAT32) の録画 4 件 (10 ファイル。2GiB を超えて 3 ファイルに分割された約 60 分の録画を含む) を全編復号し、全パケットの TS 同期と、抜き取りでの全編デコードを確認済み。
未検証と既知の限界は [docs/58](../../docs/58_dat_key_derivation_and_pc_decrypt.md) §4 にある (機器 ID は利用者が用意する、DTCP-IP の経路は扱わない、など)。
録画の一覧 (`nasne_list_recordings.py`) は、別の個体のバックアップの録画 2 件を DTCP-IP 経由の列挙結果と照合して一致を確認し、内蔵 HDD と外付け SSD で動作を確認済み ([docs/59](../../docs/59_hdd_recording_db_and_listing.md) §4)。
