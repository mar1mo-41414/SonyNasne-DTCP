# recording-index

TS から nasne の録画の索引ファイル (`<録画>/<画質>/0001/` の下の 8 ファイル) を作る参照実装。
形式と検証は [docs/62 §12](../../docs/62_arbitrary_video_recording_import.md#12-索引-画質0001-の下の形式と合成-2026-12-29)。
録画の登録そのもの (DB の書き方、本体の暗号化) は [tools/recording-import](../recording-import/) (動画を録画として登録する GUI) にある。
このディレクトリは、その部品 (索引 `nasne_index.py`、サムネイル `nasne_thumb.py`、TS の下ごしらえ `ts_stream.py`・`fix_ts.py`・`mimic_ts.py`) を持つ。

## 使い方

`ffprobe` (ffmpeg 付属) が必要。入力は 188 バイトの TS (PAT・PMT・映像 PES を含み、PMT が 1 パケットに収まるもの)。

```bash
python3 - <<'PY'
import nasne_index as ni
files, info = ni.make_index("input.ts", "dr")      # 画質: "dr" または "mobile"
for name, data in files.items():
    open(name, "wb").write(data)
print(info, "st_i_size =", ni.index_size(files))
PY
```

- `st_i_size` は、DB の録画エントリの索引サイズ欄に入れる値 (索引ファイルの合計 + 1296)。
- 実録画との一致: モバイル 1 組は 8 ファイル全バイト一致。DR 1 組は、最後のキーフレームを索引から除いた場合に全バイト一致 (実録画は DR でそれを含めなかった。含める条件は未解明)。

## 公式アプリの総時間を実際の終わりまで延ばす (モバイル索引の末尾)

公式アプリは、モバイル画質の索引の「後ろから 2 番目のキーフレームの時刻」を総時間にして、そこまでしか再生しない (本物の録画でも約 2 秒短い)。
`extend_tail()` は、作った (または読み込んだ) モバイルの索引の末尾に、実際の終わりより後の時刻の「終端の目印」を、位置が 1 つずつ増える形で 2 個足す。映像は変えない。
根拠と実験は [docs/62 §15.11](../../docs/62_arbitrary_video_recording_import.md)。

```python
import nasne_index as ni
files, _ = ni.make_index("mobile.ts", "mobile")
packets = os.path.getsize("mobile.ts") // 188
files, added = ni.extend_tail(files, "mobile", packets, packets * 188 * 8 / 2_400_000)    # 本体のパケット数、実際の終わり (秒) = パケット数 × 188 × 8 / mux レート
```

- 表は `decode_keyframes()` で復元してから作り直す。作り直した表が元と一致しない索引、足す余地が無い索引、すでに足してある索引は、そのまま返す (`added` が False)。
- DR には足さない (公式アプリは、取り込んだ録画をモバイル画質で再生する)。

## TS の下ごしらえ (公式アプリで音を出すため)

ffmpeg が作った TS をそのまま登録すると、公式アプリでは映像だけで音が出なかった。次の 3 段で、公式アプリでも音が出ることを確かめた ([docs/62 §13](../../docs/62_arbitrary_video_recording_import.md#13-音声が出ない-原因は-adts-ヘッダの-id-ビット-2026-12-29解決))。

```bash
# 1) 映像 PID 0x100・音声 PID 0x110、PMT の PID 0x1F0、番組番号 0xDE00 で多重化 (muxrate は DR 12M、モバイル 2.4M の例)
ffmpeg -i in.mp4 -map 0:v -map 0:a -c:v ... -c:a aac -streamid 0:256 -streamid 1:272 \
  -mpegts_pmt_start_pid 0x1f0 -mpegts_service_id 0xde00 -mpegts_transport_stream_id 0x7880 \
  -muxrate 12M -f mpegts raw.ts
# 2) PMT を実録画と同じ構成 (記述子つき) に差し替える。パケットの数と位置は変わらない
python3 fix_ts.py raw.ts fixed.ts dr            # 画質: dr または mobile
# 3) 音声の ADTS ヘッダの ID ビットを 1 (MPEG-2 AAC) にする。公式アプリで音を出すのに決定的だった
python3 mimic_ts.py fixed.ts out.ts dr --flip-adts
```

- `fix_ts.py`: PMT を作り直す。映像・音声 ES に stream identifier 記述子 (component_tag 0x00・0x10) を付け、プログラム情報は実録画の値を使う。これ単独の効果は切り分けていない。
- `mimic_ts.py --flip-adts`: ffmpeg が ID=0 (MPEG-4 AAC) で作る ADTS ヘッダを ID=1 にする。ビット 1 つの書き換えで、サイズも位置も変わらない。
- `mimic_ts.py --pcr-pid 0x1ff`: PCR を専用 PID に移す (実録画の形)。音が出るかどうかには関係しなかった。使わなくてよい。

`ts_stream.py` は、上の 2) と 3) を 1 回の走査で行う (長い動画でもメモリを使わない)。出力は 2) → 3) を順に掛けたものとバイト一致する。

```bash
python3 ts_stream.py raw.ts out.ts dr          # 画質: dr または mobile
```

## サムネイル

`nasne_thumb.py` が、録画のサムネイル (`0000/0001/002.dat` と `0000/0003/004.dat`) を TS から作る ([docs/62 §14](../../docs/62_arbitrary_video_recording_import.md#14-サムネイル-00000001002dat00000003004dat))。
公式アプリ共通の AES 鍵は含めていない。鍵は引数、環境変数 `NASNE_THUMB_KEY` (16 進 32 桁) / `NASNE_THUMB_KEY_FILE`、または隣の `TorneMobileHomeBrew` の `thumbnail.dart` から読む。
