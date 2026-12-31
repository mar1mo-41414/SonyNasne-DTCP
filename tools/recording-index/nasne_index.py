"""nasne の録画の索引ファイル (<録画>/<画質>/0001/ の下) を、TS から作る。

実録画 (公式 FW が作ったもの) の実測から読み取った形式を再現する。形式と検証は docs/62 §12。
モバイル 1 組は 8 ファイル全バイト一致、DR 1 組は最後のキーフレームを除けば全バイト一致。
  000_2.dat = PMT セクション (table_id 0x02 から CRC32 まで) を 4 の倍数に 0 詰め
  000_1.dat = 00000001 00000000 00000002 00000014 <len(PMT)<<16>   (20B)
  000.dat   = 000_1 + 000_2                                          → API の PMTMapGet
  001_5_0   = キーフレームごとに u32: (((PTS>>9) & 0x7ff) << 17) | (最初の TS パケット番号 & 0x1ffff)
  001_4_0   = 粗い表。ペアの列 [(j<<14 | ctr14), パケット番号]。j = 細かい表の添字、ctr14 = PTS>>19。
              先頭は j=0。以降は PTS>>19 が進むごと、およびパケット番号が 2^17 の境界を越えるごとの最初のキーフレーム。
  001_3     = 00010100 | len(001_4_0)/2 | len(001_5_0)/4<<16 | 00100000
  001.dat   = 001_3 + u32(len(001_4_0)+4) + 001_4_0 + 001_5_0         → API の SEMapDataGet
  005.dat   = [画質, 1, PTS/2, 0, 最初のキーフレームのパケット番号, 画質の定数...]
すべてビッグエンディアン。パケット番号は 188B の TS パケット単位 (録画本体の 192B 形式でも同じ番号)。
DR では実録画が最後のキーフレームを索引に含めなかった (含める条件は未解明)。ここでは含める。

公式アプリ (torne mobile) は、モバイル画質の索引の「後ろから 2 番目のキーフレームの時刻」を総時間にして、そこまでしか再生しない
(本物の録画でも約 2 秒短い。docs/62 §15.11)。extend_tail() は、モバイルの索引の末尾に、位置が 1 つずつ増える 2 個の終端の目印を足して、
総時間を実際の終わりまで延ばす (映像は変えない)。
"""
import struct, subprocess

PKT = 188

# 画質ごとの定数 (実録画で全件共通だった値)
CONST_DR = (0x05A00438, 0x01040003, 0x05A00438)                    # 1440x1080 MPEG-2
CONST_MOBILE = (0x002C001D, 0x00000105, 0x00000FA4, 0x0003A980)    # H.264 Main 720x480 29.97p


def keyframes(ts_path):
    """映像のキーフレームごとの (パケット番号, PTS[90kHz]) を返す。188B の TS を渡す。"""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts,flags,pos",
         "-of", "csv=p=0", ts_path], check=True, capture_output=True, text=True).stdout
    rows = []
    for line in out.split():
        pts, pos, flags = line.split(",")[:3]
        if "K" in flags and pts != "N/A":
            assert int(pos) % PKT == 0
            rows.append((int(pos) // PKT, int(pts)))
    assert rows, "キーフレームが無い"
    return rows


def pmt_section(ts_path):
    """TS の最初の PMT セクション (table_id 0x02 から CRC32 まで) を返す。"""
    with open(ts_path, "rb") as f:
        data = f.read(PKT * 4000)
    pmt_pid = None
    for i in range(0, len(data) - PKT, PKT):
        p = data[i:i + PKT]
        pid = ((p[1] & 0x1F) << 8) | p[2]
        if pid == 0 and (p[1] & 0x40):                    # PAT
            sec = p[5 + p[4]:]
            n = ((sec[1] & 0x0F) << 8) | sec[2]
            body = sec[8:3 + n - 4]
            for j in range(0, len(body), 4):
                if (body[j] << 8 | body[j + 1]) != 0:
                    pmt_pid = ((body[j + 2] & 0x1F) << 8) | body[j + 3]
                    break
            break
    assert pmt_pid is not None, "PAT が見つからない"
    for i in range(0, len(data) - PKT, PKT):
        p = data[i:i + PKT]
        pid = ((p[1] & 0x1F) << 8) | p[2]
        if pid == pmt_pid and (p[1] & 0x40):
            sec = p[5 + p[4]:]
            assert sec[0] == 0x02
            n = ((sec[1] & 0x0F) << 8) | sec[2]
            assert 3 + n <= len(sec), "PMT が 1 パケットに収まらない"
            return bytes(sec[:3 + n])
    raise AssertionError("PMT が見つからない")


def build_tables(kf, pmt, kind):
    """kf: [(パケット番号, PTS)], pmt: PMT セクション, kind: 'dr' | 'mobile'。{ファイル名: bytes} を返す。"""
    first_idx, first_pts = kf[0]

    pad = (-len(pmt)) % 4
    f000_2 = pmt + b"\0" * pad
    f000_1 = struct.pack(">IIIII", 1, 0, 2, 0x14, len(pmt) << 16)

    # 細かい表: ビット 17〜27 に時刻 (PTS>>9 の下位 11 ビット)、ビット 0〜16 にパケット番号の下位 17 ビット
    f5 = b"".join(struct.pack(">I", (((pts >> 9) & 0x7FF) << 17) | (idx & 0x1FFFF)) for idx, pts in kf)

    # 粗い表: (細かい表の添字 j << 14 | ctr14) と、その位置の完全なパケット番号 (32 ビット)。先頭は j=0。
    # 行を足す条件: (1) PTS>>19 が前の行より進んだ最初のキーフレーム、(2) パケット番号が 2^17 の境界を最初に越えたキーフレーム
    # (位置の上位ビットを FW が復元するための足場)
    w = [(first_pts >> 19) & 0x3FFF, first_idx]
    c = (first_pts >> 19) + 1
    next_epoch = ((first_idx >> 17) + 1) << 17
    for j, (idx, pts) in enumerate(kf):
        if j == 0:
            continue
        if (pts >> 19) >= c or idx >= next_epoch:
            w += [(j << 14) | ((pts >> 19) & 0x3FFF), idx]
            c = (pts >> 19) + 1
            next_epoch = ((idx >> 17) + 1) << 17
    f4 = b"".join(struct.pack(">I", x) for x in w)

    f001_3 = struct.pack(">IIII", 0x00010100, len(f4) // 2, (len(f5) // 4) << 16, 0x00100000)
    f001 = f001_3 + struct.pack(">I", len(f4) + 4) + f4 + f5

    const = CONST_MOBILE if kind == "mobile" else CONST_DR
    head = [1 if kind == "mobile" else 0, 1, (first_pts >> 1) & 0xFFFFFFFF, 0, first_idx]
    f005 = struct.pack(">" + "I" * (len(head) + len(const)), *head, *const)

    files = {"000.dat": f000_1 + f000_2, "000_1.dat": f000_1, "000_2.dat": f000_2, "001.dat": f001,
             "001_3.dat": f001_3, "001_4_0.dat": f4, "001_5_0.dat": f5, "005.dat": f005}
    return files


def make_index(ts_path, kind):
    """188B の TS から索引ファイル一式を作る。戻り値: ({ファイル名: bytes}, 情報)。"""
    kf = keyframes(ts_path)
    files = build_tables(kf, pmt_section(ts_path), kind)
    return files, dict(keyframes=len(kf))


TABLE_FILES = ("001.dat", "001_3.dat", "001_4_0.dat", "001_5_0.dat")      # キーフレームの表から作り直すファイル
TAIL_MARGIN = 0.12                 # 終端の目印 1 個目を、実際の終わりからどれだけ後ろに置くか (秒)
TAIL_STEP = 1.5                    # 終端の目印 2 個目は、1 個目からこれだけ後ろ (秒。モバイルのキーフレーム間隔)


def decode_keyframes(files):
    """索引 (001_4_0・001_5_0) から [(パケット番号, PTS)] を復元する。PTS の下位 9 ビットは索引に無いので 0 になる。

    build_tables が使うのは PTS の上位だけなので、decode_keyframes → build_tables で、表のファイルは元と同じバイト列に戻る。
    """
    f4, f5 = files["001_4_0.dat"], files["001_5_0.dat"]
    rows = [(struct.unpack(">I", f4[i:i + 4])[0], struct.unpack(">I", f4[i + 4:i + 8])[0]) for i in range(0, len(f4), 8)]
    kf, v, r = [], 0, 0
    for j in range(len(f5) // 4):
        w = struct.unpack(">I", f5[j * 4:j * 4 + 4])[0]
        while r + 1 < len(rows) and (rows[r + 1][0] >> 14) <= j:
            r += 1
        pkt = (rows[r][1] & 0xFFFE0000) | (w & 0x1FFFF)
        if j == 0:
            v = ((rows[0][0] & 0x3FFF) << 10) | (w >> 17)           # PTS>>9 (粗い表の PTS>>19 と、細かい表の 11 ビットは 1 ビット重なる)
        else:
            base = v - (v & 0x7FF) + (w >> 17)
            v = base + 0x800 if base < v else base
        kf.append((pkt, v << 9))
    return kf


def _has_tail(kf):
    return len(kf) >= 3 and kf[-1][0] - kf[-2][0] == 1                      # 本物のキーフレームは 1 パケットでは終わらない = すでに足してある


def has_tail(files):
    """索引に、extend_tail() の終端の目印がすでにあるか。"""
    return _has_tail(decode_keyframes(files))


def extend_tail(files, kind, total_packets, end_sec):
    """索引の末尾に、位置が増えていく 2 個の終端の目印 (実際の終わりより後の時刻のキーフレーム) を足す。映像・DB は変えない。

    公式アプリは、総時間を「後ろから 2 番目のキーフレームの時刻」にする (5 本の実測と、索引を短くした実験で確認)。
    そのため 2 個足し、1 個目を実際の終わり (end_sec、最初のキーフレームからの秒) の少し後ろにする。
    位置は最後の本物のキーフレームの +1、+2 パケット。位置が重なる足し方は、公式アプリが再生の開始直後にエラーにした。
    本体は、DMS の長さ (DB) より後ろの時刻のシークを断るので、目印の位置に飛ぶことは無い。

    files: 作った索引 {名前: bytes} (kind = "mobile" を想定)。total_packets: 本体の TS パケット数 (188B 単位)。
    戻り値: (索引, 足したか)。表を作り直しても元と一致しない・足す余地が無い・すでに足してあるときは、元の索引をそのまま返す (False)。
    """
    pmt_len = struct.unpack(">I", files["000_1.dat"][16:20])[0] >> 16
    pmt = files["000_2.dat"][:pmt_len]
    kf = decode_keyframes(files)
    again = build_tables(kf, pmt, kind)
    if any(again[n] != files[n] for n in TABLE_FILES):
        return files, False
    if _has_tail(kf):
        return files, False
    pts0, (last_pkt, last_pts) = kf[0][1], kf[-1]
    e1 = max(pts0 + int(round((end_sec + TAIL_MARGIN) * 90000)), last_pts + int(round(TAIL_MARGIN * 90000)))
    e2 = e1 + int(round(TAIL_STEP * 90000))
    if last_pkt + 2 >= total_packets or e1 - last_pts >= 0x7FF * 512 // 2:              # 位置を足す余地が無い / 時刻の差が細かい表に収まらない
        return files, False
    out = dict(files)
    out.update({n: build_tables(kf + [(last_pkt + 1, e1), (last_pkt + 2, e2)], pmt, kind)[n] for n in TABLE_FILES})
    return out, True


def index_size(files):
    """st_i_size に使う値: 0001/ の全ファイルの合計 + 1296 (「999」ファイル)。"""
    return sum(len(v) for v in files.values()) + 1296
