#!/usr/bin/env python3
"""動画を nasne の録画として登録する (進行役。GUI は import_gui.py、コマンドラインはこのファイル)。

流れ: 接続確認 → DB の控えを取る → 動画ごとに [変換 → 索引・サムネイル → 暗号化 → 送って MD5 照合]
     → (DB が変わっていないか再確認) → DB を書く → (nasne は再起動) → 件数を確かめる。
DB を書く前に失敗・中止したら、この実行で作ったフォルダは消す。DB を書いた後は、録画 1 件ずつの単位で完結している。
仕組みは docs/62_arbitrary_video_recording_import.md。

変換したものは、動画 1 本ごとの「セット」(zip。imp_set.py) として保存できる。セットは暗号化しない (暗号化は個体による) ので、
あとで別の nasne にも、変換し直さずに送れる。動画の代わりにセットを渡すと、変換を飛ばして暗号化・送信から始める。
  --save-set DIR            変換したセットを DIR に保存する (nasne にも送る)
  --save-set DIR --set-only   変換してセットを保存するだけ (nasne には送らない。接続も要らない)

使い方 (例):
  python imp_run.py --ssh 192.168.x.x --title "番組名" --desc "概要" --genre 3:f 動画.mp4
  python imp_run.py --hdd /mnt/nasne-data 動画.mp4 --dtcp-id 0123456789      # PC にマウントした内蔵 HDD
  python imp_run.py --ssh 192.168.x.x --check                                 # 接続と DB の確認だけ
  python imp_run.py --save-set sets/ --set-only 動画.mp4                       # 変換してセット (zip) を保存するだけ
  python imp_run.py --ssh 192.168.x.x sets/番組名.zip                          # 保存したセットを nasne に送る
"""
import argparse
import datetime
import hashlib
import os
import shutil
import struct
import sys
import tempfile
import time
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "dat-decrypt"))
sys.path.insert(0, os.path.join(HERE, "..", "recording-index"))
import imp_db                          # noqa: E402
import imp_log                         # noqa: E402
import imp_media                       # noqa: E402
import imp_set                         # noqa: E402
import imp_target                      # noqa: E402
import dtcp_id_from_dlm                # noqa: E402
import nasne_index as ni               # noqa: E402
import nasne_thumb as nt               # noqa: E402

Q_DR, Q_MOBILE = "0001", "0004"
BACKUP_DIR = os.path.join(imp_target.DATA_DIR, "backup")


class RunError(Exception):
    """処理を続けられない。メッセージは利用者にそのまま見せてよい。"""


Cancelled = imp_target.Cancelled


@dataclass
class Job:
    path: str                          # 動画、または変換済みのセット (zip)
    program: imp_db.Program
    info: imp_media.SourceInfo = None
    pack: object = None                # セット (zip) のとき、imp_set.read_set() の結果。動画なら None

    @property
    def is_set(self):
        return self.pack is not None

    @classmethod
    def from_set(cls, path):
        """セット (zip) から Job を作る。番組情報はセットの中身 (あとで変えてよい)。壊れていれば imp_set.SetError。"""
        pack = imp_set.read_set(path)
        return cls(path, pack.program, pack.info, pack)


@dataclass
class Options:
    nasne_scripts: str = None          # 姉妹リポジトリ SonyNasne-debian の scripts/
    dtcp_id: bytes = None              # 5 バイト。None なら本体の 00110022.dlm から読む
    thumb_key_file: str = None         # サムネイルの鍵 (16 進のファイル、または thumbnail.dart)。無ければ自動で探し、無ければサムネイル無し
    work_dir: str = None               # 作業フォルダ (変換の途中経過)。None なら OS の一時フォルダ
    backup_dir: str = BACKUP_DIR
    restart: bool = True               # nasne は再起動して DB を反映する
    allow_busy: bool = False           # 録画中でも続ける (再起動で録画が切れる)
    save_dir: str = None               # 変換したセット (zip) を保存するフォルダ。None なら保存しない
    verbose: bool = False              # 詳しいログ (ffmpeg のコマンドと出力、30 秒ごとの進み具合と残り時間)
    gpu: bool = False                  # NVIDIA GPU を使う (デコードとモバイル画質の変換)
    tail_pad: float = 0.0              # 変換のとき末尾に足す余白 (秒)。既定は足さない (映像を変えない)。公式アプリで最後まで再生したいときの手段: imp_media.TAIL_PAD (2.5 秒)
    tail_index: bool = True            # モバイル画質の索引の末尾に終端の目印を足す (映像は変えない)。公式アプリの総時間が約 2 秒短くなるのを避ける (docs/62 §15.11)
    send: bool = True                  # False なら nasne に送らず、セットの保存だけをする (save_dir が要る。target は None でよい)


def parse_dtcp_id(text):
    t = "".join(c for c in (text or "") if c not in " :-_\t\r\n").lower()
    if len(t) != 10 or any(c not in "0123456789abcdef" for c in t):
        raise RunError("DTCP 機器 ID は 16 進 10 桁 (5 バイト) で入力してください")
    return bytes.fromhex(t)


# --------------------------------------------------------------------------- フォルダの指定

VIDEO_SUFFIXES = tuple(".mp4 .mkv .avi .mov .webm .ts .m2ts .mts .flv .wmv .mpg .mpeg .m4v".split())


def list_folder(folder):
    """フォルダ直下 (下の階層は見ない) の、動画とセット (zip) を名前順に返す。「.」で始まるものは除く。"""
    try:
        names = sorted(os.listdir(folder))
    except OSError as e:
        raise RunError(f"フォルダを読めません: {folder} ({e.strerror or e})")
    found = [os.path.join(folder, n) for n in names
             if not n.startswith(".") and (n.lower().endswith(VIDEO_SUFFIXES) or imp_set.is_set_path(n))]
    found = [p for p in found if os.path.isfile(p)]
    if not found:
        raise RunError(f"動画もセット (zip) もありません: {folder}")
    return found


# --------------------------------------------------------------------------- 接続確認

def load_mod(opts):
    return imp_db.load_module(opts.nasne_scripts)


def read_dtcp_id(target, opts):
    """DTCP 機器 ID を返す。手入力があればそれ、無ければ本体の 00110022.dlm から。"""
    if opts.dtcp_id:
        return opts.dtcp_id
    data = target.read_dlm()
    if not data:
        raise RunError("DTCP 機器 ID を取れませんでした (00110022.dlm が見つかりません)。"
                       "内蔵 HDD を PC に挿した場合は sys1 の場所か、基板裏面の DTCP ラベルの ID を指定してください")
    try:
        mod = dtcp_id_from_dlm.load_dlm_mng(opts.nasne_scripts)
        r = mod.parse(data)
    except dtcp_id_from_dlm.DlmIdError as e:
        raise RunError(str(e))
    except Exception as e:
        raise RunError(f"00110022.dlm を読めません: {e}")
    if not r["crc_ok"]:
        raise RunError("00110022.dlm の CRC が合いません")
    return bytes(r["chipid"][:dtcp_id_from_dlm.ID_BYTES])


def preflight(target, opts):
    """接続して、DB と ID を確かめる。戻り値: {"listing": [...], "busy": [...], "free": バイト, "thumb": bool, "count": API の件数,
    "stations": 選べる放送局 (imp_db.Station) の一覧}"""
    target.check()
    mod = load_mod(opts)
    db = imp_db.Library(target, mod)
    read_dtcp_id(target, opts)                           # 取れるかだけ確かめる (値は保持・表示しない)
    try:
        nt.find_key(opts.thumb_key_file)
        thumb = True
    except nt.KeyNotFound:
        thumb = False
    busy = [ci.findtext("rec_path") for ci in db.entries() if (ci.findtext("rec_stat") or "Idle") != "Idle"]
    api = []
    for c in target.stations():
        try:
            api.append(imp_db.Station(c["nw_id"], c["ts_id"], c["svc_id"], c["ch_no"], c["key"], c["name"]))
        except KeyError:
            pass
    return {"listing": db.listing(), "busy": busy, "free": target.free_bytes(), "thumb": thumb, "count": target.api_count(),
            "gens": db.dbs[imp_db.BUCKET].gens, "stations": imp_db.merge_stations(api, imp_db.stations_from_db(db))}


# --------------------------------------------------------------------------- 取り込み済みの録画の索引を直す

MOBILE_INDEX = "0004/0001"
INDEX_READ = ("000.dat", "000_1.dat", "000_2.dat", "001.dat", "001_3.dat", "001_4_0.dat", "001_5_0.dat", "005.dat")
INDEX_WRITE_ORDER = ("001_5_0.dat", "001_4_0.dat", "001_3.dat", "001.dat")       # 後ろの表から。読む側が見る 001 / 001_3 を最後にする


def fix_tail(target, opts, log=print, dry_run=False):
    """すでに nasne にある、このツールで取り込んだ録画のモバイル索引に、終端の目印を足す (公式アプリの総時間を実際の終わりまで延ばす)。

    書き換えるのは、モバイル画質の索引の表 4 ファイルだけ。映像・DB・サムネイルは変えない。本体は索引を再起動なしで読み直すので、再起動は要らない。
    DB の索引の大きさ (st_i_size2) は更新しない (数十バイトの差。本体の動作には影響しなかった)。再生中の録画は避けること。
    対象は、モバイルの長さ (st_dur2) が本体の大きさと 2.4 Mbps から換算した長さと合う録画 = このツールで取り込んだもの。放送を録画したものは触らない。
    書く前の索引は <控えの場所>/<日時>/index/ に保存する。戻り値: [{"rec_path", "title", "status", "note"}]。
    status: fixed (書いた) / would (dry_run で、書くはずだった) / done (すでに足してある) / skip (対象外・足せない) / busy (録画中)。
    """
    target.check()
    mod = load_mod(opts)
    db = imp_db.Library(target, mod)
    bdir = os.path.join(opts.backup_dir, datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), "index")
    out = []

    def note(rp, title, status, msg):
        out.append(dict(rec_path=rp, title=title, status=status, note=msg))
        log(f"  {rp}  「{title}」  {msg}")

    log(f"取り込み済みの録画の索引を調べます ({target.describe()})" + (" — 確認だけ (書き込みません)" if dry_run else ""))
    for ci in sorted(db.entries(), key=lambda c: c.findtext("rec_path") or ""):
        rp, title = ci.findtext("rec_path") or "", ci.findtext("evt_inf_tbl/evt_inf/evt_name") or ""
        if (ci.findtext("rec_stat") or "Idle") != "Idle":
            note(rp, title, "busy", "録画中なので飛ばします")
            continue
        size2, dur2 = int(ci.findtext("st_c_size2") or 0), int(ci.findtext("st_dur2") or 0)
        packets = size2 // 192
        if size2 <= 0 or size2 % 192 or dur2 != int(packets * 188 * 8 / imp_media.MUX_MOBILE):
            note(rp, title, "skip", "このツールで取り込んだ録画ではないので、触りません")
            continue
        try:
            files = {n: target.read(f"{rp}/{MOBILE_INDEX}/{n}") for n in INDEX_READ}
            new, added = ni.extend_tail(files, "mobile", packets, packets * 188 * 8 / imp_media.MUX_MOBILE)
        except (OSError, imp_target.TargetError, struct.error, KeyError, IndexError, AssertionError) as e:
            note(rp, title, "skip", f"モバイルの索引を読めないので飛ばします ({e})")
            continue
        if not added:
            if ni.has_tail(files):
                note(rp, title, "done", "終端の目印はすでにあります")
            else:
                note(rp, title, "skip", "索引が想定した形でないので、触りません")
            continue
        if dry_run:
            note(rp, title, "would", "終端の目印を足します")
            continue
        dst = os.path.join(bdir, rp, MOBILE_INDEX)
        os.makedirs(dst, exist_ok=True)
        for n in INDEX_WRITE_ORDER:
            with open(os.path.join(dst, n), "wb") as f:
                f.write(files[n])
        imp_target.give_to_invoker(imp_target.DATA_DIR)
        try:
            for n in INDEX_WRITE_ORDER:
                target.write(f"{rp}/{MOBILE_INDEX}/{n}", new[n])
            for n in INDEX_WRITE_ORDER:
                if target.read(f"{rp}/{MOBILE_INDEX}/{n}") != new[n]:
                    raise RunError(f"{rp} の {n} を書いたのに、読み戻した内容が違います")
        except BaseException:
            for n in INDEX_WRITE_ORDER[::-1]:                       # 失敗したら、控えの内容に戻す
                try:
                    target.write(f"{rp}/{MOBILE_INDEX}/{n}", files[n])
                except Exception:
                    pass
            raise
        note(rp, title, "fixed", "終端の目印を足しました")
    n_fixed = sum(1 for r in out if r["status"] in ("fixed", "would"))
    log(f"{'足せる録画' if dry_run else '足した録画'}: {n_fixed} 件" + ("" if dry_run or not n_fixed else f" (書き換え前の索引: {bdir})")
        + "。公式アプリは、開き直すと新しい総時間になります")
    return out


# --------------------------------------------------------------------------- 進み具合

def fmt_dur(sec):
    m, s = divmod(int(round(sec)), 60)
    h, m = divmod(m, 60)
    return f"{h}時間{m:02d}分{s:02d}秒" if h else f"{m}分{s:02d}秒"


STAGE_LABEL = {"dr": "DR 画質の変換", "mo": "モバイル画質の変換", "idx": "索引・サムネイル", "ext": "セットの読み込み",
               "body": "本体の暗号化", "save": "セットの保存", "up": "転送・MD5 照合"}
STAGE_ORDER = ("dr", "mo", "idx", "ext", "body", "save", "up")
# 段階の名前 → 所要時間をまとめる先 (DR 用とモバイル用に分けてあるのは、進み具合を実際の処理の順に並べるため)
STAGE_GROUP = {"ext_dr": "ext", "ext_mo": "ext", "body_dr": "body", "body_mo": "body", "save_dr": "save", "save_mo": "save"}
# 動画 1 本の段階ごとの重み (全体の進み具合の目安)。実際に処理する順に並べる。合計は 1
WEIGHTS = {
    "video": (("dr", 0.30), ("body_dr", 0.08), ("mo", 0.10), ("idx", 0.05), ("body_mo", 0.02), ("up", 0.45)),      # 変換して送る
    "video+save": (("dr", 0.28), ("save_dr", 0.03), ("body_dr", 0.08), ("mo", 0.10), ("idx", 0.05),
                   ("save_mo", 0.01), ("body_mo", 0.02), ("up", 0.43)),                                           # 変換して送り、セットも保存
    "save-only": (("dr", 0.58), ("save_dr", 0.08), ("mo", 0.24), ("idx", 0.05), ("save_mo", 0.05)),               # 変換してセットを保存するだけ
    "set": (("ext_dr", 0.12), ("body_dr", 0.16), ("ext_mo", 0.03), ("body_mo", 0.04), ("up", 0.65)),              # セットを送る (変換しない)
}


class Progress:
    """動画ごとの段階の重みで、全体の進み具合 (0〜1) を出す。段階ごとの所要時間も数える。"""
    W = WEIGHTS["video"]

    def __init__(self, cb, njobs):
        self.cb, self.n, self.job, self.base = cb, max(1, njobs), 0, 0.0
        self.acc, self.cur, self.t, self.hi = {}, None, time.time(), 0.0
        self.vlog, self.said, self.began = None, 0.0, {}        # 詳しいログの出力先と、段階ごとの (開始時刻, 開始時の割合)

    def start_job(self, i, kind="video"):
        self.job = i
        self.W = WEIGHTS[kind]
        self.began = {}

    def breakdown(self):
        """{段階: 秒}。直前の段階の分も数え終える。"""
        now = time.time()
        if self.cur is not None:
            self.acc[self.cur] = self.acc.get(self.cur, 0.0) + (now - self.t)
            self.t, self.cur = now, None
        out = {}
        for k, v in self.acc.items():
            g = STAGE_GROUP.get(k, k)
            out[g] = out.get(g, 0.0) + v
        return out

    def stage(self, name, frac, text):
        now = time.time()
        if self.cur is not None:
            self.acc[self.cur] = self.acc.get(self.cur, 0.0) + (now - self.t)
        self.cur, self.t = name, now
        if self.vlog:
            t0, f0 = self.began.setdefault(name, (now, frac))
            if now - self.said >= imp_media.VERBOSE_SEC and frac > f0:
                self.said = now
                left = (now - t0) * max(0.0, 1.0 - frac) / (frac - f0)
                self.vlog(f"{text} {frac * 100:.1f}% (経過 {fmt_dur(now - t0)}、この段階の残り 約 {fmt_dur(left)})")
        off = 0.0
        for k, w in self.W:
            if k == name:
                total = (self.job + off + w * min(1.0, max(0.0, frac))) / self.n
                self.hi = max(self.hi, total)                    # 段階が行き来しても、進み具合は戻さない
                if self.cb:
                    self.cb(min(0.99, self.hi), text)
                return
            off += w


# --------------------------------------------------------------------------- 1 本分の準備

def stage_body(ts, q, label, mux, pre, rec_disk, dtcp, stage, files, P, key, log, cancel):
    """188 バイトの TS を暗号化して、本体 (000.dat …)・999・索引を stage/<pre>/<q>/ の下に作る (docs/58・62)。

    戻り値: (相対パスの一覧, {"size": 本体のバイト数, "index": st_i_size に入れる値, "dur": 秒})。
    進み具合は段階 key (body_dr / body_mo) に出す。
    """
    log(f"  {label}の本体を暗号化")
    r = imp_media.write_body(ts, f"{rec_disk}/{q}/0000", mux, dtcp, os.path.join(stage, pre, q, "0000"),
                             progress=lambda f: P.stage(key, f, "本体を暗号化中"), cancel=cancel)
    part = dict(size=r["size"], index=ni.index_size(files), dur=int(r["packets"] * 188 * 8 / mux))
    imp_media.make_999(r, os.path.join(stage, pre, q, "0000", "999"))
    rels = [f"{pre}/{q}/0000/{fl['name']}" for fl in r["files"]] + [f"{pre}/{q}/0000/999"]
    if len(r["files"]) > 1:
        log(f"  {label}の本体は {len(r['files'])} ファイルに分かれます ({r['size'] / 2**30:.2f} GiB)")
    rels += imp_media.write_files(stage, f"{pre}/{q}/0001", files)
    rels.append(f"{pre}/{q}/0002/")
    return rels, part


def ts_part(ts, mux):
    """送らないとき用に、stage_body と同じ形で本体の大きさ・長さだけ返す (index は使わない)。"""
    n = os.path.getsize(ts) // 188
    return dict(size=n * 192, index=0, dur=int(n * 188 * 8 / mux))


def prepare(job, bucket_db, group, work, dtcp, thumb_key, target, mod, db, log, P, cancel, saver=None, gpu=False, verbose=False, tail_index=True):
    """動画 (またはセット) 1 本を用意する。

    動画なら DR・モバイルに変換して、188 バイトの TS・索引・サムネイルを作る。セットなら zip から取り出す。
    saver (imp_set.SetWriter) があれば、その変換結果をセットに足す (暗号化の前の、個体に依らない形)。
    group があれば (nasne に送る)、暗号化して work/stage/00/<group>/ の下に、送るファイルを全部作る。

    戻り値: (相対パスの一覧 ("00/GG/…"。空フォルダは末尾が /), cont_inf の XML 要素, 画質ごとの大きさ・長さ)。
    group が None (送らない) のときは、前の 2 つが None。
    """
    info, prog = job.info, job.program
    send = group is not None
    stage = os.path.join(work, "stage")
    tmp = os.path.join(work, "tmp")
    os.makedirs(tmp, exist_ok=True)
    pre = f"{bucket_db.bucket}/{group}" if send else None
    rec_disk = None
    if send:
        os.makedirs(os.path.join(stage, pre), exist_ok=True)
        rec_disk = f"{target.disk_prefix}/{imp_target.ROOT_DIR}/{pre}"
    rels, parts = [], {}
    src = imp_set.open_set(job.path) if job.is_set else None
    try:
        # --- DR 画質
        ts = os.path.join(tmp, "dr.ts")
        if src is not None:
            mux = src.info.dr["mux"]
            log(f"  セットから DR 画質を取り出す ({mux / 1e6:.1f} Mbps)")
            src.extract_ts("dr", ts, progress=lambda f: P.stage("ext_dr", f, "セットを読み込み中"), cancel=cancel)
            files = src.index_files("dr")
        else:
            plan = imp_media.dr_plan(info.out_duration)
            mux = plan["mux"]
            log(f"  DR 画質に変換 ({mux / 1e6:.1f} Mbps)" + (f"、末尾に {info.tail_pad:g} 秒の余白を足す" if info.tail_pad > 0 else ""))
            imp_media.make_ts(info, "dr", ts, plan, progress=lambda f: P.stage("dr", f, "DR 画質に変換中"), cancel=cancel, station=prog.station, gpu=gpu, vlog=log if verbose else None)
            files, _ = ni.make_index(ts, "dr")
        if saver is not None:
            log("  DR 画質をセットに保存")
            saver.add_quality("dr", ts, mux, files, progress=lambda f: P.stage("save_dr", f, "セットを保存中"), cancel=cancel)
        if send:
            r, parts["dr"] = stage_body(ts, Q_DR, "DR 画質", mux, pre, rec_disk, dtcp, stage, files, P, "body_dr", log, cancel)
            rels += r
        else:
            parts["dr"] = ts_part(ts, mux)
        os.remove(ts)

        # --- モバイル画質 (サムネイルもこの TS から作る)
        ts = os.path.join(tmp, "mobile.ts")
        thumbs, thumb_size = None, 0
        if src is not None:
            mux = src.info.mobile["mux"]
            log("  セットからモバイル画質を取り出す")
            src.extract_ts("mobile", ts, progress=lambda f: P.stage("ext_mo", f, "セットを読み込み中"), cancel=cancel)
            files = src.index_files("mobile")
            thumbs = src.thumbs()
        else:
            mux = imp_media.MUX_MOBILE
            log("  モバイル画質に変換")
            imp_media.make_ts(info, "mobile", ts, None, progress=lambda f: P.stage("mo", f, "モバイル画質に変換中"), cancel=cancel, station=prog.station, gpu=gpu, vlog=log if verbose else None)
            P.stage("idx", 0.0, "索引・サムネイルを作成中")
            kf = ni.keyframes(ts)
            files, _ = ni.make_index(ts, "mobile")
            if saver is not None or (send and thumb_key):                # セットには、鍵が無くても付ける (鍵は取り込み時に使う)
                log("  サムネイルを作成")
                thumbs = nt.thumb_frames(ts, kf)
            P.stage("idx", 1.0, "索引を作成しました")
        if saver is not None:
            log("  モバイル画質をセットに保存")
            saver.add_quality("mobile", ts, mux, files, progress=lambda f: P.stage("save_mo", f, "セットを保存中"), cancel=cancel)
            if thumbs is not None:
                saver.add_thumbs(*thumbs)
        if send:
            if tail_index:                                  # セットには足さない (足すのは、nasne に送るこのとき)
                n_pkt = os.path.getsize(ts) // 188
                files, added = ni.extend_tail(files, "mobile", n_pkt, n_pkt * 188 * 8 / mux)
                log("  モバイル画質の索引の末尾に、終端の目印を 2 つ足す (公式アプリが総時間を約 2 秒短く数えるのを避ける。映像は変えない)" if added
                    else "  モバイル画質の索引には、終端の目印を足さない (すでにあるか、足せない形)")
            if thumbs is not None and thumb_key:
                m, frames, _n = thumbs
                b = nt.encrypt_thumbs(frames, thumb_key)
                rels += imp_media.write_files(stage, f"{pre}/0000/0001", {"002.dat": m})
                rels += imp_media.write_files(stage, f"{pre}/0000/0003", {"004.dat": b})
                thumb_size = len(m) + len(b)
            elif not thumb_key:
                log("  サムネイルの鍵が無いので、サムネイル無しで登録します (再生には影響しません)")
            else:
                log("  セットにサムネイルが無いので、サムネイル無しで登録します (再生には影響しません)")
            r, parts["mo"] = stage_body(ts, Q_MOBILE, "モバイル画質", mux, pre, rec_disk, dtcp, stage, files, P, "body_mo", log, cancel)
            rels += r
        else:
            parts["mo"] = ts_part(ts, mux)
        os.remove(ts)
    finally:
        if src is not None:
            src.close()
    if not send:
        return None, None, parts

    # --- DB のエントリ (cont_id・番組 ID は、登録済みの録画と重ならないように決める)
    start = prog.start or info.mtime
    entry = imp_db.make_entry(prog, pre, db.next_cont_id(start), db.next_evt_id(), start, parts["dr"], parts["mo"], thumb_size)
    with open(os.path.join(stage, pre, "ffffffff.dat"), "wb") as f:
        f.write(mod.build(imp_db.group_file(bucket_db.root, entry), level=9, pad=0))
    rels.append(f"{pre}/ffffffff.dat")
    return rels, entry, parts


def local_md5s(stage, rels, cancel):
    out = {}
    for rel in rels:
        if rel.endswith("/"):
            continue
        if cancel is not None and cancel():
            raise Cancelled("中止しました")
        h = hashlib.md5()
        with open(os.path.join(stage, rel), "rb") as f:
            for b in iter(lambda: f.read(1 << 22), b""):
                h.update(b)
        out[rel] = h.hexdigest()
    return out


# --------------------------------------------------------------------------- 本体

def work_need(job):
    """作業フォルダに要る領域の見積もり (バイト)。"""
    if job.is_set:
        return int(job.pack.ts_size("dr") * 2.1) + (1 << 28)          # 取り出した TS + 暗号化した本体
    return imp_media.estimate(job.info.out_duration)


def target_need(job):
    """nasne の HDD に置く大きさの見積もり (バイト)。"""
    if job.is_set:
        return job.pack.body_size()
    d = job.info.out_duration
    return (imp_media.dr_plan(d)["mux"] / 8 * d * 192 / 188 + imp_media.MUX_MOBILE / 8 * d * 192 / 188)


def run(target, jobs, opts, log=print, progress=None, cancel=None):
    """動画 (または変換済みのセット) を録画として登録する。

    opts.save_dir があれば、変換したセット (zip) もそこに保存する。opts.send が False なら nasne には送らず、
    セットを保存するだけにする (target は None でよい。動画ではなくセットが渡されたものは、変換済みなので飛ばす)。
    戻り値: 処理した動画ごとの [{rec_path, cont_id, api_id, title, set_path, ...}]。送らないときの rec_path・cont_id・api_id は None。
    """
    send, save = opts.send, bool(opts.save_dir)
    if not jobs:
        raise RunError("登録する動画がありません")
    if not send and not save:
        raise RunError("nasne に送らないときは、セットの保存先を指定してください")
    if send and target is None:
        raise RunError("登録先がありません")
    t_start = time.time()
    log_out = log

    def log(s):                                          # すべての行に、開始からの経過時間を付ける
        log_out(f"[{fmt_dur(time.time() - t_start)}] {s}")

    P = Progress(progress, len(jobs))
    log(f"開始: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}")
    mod = dtcp = db = thumb_key = None
    count0 = None
    if send:
        log(f"対象: {target.describe()}")
        target.check()
        mod = load_mod(opts)
        dtcp = read_dtcp_id(target, opts)
        try:
            thumb_key = nt.find_key(opts.thumb_key_file)
        except nt.KeyNotFound:
            pass
        db = imp_db.Library(target, mod)
        log(f"録画 DB を読み込みました ({len(db.dbs)} バケット、{len(db.entries())} 件)")
        busy = [ci.findtext("rec_path") for ci in db.entries() if (ci.findtext("rec_stat") or "Idle") != "Idle"]
        if busy and not opts.allow_busy and target.kind == "ssh" and opts.restart:
            raise RunError("録画中の番組があります。本体の再起動で録画が切れるので、終わってからやり直してください")
        count0 = target.api_count()
    else:
        log("対象: なし (変換してセットを保存するだけ。nasne には送りません)")
        done_sets = [j for j in jobs if j.is_set]
        for j in done_sets:
            log(f"変換済みのセットなので保存の対象外にします: {os.path.basename(j.path)}")
        jobs = [j for j in jobs if not j.is_set]
        if not jobs:
            raise RunError("保存する動画がありません (zip のセットは変換済みです)")
        P = Progress(progress, len(jobs))

    if opts.gpu:
        if not imp_media.nvidia_available():
            raise RunError("NVIDIA GPU を使えません (NVIDIA のドライバと、h264_nvenc のある ffmpeg が要ります)")
        log("NVIDIA GPU を使います (デコードとモバイル画質。DR 画質の変換は CPU)")

    if opts.verbose:
        P.vlog = log

    # 動画と番組情報の検査
    for j in jobs:
        j.program = imp_db.validate(j.program)
        if j.info is None:
            j.info = imp_media.probe(j.path)
        if not j.is_set:
            j.info.tail_pad = max(0.0, float(opts.tail_pad or 0))
            imp_media.dr_plan(j.info.out_duration)              # 長すぎる動画はここで断る
    if send:
        db.check_fit([j.program for j in jobs])                 # DB の容量に収まるか (変換を始める前に)
    work_base = opts.work_dir or tempfile.gettempdir()
    os.makedirs(work_base, exist_ok=True)
    need = max(work_need(j) for j in jobs)
    if shutil.disk_usage(work_base).free < need:
        raise RunError(f"作業フォルダの空きが足りません (約 {need / 2**30:.1f} GiB 必要): {work_base}")
    if send:
        tfree = target.free_bytes()
        tneed = sum(target_need(j) for j in jobs)
        if tfree < tneed * 1.02 + (1 << 28):
            raise RunError(f"nasne の HDD の空きが足りません (空き {tfree / 2**30:.1f} GiB、必要 約 {tneed / 2**30:.1f} GiB)")
    if save:
        try:
            os.makedirs(opts.save_dir, exist_ok=True)
        except OSError as e:
            raise RunError(f"セットの保存先を作れません: {opts.save_dir} ({e.strerror or e})")
        sneed = sum(imp_set.estimate(j.info.out_duration, imp_media.dr_plan(j.info.out_duration)["mux"]) for j in jobs if not j.is_set)
        if shutil.disk_usage(opts.save_dir).free < sneed:
            raise RunError(f"セットの保存先の空きが足りません (約 {sneed / 2**30:.1f} GiB 必要): {opts.save_dir}")

    # DB の控え (書き込むバケットが決まった時点で、そのバケットの分を取る)
    bdir, backed, used_dbs = None, set(), {}
    if send:
        bdir = os.path.join(opts.backup_dir, datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))

    def backup(bucket):
        if bucket in backed:
            return
        dst = os.path.join(bdir, bucket)
        os.makedirs(dst, exist_ok=True)
        for n in imp_db.FACE_GEN + imp_db.FACE_DB:
            with open(os.path.join(dst, n), "wb") as f:
                f.write(target.read(f"{bucket}/{n}"))
        backed.add(bucket)
        imp_target.give_to_invoker(imp_target.DATA_DIR)          # sudo で動かしたとき、控えを起動した本人のものにする
        log(f"DB の控えを保存しました: {dst}")

    work = tempfile.mkdtemp(prefix="nasne-import-", dir=work_base)
    stage = os.path.join(work, "stage")
    created, added, results, committed, saved_paths = [], [], [], set(), []
    try:
        for i, job in enumerate(jobs):
            P.start_job(i, "set" if job.is_set else ("video+save" if save and send else "save-only" if not send else "video"))
            log(f"[{i + 1}/{len(jobs)}] {os.path.basename(job.path)} → 「{job.program.title}」")
            if not job.program.start:
                job.program.start = job.info.mtime
            group = bucket_db = None
            if send:
                bucket_db, group = db.allocate()
                backup(bucket_db.bucket)
                used_dbs[bucket_db.bucket] = bucket_db
            saver = imp_set.SetWriter(opts.save_dir, job.program.title) if (save and not job.is_set) else None
            saved = None
            try:
                rels, entry, parts = prepare(job, bucket_db, group, work, dtcp, thumb_key, target, mod, db, log, P, cancel, saver, opts.gpu, opts.verbose, opts.tail_index)
                if saver is not None:
                    saved = saver.close(job.program, job.info)
                    saved_paths.append(saved)
                    log(f"  セットを保存しました: {saved} ({os.path.getsize(saved) / 2**20:.0f} MiB)")
            except BaseException as e:
                if saver is not None:
                    saver.abort()                               # 書きかけの zip は残さない
                if isinstance(e, imp_set.SetError):
                    raise RunError(str(e)) from e
                raise
            res = dict(rec_path=None, cont_id=None, api_id=None, title=job.program.title, set_path=saved,
                       duration=parts["dr"]["dur"], dr_size=parts["dr"]["size"], mobile_size=parts["mo"]["size"])
            if not send:
                results.append(res)
                continue
            total = sum(os.path.getsize(os.path.join(stage, r)) for r in rels if not r.endswith("/"))
            dest, verb = ("HDD", "書き込み") if target.kind == "local" else ("nasne", "転送")
            log(f"  {dest} へ{verb} ({total / 2**20:.0f} MiB)")
            created.append(f"{bucket_db.bucket}/{group}")
            target.put_tree(stage, rels, lambda n: P.stage("up", 0.95 * n / max(1, total), f"{dest} へ{verb}中"), cancel)
            log("  MD5 を照合")
            want = local_md5s(stage, rels, cancel)
            got = target.md5s(list(want), cancel)
            for r, h in want.items():
                if got.get(r) != h:
                    raise RunError(f"{verb}んだファイルが一致しません: {r}" if verb == "書き込み" else f"転送したファイルが一致しません: {r}")
            P.stage("up", 1.0, f"{verb}完了")
            shutil.rmtree(os.path.join(stage, bucket_db.bucket, group), ignore_errors=True)
            bucket_db.add(entry)
            added.append((f"{bucket_db.bucket}/{group}", entry))
            cid = entry.findtext("cont_id")
            res.update(rec_path=f"{bucket_db.bucket}/{group}", cont_id=cid, api_id=f"{int(cid[:8], 16)}{int(cid[8:], 16):010d}")
            results.append(res)
            log(f"  録画 {bucket_db.bucket}/{group} を送りました")

        if send:
            # 先に全バケットの内容を確定してから、まとめて書く
            writes = []
            for b, bdb in sorted(used_dbs.items()):
                mine = [(p, e) for p, e in added if p.startswith(b + "/")]
                # DB が変わっていないか (再生で FW が書き換えることがある)
                if imp_db.BucketDb.read_gens(target, b) != bdb.raw_gens:
                    log(f"変換中に DB (バケット {b}) が更新されていました。読み直して反映します")
                    bdb = imp_db.BucketDb.load(target, mod, b)
                    used = bdb.used_paths()
                    ids = {c.findtext("cont_id") for c in bdb.entries()}
                    for p, e in mine:
                        if p in used or e.findtext("cont_id") in ids:
                            raise RunError(f"変換中に同じ番号の録画が作られました ({p})。もう一度実行してください")
                        bdb.add(e)
                    if len(bdb.entries()) > imp_db.BUCKET_SIZE:
                        raise RunError(f"変換中にバケット {b} が埋まりました。もう一度実行してください")
                writes.append((b, mine, bdb.serialize()))
            log("録画 DB を書き込みます")
            if cancel is not None and cancel():
                raise Cancelled("中止しました")
            for b, mine, (face, dbb, genb) in writes:
                target.write(f"{b}/{imp_db.FACE_DB[face]}", dbb)
                target.write(f"{b}/{imp_db.FACE_GEN[face]}", genb)
                committed.update(p for p, _ in mine)

                # 読み戻して確かめる
                chk = imp_db.BucketDb.load(target, mod, b)
                have = chk.used_paths()
                for p, _ in mine:
                    if p not in have:
                        raise RunError(f"DB を書いたのに {p} が読み戻せません。控え ({bdir}) から戻してください")
                log(f"DB を確認しました (バケット {b}、世代 {max(chk.gens)}、{len(chk.entries())} 件)")
    except BaseException:
        orphans = [p for p in created if p not in committed]        # DB に載せていないものだけ消す
        if send and orphans:
            for p in orphans:
                try:
                    target.remove_group(p)
                except Exception:
                    pass
            if orphans:
                log("途中まで送ったファイルを削除しました")
        if saved_paths:
            log("保存済みのセットは残してあります: " + "、".join(saved_paths))
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if send:
        target.finish(opts.restart, log)
    elapsed = time.time() - t_start
    bd = P.breakdown()
    other = max(0.0, elapsed - sum(bd.values()))
    what = f"動画 {len(results)} 本" if send else f"セット {len(results)} 本を保存"
    log(f"終了: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}　所要時間 {fmt_dur(elapsed)} ({what}、動画の長さの合計 {fmt_dur(sum(j.info.duration for j in jobs))})")
    log("内訳: " + "、".join(f"{STAGE_LABEL[k]} {fmt_dur(bd[k])}" for k in STAGE_ORDER if k in bd)
        + f"、その他 ({'接続・DB・再起動など' if send else 'ファイルの後始末など'}) {fmt_dur(other)}")
    for r in results:
        r["elapsed"] = elapsed
    if send and count0 is not None and opts.restart and target.kind == "ssh":
        n = target.api_count()
        if n == count0 + len(results):
            log(f"本体の録画件数: {count0} → {n} 件")
        else:
            log(f"注意: 本体の録画件数が想定と違います ({count0} → {n}、想定 {count0 + len(results)})")
    if progress:
        progress(1.0, "完了")
    return results


# --------------------------------------------------------------------------- コマンドライン

def _genres(specs):
    out = []
    for s in specs or []:
        a, _, b = s.partition(":")
        out.append((a or "f", b or "f"))
    return out or [("f", "f")]


def pick_station(stations, ch_no):
    """チャンネル番号で放送局を選ぶ。無ければ RunError。"""
    hit = [s for s in stations if s.ch_no == ch_no]
    if not hit:
        raise RunError(f"チャンネル {ch_no} は、選べる放送局にありません (--list-stations で確認できます)")
    return hit[0]


def main(argv=None):
    ap = argparse.ArgumentParser(description="動画を nasne の録画として登録する", formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ssh", metavar="HOST", help="sshd を入れた nasne のアドレス")
    g.add_argument("--hdd", metavar="DIR", help="PC にマウントした内蔵 HDD のデータ区画 (直下に 00000015/ がある場所)")
    ap.add_argument("--user", default="root")
    ap.add_argument("--port", type=int, default=22)
    ap.add_argument("--key", help="ssh の秘密鍵 (パスフレーズ無し)。省略すると ssh-agent や既定の鍵")
    ap.add_argument("--sys1", help="--hdd のとき、00110022.dlm のあるディレクトリ (sys1 のマウント先)。省略すると自動で探す")
    ap.add_argument("--dtcp-id", help="DTCP 機器 ID (16 進 10 桁)。省略すると 00110022.dlm から読む")
    ap.add_argument("--nasne-scripts", metavar="DIR", help="SonyNasne-debian の scripts/ の場所")
    ap.add_argument("--thumb-key-file", help="サムネイルの鍵 (16 進のファイル、または thumbnail.dart)")
    ap.add_argument("-v", "--verbose", action="store_true", help="詳しいログ (ffmpeg のコマンドと出力、30 秒ごとの進み具合と残り時間)")
    ap.add_argument("--gpu", action="store_true", help="NVIDIA GPU を使う (デコードとモバイル画質の変換)")
    ap.add_argument("--tail-pad", type=float, default=0.0, metavar="秒",
                    help=f"変換のとき末尾に足す余白の秒数 (最後の映像を止めた絵と無音。既定は 0 = 足さない。{imp_media.TAIL_PAD:g} を勧める)。"
                         "映像を変えるので、公式アプリで最後まで再生したいときだけ使う。セットから取り込むときは効かない")
    ap.add_argument("--no-tail-index", action="store_true",
                    help="モバイル画質の索引の末尾に終端の目印を足さない (既定は足す。足すと公式アプリが最後まで再生する。映像は変えない)")
    ap.add_argument("--work-dir", help="作業フォルダ (動画の長さの数倍の空きが要る)")
    ap.add_argument("--no-restart", action="store_true", help="nasne を再起動しない (DB は次の起動で反映される)")
    ap.add_argument("--save-set", metavar="DIR", help="変換したセット (動画 1 本ごとの zip。暗号化しない) を DIR に保存する")
    ap.add_argument("--set-only", action="store_true",
                    help="nasne に送らず、変換してセットを保存するだけにする (--save-set が要る。--ssh / --hdd は放送局の一覧を読むときだけ)")
    ap.add_argument("--check", action="store_true", help="接続・DB・ID の確認だけして終わる")
    ap.add_argument("--fix-tail", action="store_true",
                    help="すでに nasne にある、このツールで取り込んだ録画のモバイル索引に、終端の目印を足して終わる (公式アプリが最後まで再生する。"
                         "索引の 4 ファイルだけを書き換え、映像・DB は変えない。再起動は要らない)")
    ap.add_argument("--dry-run", action="store_true", help="--fix-tail で、足せる録画を表示するだけで書き込まない")
    ap.add_argument("--title", help="番組名 (動画が 1 本のとき)。省略するとファイル名")
    ap.add_argument("--desc", default="", help="番組概要")
    ap.add_argument("--detail", action="append", default=[], metavar="見出し=本文", help="番組詳細 (複数可)")
    ap.add_argument("--genre", action="append", metavar="大:中", help="ジャンル (16 進 1 桁ずつ。例 3:f=ドラマ。最大 3)")
    ap.add_argument("--channel", help="チャンネル名 (一覧の放送局名)。省略すると、--station の局名、なければ PC取り込み")
    ap.add_argument("--station", type=int, metavar="CH", help="放送局のチャンネル番号 (本体のチャンネル一覧にあるもの。例: 21)。--list-stations で一覧")
    ap.add_argument("--list-stations", action="store_true", help="選べる放送局を表示して終わる")
    ap.add_argument("--start", help="放送日時 (日本時間。例: 2026-12-29 20:00)。省略するとファイルの更新日時")
    ap.add_argument("videos", nargs="*", help="動画、保存したセット (.zip)、またはそれらを置いたフォルダ (直下だけ)")
    a = ap.parse_args(argv)
    if a.set_only and not a.save_set:
        ap.error("--set-only には --save-set DIR が要ります")
    if not a.set_only and not (a.ssh or a.hdd):
        ap.error("--ssh か --hdd を指定してください (変換してセットを保存するだけなら --save-set DIR --set-only)")
    if (a.check or a.list_stations or a.fix_tail) and not (a.ssh or a.hdd):
        ap.error("--check・--list-stations・--fix-tail には --ssh か --hdd が要ります")
    if a.dry_run and not a.fix_tail:
        ap.error("--dry-run は --fix-tail と一緒に使います")
    opts = Options(nasne_scripts=a.nasne_scripts, thumb_key_file=a.thumb_key_file, work_dir=a.work_dir, restart=not a.no_restart,
                   save_dir=a.save_set, send=not a.set_only, gpu=a.gpu, verbose=a.verbose, tail_pad=max(0.0, a.tail_pad),
                   tail_index=not a.no_tail_index)
    logfile = imp_log.LogFile()

    def emit(s):
        print(s, flush=True)
        logfile.write(s)
    try:
        if a.dtcp_id:
            opts.dtcp_id = parse_dtcp_id(a.dtcp_id)
        target = None
        if a.ssh or a.hdd:
            target = (imp_target.SshTarget(a.ssh, a.user, a.key, a.port) if a.ssh else imp_target.LocalTarget(a.hdd, a.sys1))
        if a.check:
            r = preflight(target, opts)
            print(f"録画 {len(r['listing'])} 件、空き {r['free'] / 2**30:.1f} GiB、サムネイルの鍵 {'あり' if r['thumb'] else 'なし'}、"
                  f"録画中 {len(r['busy'])} 件、API 件数 {r['count']}")
            for p, t, s, d in r["listing"]:
                print(f"  {p}  {imp_db.fmt_start(s)}  {d // 60}分  {t}")
            return 0
        if a.fix_tail:
            fix_tail(target, opts, log=emit, dry_run=a.dry_run)
            return 0
        if a.list_stations:
            for st in preflight(target, opts)["stations"]:
                print(f"{st.ch_no:>4}  {st.name}  (nw=0x{st.nw_id:04x} ts=0x{st.ts_id:04x} svc=0x{st.svc_id:04x} リモコン {st.one_touch})")
            return 0
        if not a.videos:
            ap.error("動画を指定してください")
        if a.station is not None and target is None:
            raise RunError("--station には、放送局の一覧を読む --ssh か --hdd が要ります")
        station = pick_station(preflight(target, opts)["stations"], a.station) if a.station is not None else None
        channel = a.channel or (station.name if station and station.name else "PC取り込み")
        start = 0
        if a.start:
            start = imp_db.parse_start(a.start)
        jobs = []
        a.videos = [p for v in a.videos for p in (list_folder(v) if os.path.isdir(v) else [v])]
        for v in a.videos:
            if imp_set.is_set_path(v):
                jobs.append(Job.from_set(v))                       # 変換済み。番組情報はセットの中身を使う
                continue
            info = imp_media.probe(v)
            title = a.title if (a.title and len(a.videos) == 1) else (info.title or os.path.splitext(os.path.basename(v))[0])
            det = [tuple(d.split("=", 1)) if "=" in d else ("番組内容", d) for d in a.detail]
            jobs.append(Job(v, imp_db.Program(title=title, short=a.desc, details=det, genres=_genres(a.genre), channel=channel,
                                              start=start, wide=info.wide, station=station), info))
        res = run(target, jobs, opts, log=emit,
                  progress=lambda f, t: print(f"\r  {f * 100:5.1f}%  {t}      ", end="", file=sys.stderr, flush=True))
        print(file=sys.stderr)
        for r in res:
            if r["rec_path"]:
                emit(f"登録: {r['rec_path']}  「{r['title']}」  {r['duration'] // 60}分{r['duration'] % 60}秒  (API id {r['api_id']})")
            if r.get("set_path"):
                emit(f"セット: {r['set_path']}  「{r['title']}」")
        return 0
    except (RunError, imp_db.DbError, imp_media.MediaError, imp_target.TargetError, imp_set.SetError, ValueError) as e:
        print(f"\nエラー: {e}", file=sys.stderr)
        logfile.write(f"エラー: {e}")
        return 1
    except Cancelled as e:
        print(f"\n{e}", file=sys.stderr)
        logfile.write(str(e))
        return 130


if __name__ == "__main__":
    sys.exit(main())
