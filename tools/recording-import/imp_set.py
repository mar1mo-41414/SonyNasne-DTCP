"""変換済みのセット (zip) の読み書き。

セット = 動画 1 本ぶんの、nasne の録画にする前の変換結果。個体 (DTCP 機器 ID・録画 DB) に依らないものだけを入れるので、
暗号化はしない。取り込むときに、送り先の nasne に合わせて暗号化して送る (imp_run.py)。

  nasne-set.json        番組情報・元動画の情報・各画質の muxrate とパケット数・サムネイルの個数 (JSON)
  dr/video.ts           DR 画質の 188 バイト TS (平文。zip では圧縮せずに格納)
  dr/index/<名前>        DR 画質の索引ファイル (nasne_index が作る 0001/ の中身)
  mobile/video.ts       モバイル画質の 188 バイト TS
  mobile/index/<名前>    モバイル画質の索引ファイル
  thumb/002.dat         サムネイルの索引 (鍵に依らない)
  thumb/frames.bin      サムネイルのフレーム (暗号化前、360x240 の 1 枚 172800 バイトを個数分)。無いこともある

サムネイルの暗号化に使う鍵 (公式アプリ共通) はセットに入れない。取り込み時に鍵があればサムネイルを付ける。
zip は他人から受け取ったものも読むので、読むときは中身の名前・大きさを検査し、決まった名前の項目だけを読む。
"""
import dataclasses
import datetime
import json
import os
import re
import time
import zipfile
import zlib
from dataclasses import dataclass

import imp_db
import imp_media
import nasne_thumb as nt
from imp_target import Cancelled

FORMAT = "nasne-recording-set"
VERSION = 1
MANIFEST = "nasne-set.json"
TS_NAME = {"dr": "dr/video.ts", "mobile": "mobile/video.ts"}
INDEX_DIR = {"dr": "dr/index/", "mobile": "mobile/index/"}
THUMB_INDEX = "thumb/002.dat"
THUMB_FRAMES = "thumb/frames.bin"
KINDS = ("dr", "mobile")
CHUNK = 1 << 22
MAX_MANIFEST = 1 << 20                 # 番組情報は小さい。これを超える manifest は読まない
MAX_INDEX_FILE = 64 << 20
MUX_MIN = 500_000
_NAME = re.compile(r"[0-9A-Za-z_]+(\.[0-9A-Za-z_]+)?")
_BAD_FILE = re.compile('[\\\\/:*?"<>|\x00-\x1f\x7f\ue000-\uf8ff]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class SetError(Exception):
    """セットを読めない・書けない。メッセージは利用者にそのまま見せてよい。"""


@dataclass
class SetInfo:
    """読み込んだセットの内容 (manifest)。本体 (TS など) は含まない。"""
    path: str
    program: imp_db.Program
    info: imp_media.SourceInfo
    dr: dict                           # {"mux", "packets", "index": [名前]}
    mobile: dict
    thumb: dict = None                 # {"count": 個数}。無ければ None
    created: str = ""

    def quality(self, kind):
        return self.dr if kind == "dr" else self.mobile

    def ts_size(self, kind):
        return self.quality(kind)["packets"] * 188

    def body_size(self):
        """nasne に置いたときの本体 (192 バイトのパケット) の大きさの合計。"""
        return sum(q["packets"] * 192 for q in (self.dr, self.mobile))


# --------------------------------------------------------------------------- ファイル名

def safe_name(title):
    """番組名からファイル名 (拡張子なし) を作る。OS で使えない文字は _ にする。"""
    s = _BAD_FILE.sub("_", title or "").strip(" .")[:80].strip(" .")
    if s.split(".")[0].upper() in _RESERVED:
        s = "_" + s
    return s or "nasne-set"


def unique_path(directory, filename):
    """directory/filename。あれば「名前 (2).zip」のように番号を付けて、まだ無い名前にする。"""
    base, ext = os.path.splitext(filename)
    n = 1
    while True:
        name = filename if n == 1 else f"{base} ({n}){ext}"
        p = os.path.join(directory, name)
        if not os.path.exists(p) and not os.path.exists(p + ".part"):
            return p
        n += 1


def estimate(duration, dr_mux):
    """セット 1 本の zip の大きさの見積もり (バイト)。TS が大半で、サムネイルは圧縮されるので多めに見ておく。"""
    ts = (dr_mux + imp_media.MUX_MOBILE) / 8 * duration
    return int(ts * 1.01 + (duration / 15 + 1) * nt.FRAME + (64 << 20))


def is_set_path(path):
    return str(path).lower().endswith(".zip")


# --------------------------------------------------------------------------- manifest

def program_to_dict(p):
    return dict(title=p.title, short=p.short, details=[list(d) for d in p.details], genres=[list(g) for g in p.genres],
                channel=p.channel, start=int(p.start), wide=bool(p.wide),
                station=dataclasses.asdict(p.station) if p.station is not None else None)


def program_from_dict(d):
    try:
        st = d.get("station")
        station = imp_db.Station(int(st["nw_id"]), int(st["ts_id"]), int(st["svc_id"]), int(st["ch_no"]), int(st["one_touch"]),
                                 str(st.get("name", ""))) if st else None
        p = imp_db.Program(title=str(d["title"]), short=str(d.get("short", "")),
                           details=[(str(a), str(b)) for a, b in d.get("details", [])],
                           genres=[(str(a), str(b)) for a, b in d.get("genres", [["f", "f"]])],
                           channel=str(d.get("channel", "PC取り込み")), start=int(d.get("start", 0)), wide=bool(d.get("wide", True)),
                           station=station)
        return imp_db.validate(p)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise SetError(f"セットの番組情報が正しくありません: {e}")


def _manifest(program, info, qualities, thumb):
    return dict(format=FORMAT, version=VERSION, created=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                program=program_to_dict(program),
                source=dict(duration=info.duration, width=info.width, height=info.height, sar=list(info.sar),
                            has_audio=bool(info.has_audio), mtime=int(info.mtime)),
                dr=qualities["dr"], mobile=qualities["mobile"], thumb=thumb)


def _need(ok, msg):
    if not ok:
        raise SetError(msg)


def _int(d, key, lo, hi, what):
    v = d.get(key) if isinstance(d, dict) else None
    _need(isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi, f"セットの {what} が正しくありません")
    return v


def _parse(zf, path):
    """zip の中身を検査して SetInfo にする。他人が作った zip でも安全に読めるよう、名前と大きさを全部確かめる。"""
    names = {zi.filename: zi for zi in zf.infolist()}
    _need(MANIFEST in names, f"nasne の変換済みセットではありません ({MANIFEST} がありません)")
    _need(names[MANIFEST].file_size <= MAX_MANIFEST, f"{MANIFEST} が大きすぎます")
    try:
        m = json.loads(zf.read(MANIFEST).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise SetError(f"{MANIFEST} を読めません: {e}")
    _need(isinstance(m, dict) and m.get("format") == FORMAT, "nasne の変換済みセットではありません")
    _need(isinstance(m.get("version"), int) and m["version"] >= 1, "セットの版が正しくありません")
    _need(m["version"] <= VERSION, f"新しい形式のセットです (版 {m['version']})。このツールを更新してください")
    program = program_from_dict(m.get("program") or {})
    s = m.get("source")
    _need(isinstance(s, dict), "セットに元動画の情報がありません")
    sar = s.get("sar")
    _need(isinstance(sar, list) and len(sar) == 2 and all(isinstance(x, int) and x > 0 for x in sar), "セットの画素の縦横比が正しくありません")
    dur = s.get("duration")
    _need(isinstance(dur, (int, float)) and not isinstance(dur, bool) and 1 <= dur <= 10 ** 6, "セットの動画の長さが正しくありません")
    info = imp_media.SourceInfo(path, float(dur), _int(s, "width", 2, 16384, "映像の幅"), _int(s, "height", 2, 16384, "映像の高さ"),
                                (sar[0], sar[1]), bool(s.get("has_audio")), _int(s, "mtime", 0, 4102444800, "元動画の日時"), program.title)
    qs = {}
    for kind in KINDS:
        q = m.get(kind)
        _need(isinstance(q, dict), f"セットに {kind} 画質がありません")
        mux = _int(q, "mux", MUX_MIN, imp_media.MUX_DR_MAX, f"{kind} 画質の muxrate")
        packets = _int(q, "packets", 1, imp_media.body_limit() // 192, f"{kind} 画質のパケット数")
        zi = names.get(TS_NAME[kind])
        _need(zi is not None, f"セットに {TS_NAME[kind]} がありません")
        _need(zi.file_size == packets * 188, f"{TS_NAME[kind]} の大きさが、パケット数と合いません")
        idx = q.get("index")
        _need(isinstance(idx, list) and idx, f"セットに {kind} 画質の索引がありません")
        for n in idx:
            _need(isinstance(n, str) and _NAME.fullmatch(n), "セットの索引ファイルの名前が正しくありません")
            zi = names.get(INDEX_DIR[kind] + n)
            _need(zi is not None and zi.file_size <= MAX_INDEX_FILE, f"セットに索引 {INDEX_DIR[kind] + n} がありません")
        qs[kind] = dict(mux=mux, packets=packets, index=list(idx))
    thumb = m.get("thumb")
    if thumb is not None:
        n = _int(thumb, "count", 1, 100_000, "サムネイルの個数")
        _need(THUMB_INDEX in names and names[THUMB_INDEX].file_size == 4 + 4 * n, "セットのサムネイルの索引が正しくありません")
        _need(THUMB_FRAMES in names and names[THUMB_FRAMES].file_size == n * nt.FRAME, "セットのサムネイルの画像が正しくありません")
        thumb = dict(count=n)
    return SetInfo(path, program, info, qs["dr"], qs["mobile"], thumb, str(m.get("created", "")))


class SetFile:
    """セット (zip) を開く。``with open_set(path) as s:`` で使う。中身は必要な分だけ読む。"""

    def __init__(self, path):
        try:
            self.zf = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, zlib.error) as e:
            raise SetError(f"zip として読めません: {os.path.basename(path)} ({e})")
        except OSError as e:
            raise SetError(f"開けません: {path} ({e.strerror or e})")
        try:
            self.info = _parse(self.zf, path)
        except BaseException:
            self.zf.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.zf.close()

    def close(self):
        self.zf.close()

    def extract_ts(self, kind, dest, progress=None, cancel=None):
        """188 バイトの TS を dest に取り出す。zip の CRC は、読み終えたときに確かめられる。"""
        zi = self.zf.getinfo(TS_NAME[kind])
        done = 0
        try:
            with self.zf.open(zi) as src, open(dest, "wb") as out:
                while True:
                    if cancel is not None and cancel():
                        raise Cancelled("中止しました")
                    b = src.read(CHUNK)
                    if not b:
                        break
                    out.write(b)
                    done += len(b)
                    if progress:
                        progress(done / max(1, zi.file_size))
        except (zipfile.BadZipFile, zlib.error) as e:
            raise SetError(f"セットが壊れています ({TS_NAME[kind]}: {e})")
        if done != zi.file_size:
            raise SetError(f"セットが壊れています ({TS_NAME[kind]} の大きさが違います)")

    def index_files(self, kind):
        """{名前: bytes}。nasne の <録画>/<画質>/0001/ に置くファイル。"""
        try:
            return {n: self.zf.read(INDEX_DIR[kind] + n) for n in self.info.quality(kind)["index"]}
        except (zipfile.BadZipFile, zlib.error) as e:
            raise SetError(f"セットが壊れています ({kind} の索引: {e})")

    def thumbs(self):
        """(002.dat, フレームを 1 枚ずつ返す反復可能なもの, 個数)。サムネイルが無ければ None。"""
        t = self.info.thumb
        if not t:
            return None
        try:
            m = self.zf.read(THUMB_INDEX)
        except (zipfile.BadZipFile, zlib.error) as e:
            raise SetError(f"セットが壊れています (サムネイル: {e})")

        def frames():
            try:
                with self.zf.open(THUMB_FRAMES) as f:
                    for _ in range(t["count"]):
                        b = f.read(nt.FRAME)
                        if len(b) != nt.FRAME:
                            raise SetError("セットのサムネイルが途中で切れています")
                        yield b
                    f.read(1)                                  # 最後まで読んで CRC を確かめさせる
            except (zipfile.BadZipFile, zlib.error) as e:
                raise SetError(f"セットが壊れています (サムネイル: {e})")
        return m, frames(), t["count"]


def open_set(path):
    return SetFile(path)


def read_set(path):
    """セットの内容 (SetInfo) だけを読む。壊れていれば SetError。"""
    with SetFile(path) as s:
        return s.info


# --------------------------------------------------------------------------- 書き込み

class SetWriter:
    """セットを書く。途中の名前は ``<名前>.zip.part``、``close()`` で ``<名前>.zip`` にする。失敗・中止は ``abort()`` で消す。"""

    def __init__(self, dest_dir, title):
        try:
            os.makedirs(dest_dir, exist_ok=True)
            self.path = unique_path(dest_dir, safe_name(title) + ".zip")
            self._part = self.path + ".part"
            self.zf = zipfile.ZipFile(self._part, "w", allowZip64=True, compresslevel=1)
        except OSError as e:
            raise SetError(f"セットの保存先を開けません: {dest_dir} ({e.strerror or e})")
        self.q, self.thumb, self.done = {}, None, False

    @staticmethod
    def _zi(name, compress, size=None):
        zi = zipfile.ZipInfo(name, date_time=time.localtime()[:6])
        zi.compress_type = compress
        zi.external_attr = 0o644 << 16
        if size is not None:
            zi.file_size = size
        return zi

    def _guard(self, fn):
        try:
            return fn()
        except OSError as e:
            raise SetError(f"セットを書けません: {e.strerror or e}")

    def add_quality(self, kind, ts_path, mux, index_files, progress=None, cancel=None):
        """1 画質ぶん (188 バイト TS と索引) を足す。TS は圧縮しない。"""
        size = os.path.getsize(ts_path)
        _need(size > 0 and size % 188 == 0, "TS の大きさが 188 バイトの倍数ではありません")
        for n in index_files:
            _need(_NAME.fullmatch(n), f"索引ファイルの名前が正しくありません: {n}")

        def write():
            with open(ts_path, "rb") as src, self.zf.open(self._zi(TS_NAME[kind], zipfile.ZIP_STORED, size), "w", force_zip64=True) as out:
                done = 0
                while True:
                    if cancel is not None and cancel():
                        raise Cancelled("中止しました")
                    b = src.read(CHUNK)
                    if not b:
                        break
                    out.write(b)
                    done += len(b)
                    if progress:
                        progress(done / size)
            for n, data in index_files.items():
                self.zf.writestr(self._zi(INDEX_DIR[kind] + n, zipfile.ZIP_DEFLATED), data)
        self._guard(write)
        self.q[kind] = dict(mux=int(mux), packets=size // 188, index=sorted(index_files))

    def add_thumbs(self, index, frames, count):
        """サムネイル (nasne_thumb.thumb_frames の結果。暗号化前) を足す。"""
        _need(len(index) == 4 + 4 * count, "サムネイルの索引の大きさが個数と合いません")

        def write():
            self.zf.writestr(self._zi(THUMB_INDEX, zipfile.ZIP_DEFLATED), index)
            n = 0
            with self.zf.open(self._zi(THUMB_FRAMES, zipfile.ZIP_DEFLATED), "w") as out:
                for f in frames:
                    _need(len(f) == nt.FRAME, "サムネイルのフレームの大きさが違います")
                    out.write(f)
                    n += 1
            _need(n == count, "サムネイルの個数が合いません")
        self._guard(write)
        self.thumb = dict(count=count)

    def close(self, program, info):
        """manifest を書いて閉じ、``<名前>.zip`` にする。戻り値: 保存先のパス。"""
        _need(all(k in self.q for k in KINDS), "DR 画質とモバイル画質がそろっていません")

        def finish():
            self.zf.writestr(self._zi(MANIFEST, zipfile.ZIP_DEFLATED),
                             json.dumps(_manifest(program, info, self.q, self.thumb), ensure_ascii=False, indent=1).encode("utf-8"))
            self.zf.close()
            os.replace(self._part, self.path)
        self._guard(finish)
        self.done = True
        return self.path

    def abort(self):
        """書きかけを消す。何度呼んでもよい。"""
        if self.done:
            return
        try:
            self.zf.close()
        except Exception:
            pass
        try:
            os.remove(self._part)
        except OSError:
            pass
