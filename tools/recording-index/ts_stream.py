"""ffmpeg が作った TS を、公式アプリで音が出る形に直す (ストリーム処理版。長い動画でもメモリを使わない)。

``fix_ts.py`` (PMT の差し替え) と ``mimic_ts.py --flip-adts`` (ADTS の ID ビット) を、TS を 1 回なめるだけで同時に行う。
出力は 2 つを順に掛けたものとバイト一致する (docs/62 §13)。パケットの数と位置は変わらない。

- PMT (PID 0x1F0) を、実録画と同じ構成 (識別記述子つき、映像 0x100・音声 0x110) に差し替える。
- 音声 (PID 0x110) の ADTS ヘッダの ID ビットを 1 (MPEG-2 AAC) にする。ffmpeg は 0 で作るが、公式アプリは 1 でないと音を出さない。

ADTS のフレームは PES の中で連続して並ぶ。ヘッダ先頭の 6 バイトからフレーム長を読み、次のヘッダの位置を数える状態機械を、
パケットをまたいで持ち回る (PES の先頭でリセットする)。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fix_ts

PKT = 188
AUDIO_PID = 0x110


class TsError(ValueError):
    """TS が想定した形ではない。"""


def process(src, dst, kind, progress=None, cancel=None, chunk_packets=16384, program=fix_ts.PROGRAM):
    """src (188 バイト形式の TS) を処理して dst に書く。戻り値: {'pmt': 差し替えた PMT の数, 'adts': 直した ADTS フレーム数, 'packets': 総数}。"""
    pmt = fix_ts.build_pmt(kind, program=program)
    assert len(pmt) <= 183
    pmt_fill = pmt + b"\xff" * (183 - len(pmt))
    total = os.path.getsize(src)
    if total % PKT:
        raise TsError("TS の大きさが 188 バイトの倍数ではない")
    n_pmt = n_adts = 0
    hdr = bytearray()                 # 読みかけの ADTS ヘッダ (元のバイト)
    skip = 0                          # 次のヘッダまでの残りバイト数
    in_pes = False
    done = 0
    with open(src, "rb") as f, open(dst, "wb") as g:
        while True:
            if cancel is not None and cancel():
                raise InterruptedError("中止しました")
            blk = bytearray(f.read(PKT * chunk_packets))
            if not blk:
                break
            for b in range(0, len(blk), PKT):
                if blk[b] != 0x47:
                    raise TsError(f"同期バイトが無い (パケット {(done + b) // PKT})")
                pid = ((blk[b + 1] & 0x1F) << 8) | blk[b + 2]
                pusi = bool(blk[b + 1] & 0x40)
                if pid == fix_ts.PMT_PID and pusi:
                    if blk[b + 4] != 0 or blk[b + 5] != 0x02:
                        raise TsError("PMT の先頭が想定と違う")
                    blk[b + 5:b + PKT] = pmt_fill
                    n_pmt += 1
                elif pid == AUDIO_PID:
                    afc = (blk[b + 3] >> 4) & 3
                    if not afc & 1:
                        continue
                    o = b + 4 + ((1 + blk[b + 4]) if afc & 2 else 0)
                    if pusi:
                        if skip or hdr:
                            raise TsError("音声 PES の途中で次の PES が始まった (ADTS フレームの途中)")
                        if blk[o:o + 3] != b"\x00\x00\x01" or o + 9 >= b + PKT:
                            raise TsError("音声 PES の先頭が不正")
                        o += 9 + blk[o + 8]
                        in_pes = True
                    elif not in_pes:
                        continue
                    i, end = o, b + PKT
                    while i < end:
                        if skip:
                            k = min(skip, end - i)
                            skip -= k
                            i += k
                            continue
                        idx = len(hdr)
                        take = min(6 - idx, end - i)
                        for k in range(take):
                            v = blk[i + k]
                            if idx + k == 0 and v != 0xFF:
                                raise TsError("ADTS の同期が取れない")
                            if idx + k == 1:
                                if (v & 0xF0) != 0xF0:
                                    raise TsError("ADTS の同期が取れない")
                                blk[i + k] = v | 0x08                # ID = 1 (MPEG-2 AAC)
                                n_adts += 1
                            hdr.append(v)
                        i += take
                        if len(hdr) == 6:
                            fl = ((hdr[3] & 3) << 11) | (hdr[4] << 3) | (hdr[5] >> 5)
                            if fl < 7:
                                raise TsError("ADTS のフレーム長が不正")
                            skip = fl - 6
                            hdr.clear()
            g.write(blk)
            done += len(blk)
            if progress is not None:
                progress(done, total)
    if skip or hdr:
        raise TsError("最後の音声フレームが途中で終わっている")
    if not n_pmt:
        raise TsError("PMT が見つからない")
    return {"pmt": n_pmt, "adts": n_adts, "packets": total // PKT}


def main():
    if len(sys.argv) != 4:
        print("使い方: ts_stream.py <入力.ts> <出力.ts> <dr|mobile>")
        return 2
    r = process(sys.argv[1], sys.argv[2], sys.argv[3])
    print(f"{sys.argv[2]}: PMT {r['pmt']} 箇所、ADTS {r['adts']} フレーム、{r['packets']} パケット")
    return 0


if __name__ == "__main__":
    sys.exit(main())
