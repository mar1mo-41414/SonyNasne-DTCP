"""ffmpeg が作った TS を、実録画 (公式 FW 録画) の TS の癖に寄せる。

**公式アプリで音を出すのに必要なのは --flip-adts だけ** (docs/62 §13.4)。--pcr-pid は、音が出るかどうかには関係しなかった。
ADTS の書き換えはパケットの数と位置を変えない。PCR の移動は PCR パケットを割り込ませ、null を捨てて長さを保つ。

--flip-adts : 音声 (PID 0x110) の ADTS ヘッダの ID ビットを 1 (MPEG-2 AAC) にする。実録画は全て ID=1。
              ffmpeg は MPEG-4 AAC (ID=0) で作る。ビット 1 つだけの差で、後続のデータは同じ。
--pcr-pid P : PCR を映像 PID から外し、専用の PID P に移す (実録画は 0x1FF)。
              SDT と null のパケットの場所に、約 30ms おきに PCR だけのパケットを置く。
              PMT の PCR_PID も P に書き換える (PMT は fix_ts.build_pmt で作り直す)。
使い方: mimic_ts.py <入力.ts> <出力.ts> <dr|mobile> [--flip-adts] [--pcr-pid 0x1ff]
"""
import bisect, sys, os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fix_ts

AUDIO_PID, VIDEO_PID, NULL_PID, SDT_PID = 0x110, 0x100, 0x1FFF, 0x11


def pid_of(buf, i):
    return ((buf[i * 188 + 1] & 0x1F) << 8) | buf[i * 188 + 2]


def payload_off(buf, i):
    b = i * 188
    afc = (buf[b + 3] >> 4) & 3
    if not afc & 1:
        return None
    return b + 4 + ((1 + buf[b + 4]) if afc & 2 else 0)


def flip_adts(buf, n):
    """各 PES の中の ADTS フレームを順にたどり、ID ビットを立てる。"""
    pes = None            # [(物理オフセット, 長さ), ...]
    flipped = 0

    def finish(segs):
        nonlocal flipped
        if not segs:
            return
        data = b"".join(bytes(buf[o:o + l]) for o, l in segs)
        cum = [0]
        for o, l in segs:
            cum.append(cum[-1] + l)

        def phys(k):
            j = bisect.bisect_right(cum, k) - 1
            return segs[j][0] + (k - cum[j])

        assert data[:3] == b"\x00\x00\x01", "音声 PES の先頭が不正"
        pos = 9 + data[8]
        while pos + 7 <= len(data):
            assert data[pos] == 0xFF and (data[pos + 1] & 0xF0) == 0xF0, f"ADTS 同期が取れない (PES 内 {pos})"
            fl = ((data[pos + 3] & 3) << 11) | (data[pos + 4] << 3) | (data[pos + 5] >> 5)
            assert fl >= 7
            if pos + fl > len(data):
                break
            p = phys(pos + 1)
            buf[p] |= 0x08                                    # ID=1
            flipped += 1
            pos += fl
        assert pos == len(data) or pos + 7 > len(data), "PES の終わりが ADTS フレームの境界に合わない"

    for i in range(n):
        if pid_of(buf, i) != AUDIO_PID:
            continue
        o = payload_off(buf, i)
        if o is None:
            continue
        if buf[i * 188 + 1] & 0x40:
            finish(pes)
            pes = []
        if pes is not None:
            pes.append((o, i * 188 + 188 - o))
    finish(pes)
    return flipped


def move_pcr(buf, n, kind, pcr_pid):
    # 1) 映像 PID の PCR を集めて消す (AF の PCR 6 バイトを 0xFF の詰め物にする)
    pcrs = []
    for i in range(n):
        if pid_of(buf, i) != VIDEO_PID:
            continue
        b = i * 188
        if (buf[b + 3] >> 4) & 2 and buf[b + 4] >= 7 and buf[b + 5] & 0x10:
            v = (buf[b + 6] << 25) | (buf[b + 7] << 17) | (buf[b + 8] << 9) | (buf[b + 9] << 1) | (buf[b + 10] >> 7)
            ext = ((buf[b + 10] & 1) << 8) | buf[b + 11]
            pcrs.append((i, v * 300 + ext))
            buf[b + 5] &= ~0x10
            buf[b + 6:b + 12] = b"\xff" * 6
    assert len(pcrs) > 10
    (i0, c0), (i1, c1) = pcrs[0], pcrs[-1]
    rate = (c1 - c0) / (i1 - i0)                  # 27MHz / パケット (CBR)
    # CBR であること: 全ての PCR が直線に乗る (±1 パケット相当)
    worst = max(abs(c - (c0 + (i - i0) * rate)) for i, c in pcrs)
    assert worst < rate * 1.5, f"PCR が CBR の直線に乗らない (最大ずれ {worst / rate:.2f} パケット)"
    # 2) SDT は不要 (実録画に無い) なので null にする
    NULL = b"\x47\x1f\xff\x10" + b"\xff" * 184
    for i in range(n):
        if pid_of(buf, i) == SDT_PID:
            buf[i * 188:(i + 1) * 188] = NULL
    # 3) 先頭から順に出力する。約 30ms ごとに PCR だけのパケットを置く。
    #    null (SDT を null にしたものを含む) の場所なら、そこを PCR パケットに置き換える。
    #    null 以外の場所なら、PCR パケットを割り込ませ、次に出てくる null を 1 つ捨てて時間のずれを戻す。
    step = 0.030 * 27_000_000 / rate
    out = bytearray()
    j = 0
    next_due = 0.0
    debt = 0
    placed = 0
    max_debt = 0
    NULLP = b"\x47\x1f\xff"

    def pcr_packet(idx, first):
        pcr = int(round(c0 + (idx - i0) * rate))
        base, ext = divmod(pcr, 300)
        base &= (1 << 33) - 1
        pk = bytearray(188)
        pk[0:4] = bytes([0x47, pcr_pid >> 8, pcr_pid & 0xFF, 0x20])
        pk[4] = 183
        pk[5] = 0x90 if first else 0x10                  # 先頭だけ不連続指示 (実録画と同じ)
        pk[6:12] = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                          ((base & 1) << 7) | 0x7E | (ext >> 8), ext & 0xFF])
        pk[12:] = b"\xff" * 176
        return bytes(pk)

    for i in range(n):
        pk = bytes(buf[i * 188:(i + 1) * 188])
        is_null = pk[:3] == NULLP
        due = j >= next_due
        if is_null and due:
            out += pcr_packet(j, placed == 0); placed += 1; next_due = j + step; j += 1
        elif is_null and debt > 0:
            debt -= 1                                    # 捨てる
        elif is_null:
            out += pk; j += 1
        else:
            if due:
                out += pcr_packet(j, placed == 0); placed += 1; next_due = j + step; j += 1
                debt += 1; max_debt = max(max_debt, debt)
            out += pk; j += 1
    assert debt == 0 or debt < 50
    buf[:] = out
    n2 = len(buf) // 188
    # 4) PMT の PCR_PID
    pmt = fix_ts.build_pmt(kind, pcr_pid=pcr_pid)
    patched = 0
    for i in range(n2):
        if pid_of(buf, i) == fix_ts.PMT_PID and buf[i * 188 + 1] & 0x40:
            assert buf[i * 188 + 4] == 0 and buf[i * 188 + 5] == 0x02
            buf[i * 188 + 5:(i + 1) * 188] = pmt + b"\xff" * (183 - len(pmt))
            patched += 1
    return len(pcrs), placed, patched, step, max_debt, n, n2


def main():
    a = [x for x in sys.argv[1:] if not x.startswith("--")]
    src, dst, kind = a[0], a[1], a[2]
    buf = bytearray(open(src, "rb").read())
    assert len(buf) % 188 == 0
    n = len(buf) // 188
    msg = []
    if "--flip-adts" in sys.argv:
        msg.append(f"ADTS ID=1: {flip_adts(buf, n)} フレーム")
    if "--pcr-pid" in sys.argv:
        pp = int(sys.argv[sys.argv.index("--pcr-pid") + 1], 0)
        old, new, pm, step, md, n0, n1 = move_pcr(buf, n, kind, pp)
        msg.append(f"PCR: 映像から {old} 個を外し、PID {pp:#x} に {new} 個 (約 {step:.1f} パケットおき、割り込みの最大 {md})、PMT {pm} 箇所を更新、{n0}→{n1} パケット")
    open(dst, "wb").write(buf)
    print(dst + ": " + " / ".join(msg))


if __name__ == "__main__":
    main()
