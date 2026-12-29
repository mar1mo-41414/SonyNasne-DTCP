#!/usr/bin/env python3
"""動画を nasne の録画として登録する (進行役。GUI は import_gui.py、コマンドラインはこのファイル)。

流れ: 接続確認 → DB の控えを取る → 動画ごとに [変換 → 索引・サムネイル → 暗号化 → 送って MD5 照合]
     → (DB が変わっていないか再確認) → DB を書く → (nasne は再起動) → 件数を確かめる。
DB を書く前に失敗・中止したら、この実行で作ったフォルダは消す。DB を書いた後は、録画 1 件ずつの単位で完結している。
仕組みは docs/62_arbitrary_video_recording_import.md。

使い方 (例):
  python imp_run.py --ssh 192.168.x.x --title "番組名" --desc "概要" --genre 3:f 動画.mp4
  python imp_run.py --hdd /mnt/nasne-data 動画.mp4 --dtcp-id 0123456789      # PC にマウントした内蔵 HDD
  python imp_run.py --ssh 192.168.x.x --check                                 # 接続と DB の確認だけ
"""
import argparse
import datetime
import hashlib
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "dat-decrypt"))
sys.path.insert(0, os.path.join(HERE, "..", "recording-index"))
import imp_db                          # noqa: E402
import imp_media                       # noqa: E402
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
    path: str
    program: imp_db.Program
    info: imp_media.SourceInfo = None


@dataclass
class Options:
    nasne_scripts: str = None          # 姉妹リポジトリ SonyNasne-debian の scripts/
    dtcp_id: bytes = None              # 5 バイト。None なら本体の 00110022.dlm から読む
    thumb_key_file: str = None         # サムネイルの鍵 (16 進のファイル、または thumbnail.dart)。無ければ自動で探し、無ければサムネイル無し
    work_dir: str = None               # 作業フォルダ (変換の途中経過)。None なら OS の一時フォルダ
    backup_dir: str = BACKUP_DIR
    restart: bool = True               # nasne は再起動して DB を反映する
    allow_busy: bool = False           # 録画中でも続ける (再起動で録画が切れる)


def parse_dtcp_id(text):
    t = "".join(c for c in (text or "") if c not in " :-_\t\r\n").lower()
    if len(t) != 10 or any(c not in "0123456789abcdef" for c in t):
        raise RunError("DTCP 機器 ID は 16 進 10 桁 (5 バイト) で入力してください")
    return bytes.fromhex(t)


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
    db = imp_db.BucketDb.load(target, mod)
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
            "gens": db.gens, "stations": imp_db.merge_stations(api, imp_db.stations_from_db(db))}


# --------------------------------------------------------------------------- 進み具合

def fmt_dur(sec):
    m, s = divmod(int(round(sec)), 60)
    h, m = divmod(m, 60)
    return f"{h}時間{m:02d}分{s:02d}秒" if h else f"{m}分{s:02d}秒"


STAGE_LABEL = {"dr": "DR 画質の変換", "mo": "モバイル画質の変換", "idx": "索引・サムネイル", "body": "本体の暗号化", "up": "転送・MD5 照合"}


class Progress:
    """動画ごとの段階の重みで、全体の進み具合 (0〜1) を出す。段階ごとの所要時間も数える。"""
    W = (("dr", 0.30), ("mo", 0.10), ("idx", 0.05), ("body", 0.10), ("up", 0.45))

    def __init__(self, cb, njobs):
        self.cb, self.n, self.job, self.base = cb, max(1, njobs), 0, 0.0
        self.acc, self.cur, self.t = {}, None, time.time()

    def start_job(self, i):
        self.job = i

    def breakdown(self):
        """{段階: 秒}。直前の段階の分も数え終える。"""
        now = time.time()
        if self.cur is not None:
            self.acc[self.cur] = self.acc.get(self.cur, 0.0) + (now - self.t)
            self.t, self.cur = now, None
        return dict(self.acc)

    def stage(self, name, frac, text):
        now = time.time()
        if self.cur is not None:
            self.acc[self.cur] = self.acc.get(self.cur, 0.0) + (now - self.t)
        self.cur, self.t = name, now
        off = 0.0
        for k, w in self.W:
            if k == name:
                total = (self.job + off + w * min(1.0, max(0.0, frac))) / self.n
                if self.cb:
                    self.cb(min(0.99, total), text)
                return
            off += w


# --------------------------------------------------------------------------- 1 本分の準備

def prepare(job, group, work, dtcp, thumb_key, target, mod, db, log, P, cancel):
    """動画 1 本を変換して、work/stage/00/<group>/ の下に、送るファイルを全部作る。

    戻り値: (相対パスの一覧 ("00/GG/…"。空フォルダは末尾が /), cont_inf の XML 要素, 画質ごとの大きさ・長さ)
    """
    info, prog = job.info, job.program
    stage = os.path.join(work, "stage")
    pre = f"{imp_db.BUCKET}/{group}"
    os.makedirs(os.path.join(stage, pre), exist_ok=True)
    tmp = os.path.join(work, "tmp")
    os.makedirs(tmp, exist_ok=True)
    rels, parts = [], {}
    plan = imp_media.dr_plan(info.duration)
    rec_disk = f"{target.disk_prefix}/{imp_target.ROOT_DIR}/{pre}"

    # --- DR 画質
    log(f"  DR 画質に変換 ({plan['mux'] / 1e6:.1f} Mbps)")
    ts = os.path.join(tmp, "dr.ts")
    imp_media.make_ts(info, "dr", ts, plan, progress=lambda f: P.stage("dr", f, "DR 画質に変換中"), cancel=cancel, station=prog.station)
    files, _ = ni.make_index(ts, "dr")
    log("  DR 画質の本体を暗号化")
    r = imp_media.write_body(ts, f"{rec_disk}/{Q_DR}/0000", plan["mux"], dtcp, os.path.join(stage, pre, Q_DR, "0000"),
                             progress=lambda f: P.stage("body", f * 0.8, "本体を暗号化中"), cancel=cancel)
    os.remove(ts)
    parts["dr"] = dict(size=r["size"], index=ni.index_size(files), dur=int(r["packets"] * 188 * 8 / plan["mux"]))
    imp_media.make_999(r, os.path.join(stage, pre, Q_DR, "0000", "999"))
    rels += [f"{pre}/{Q_DR}/0000/{fl['name']}" for fl in r["files"]] + [f"{pre}/{Q_DR}/0000/999"]
    if len(r["files"]) > 1:
        log(f"  DR 画質の本体は {len(r['files'])} ファイルに分かれます ({r['size'] / 2**30:.2f} GiB)")
    rels += imp_media.write_files(stage, f"{pre}/{Q_DR}/0001", files)
    rels.append(f"{pre}/{Q_DR}/0002/")

    # --- モバイル画質 (サムネイルもこの TS から作る)
    log("  モバイル画質に変換")
    ts = os.path.join(tmp, "mobile.ts")
    imp_media.make_ts(info, "mobile", ts, None, progress=lambda f: P.stage("mo", f, "モバイル画質に変換中"), cancel=cancel, station=prog.station)
    P.stage("idx", 0.0, "索引・サムネイルを作成中")
    kf = ni.keyframes(ts)
    files, _ = ni.make_index(ts, "mobile")
    thumb_size = 0
    if thumb_key:
        log("  サムネイルを作成")
        m, b, _n = nt.make_thumbs(ts, kf, thumb_key)
        rels += imp_media.write_files(stage, f"{pre}/0000/0001", {"002.dat": m})
        rels += imp_media.write_files(stage, f"{pre}/0000/0003", {"004.dat": b})
        thumb_size = len(m) + len(b)
    else:
        log("  サムネイルの鍵が無いので、サムネイル無しで登録します (再生には影響しません)")
    P.stage("idx", 1.0, "索引を作成しました")
    log("  モバイル画質の本体を暗号化")
    r = imp_media.write_body(ts, f"{rec_disk}/{Q_MOBILE}/0000", imp_media.MUX_MOBILE, dtcp,
                             os.path.join(stage, pre, Q_MOBILE, "0000"),
                             progress=lambda f: P.stage("body", 0.8 + f * 0.2, "本体を暗号化中"), cancel=cancel)
    os.remove(ts)
    parts["mo"] = dict(size=r["size"], index=ni.index_size(files), dur=int(r["packets"] * 188 * 8 / imp_media.MUX_MOBILE))
    imp_media.make_999(r, os.path.join(stage, pre, Q_MOBILE, "0000", "999"))
    rels += [f"{pre}/{Q_MOBILE}/0000/{fl['name']}" for fl in r["files"]] + [f"{pre}/{Q_MOBILE}/0000/999"]
    rels += imp_media.write_files(stage, f"{pre}/{Q_MOBILE}/0001", files)
    rels.append(f"{pre}/{Q_MOBILE}/0002/")

    # --- DB のエントリ (cont_id・番組 ID は、登録済みの録画と重ならないように決める)
    start = prog.start or info.mtime
    entry = imp_db.make_entry(prog, pre, db.next_cont_id(start), db.next_evt_id(), start, parts["dr"], parts["mo"], thumb_size)
    with open(os.path.join(stage, pre, "ffffffff.dat"), "wb") as f:
        f.write(mod.build(imp_db.group_file(db.root, entry), level=9, pad=0))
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

def run(target, jobs, opts, log=print, progress=None, cancel=None):
    """動画を録画として登録する。戻り値: 登録した録画の [{rec_path, cont_id, api_id, title, ...}]"""
    if not jobs:
        raise RunError("登録する動画がありません")
    t_start = time.time()
    log_out = log

    def log(s):                                          # すべての行に、開始からの経過時間を付ける
        log_out(f"[{fmt_dur(time.time() - t_start)}] {s}")

    P = Progress(progress, len(jobs))
    log(f"開始: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}")
    log(f"対象: {target.describe()}")
    target.check()
    mod = load_mod(opts)
    dtcp = read_dtcp_id(target, opts)
    thumb_key = None
    try:
        thumb_key = nt.find_key(opts.thumb_key_file)
    except nt.KeyNotFound:
        pass
    db = imp_db.BucketDb.load(target, mod)
    log(f"録画 DB を読み込みました (世代 {max(db.gens)}、{len(db.entries())} 件)")
    busy = [ci.findtext("rec_path") for ci in db.entries() if (ci.findtext("rec_stat") or "Idle") != "Idle"]
    if busy and not opts.allow_busy and target.kind == "ssh" and opts.restart:
        raise RunError("録画中の番組があります。本体の再起動で録画が切れるので、終わってからやり直してください")
    count0 = target.api_count()

    # 動画と番組情報の検査
    for j in jobs:
        j.program = imp_db.validate(j.program)
        if j.info is None:
            j.info = imp_media.probe(j.path)
        imp_media.dr_plan(j.info.duration)                      # 長すぎる動画はここで断る
    db.check_fit([j.program for j in jobs])                     # DB の容量に収まるか (変換を始める前に)
    work_base = opts.work_dir or tempfile.gettempdir()
    os.makedirs(work_base, exist_ok=True)
    need = max(imp_media.estimate(j.info.duration) for j in jobs)
    if shutil.disk_usage(work_base).free < need:
        raise RunError(f"作業フォルダの空きが足りません (約 {need / 2**30:.1f} GiB 必要): {work_base}")
    tfree = target.free_bytes()
    tneed = sum(imp_media.dr_plan(j.info.duration)["mux"] / 8 * j.info.duration * 192 / 188
                + imp_media.MUX_MOBILE / 8 * j.info.duration * 192 / 188 for j in jobs)
    if tfree < tneed * 1.02 + (1 << 28):
        raise RunError(f"nasne の HDD の空きが足りません (空き {tfree / 2**30:.1f} GiB、必要 約 {tneed / 2**30:.1f} GiB)")

    # DB の控え
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(opts.backup_dir, stamp, imp_db.BUCKET)
    os.makedirs(bdir, exist_ok=True)
    for n in imp_db.FACE_GEN + imp_db.FACE_DB:
        with open(os.path.join(bdir, n), "wb") as f:
            f.write(target.read(f"{imp_db.BUCKET}/{n}"))
    log(f"DB の控えを保存しました: {os.path.dirname(bdir)}")

    work = tempfile.mkdtemp(prefix="nasne-import-", dir=work_base)
    stage = os.path.join(work, "stage")
    created, added, results, committed = [], [], [], False
    try:
        for i, job in enumerate(jobs):
            P.start_job(i)
            log(f"[{i + 1}/{len(jobs)}] {os.path.basename(job.path)} → 「{job.program.title}」")
            if not job.program.start:
                job.program.start = job.info.mtime
            taken = list(target.listdir(imp_db.BUCKET)) + [c.split("/")[1] for c in created]
            group = db.next_group(taken)
            rels, entry, parts = prepare(job, group, work, dtcp, thumb_key, target, mod, db, log, P, cancel)
            total = sum(os.path.getsize(os.path.join(stage, r)) for r in rels if not r.endswith("/"))
            dest, verb = ("HDD", "書き込み") if target.kind == "local" else ("nasne", "転送")
            log(f"  {dest} へ{verb} ({total / 2**20:.0f} MiB)")
            created.append(f"{imp_db.BUCKET}/{group}")
            target.put_tree(stage, rels, lambda n: P.stage("up", 0.95 * n / max(1, total), f"{dest} へ{verb}中"), cancel)
            log("  MD5 を照合")
            want = local_md5s(stage, rels, cancel)
            got = target.md5s(list(want), cancel)
            for r, h in want.items():
                if got.get(r) != h:
                    raise RunError(f"{verb}んだファイルが一致しません: {r}" if verb == "書き込み" else f"転送したファイルが一致しません: {r}")
            P.stage("up", 1.0, f"{verb}完了")
            shutil.rmtree(os.path.join(stage, imp_db.BUCKET, group), ignore_errors=True)
            db.add(entry)
            added.append((f"{imp_db.BUCKET}/{group}", entry))
            cid = entry.findtext("cont_id")
            results.append(dict(rec_path=f"{imp_db.BUCKET}/{group}", cont_id=cid, title=job.program.title,
                                api_id=f"{int(cid[:8], 16)}{int(cid[8:], 16):010d}",
                                duration=parts["dr"]["dur"], dr_size=parts["dr"]["size"], mobile_size=parts["mo"]["size"]))
            log(f"  録画 {imp_db.BUCKET}/{group} を送りました")

        # DB が変わっていないか (再生で FW が書き換えることがある)
        gens = imp_db.BucketDb.read_gens(target)
        if gens != db.raw_gens:
            log("変換中に DB が更新されていました。読み直して反映します")
            db = imp_db.BucketDb.load(target, mod)
            used = db.used_paths()
            ids = {c.findtext("cont_id") for c in db.entries()}
            for p, e in added:
                if p in used or e.findtext("cont_id") in ids:
                    raise RunError(f"変換中に同じ番号の録画が作られました ({p})。もう一度実行してください")
                db.add(e)
        face, dbb, genb = db.serialize()
        log("録画 DB を書き込みます")
        if cancel is not None and cancel():
            raise Cancelled("中止しました")
        target.write(f"{imp_db.BUCKET}/{imp_db.FACE_DB[face]}", dbb)
        target.write(f"{imp_db.BUCKET}/{imp_db.FACE_GEN[face]}", genb)
        committed = True

        # 読み戻して確かめる
        chk = imp_db.BucketDb.load(target, mod)
        have = chk.used_paths()
        for p, _ in added:
            if p not in have:
                raise RunError(f"DB を書いたのに {p} が読み戻せません。控え ({os.path.dirname(bdir)}) から戻してください")
        log(f"DB を確認しました (世代 {max(chk.gens)}、{len(chk.entries())} 件)")
    except BaseException:
        if not committed:
            for p in created:
                try:
                    target.remove_group(p)
                except Exception:
                    pass
            if created:
                log("途中まで送ったファイルを削除しました")
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)

    target.finish(opts.restart, log)
    elapsed = time.time() - t_start
    bd = P.breakdown()
    other = max(0.0, elapsed - sum(bd.values()))
    log(f"終了: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}　所要時間 {fmt_dur(elapsed)} (動画 {len(results)} 本、動画の長さの合計 {fmt_dur(sum(j.info.duration for j in jobs))})")
    log("内訳: " + "、".join(f"{STAGE_LABEL[k]} {fmt_dur(bd[k])}" for k, _ in P.W if k in bd) + f"、その他 (接続・DB・再起動など) {fmt_dur(other)}")
    for r in results:
        r["elapsed"] = elapsed
    if count0 is not None and opts.restart and target.kind == "ssh":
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
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--ssh", metavar="HOST", help="sshd を入れた nasne のアドレス")
    g.add_argument("--hdd", metavar="DIR", help="PC にマウントした内蔵 HDD のデータ区画 (直下に 00000015/ がある場所)")
    ap.add_argument("--user", default="root")
    ap.add_argument("--port", type=int, default=22)
    ap.add_argument("--key", help="ssh の秘密鍵 (パスフレーズ無し)。省略すると ssh-agent や既定の鍵")
    ap.add_argument("--sys1", help="--hdd のとき、00110022.dlm のあるディレクトリ (sys1 のマウント先)。省略すると自動で探す")
    ap.add_argument("--dtcp-id", help="DTCP 機器 ID (16 進 10 桁)。省略すると 00110022.dlm から読む")
    ap.add_argument("--nasne-scripts", metavar="DIR", help="SonyNasne-debian の scripts/ の場所")
    ap.add_argument("--thumb-key-file", help="サムネイルの鍵 (16 進のファイル、または thumbnail.dart)")
    ap.add_argument("--work-dir", help="作業フォルダ (動画の長さの数倍の空きが要る)")
    ap.add_argument("--no-restart", action="store_true", help="nasne を再起動しない (DB は次の起動で反映される)")
    ap.add_argument("--check", action="store_true", help="接続・DB・ID の確認だけして終わる")
    ap.add_argument("--title", help="番組名 (動画が 1 本のとき)。省略するとファイル名")
    ap.add_argument("--desc", default="", help="番組概要")
    ap.add_argument("--detail", action="append", default=[], metavar="見出し=本文", help="番組詳細 (複数可)")
    ap.add_argument("--genre", action="append", metavar="大:中", help="ジャンル (16 進 1 桁ずつ。例 3:f=ドラマ。最大 3)")
    ap.add_argument("--channel", help="チャンネル名 (一覧の放送局名)。省略すると、--station の局名、なければ PC取り込み")
    ap.add_argument("--station", type=int, metavar="CH", help="放送局のチャンネル番号 (本体のチャンネル一覧にあるもの。例: 21)。--list-stations で一覧")
    ap.add_argument("--list-stations", action="store_true", help="選べる放送局を表示して終わる")
    ap.add_argument("--start", help="放送日時 (日本時間。例: 2026-12-29 20:00)。省略するとファイルの更新日時")
    ap.add_argument("videos", nargs="*")
    a = ap.parse_args(argv)
    opts = Options(nasne_scripts=a.nasne_scripts, thumb_key_file=a.thumb_key_file, work_dir=a.work_dir, restart=not a.no_restart)
    try:
        if a.dtcp_id:
            opts.dtcp_id = parse_dtcp_id(a.dtcp_id)
        target = (imp_target.SshTarget(a.ssh, a.user, a.key, a.port) if a.ssh else imp_target.LocalTarget(a.hdd, a.sys1))
        if a.check:
            r = preflight(target, opts)
            print(f"録画 {len(r['listing'])} 件、空き {r['free'] / 2**30:.1f} GiB、サムネイルの鍵 {'あり' if r['thumb'] else 'なし'}、"
                  f"録画中 {len(r['busy'])} 件、API 件数 {r['count']}")
            for p, t, s, d in r["listing"]:
                print(f"  {p}  {imp_db.fmt_start(s)}  {d // 60}分  {t}")
            return 0
        if a.list_stations:
            for st in preflight(target, opts)["stations"]:
                print(f"{st.ch_no:>4}  {st.name}  (nw=0x{st.nw_id:04x} ts=0x{st.ts_id:04x} svc=0x{st.svc_id:04x} リモコン {st.one_touch})")
            return 0
        if not a.videos:
            ap.error("動画を指定してください")
        station = pick_station(preflight(target, opts)["stations"], a.station) if a.station is not None else None
        channel = a.channel or (station.name if station and station.name else "PC取り込み")
        start = 0
        if a.start:
            start = imp_db.parse_start(a.start)
        jobs = []
        for v in a.videos:
            info = imp_media.probe(v)
            title = a.title if (a.title and len(a.videos) == 1) else (info.title or os.path.splitext(os.path.basename(v))[0])
            det = [tuple(d.split("=", 1)) if "=" in d else ("番組内容", d) for d in a.detail]
            jobs.append(Job(v, imp_db.Program(title=title, short=a.desc, details=det, genres=_genres(a.genre), channel=channel,
                                              start=start, wide=info.wide, station=station), info))
        res = run(target, jobs, opts, log=lambda s: print(s, flush=True),
                  progress=lambda f, t: print(f"\r  {f * 100:5.1f}%  {t}      ", end="", file=sys.stderr, flush=True))
        print(file=sys.stderr)
        for r in res:
            print(f"登録: {r['rec_path']}  「{r['title']}」  {r['duration'] // 60}分{r['duration'] % 60}秒  (API id {r['api_id']})")
        return 0
    except (RunError, imp_db.DbError, imp_media.MediaError, imp_target.TargetError, ValueError) as e:
        print(f"\nエラー: {e}", file=sys.stderr)
        return 1
    except Cancelled as e:
        print(f"\n{e}", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
