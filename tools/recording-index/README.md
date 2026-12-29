# recording-index

TS から nasne の録画の索引ファイル (`<録画>/<画質>/0001/` の下の 8 ファイル) を作る参照実装。
形式と検証は [docs/62 §12](../../docs/62_arbitrary_video_recording_import.md#12-索引-画質0001-の下の形式と合成-2026-12-29)。
録画の登録そのもの (DB の書き方、本体の暗号化) はここには含まない。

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
