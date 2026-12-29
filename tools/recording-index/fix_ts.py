"""ffmpeg が作った TS の PMT を、実録画 (公式 FW 録画) と同じ構成に差し替える。
映像 PID 0x100 (識別記述子 component_tag 0x00)、音声 PID 0x110 (ADTS AAC、component_tag 0x10)、
プログラム情報の記述子は実録画のものをそのまま使う。パケットの数と位置は変えない。
使い方: fix_ts.py <入力.ts> <出力.ts> <dr|mobile>
"""
import sys

PMT_PID = 0x1F0
PROGRAM = 0xDE00
PROG_INFO = bytes.fromhex("c1018488040ffffdfc")          # 実録画の PMT のプログラム情報 (デジタルコピー制御ほか)
VIDEO_DESC = bytes.fromhex("520100" "c80147")            # stream identifier (tag 0x00) + 映像デコード制御
AUDIO_DESC = bytes.fromhex("520110")                     # stream identifier (tag 0x10)


def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def build_pmt(kind, pcr_pid=0x100, program=PROGRAM):
    vtype = 0x02 if kind == "dr" else 0x1B
    es = bytes([vtype]) + (0xE000 | 0x100).to_bytes(2, "big") + (0xF000 | len(VIDEO_DESC)).to_bytes(2, "big") + VIDEO_DESC
    es += bytes([0x0F]) + (0xE000 | 0x110).to_bytes(2, "big") + (0xF000 | len(AUDIO_DESC)).to_bytes(2, "big") + AUDIO_DESC
    body = program.to_bytes(2, "big") + bytes([0xC1, 0x00, 0x00]) + (0xE000 | pcr_pid).to_bytes(2, "big") \
        + (0xF000 | len(PROG_INFO)).to_bytes(2, "big") + PROG_INFO + es
    sec = bytes([0x02]) + (0xB000 | (len(body) + 4)).to_bytes(2, "big") + body
    return sec + crc32_mpeg(sec).to_bytes(4, "big")


def main(src, dst, kind):
    data = bytearray(open(src, "rb").read())
    assert len(data) % 188 == 0
    pmt = build_pmt(kind)
    assert len(pmt) <= 183
    patched = 0
    for i in range(0, len(data), 188):
        pid = ((data[i + 1] & 0x1F) << 8) | data[i + 2]
        if pid == PMT_PID and data[i + 1] & 0x40:
            assert data[i + 4] == 0 and data[i + 5] == 0x02       # pointer_field 0、PMT の先頭
            data[i + 5:i + 188] = pmt + b"\xff" * (183 - len(pmt))
            patched += 1
    assert patched, "PMT が見つからない"
    open(dst, "wb").write(data)
    print(f"{dst}: PMT {len(pmt)}B を {patched} 箇所差し替え")


if __name__ == "__main__":
    main(*sys.argv[1:4])
