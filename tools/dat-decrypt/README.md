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

## 状態

内蔵 HDD の録画 4 件 (8 ファイル) と、外付け (ディスク全体 FAT32) の録画 4 件 (10 ファイル。2GiB を超えて 3 ファイルに分割された約 60 分の録画を含む) を全編復号し、全パケットの TS 同期と、抜き取りでの全編デコードを確認済み。
未検証と既知の限界は [docs/58](../../docs/58_dat_key_derivation_and_pc_decrypt.md) §4 にある (機器 ID は利用者が用意する、DTCP-IP の経路は扱わない、など)。
