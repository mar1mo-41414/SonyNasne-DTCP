"""nasne の録画のサムネイル (<録画>/0000/0001/002.dat と 0000/0003/004.dat) を、TS から作る。

形式は TorneMobileHomeBrew の thumbnail.dart (plan 97 / 99 / 220 / 228) の解析と、実録画 5 組の実測による (docs/62 §14)。
  002.dat = u32 個数 + 個数 × u32。値 = 0x03000000 | ((キーフレームの PTS >> 9) & 0xffffff)
            キーフレームは「先頭のキーフレームから k×15 秒以上の最初のもの」(k = 0 …)。個数 = 先頭〜最後のキーフレームの秒数 ÷ 15 の切り捨て + 1
  004.dat = 個数 × [32B ヘッダ (u32 k, u32 172800, 0 詰め) + 172800B のフレーム]
            フレーム = 360x240 YUV 4:2:2 を AES-128-CBC (公式アプリ共通の鍵、IV は 0) で暗号化。
            バイト並びは [U, Y右, V, Y左] (標準の UYVY とは輝度が対で入れ替わる)
DB の thumb_size = 002.dat + 004.dat のサイズの合計。

**鍵はこのリポジトリに入れない** (公式アプリ共通の定数)。次のどれかで渡す:
  - 関数の引数 ``key`` (16 バイト)
  - 環境変数 ``NASNE_THUMB_KEY`` (16 進 32 桁)、または ``NASNE_THUMB_KEY_FILE`` (16 進 32 桁を書いたファイル、
    または TorneMobileHomeBrew の thumbnail.dart)
  - 隣の ``../TorneMobileHomeBrew/lib/core/parsing/thumbnail.dart`` (あれば)
見つからなければ ``KeyNotFound``。サムネイルは無くても録画は再生できる (一覧にサムネイルが出ないだけ)。
"""
import os
import re
import struct
import subprocess

W, H = 360, 240
FRAME = W * H * 2
STEP = 15 * 90000
HERE = os.path.dirname(os.path.abspath(__file__))
DART_REL = os.path.join(HERE, "..", "..", "..", "TorneMobileHomeBrew", "lib", "core", "parsing", "thumbnail.dart")


class KeyNotFound(RuntimeError):
    """サムネイルの AES 鍵が見つからない。"""


def parse_key(text):
    """16 進 32 桁、または Dart のソース (``_thumbnailKey = [0x.., ...]``) から 16 バイトの鍵を取り出す。"""
    m = re.search(r"_thumbnailKey\s*=\s*\[(.*?)\];", text, re.S)
    if m:
        vals = re.findall(r"0x([0-9a-fA-F]{2})", m.group(1))
        key = bytes(int(x, 16) for x in vals)
    else:
        hexs = re.sub(r"\s+", "", text)
        if not re.fullmatch(r"[0-9a-fA-F]{32}", hexs):
            raise KeyNotFound("鍵の形式が違う (16 進 32 桁か、thumbnail.dart を指定してください)")
        key = bytes.fromhex(hexs)
    if len(key) != 16:
        raise KeyNotFound("鍵は 16 バイトのはず")
    return key


def find_key(hint=None):
    """鍵を探して返す。hint はファイルのパス (16 進のファイルか thumbnail.dart)。"""
    cands = []
    if hint:
        cands.append(("file", hint))
    if os.environ.get("NASNE_THUMB_KEY"):
        return parse_key(os.environ["NASNE_THUMB_KEY"])
    if os.environ.get("NASNE_THUMB_KEY_FILE"):
        cands.append(("file", os.environ["NASNE_THUMB_KEY_FILE"]))
    cands.append(("file", DART_REL))
    for _, p in cands:
        if p and os.path.isfile(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                return parse_key(f.read())
    raise KeyNotFound("サムネイルの鍵が見つからない (--thumb-key-file か NASNE_THUMB_KEY)")


def iframes(ts_path, want=None):
    """映像の I フレームを、表示順に 360x240 の標準 UYVY で順に返すジェネレーター (番号, フレーム)。

    want (番号の集合) を渡すと、その番号のフレームだけ中身を返し、他は None (メモリを使わない)。
    """
    p = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", ts_path, "-map", "0:v:0",
         "-vf", f"select='eq(pict_type,I)',scale={W}:{H}:flags=lanczos,format=uyvy422",
         "-fps_mode", "passthrough", "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
    try:
        i = 0
        while True:
            buf = p.stdout.read(FRAME)
            if not buf:
                break
            if len(buf) != FRAME:
                raise RuntimeError("ffmpeg の出力が途中で切れた")
            yield i, (buf if want is None or i in want else None)
            i += 1
    finally:
        p.stdout.close()
        p.wait()


def thumb_frames(ts_path, kf):
    """暗号化する前のサムネイル。戻り値: (002.dat, [フレーム (FRAME バイト、[U, Y右, V, Y左] の並び)], 個数)

    002.dat は鍵に依らない (そのまま書ける)。フレームは ``encrypt_thumbs`` で 004.dat にする。
    変換済みのセット (imp_set.py) は、鍵と個体に依らないこの形で持つ。
    kf: nasne_index.keyframes() の結果 [(パケット番号, PTS)]
    """
    pts0 = kf[0][1]
    n = int((kf[-1][1] - pts0) // STEP) + 1
    sel = [next(i for i, (_, p) in enumerate(kf) if p - pts0 >= k * STEP) for k in range(n)]
    got = {}
    count = 0
    for i, fr in iframes(ts_path, set(sel)):
        count += 1
        if fr is not None:
            got[i] = fr
    if count != len(kf):
        raise RuntimeError(f"I フレーム数 {count} とキーフレーム数 {len(kf)} が合わない")
    m = struct.pack(">I", n)
    frames = []
    for i in sel:
        m += struct.pack(">I", 0x03000000 | ((kf[i][1] >> 9) & 0xFFFFFF))
        f = bytearray(got[i])
        f[1::4], f[3::4] = f[3::4], f[1::4]                      # 標準の UYVY → [U, Y右, V, Y左]
        frames.append(bytes(f))
    return m, frames, n


def encrypt_thumbs(frames, key):
    """thumb_frames のフレーム (反復可) を 16 バイトの鍵で暗号化して、004.dat にする。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    body = bytearray()
    for k, f in enumerate(frames):
        if len(f) != FRAME:
            raise ValueError(f"サムネイルのフレームの大きさが違います ({len(f)} バイト)")
        enc = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
        body += struct.pack(">II", k, FRAME) + bytes(24) + enc.update(bytes(f)) + enc.finalize()
    return bytes(body)


def make_thumbs(ts_path, kf, key):
    """kf: nasne_index.keyframes() の結果 [(パケット番号, PTS)]、key: 16 バイト。戻り値: (002.dat, 004.dat, 個数)"""
    m, frames, n = thumb_frames(ts_path, kf)
    return m, encrypt_thumbs(frames, key), n
