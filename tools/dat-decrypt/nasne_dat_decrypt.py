#!/usr/bin/env python3
"""nasne の録画本体 (.dat) を PC だけで復号する。

公式 FW が HDD に保存した録画 (``<録画>/0001/0000/000.dat`` など) を、本体の DTCP 機器 ID (5 バイト。
本体裏面の ``DTCP`` ラベルの値) から導いた鍵で AES-128-CBC 復号し、TS にして書き出す。
仕組みは docs/58_dat_key_derivation_and_pc_decrypt.md にある。

使い方:
    python nasne_dat_decrypt.py --dtcp-id 0123456789 000.dat [001.dat ...] -o out.ts

- 複数ファイルを渡すと、その順に 1 本の TS へ連結する (本体は約 2GiB ごとに 000.dat, 001.dat ... へ分割される)。
- ファイルごとの鍵バイト (fb) は、先頭 3 パケットの TS 同期バイトから自動で判別する。
- 既定では 192 バイト単位 (4 バイトのタイムスタンプ + 188 バイト TS) の先頭 4 バイトを外して 188 バイト TS にする。
  ``--keep-timestamp`` でタイムスタンプ付き (192 バイト単位) のまま出す。
"""
import argparse
import hashlib
import sys

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    CRYPTO_ERROR = None
except ImportError:  # pragma: no cover
    Cipher = algorithms = modes = None
    CRYPTO_ERROR = "cryptography が必要です: python -m pip install cryptography (venv の中で)"


class Cancelled(Exception):
    """復号の途中で、呼び出し側から中止が要求された。"""


def require_crypto() -> None:
    """cryptography が無ければ RuntimeError (CLI は終了、GUI はダイアログにする)。"""
    if CRYPTO_ERROR:
        raise RuntimeError(CRYPTO_ERROR)

# 鍵導出の定数 (アルゴリズム定数であり、個体の値ではない)
_XOR_TABLE = bytes.fromhex("71f297a543b1d9cc4f02b4fd1966c23d")   # 機器 ID に XOR する表
_POS_TABLE = bytes.fromhex("02030e070f08060c0d01040900050b0a")   # 導出後に機器 ID を書き戻す位置の表

SEGMENT = 0x4FDD00        # 鍵を切り替える単位 (各ファイルの先頭からのバイト数)
PKT = 192                 # 4 バイトのタイムスタンプ + 188 バイトの TS
CHUNK = 16 * 1024 * 1024  # 16 の倍数であること


def base_key(dtcp_id: bytes) -> bytes:
    """機器 ID (5 バイト) から録画鍵のベース (16 バイト) を作る。バイト 10 だけ区間ごとに差し替える。"""
    if len(dtcp_id) != 5:
        raise ValueError("DTCP 機器 ID は 5 バイト (16 進 10 桁) です")
    x = bytes(a ^ b for a, b in zip(dtcp_id, _XOR_TABLE))
    g = bytearray(hashlib.md5(x).digest())
    for i, b in enumerate(dtcp_id):
        g[_POS_TABLE[i]] = b
    return bytes(g)


def segment_key(base: bytes, fb: int, seg: int) -> bytes:
    k = bytearray(base)
    k[10] = (fb + seg) & 0xFF
    return bytes(k)


def path_fb(path: str) -> int:
    """本体が見ているパス文字列 (例 ``/disk0/00000015/00/08/0002/0000/000.dat``) の MD5 の末尾バイト。"""
    return hashlib.md5(path.encode()).digest()[15]


def _cbc_dec(key: bytes, iv: bytes, data: bytes) -> bytes:
    return Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor().update(data)


def detect_fb(base: bytes, head: bytes) -> int:
    """ファイル先頭の 3 パケットが TS 同期 (各 192 バイトの +4 が 0x47) になる fb を探す。"""
    n = 3
    if len(head) < PKT * n:
        raise ValueError("先頭が短すぎて fb を判別できません")
    found = [fb for fb in range(256)
             if all(_cbc_dec(segment_key(base, fb, 0), bytes(16), head[:PKT * n])[i * PKT + 4] == 0x47
                    for i in range(n))]
    if not found:
        raise ValueError("どの fb でも TS 同期にならない (機器 ID が違う / 別の個体の録画 / 別形式)")
    if len(found) > 1:
        raise ValueError("fb が一意に決まりません")
    return found[0]


def decrypt_file(path, out, base, fb=None, strip_ts=True, progress=None, cancel=None):
    """1 ファイルを復号して out へ書く。戻り値は (使った fb, パケット数, 同期したパケット数, 端数バイト数)。

    progress: 16MiB ごとに ``progress(このファイルの処理済みバイト数)`` を呼ぶ。
    cancel:   ``is_set()`` が真になったら ``Cancelled`` を投げて止める (threading.Event を渡せる)。
    """
    require_crypto()
    pkts = sync = 0
    with open(path, "rb") as f:
        if fb is None:
            fb = detect_fb(base, f.read(PKT * 3))
            f.seek(0)
        pos = 0
        iv = bytes(16)
        carry = b""
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            seg = pos // SEGMENT
            raw = f.read(min(CHUNK, (seg + 1) * SEGMENT - pos))
            if not raw:
                break
            if pos % SEGMENT == 0:
                iv = bytes(16)                       # 区間の先頭は IV = 0
            usable = len(raw) // 16 * 16
            dec = _cbc_dec(segment_key(base, fb, seg), iv, raw[:usable]) if usable else b""
            if usable:
                iv = raw[usable - 16:usable]         # 次のチャンクへ続く CBC の IV
            buf = carry + dec + raw[usable:]
            n = len(buf) // PKT
            pkts += n
            sync += buf[4:n * PKT:PKT].count(0x47)
            out.write(b"".join(buf[i * PKT + 4:(i + 1) * PKT] for i in range(n)) if strip_ts else buf[:n * PKT])
            carry = buf[n * PKT:]
            pos += len(raw)
            if progress is not None:
                progress(pos)
    return fb, pkts, sync, len(carry)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dtcp-id", required=True, help="本体の DTCP 機器 ID (16 進 10 桁)")
    ap.add_argument("-o", "--output", required=True, help="出力ファイル (TS)")
    ap.add_argument("--keep-timestamp", action="store_true", help="192 バイト単位 (タイムスタンプ付き) のまま出す")
    ap.add_argument("--fb", type=lambda s: int(s, 0), help="先頭ファイルの fb を手で指定 (通常は自動判別)")
    ap.add_argument("files", nargs="+", help="000.dat, 001.dat ... (この順に連結)")
    a = ap.parse_args()

    try:
        require_crypto()
    except RuntimeError as e:
        sys.exit(str(e))
    base = base_key(bytes.fromhex(a.dtcp_id))
    tp = ts = 0
    with open(a.output, "wb") as out:
        for i, path in enumerate(a.files):
            fb, p, s, rest = decrypt_file(path, out, base, a.fb if i == 0 else None, not a.keep_timestamp)
            print(f"{path}: fb=0x{fb:02x}  {p} パケット中 {s} が TS 同期 (端数 {rest} バイト)", file=sys.stderr)
            tp += p
            ts += s
    if tp == 0 or ts * 100 < tp * 99:
        print("警告: 同期しないパケットが 1% を超えています。機器 ID か入力を確認してください", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
