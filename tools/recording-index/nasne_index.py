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


def index_size(files):
    """st_i_size に使う値: 0001/ の全ファイルの合計 + 1296 (「999」ファイル)。"""
    return sum(len(v) for v in files.values()) + 1296
