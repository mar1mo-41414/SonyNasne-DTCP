# 59. HDD 上の録画 DB と、録画情報の JSON 抽出 (nasne_list_recordings.py)

2026-12-28。**結論: 録画の番組名・局名・時刻・ジャンル・長さ・サイズ・残コピー数は、HDD の `00000015/` にある録画 DB (DB コンテナ) から、機器 ID も DTCP-IP も使わずに読める。**
これを [tools/dtcpip-rescue/list_recordings.py](../tools/dtcpip-rescue/list_recordings.py) (DTCP-IP 経由の列挙) と同じ形の JSON にするツールを [tools/dat-decrypt/nasne_list_recordings.py](../tools/dat-decrypt/nasne_list_recordings.py) として追加した。
録画本体 (`.dat`) の復号は [docs/58](58_dat_key_derivation_and_pc_decrypt.md) のツールが担い、このツールの出力 (ストリームごとのファイル一覧) をそのまま渡せる。

## 1. 位置づけと範囲

- 読むのは録画の索引 (DB) だけ。録画本体は開かない。機器 ID・資格情報・本体 (nasne) は要らない。
- DB コンテナの暗号は、`.dlm` と同じ **固定鍵** の Blowfish 変種で、個体に依存しない (開発側の観測)。この文書とこのリポジトリには鍵を書かない。
  実装と鍵は姉妹リポジトリ SonyNasne-debian の `scripts/nasne_db.py` と `scripts/dlm_crypto.py` にあり、ツールはそれを実行時に読み込む (`--nasne-scripts` か環境変数 `NASNE_SCRIPTS`。既定は隣のチェックアウト)。
- 対象は公式 FW (v2.60) で録画した HDD。書き込みはしない (読み取りだけ)。

## 2. 観測した HDD 上の構造

内蔵 HDD の p3 (XFS) と外付け (FAT) は、どちらも同じ `00000015/` 以下の構造を持つ。違いは、本体が見るパスの接頭辞だけ (内蔵 `/disk0`、外付け `/disk1`。docs/58 §2.3)。

```
00000015/
  10000000.dat, 10000001.dat      ルート DB (コピー数管理。録画の情報は無い)
  NN/                              バケット (00〜95)
    000000010.dat  8 バイト        DB の 1 面目の世代ファイル
    000000011.dat  51,200 バイト   DB の 1 面目 (録画の索引。DB コンテナ)
    000000110.dat  8 バイト        2 面目の世代ファイル
    000000111.dat  51,200 バイト   2 面目
    GG/                            グループ (録画 1 件ごと。rec_path = "NN/GG")
      ffffffff.dat                 その録画の、録画終了時の完全な情報 (DB コンテナ)
      0000/0001/002.dat, 0000/0003/004.dat    サムネイル (thumb_size は 2 つの合計)
      0000/0004/006.dat, 0000/0004/007.dat    チャプター (chapter_size は 2 つの合計)
      QQQQ/0000/000.dat, 001.dat ...          録画本体 (画質コード QQQQ ごと。約 2GiB で分割)
      QQQQ/0000/999                           平文の疎な構造 (録画本体ではない)
      QQQQ/0001/*.dat                         索引・メタデータ (バイナリ)
```

### 2.1 DB の 2 面と世代

- バケットの DB は **2 面**ある。世代ファイルは 8 バイトで、LE32 を 2 つ並べたもののうち後半が世代番号に見える (観測値: `0,10` と `0,9`、`0,2` と `0,1` など。前半は 0)。
- **世代が大きい面が新しい**。外付けのバケット 00 は、世代 10 の面が録画 2 件とも `Success` / `Idle`、世代 9 の面は 2 件目が `Recording` のまま (録画の途中の状態)。
  内蔵のバケット 00 は、世代 2 の面が空 (録画 0 件)、世代 1 の面に `Recording` の録画 1 件が残っていた。新しい面が空なので、その録画は中断または削除されて、今は無いと読める (解釈)。
- 古い面を読むと、実在しない録画や途中状態を拾う。ツールは世代の新しい面だけを使い、読めない (CRC 不一致など) ときだけ古い面へ戻る。

### 2.2 グループの `ffffffff.dat`

録画 1 件ごとに、バケットの DB と同じ形式の `cont_inf` が 1 件入っている。バケットの DB に載っていない録画 (索引が失われた場合など) の救済に使える。
ツールは両方を読み、同じ `cont_id` は 1 件にまとめて、`sources` に出どころを書く。

## 3. `cont_inf` の項目と JSON の対応

DB コンテナを復号すると XML (`<pvr_db_manage><cont_inf_tbl><cont_inf>…`) になる。主な対応:

| JSON の項目 | DB の項目 | 備考 |
|---|---|---|
| `content_id` | `cont_id` | 16 進 8 桁の時刻 + 16 進 8 桁の連番 → **10 進の時刻 + 10 桁ゼロ詰めの連番** (DLNA の `pvr?id=` と同じ。§4 で 2 件一致) |
| `title` | `evt_inf/evt_name` | 外字は §5.1 |
| `date` | `r_start` | 録画の開始 (JST) |
| `duration` | `st_dur1` (原本画質) | 無ければ `r_end - r_start` |
| `channel_name` | `ch_name` | |
| `description` | `evt_desc_short` | |
| `long_description_items` | `evt_dl_inf` (`evt_dl_name` / `evt_dl_detail`) | すべての項目 |
| `long_description` | 同上の先頭 1 項目 | 項目名を全角 8 字ぶんの幅にそろえる (§5.2) |
| `genres` / `genre_codes` | `evt_gnr_*` (先頭 `evt_gnr_num` 件) | 第 1 ジャンルの名前 (ARIB)。重複は除く |
| `remaining_copy_count` | `rest_copy_cnt` | ダビング 10 の残り回数 |
| `resources[]` | `st_q1`〜`st_q3` (0 は無し) | 画質ごと。`cleartext_size` = `st_c_size*`、`role`: コード 4 = `mobile`、それ以外で最初のもの = `original` (録画した画質)、ほかは `q<コード>`。`quality_label` は 1 = DR、2 = 3倍、4 = モバイル ([docs/61](61_3x_quality_and_file_mismatch.md)) |
| `resources[].files[]` | 実ファイル `rec_path/QQQQ/0000/NNN.dat` | DB ではなくファイルシステムから列挙。`disk_path` は本体が見るパス |
| `recording.*` | `rec_result` `rec_stat` `r_start` `r_end` `s_start` `s_end` `nw_id` `ts_id` `svc_id` ほか | `complete` = `Success` かつ `Idle` |
| `copy_control` | `cp_ctrl_type` `d_cp_desc` `dr_c_data` `aps_c_data` `cp_ctrl` `c_avl_desc` `cp_r_mode` | 生の値 |
| `raw` | `cont_inf` 直下のスカラーの全項目 | 上の表に無いものはここ |

録画の整合を見るための項目として、`resources[].files_ok` (実ファイルの合計 = `st_c_size`)、`files_check` (合わないときの内訳: 状態、何本のはずか、無い番号、`NNN.dat` 以外のファイル、画質フォルダの並び)、録画ごとの `files_problems` (その説明文)、`files_total_size`、`packets_192` (192 バイト単位のパケット数。割り切れないと null)、`thumbnail` / `chapter` の `size_matches` を出す。

## 4. 検証

### 4.1 DTCP-IP 経由の列挙結果との照合 (正解あり)

別の個体の HDD のファイルレベルのバックアップ (録画 2 件) の DB を読み、同じ録画を DTCP-IP 経由で列挙した結果 (`list_recordings.py` の JSON) と項目ごとに比べた。

| 項目 | 結果 |
|---|---|
| `content_id` | 2/2 一致 (DB の `cont_id` から導出) |
| `title` `date` `duration` `channel_name` `description` `long_description` `genres` | 2/2 一致 |
| `resources[].cleartext_size` | 2/2 一致 (DLNA 側は原本の res が 2 つ並ぶので、重複を除いた集合で一致) |
| `remaining_copy_count` | 1/2 一致。違った 1 件は DLNA 側が 9、DB が 10 で、バックアップの後に 1 回消費された (DB の方が古い) と整合する |

### 4.2 別の個体の内蔵 HDD と外付け SSD (参考データ)

- **外付け SSD (録画 2 件)**: 2 件とも `Success` / `Idle`、バケット 00、世代 10 の面から読めた。実ファイルの合計が `st_c_size` に一致 (`files_ok`)。
  約 60 分の録画は DR が 2GiB 超で 3 ファイルに分かれ、`packets_192` が 32,977,933 / 5,722,363 (docs/58 §3 で全編復号したパケット数と同じ)。サムネイルとチャプターのファイル合計も `thumb_size` / `chapter_size` に一致した。
- **内蔵 HDD (録画 0 件)**: 新しい面が空。古い面の `Recording` の 1 件は、世代で除外された (§2.1)。
- 公開側の姉妹リポジトリの `scripts/` と、開発側の同名スクリプトのどちらを読み込んでも、出力は同一だった。

## 5. 既知の限界・未確認

### 5.1 外字 (私用領域の文字)

DB は ARIB の外字を私用領域 (U+E000〜U+F8FF) の文字で持つ。DLNA 側のタイトルと突き合わせて **対応が確かめられた 2 文字だけ** (U+E0FD → 🈐、U+E0FE → 🈑) を変換する。
それ以外は変換せずそのまま出し、録画ごとの `unmapped_private_use` に一覧する。対応表の拡張は、DLNA 側のタイトルとの突き合わせで確かめたものから足す。

### 5.2 `long_description`

DLNA の `long_description` は、**先頭 1 項目だけ**で、`項目名 + 3 × (8 − 項目名の字数) 個の空白 + 本文` の形だった (2 件で一致。単一項目しか持たない録画が多く、複数項目の挙動は他の録画で確認していない)。
ツールの `long_description` はこれに倣う。全項目は `long_description_items` にある。

### 5.3 その他

- `date` は `r_start` (2/2 一致)。ただし、以前の DLNA 列挙 (9 件) には、`date` が `content_id` の時刻部より 1 秒遅いものが 3 件あった。DB 側でその差の由来は未確認。
- `remaining_copy_count`: 実機の内蔵 HDD の録画 5 件 (録画したばかりの 3倍録画を含む) で、DB の `rest_copy_cnt` は 10、DTCP-IP の一覧は 9 だった (取り出しの前後で 9 のまま)。§4.1 の「違った 1 件は消費された」という説明は、少なくともこの 5 件には当てはまらない。DTCP-IP 側が 9 で頭打ちになっている (ダビング 10 の「コピー 9 回 + ムーブ 1 回」の表示) ように見えるが、**推測**で、DB と DTCP-IP の値の関係は未確認。
- 画質コードは 1 (DR)、2 (3倍)、4 (モバイル) を観測した。2 (3倍) は公式 FW の静的解析で読み、実機の HDD の 3倍録画の DB で確認した (`st_q1` = 2、本体は `0002/0000/`。[docs/61](61_3x_quality_and_file_mismatch.md))。3 は未観測。`role` はコードの対応ではなく「モバイル以外で最初 = 原本」で決めるので、未知のコードでも原本として扱える。
- バケット DB は 51,200 バイト固定で、1 バケットに入る録画の数に上限があるはず (未確認)。グループの `ffffffff.dat` も読むので、一覧からは漏れない。
- 録画を削除したあとに、グループの `ffffffff.dat` が残るかは未確認 (残るなら、削除済みの録画も一覧に出る)。出どころは `sources` で区別できる。
- 内蔵 HDD の XFS は、ジャーナルの再生をしないよう `ro,norecovery` でマウントして読んだ。
- 暗号化されたままの `thumbnail` / `chapter` の中身は解析していない。

## 6. 再現手順

```bash
# 内蔵 (XFS) は読み取り専用・ジャーナル再生なしで。外付け (FAT) はそのままのマウント先でよい
sudo mkdir -p /mnt/nasne-int && sudo mount -o ro,norecovery,nouuid /dev/<内蔵のp3> /mnt/nasne-int
python3 tools/dat-decrypt/nasne_list_recordings.py --internal /mnt/nasne-int --external <外付けのマウント先> -o list.json
```

- 正常に終わっていない録画も見たいときは `--all`、1 件だけは `--content-id`。
- `list.json` の `resources[].files[].path` を、順に `nasne_dat_decrypt.py` へ渡すと復号できる (機器 ID は利用者が用意する)。録画を選んで復号し、指定した出力先に動画と同名の録画情報 JSON を並べて置く GUI と CLI は [docs/60](60_pc_decrypt_gui_and_sidecar_json.md)。
