#!/usr/bin/env python3
"""動画を nasne の録画として登録する GUI (Tkinter。Linux / macOS / Windows)。

  1. 登録先を選ぶ: sshd を入れた nasne (ssh)、または PC にマウントした nasne の内蔵 HDD
  2. 登録する動画を追加する
  3. 動画ごとに「タイトル設定」で番組名・番組概要・番組詳細・ジャンル・チャンネル名・放送日時を入れる
  4. 「登録を開始」: 変換 (DR 画質とモバイル画質) → 暗号化 → 送信 → 録画 DB に登録
登録した録画は、公式アプリ・HBe の録画一覧に並び、再生できる。仕組みは docs/62、処理の本体は imp_run.py。

「セット保存」をオンにすると、変換したものを動画 1 本ごとの zip (セット。imp_set.py) にも残す。個体に依らないので暗号化はしない。
「変換だけして保存」なら nasne に送らない (登録先の指定も要らない)。保存したセットは、動画と同じ「追加」で読み込めて、
変換を飛ばしてそのまま nasne に送れる。

nasne は DB の反映のために再起動する (約 30 秒。録画・ダビング中は避ける)。内蔵 HDD を PC に挿した場合は再起動不要で、
HDD を本体に戻せば反映される。登録の前に DB の控え (data/backup/) を取る。機器 ID は保存せず、ログにも出さない。
"""
from __future__ import annotations

import datetime
import json
import os
import queue
import sys
import threading
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import imp_db       # noqa: E402
import imp_log      # noqa: E402
import imp_media    # noqa: E402
import imp_run      # noqa: E402
import imp_set      # noqa: E402
import imp_target   # noqa: E402
import nasne_thumb  # noqa: E402

SETTINGS = os.path.join(imp_target.DATA_DIR, "gui_settings.json")
GENRE_NONE = "(なし)"
STATION_NONE = "指定しない (031 として登録)"
GENRE_ITEMS = [GENRE_NONE] + [f"{v}" for k, v in imp_db.GENRES.items()]
GENRE_BY_LABEL = {v: k for k, v in imp_db.GENRES.items()}
KNOWN_ERRORS = (imp_run.RunError, imp_db.DbError, imp_media.MediaError, imp_target.TargetError, imp_set.SetError, ValueError)
VIDEO_EXTS = " ".join("*" + s for s in imp_run.VIDEO_SUFFIXES)
VIDEO_TYPES = [("動画・セット (zip)", VIDEO_EXTS + " *.zip"), ("動画", VIDEO_EXTS), ("変換済みのセット (zip)", "*.zip"), ("すべてのファイル", "*.*")]


# --------------------------------------------------------------------------- 設定

def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_settings(d):
    try:
        os.makedirs(imp_target.DATA_DIR, exist_ok=True)
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
            f.write("\n")
        imp_target.give_to_invoker(imp_target.DATA_DIR)       # sudo で起動したときも、普通の起動で書き直せるように
    except Exception:
        pass                                              # 設定は利便のため。作業は止めない


def human_dur(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def human_size(n):
    return f"{n / 2**30:.1f} GiB" if n >= 2**30 else f"{n / 2**20:.0f} MiB"


def detect_disks(roots=None, mounts=None):
    """録画 DB (00000015/00) のあるマウント先の候補。

    自動マウントの置き場 (``/media/<ユーザー>/`` など。sudo で起動しても元のユーザーの分を見る) の直下と、
    Linux では /proc/mounts にあるブロックデバイスのマウント先 (場所は問わない) を見る。roots / mounts はテスト用。
    """
    dlm = imp_target.dlm_module()
    cands = []
    for base in (dlm.media_roots() if roots is None else roots):
        try:
            cands += [os.path.join(base, n) for n in sorted(os.listdir(base))]
        except OSError:
            pass
    cands += dlm.block_mounts() if mounts is None else mounts
    if sys.platform == "win32":
        cands += [f"{c}:\\" for c in "DEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(f"{c}:\\")]
    found, seen = [], set()
    for r in cands:
        key = os.path.realpath(r)
        if key in seen:
            continue
        seen.add(key)
        try:
            if os.path.isdir(os.path.join(r, imp_target.ROOT_DIR, imp_db.BUCKET)):
                found.append(r)
        except OSError:
            pass
    return found


# --------------------------------------------------------------------------- タイトル設定画面

def hide_hidden_files(root):
    """ファイル・フォルダの選択画面で、隠しファイル (.で始まる名前) を最初は出さない。
    Linux の Tk の選択画面は、何もしないと全部出る (「隠しファイルを表示」のチェックで切り替えられるようになる)。
    macOS・Windows は OS の選択画面を使うので、何もしない。"""
    if root.tk.call("tk", "windowingsystem") != "x11":
        return
    try:
        root.tk.call("tk_getOpenFile", "-nonexistent-option")    # 選択画面の定義だけを読み込ませる (必ず失敗する)
    except tk.TclError:
        pass
    root.tk.call("set", "::tk::dialog::file::showHiddenBtn", "1")
    root.tk.call("set", "::tk::dialog::file::showHiddenVar", "0")


class ProgramDialog(tk.Toplevel):
    """動画 1 本の、番組名・番組情報を入力する画面。OK すると self.result に Program が入る。"""

    def __init__(self, parent, job, apply_all=None, stations=()):
        super().__init__(parent)
        self.title("タイトル設定 — 番組名・番組情報")
        self.transient(parent)
        self.resizable(True, True)
        self.job, self.result, self.apply_all = job, None, apply_all
        p = job.program
        self.rows = [list(r) for r in p.details]
        pad = dict(padx=8, pady=4)

        info = job.info
        ttk.Label(self, text=f"{'セット' if job.is_set else '動画'}: {os.path.basename(job.path)}", font=("", 10, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", **pad)
        if job.is_set:
            pk = job.pack
            det = (f"変換済みのセット　長さ {human_dur(info.duration)}　DR {pk.dr['mux'] / 1e6:.1f} Mbps / モバイル {pk.mobile['mux'] / 1e6:.1f} Mbps　"
                   f"{'サムネイルあり' if pk.thumb else 'サムネイルなし'}\n映像と音声は変換済みです。番組名などは変えられます "
                   f"(放送局を変えると、一覧に出る局の表示だけが変わります)")
        else:
            det = f"長さ {human_dur(info.duration)}　{info.width}×{info.height}　{'音声あり' if info.has_audio else '音声なし (無音の音声を付けます)'}"
            try:
                mux = imp_media.dr_plan(info.duration)["mux"]
                if mux < imp_media.MUX_DR_MAX:
                    det += f"\n長い動画のため、DR 画質のビットレートを {mux / 1e6:.1f} Mbps に下げて作ります (本体の大きさの上限に収めるため)"
            except imp_media.MediaError as e:
                det += f"\n{e}"
        ttk.Label(self, text=det, foreground="#555").grid(row=1, column=0, columnspan=3, sticky="w", padx=8)

        body = ttk.Frame(self)
        body.grid(row=2, column=0, columnspan=3, sticky="nsew", **pad)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        body.columnconfigure(1, weight=1)
        r = 0

        ttk.Label(body, text="番組名").grid(row=r, column=0, sticky="ne", pady=3)
        self.v_title = tk.StringVar(value=p.title)
        ttk.Entry(body, textvariable=self.v_title).grid(row=r, column=1, columnspan=2, sticky="ew", pady=3)
        r += 1
        ttk.Label(body, text="番組概要").grid(row=r, column=0, sticky="ne", pady=3)
        self.t_short = tk.Text(body, height=3, width=60, wrap="word", undo=True)
        self.t_short.insert("1.0", p.short)
        self.t_short.grid(row=r, column=1, columnspan=2, sticky="ew", pady=3)
        r += 1

        ttk.Label(body, text="番組詳細").grid(row=r, column=0, sticky="ne", pady=3)
        box = ttk.Frame(body)
        box.grid(row=r, column=1, columnspan=2, sticky="nsew", pady=3)
        body.rowconfigure(r, weight=1)
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.lb = tk.Listbox(box, height=4, exportselection=False)
        self.lb.grid(row=0, column=0, rowspan=3, sticky="nsew")
        sb = ttk.Scrollbar(box, command=self.lb.yview)
        sb.grid(row=0, column=1, rowspan=3, sticky="ns")
        self.lb.configure(yscrollcommand=sb.set)
        ttk.Button(box, text="追加", command=self._row_add).grid(row=0, column=2, padx=(6, 0), sticky="ew")
        ttk.Button(box, text="選択を更新", command=self._row_update).grid(row=1, column=2, padx=(6, 0), sticky="ew")
        ttk.Button(box, text="削除", command=self._row_del).grid(row=2, column=2, padx=(6, 0), sticky="ew")
        self.lb.bind("<<ListboxSelect>>", self._row_select)
        r += 1
        ttk.Label(body, text="　見出し").grid(row=r, column=0, sticky="e")
        self.v_dname = tk.StringVar(value="番組内容")
        ttk.Entry(body, textvariable=self.v_dname).grid(row=r, column=1, columnspan=2, sticky="ew", pady=2)
        r += 1
        ttk.Label(body, text="　本文").grid(row=r, column=0, sticky="ne")
        self.t_detail = tk.Text(body, height=5, width=60, wrap="word", undo=True)
        self.t_detail.grid(row=r, column=1, columnspan=2, sticky="nsew", pady=2)
        body.rowconfigure(r, weight=1)
        r += 1
        ttk.Label(body, text="　見出しは「番組内容」「出演者」「制作」などの小見出し。1 項目ずつ入力して「追加」(最大 8)。",
                  foreground="#666").grid(row=r, column=1, columnspan=2, sticky="w")
        r += 1

        ttk.Label(body, text="ジャンル").grid(row=r, column=0, sticky="e", pady=3)
        gf = ttk.Frame(body)
        gf.grid(row=r, column=1, columnspan=2, sticky="w", pady=3)
        self.v_gn = []
        cur = [imp_db.GENRES.get(c1) for c1, _ in p.genres] + [None] * imp_db.MAX_GENRES
        for i in range(imp_db.MAX_GENRES):
            v = tk.StringVar(value=cur[i] or GENRE_NONE)
            ttk.Combobox(gf, textvariable=v, values=GENRE_ITEMS, state="readonly", width=18).grid(row=0, column=i, padx=(0, 6))
            self.v_gn.append(v)
        r += 1

        ttk.Label(body, text="放送局").grid(row=r, column=0, sticky="e", pady=3)
        self.st_items = [None] + list(stations)
        if p.station is not None and not any(s.ids() == p.station.ids() for s in stations):
            self.st_items.append(p.station)                    # 接続確認の前でも、設定済みの局は選んだまま残す
        self.v_st = tk.StringVar()
        self.cb_st = ttk.Combobox(body, textvariable=self.v_st, state="readonly", width=34,
                                  values=[STATION_NONE] + [s.label() for s in self.st_items[1:]])
        self.cb_st.grid(row=r, column=1, sticky="w", pady=3)
        k = next((i for i, s in enumerate(self.st_items) if s is not None and p.station is not None and s.ids() == p.station.ids()), 0)
        self.cb_st.current(k)
        self._st_prev = self.st_items[k].name if k else ""
        self.cb_st.bind("<<ComboboxSelected>>", self._on_station)
        ttk.Label(body, text="本体のチャンネル一覧から選びます" if stations else "登録先を「接続確認」すると選べます",
                  foreground="#666").grid(row=r, column=2, sticky="w")
        r += 1

        ttk.Label(body, text="チャンネル名").grid(row=r, column=0, sticky="e", pady=3)
        self.v_ch = tk.StringVar(value=p.channel)
        ttk.Entry(body, textvariable=self.v_ch, width=24).grid(row=r, column=1, sticky="w", pady=3)
        ttk.Label(body, text="一覧に出る放送局名", foreground="#666").grid(row=r, column=2, sticky="w")
        r += 1

        ttk.Label(body, text="放送日時").grid(row=r, column=0, sticky="e", pady=3)
        df = ttk.Frame(body)
        df.grid(row=r, column=1, columnspan=2, sticky="w", pady=3)
        self.v_start = tk.StringVar(value=imp_db.fmt_start(p.start or info.mtime))
        ttk.Entry(df, textvariable=self.v_start, width=18).pack(side="left")
        ttk.Button(df, text="ファイルの日時", command=lambda: self.v_start.set(imp_db.fmt_start(info.mtime))).pack(side="left", padx=4)
        ttk.Button(df, text="現在", command=lambda: self.v_start.set(imp_db.fmt_start(int(datetime.datetime.now().timestamp())))).pack(side="left")
        ttk.Label(df, text="　日本時間。例: 2026-12-29 20:00", foreground="#666").pack(side="left")
        r += 1

        ttk.Label(body, text="画面の縦横比").grid(row=r, column=0, sticky="e", pady=3)
        af = ttk.Frame(body)
        af.grid(row=r, column=1, columnspan=2, sticky="w", pady=3)
        self.v_wide = tk.BooleanVar(value=p.wide)
        ttk.Radiobutton(af, text="16:9", variable=self.v_wide, value=True).pack(side="left")
        ttk.Radiobutton(af, text="4:3", variable=self.v_wide, value=False).pack(side="left", padx=8)
        ttk.Label(af, text="(変換済み。一覧の表示用の値です)" if job.is_set else
                  f"(動画は {info.width * info.sar[0] / (info.height * info.sar[1]):.2f}:1 → 黒帯を付けて収めます)", foreground="#666").pack(side="left")

        bf = ttk.Frame(self)
        bf.grid(row=3, column=0, columnspan=3, sticky="ew", padx=8, pady=8)
        if apply_all:
            ttk.Button(bf, text="放送局・チャンネル名・ジャンルを全動画に適用", command=self._apply_all).pack(side="left")
        ttk.Button(bf, text="キャンセル", command=self.destroy).pack(side="right")
        ttk.Button(bf, text="OK", command=self._ok, default="active").pack(side="right", padx=6)
        self.bind("<Escape>", lambda e: self.destroy())
        self._refresh_rows()
        self.geometry("720x640")
        self.minsize(600, 560)
        try:
            self.wait_visibility()                          # 表示される前の grab は、環境によって失敗する (window not viewable)
            self.grab_set()
        except tk.TclError:
            pass                                            # 親の操作を止められないだけ。入力はできる
        self.focus_set()

    # --- 番組詳細の行
    def _refresh_rows(self, sel=None):
        self.lb.delete(0, "end")
        for n, b in self.rows:
            self.lb.insert("end", f"{n}: {b.splitlines()[0][:50] if b else ''}")
        if sel is not None and 0 <= sel < len(self.rows):
            self.lb.selection_set(sel)

    def _fields(self):
        return self.v_dname.get().strip(), self.t_detail.get("1.0", "end").strip()

    def _row_add(self):
        n, b = self._fields()
        if not (n or b):
            return
        if len(self.rows) >= imp_db.MAX_DETAILS:
            messagebox.showwarning("番組詳細", f"番組詳細は {imp_db.MAX_DETAILS} 項目までです", parent=self)
            return
        self.rows.append([n or "番組内容", b])
        self._refresh_rows(len(self.rows) - 1)
        self.t_detail.delete("1.0", "end")

    def _row_update(self):
        s = self.lb.curselection()
        if s:
            n, b = self._fields()
            self.rows[s[0]] = [n or "番組内容", b]
            self._refresh_rows(s[0])

    def _row_del(self):
        s = self.lb.curselection()
        if s:
            del self.rows[s[0]]
            self._refresh_rows(min(s[0], len(self.rows) - 1))

    def _row_select(self, _e=None):
        s = self.lb.curselection()
        if s:
            n, b = self.rows[s[0]]
            self.v_dname.set(n)
            self.t_detail.delete("1.0", "end")
            self.t_detail.insert("1.0", b)

    # --- 確定
    def _genres(self):
        return [(GENRE_BY_LABEL[v.get()], "f") for v in self.v_gn if v.get() in GENRE_BY_LABEL]

    def _station(self):
        return self.st_items[max(0, self.cb_st.current())]

    def _on_station(self, _e=None):
        """局を選んだら、チャンネル名を局名にする (名前を自分で変えていたら、そのまま)。"""
        st = self._station()
        name = self.v_ch.get().strip()
        if not name or name in (self._st_prev, "PC取り込み"):
            self.v_ch.set(st.name if st is not None and st.name else "PC取り込み")
        self._st_prev = st.name if st is not None else ""

    def _program(self):
        rows = [tuple(x) for x in self.rows]               # 入力欄だけにある内容は「追加」されるまで入れない (_ok で確認する)
        return imp_db.validate(imp_db.Program(
            title=self.v_title.get(), short=self.t_short.get("1.0", "end"), details=rows, genres=self._genres(),
            channel=self.v_ch.get(), start=imp_db.parse_start(self.v_start.get()), wide=bool(self.v_wide.get()),
            station=self._station()))

    def _ok(self):
        n, b = self._fields()
        if b and not self.lb.curselection() and not any(r[1] == b for r in self.rows):
            if messagebox.askyesno("番組詳細", "入力中の番組詳細がまだ「追加」されていません。追加してから OK しますか？", parent=self):
                self._row_add()
        try:
            self.result = self._program()
        except ValueError as e:
            messagebox.showwarning("入力を確認してください", str(e), parent=self)
            return
        self.destroy()

    def _apply_all(self):
        try:
            prog = self._program()
        except ValueError as e:
            messagebox.showwarning("入力を確認してください", str(e), parent=self)
            return
        self.apply_all(prog.channel, prog.genres, prog.station)
        messagebox.showinfo("適用", "他の動画にも、放送局・チャンネル名・ジャンルを適用しました", parent=self)


# --------------------------------------------------------------------------- 本体の画面

class ImportApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("nasne 録画取り込み — 動画を録画として登録")
        hide_hidden_files(self)
        self.geometry("900x960")
        self.minsize(780, 760)
        self.q = queue.Queue()
        self.cancel_ev = threading.Event()
        self.logfile = imp_log.LogFile()
        self.running = False
        self.jobs = []                                     # imp_run.Job
        self.stations = []                                 # 接続確認で得た、選べる放送局 (imp_db.Station)
        st = load_settings()
        self.v_kind = tk.StringVar(value=st.get("kind", "ssh"))
        self.v_host = tk.StringVar(value=st.get("host", ""))
        self.v_user = tk.StringVar(value=st.get("user", "root"))
        self.v_key = tk.StringVar(value=st.get("key", ""))
        self.v_port = tk.StringVar(value=str(st.get("port", 22)))
        self.v_hdd = tk.StringVar(value=st.get("hdd", ""))
        self.v_sys1 = tk.StringVar(value=st.get("sys1", ""))
        self.v_id = tk.StringVar(value="")                 # 保存しない
        self.v_work = tk.StringVar(value=st.get("work", ""))
        self.v_thumbkey = tk.StringVar(value=st.get("thumbkey", ""))
        self.v_scripts = tk.StringVar(value=st.get("scripts", ""))
        self.v_restart = tk.BooleanVar(value=st.get("restart", True))
        self.v_verbose = tk.BooleanVar(value=st.get("verbose", False))
        self.v_tailpad = tk.BooleanVar(value=st.get("tailpad", False))          # 変換のとき末尾に余白を足す
        self.v_tailindex = tk.BooleanVar(value=st.get("tailindex", True))       # モバイル画質の索引の末尾に終端の目印を足す
        self.has_nvidia = imp_media.nvidia_available()
        self.v_gpu = tk.BooleanVar(value=self.has_nvidia and st.get("gpu", False))
        self.v_saveset = tk.BooleanVar(value=st.get("saveset", False))          # 変換したセット (zip) を保存する
        self.v_savemode = tk.StringVar(value=st.get("savemode", "both") if st.get("savemode") in ("both", "only") else "both")
        self.v_savedir = tk.StringVar(value=st.get("savedir", ""))
        self._run_only = False                              # 実行中のものが「変換だけして保存」か
        self._build()
        self._on_kind()
        self._on_saveset()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)

    # --- 画面の組み立て
    def _build(self):
        pad = dict(padx=8, pady=4)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self.rowconfigure(6, weight=1)

        tgt = ttk.LabelFrame(self, text="1. 登録先")
        tgt.grid(row=0, column=0, sticky="ew", **pad)
        tgt.columnconfigure(1, weight=1)
        kf = ttk.Frame(tgt)
        kf.grid(row=0, column=0, columnspan=4, sticky="w", padx=6, pady=2)
        ttk.Radiobutton(kf, text="sshd を入れた nasne", variable=self.v_kind, value="ssh", command=self._on_kind).pack(side="left")
        ttk.Radiobutton(kf, text="PC にマウントした nasne の内蔵 HDD", variable=self.v_kind, value="hdd", command=self._on_kind).pack(side="left", padx=14)

        self.f_ssh = ttk.Frame(tgt)
        self.f_ssh.grid(row=1, column=0, columnspan=4, sticky="ew", padx=6)
        self.f_ssh.columnconfigure(1, weight=1)
        ttk.Label(self.f_ssh, text="アドレス").grid(row=0, column=0, sticky="e")
        ttk.Entry(self.f_ssh, textvariable=self.v_host).grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        ttk.Label(self.f_ssh, text="ユーザー").grid(row=0, column=2, sticky="e")
        ttk.Entry(self.f_ssh, textvariable=self.v_user, width=10).grid(row=0, column=3, padx=4)
        ttk.Label(self.f_ssh, text="ssh の鍵").grid(row=1, column=0, sticky="e")
        ttk.Entry(self.f_ssh, textvariable=self.v_key).grid(row=1, column=1, sticky="ew", padx=4, pady=2)
        ttk.Button(self.f_ssh, text="選択…", command=lambda: self._pick_file(self.v_key, "ssh の秘密鍵")).grid(row=1, column=2)
        ttk.Label(self.f_ssh, text="ポート").grid(row=1, column=3, sticky="e")
        ttk.Entry(self.f_ssh, textvariable=self.v_port, width=6).grid(row=1, column=4, padx=4)
        ttk.Label(self.f_ssh, text="鍵は空欄なら ssh-agent / 既定の鍵を使います (パスワード認証は使えません)", foreground="#666").grid(
            row=2, column=1, columnspan=4, sticky="w")

        self.f_hdd = ttk.Frame(tgt)
        self.f_hdd.grid(row=2, column=0, columnspan=4, sticky="ew", padx=6)
        self.f_hdd.columnconfigure(1, weight=1)
        ttk.Label(self.f_hdd, text="データ区画").grid(row=0, column=0, sticky="e")
        ttk.Entry(self.f_hdd, textvariable=self.v_hdd).grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        ttk.Button(self.f_hdd, text="選択…", command=lambda: self._pick_dir(self.v_hdd, "内蔵 HDD のデータ区画 (00000015 がある場所)")).grid(row=0, column=2)
        ttk.Button(self.f_hdd, text="自動検出", command=self._detect).grid(row=0, column=3, padx=4)
        ttk.Label(self.f_hdd, text="sys1 の場所").grid(row=1, column=0, sticky="e")
        ttk.Entry(self.f_hdd, textvariable=self.v_sys1).grid(row=1, column=1, sticky="ew", padx=4, pady=2)
        ttk.Button(self.f_hdd, text="選択…", command=lambda: self._pick_dir(self.v_sys1, "00110022.dlm のある場所 (sys1)")).grid(row=1, column=2)
        ttk.Label(self.f_hdd, text="DTCP ID").grid(row=2, column=0, sticky="e")
        ttk.Entry(self.f_hdd, textvariable=self.v_id, show="•", width=16).grid(row=2, column=1, sticky="w", padx=4, pady=2)
        ttk.Label(self.f_hdd, text="sys1 が無いときだけ。基板裏面の DTCP ラベルの 16 進 10 桁 (保存しません)", foreground="#666").grid(
            row=3, column=1, columnspan=3, sticky="w")

        cf = ttk.Frame(tgt)
        cf.grid(row=3, column=0, columnspan=4, sticky="ew", padx=6, pady=4)
        ttk.Button(cf, text="接続確認 (登録済みの録画を読む)", command=self._check).pack(side="left")
        self.b_fix = ttk.Button(cf, text="取り込み済みの録画の索引を直す", command=self._fix_tail)
        self.b_fix.pack(side="left", padx=(8, 0))
        self.v_conn = tk.StringVar(value="")
        ttk.Label(cf, textvariable=self.v_conn).pack(side="left", padx=10)

        ex = ttk.LabelFrame(self, text="登録済みの録画 (参考)")
        ex.grid(row=1, column=0, sticky="ew", **pad)
        ex.columnconfigure(0, weight=1)
        self.tv_ex = ttk.Treeview(ex, columns=("path", "when", "dur", "title"), show="headings", height=4)
        for c, t, w in (("path", "場所", 60), ("when", "放送日時", 150), ("dur", "長さ", 60), ("title", "番組名", 560)):
            self.tv_ex.heading(c, text=t)
            self.tv_ex.column(c, width=w, anchor="w", stretch=(c == "title"))
        self.tv_ex.grid(row=0, column=0, sticky="ew")
        sb = ttk.Scrollbar(ex, command=self.tv_ex.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tv_ex.configure(yscrollcommand=sb.set)

        vf = ttk.LabelFrame(self, text="2. 登録する動画・変換済みのセット (ダブルクリックで「タイトル設定」)")
        vf.grid(row=2, column=0, sticky="nsew", **pad)
        vf.columnconfigure(0, weight=1)
        vf.rowconfigure(0, weight=1)
        self.tv = ttk.Treeview(vf, columns=("title", "kind", "file", "dur", "wide"), show="headings", height=5, selectmode="browse")
        for c, t, w in (("title", "番組名", 280), ("kind", "種別", 50), ("file", "ファイル", 240), ("dur", "長さ", 60), ("wide", "縦横比", 60)):
            self.tv.heading(c, text=t)
            self.tv.column(c, width=w, minwidth=w if c in ("kind", "dur", "wide") else 120, anchor="w", stretch=c in ("title", "file"))
        self.tv.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(vf, command=self.tv.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.bind("<Double-1>", lambda e: self._edit())
        bf = ttk.Frame(vf)
        bf.grid(row=0, column=2, sticky="n", padx=6)
        ttk.Button(bf, text="動画・セットを追加…", command=self._add).pack(fill="x", pady=2)
        ttk.Button(bf, text="フォルダを追加…", command=self._add_folder).pack(fill="x", pady=2)
        ttk.Button(bf, text="タイトル設定…", command=self._edit).pack(fill="x", pady=2)
        ttk.Button(bf, text="削除", command=self._remove).pack(fill="x", pady=2)

        sf = ttk.LabelFrame(self, text="セット保存 (変換したものを zip に残す)")
        sf.grid(row=3, column=0, sticky="ew", **pad)
        sf.columnconfigure(1, weight=1)
        ttk.Checkbutton(sf, text="変換したセットを zip で保存する (動画 1 本につき 1 つ。個体に依らないので暗号化しません)",
                        variable=self.v_saveset, command=self._on_saveset).grid(row=0, column=0, columnspan=3, sticky="w", padx=6, pady=2)
        mf = ttk.Frame(sf)
        mf.grid(row=1, column=0, columnspan=3, sticky="w", padx=26)
        self.rb_both = ttk.Radiobutton(mf, text="nasne に送りつつ保存", variable=self.v_savemode, value="both", command=self._on_saveset)
        self.rb_both.pack(side="left")
        self.rb_only = ttk.Radiobutton(mf, text="変換だけして保存 (nasne には送らない。登録先の指定は要らない)", variable=self.v_savemode,
                                       value="only", command=self._on_saveset)
        self.rb_only.pack(side="left", padx=14)
        ttk.Label(sf, text="保存先").grid(row=2, column=0, sticky="e")
        self.e_savedir = ttk.Entry(sf, textvariable=self.v_savedir)
        self.e_savedir.grid(row=2, column=1, sticky="ew", padx=4, pady=2)
        self.b_savedir = ttk.Button(sf, text="選択…", command=lambda: self._pick_dir(self.v_savedir, "セット (zip) の保存先フォルダ"))
        self.b_savedir.grid(row=2, column=2, padx=4)
        ttk.Label(sf, text="保存したセットは「動画・セットを追加…」で選ぶと、変換を飛ばしてそのまま nasne に送れます。空き容量は動画の DR 画質の大きさ + 2 割ほど要ります",
                  foreground="#666").grid(row=3, column=1, columnspan=2, sticky="w")

        op = ttk.LabelFrame(self, text="詳細設定")
        op.grid(row=4, column=0, sticky="ew", **pad)
        op.columnconfigure(1, weight=1)
        ttk.Label(op, text="作業フォルダ").grid(row=0, column=0, sticky="e")
        ttk.Entry(op, textvariable=self.v_work).grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        ttk.Button(op, text="選択…", command=lambda: self._pick_dir(self.v_work, "作業フォルダ (変換の途中経過を置く。空きが要る)")).grid(row=0, column=2, padx=4)
        ttk.Label(op, text="空欄で OS の一時フォルダ。動画 1 本あたり、DR 画質の 2 倍強の空きが要ります", foreground="#666").grid(row=1, column=1, columnspan=2, sticky="w")
        ttk.Label(op, text="サムネイルの鍵").grid(row=2, column=0, sticky="e")
        ttk.Entry(op, textvariable=self.v_thumbkey).grid(row=2, column=1, sticky="ew", padx=4, pady=2)
        ttk.Button(op, text="選択…", command=lambda: self._pick_file(self.v_thumbkey, "サムネイルの鍵 (16 進のファイル / thumbnail.dart)")).grid(row=2, column=2, padx=4)
        try:
            nasne_thumb.find_key()
            hint = "空欄で自動検出 (見つかっています)"
        except nasne_thumb.KeyNotFound:
            hint = "空欄で自動検出 (今は見つかっていません。無くても登録できますが、一覧にサムネイルが出ません)"
        ttk.Label(op, text=hint, foreground="#666").grid(row=3, column=1, columnspan=2, sticky="w")
        ttk.Label(op, text="姉妹リポジトリ").grid(row=4, column=0, sticky="e")
        ttk.Entry(op, textvariable=self.v_scripts).grid(row=4, column=1, sticky="ew", padx=4, pady=2)
        ttk.Button(op, text="選択…", command=lambda: self._pick_dir(self.v_scripts, "SonyNasne-debian の scripts/")).grid(row=4, column=2, padx=4)
        ttk.Label(op, text="SonyNasne-debian の scripts/ (空欄で ../SonyNasne-debian/scripts を探します)", foreground="#666").grid(row=5, column=1, columnspan=2, sticky="w")
        self.cb_restart = ttk.Checkbutton(op, text="登録後に nasne を再起動する (DB の反映に必要。約 30 秒。録画・ダビング中は避ける)", variable=self.v_restart)
        self.cb_restart.grid(row=6, column=0, columnspan=3, sticky="w", padx=6, pady=2)
        self.cb_gpu = ttk.Checkbutton(op, variable=self.v_gpu, text="NVIDIA GPU を使う (デコードとモバイル画質の変換。DR 画質は CPU)"
                                      + ("" if self.has_nvidia else " — この PC では使えません"))
        self.cb_gpu.grid(row=7, column=0, columnspan=3, sticky="w", padx=6, pady=2)
        if not self.has_nvidia:
            self.cb_gpu.state(["disabled"])
        ttk.Checkbutton(op, variable=self.v_verbose, text="詳しいログ (ffmpeg の出力と、30 秒ごとの進み具合・残り時間)").grid(
            row=8, column=0, columnspan=3, sticky="w", padx=6, pady=2)
        ttk.Checkbutton(op, variable=self.v_tailindex, text="索引の末尾に終端の目印を足す (公式アプリが末尾を約 2 秒短く再生するのを避ける。映像は変えません)").grid(
            row=9, column=0, columnspan=3, sticky="w", padx=6, pady=2)
        ttk.Checkbutton(op, variable=self.v_tailpad, text=f"末尾に {imp_media.TAIL_PAD:g} 秒の余白を足す (映像を変えます。上の索引の方法で足りるので、通常は不要。"
                        "最後の絵の静止と無音。動画から変換するときだけ)").grid(row=10, column=0, columnspan=3, sticky="w", padx=6, pady=2)

        rf = ttk.Frame(self)
        rf.grid(row=5, column=0, sticky="ew", **pad)
        rf.columnconfigure(1, weight=1)
        self.b_start = ttk.Button(rf, text="登録を開始", command=self._start)
        self.b_start.grid(row=0, column=0, padx=(0, 8))
        self.pb = ttk.Progressbar(rf, maximum=1000)
        self.pb.grid(row=0, column=1, sticky="ew")
        self.b_cancel = ttk.Button(rf, text="中止", command=self._cancel, state="disabled")
        self.b_cancel.grid(row=0, column=2, padx=(8, 0))
        self.v_status = tk.StringVar(value="登録先と動画を選んでください")
        ttk.Label(rf, textvariable=self.v_status).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 0))

        lf = ttk.LabelFrame(self, text="ログ")
        lf.grid(row=6, column=0, sticky="nsew", **pad)
        lf.columnconfigure(0, weight=1)
        lf.rowconfigure(0, weight=1)
        self.log = tk.Text(lf, height=8, wrap="word", state="disabled")
        self.log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(lf, command=self.log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log.configure(yscrollcommand=sb.set)

    # --- 小さな操作
    def _on_kind(self):
        ssh = self.v_kind.get() == "ssh"
        (self.f_ssh if ssh else self.f_hdd).grid()
        (self.f_hdd if ssh else self.f_ssh).grid_remove()
        self.cb_restart.state(["!disabled"] if ssh else ["disabled"])

    def _on_saveset(self):
        """セット保存のスイッチ・モードに合わせて、入力欄と開始ボタンの表示を変える。"""
        on = bool(self.v_saveset.get())
        for w in (self.rb_both, self.rb_only, self.e_savedir, self.b_savedir):
            w.state(["!disabled"] if on else ["disabled"])
        if not self.running:
            self.b_start.configure(text="変換して保存を開始" if on and self.v_savemode.get() == "only" else "登録を開始")

    def _pick_file(self, var, title):
        p = filedialog.askopenfilename(title=title, parent=self)
        if p:
            var.set(p)

    def _pick_dir(self, var, title):
        p = filedialog.askdirectory(title=title, parent=self)
        if p:
            var.set(p)

    def _detect(self):
        found = detect_disks()
        if not found:
            messagebox.showinfo("自動検出", "録画 DB (00000015/00) のある場所が見つかりませんでした。\n"
                                "内蔵 HDD のデータ区画 (XFS) をマウントして、その場所を「選択…」で指定してください。", parent=self)
            return
        self.v_hdd.set(found[0])
        self._log_line(f"検出: {', '.join(found)}")
        if not self.v_sys1.get().strip() and not self.v_id.get().strip():
            p = imp_target.dlm_module().find_sys1_dlm(found[0])
            self._log_line(f"機器 ID の元 ({imp_target.DLM_NAME}): {p}" if p else
                           f"機器 ID の元 ({imp_target.DLM_NAME}) が見つかりません。sys1 をマウントするか、sys1 の場所か DTCP ID を入れてください")
        if len(found) > 1:
            messagebox.showinfo("自動検出", "複数見つかりました。先頭を選びました:\n" + "\n".join(found), parent=self)

    def _log_line(self, s):
        self.log.configure(state="normal")
        self.log.insert("end", s + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")
        self.logfile.write(s)

    def _save(self):
        save_settings(dict(kind=self.v_kind.get(), host=self.v_host.get(), user=self.v_user.get(), key=self.v_key.get(),
                           port=self.v_port.get(), hdd=self.v_hdd.get(), sys1=self.v_sys1.get(), work=self.v_work.get(),
                           thumbkey=self.v_thumbkey.get(), scripts=self.v_scripts.get(), restart=bool(self.v_restart.get()),
                           gpu=bool(self.v_gpu.get()), verbose=bool(self.v_verbose.get()), tailpad=bool(self.v_tailpad.get()), tailindex=bool(self.v_tailindex.get()), saveset=bool(self.v_saveset.get()), savemode=self.v_savemode.get(), savedir=self.v_savedir.get()))

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("終了", "登録の途中です。中止して終了しますか？", parent=self):
                return
            self.cancel_ev.set()
        self._save()
        self.destroy()

    # --- 対象・オプション
    def make_target(self):
        if self.v_kind.get() == "ssh":
            host = self.v_host.get().strip()
            if not host:
                raise imp_run.RunError("nasne のアドレスを入力してください")
            try:
                port = int(self.v_port.get() or 22)
            except ValueError:
                raise imp_run.RunError("ポートは数字で入力してください")
            return imp_target.SshTarget(host, self.v_user.get(), self.v_key.get().strip() or None, port)
        hdd = self.v_hdd.get().strip()
        if not hdd:
            raise imp_run.RunError("内蔵 HDD のデータ区画 (00000015 がある場所) を選んでください")
        return imp_target.LocalTarget(hdd, self.v_sys1.get().strip() or None)

    def make_options(self):
        o = imp_run.Options(nasne_scripts=self.v_scripts.get().strip() or None, thumb_key_file=self.v_thumbkey.get().strip() or None,
                            work_dir=self.v_work.get().strip() or None, restart=bool(self.v_restart.get()),
                            gpu=bool(self.v_gpu.get()), verbose=bool(self.v_verbose.get()),
                            tail_pad=imp_media.TAIL_PAD if self.v_tailpad.get() else 0.0, tail_index=bool(self.v_tailindex.get()))
        if self.v_kind.get() == "hdd" and self.v_id.get().strip():
            o.dtcp_id = imp_run.parse_dtcp_id(self.v_id.get())
        return o

    # --- 接続確認
    def _check(self):
        if self.running:
            return
        try:
            target, opts = self.make_target(), self.make_options()
        except KNOWN_ERRORS as e:
            messagebox.showwarning("登録先", str(e), parent=self)
            return
        self._save()
        self.v_conn.set("確認中…")
        self.running = True
        self._set_busy()

        def work():
            try:
                self.q.put(("checked", imp_run.preflight(target, opts)))
            except KNOWN_ERRORS as e:
                self.q.put(("check_err", str(e)))
            except Exception:
                self.q.put(("check_err", traceback.format_exc(limit=3)))
        threading.Thread(target=work, daemon=True).start()

    def _fix_tail(self):
        """すでに nasne にある、このツールで取り込んだ録画のモバイル索引に終端の目印を足す (公式アプリが最後まで再生するようになる)。"""
        if self.running:
            return
        try:
            target, opts = self.make_target(), self.make_options()
        except KNOWN_ERRORS as e:
            messagebox.showwarning("登録先", str(e), parent=self)
            return
        if not messagebox.askokcancel(
                "取り込み済みの録画の索引を直す",
                f"対象: {target.describe()}\n\nこのツールで取り込んだ録画のモバイル画質の索引 (4 ファイル) の末尾に、終端の目印を足します。"
                "公式アプリの総時間が約 2 秒短くなるのを避け、最後まで再生できるようにします。\n\n"
                "・映像・録画 DB は変えません。nasne の再起動は要りません。\n"
                "・放送を録画したもの、録画中のものには触りません。\n"
                "・書き換え前の索引は控えを保存します。\n・再生中の録画は避けてください。", parent=self):
            return
        self._save()
        self.running = True
        self._set_busy()
        self.v_status.set("索引を直しています…")

        def work():
            try:
                self.q.put(("fixed", imp_run.fix_tail(target, opts, log=lambda s: self.q.put(("log", s)))))
            except KNOWN_ERRORS as e:
                self.q.put(("error", str(e)))
            except Exception:
                self.q.put(("error", "想定外のエラー:\n" + traceback.format_exc(limit=4)))
        threading.Thread(target=work, daemon=True).start()

    def _show_check(self, r):
        self.stations = list(r.get("stations") or [])
        for i in self.tv_ex.get_children():
            self.tv_ex.delete(i)
        for path, title, start, dur in sorted(r["listing"]):
            title = "".join(c for c in title if not "\ue000" <= c <= "\uf8ff")     # 放送の外字 (私用領域) は表示できないので除く
            self.tv_ex.insert("", "end", values=(path, imp_db.fmt_start(start), human_dur(dur), title))
        msg = f"接続しました。録画 {len(r['listing'])} 件、空き {human_size(r['free'])}、サムネイルの鍵 {'あり' if r['thumb'] else 'なし'}"
        if r["busy"]:
            msg += f"　※録画中が {len(r['busy'])} 件あります"
        self.v_conn.set(msg)

    # --- 動画
    def _refresh_videos(self):
        for i in self.tv.get_children():
            self.tv.delete(i)
        for k, j in enumerate(self.jobs):
            self.tv.insert("", "end", iid=str(k), values=(j.program.title, "セット" if j.is_set else "動画", os.path.basename(j.path),
                                                         human_dur(j.info.duration), "16:9" if j.program.wide else "4:3"))

    def add_videos(self, paths, errors=None):
        """errors (list) を渡すと、追加できなかったものは画面に出さずに、そこに入れる。"""
        added = 0
        for p in paths:
            if any(os.path.abspath(p) == os.path.abspath(j.path) for j in self.jobs):
                continue
            try:
                if imp_set.is_set_path(p):
                    job = imp_run.Job.from_set(p)                 # 変換済みのセット。番組情報はセットの中身
                else:
                    info = imp_media.probe(p)
                    imp_media.dr_plan(info.duration)
                    title = info.title or os.path.splitext(os.path.basename(p))[0]
                    first = self.jobs[0].program if self.jobs else None
                    prog = imp_db.Program(title=title, channel=first.channel if first else "PC取り込み",
                                          genres=list(first.genres) if first else [("f", "f")], start=info.mtime, wide=info.wide,
                                          station=first.station if first else None)
                    job = imp_run.Job(p, prog, info)
            except KNOWN_ERRORS as e:
                if errors is None:
                    messagebox.showwarning("追加できません", f"{os.path.basename(p)}\n{e}", parent=self)
                else:
                    errors.append(f"{os.path.basename(p)}: {e}")
                continue
            self.jobs.append(job)
            added += 1
        self._refresh_videos()
        return added

    def _add(self):
        if self.running:
            messagebox.showinfo("動画を追加", "登録中は動画を追加できません。終わってから追加してください", parent=self)
            return
        ps = filedialog.askopenfilenames(title="登録する動画、または変換済みのセット (zip)", filetypes=VIDEO_TYPES, parent=self)
        if ps and self.add_videos(ps):
            last = str(len(self.jobs) - 1)
            self.tv.selection_set(last)
            self._edit(int(last))

    def _add_folder(self):
        if self.running:
            messagebox.showinfo("フォルダを追加", "登録中は動画を追加できません。終わってから追加してください", parent=self)
            return
        d = filedialog.askdirectory(title="動画・セット (zip) のあるフォルダ (直下だけを読みます)", parent=self)
        if d:
            self.add_folder(d)

    def add_folder(self, folder):
        """フォルダの中身をまとめて追加する。セット (zip) だけなら、番組情報は入っているのでタイトル設定は開かない。"""
        try:
            paths = imp_run.list_folder(folder)
        except imp_run.RunError as e:
            messagebox.showwarning("フォルダを追加", str(e), parent=self)
            return
        errors = []
        added = self.add_videos(paths, errors)
        self._log_line(f"フォルダから {added} 本を追加しました: {folder}")
        for s in errors:
            self._log_line("追加できません: " + s)
        if errors:
            messagebox.showwarning("追加できません", f"{len(errors)} 件は追加できませんでした:\n" + "\n".join(errors[:8])
                                   + ("\n… (残りはログ欄)" if len(errors) > 8 else ""), parent=self)
        if added and not all(imp_set.is_set_path(p) for p in paths):
            last = len(self.jobs) - 1                              # 動画があるときは、ファイル追加と同じくタイトル設定を開く
            self.tv.selection_set(str(last))
            self._edit(last)

    def _selected(self):
        s = self.tv.selection()
        return int(s[0]) if s else None

    def _edit(self, idx=None):
        if self.running:
            messagebox.showinfo("タイトル設定", "登録中は番組情報を変えられません (開始時点の内容で登録されます)", parent=self)
            return
        idx = self._selected() if idx is None else idx
        if idx is None:
            messagebox.showinfo("タイトル設定", "動画を選んでください", parent=self)
            return

        def apply_all(channel, genres, station):
            for j in self.jobs:
                j.program.channel, j.program.genres, j.program.station = channel, list(genres), station

        dlg = ProgramDialog(self, self.jobs[idx], apply_all, self.stations)
        self.wait_window(dlg)
        if dlg.result is not None:
            self.jobs[idx].program = dlg.result
        self._refresh_videos()
        self.tv.selection_set(str(idx))

    def _remove(self):
        idx = self._selected()
        if idx is not None and not self.running:
            del self.jobs[idx]
            self._refresh_videos()

    # --- 実行
    def _set_busy(self):
        self.b_start.configure(state="disabled" if self.running else "normal")
        self.b_cancel.configure(state="normal" if self.running else "disabled")
        self.b_fix.configure(state="disabled" if self.running else "normal")
        self._on_saveset()

    def _cancel(self):
        self.cancel_ev.set()
        self.v_status.set("中止しています…")

    def _start(self, confirm=True):
        if self.running:
            return
        save = bool(self.v_saveset.get())
        only = save and self.v_savemode.get() == "only"          # 変換してセットを保存するだけ (nasne には送らない)
        try:
            target = None if only else self.make_target()
            opts = self.make_options()
            if not self.jobs:
                raise imp_run.RunError("変換する動画を追加してください" if only else "登録する動画を追加してください")
            if save:
                opts.save_dir = self.v_savedir.get().strip()
                if not opts.save_dir:
                    raise imp_run.RunError("セットの保存先フォルダを選んでください")
            opts.send = not only
            if only and all(j.is_set for j in self.jobs):
                raise imp_run.RunError("変換済みのセット (zip) だけです。変換して保存する動画を追加してください")
            for j in self.jobs:
                j.program = imp_db.validate(j.program)
        except KNOWN_ERRORS as e:
            messagebox.showwarning("登録できません" if not only else "保存できません", str(e), parent=self)
            return
        if confirm:
            nset = sum(1 for j in self.jobs if j.is_set)
            if only:
                lines = ["変換して、セット (zip) を保存します。nasne には送りません。", f"保存先: {opts.save_dir}"]
            else:
                lines = [f"登録先: {target.describe()}"]
                if save:
                    lines.append(f"セットの保存先: {opts.save_dir}")
            lines += [f"動画・セット: {len(self.jobs)} 本"] + [f"　・{j.program.title}{'  (変換済みのセット)' if j.is_set else ''}" for j in self.jobs[:6]]
            if only and nset:
                lines.append(f"\n※ 変換済みのセット {nset} 本は、保存の対象外です (飛ばします)。")
            if not only:
                if target.kind == "ssh":
                    lines.append("\n登録後に nasne を再起動します (録画・ダビング・再生中でないことを確認してください)。" if opts.restart
                                 else "\n再起動はしません。録画 DB は、次に電源を入れ直したときに反映されます。")
                else:
                    lines.append("\nHDD に直接書き込みます。終わったら HDD を本体に戻してください。")
                lines.append("録画 DB の控えを先に保存します。")
            if not messagebox.askokcancel("変換して保存を開始" if only else "登録を開始", "\n".join(lines), parent=self):
                return
        self._save()
        self.cancel_ev.clear()
        self.running = True
        self._run_only = only
        self._set_busy()
        self.pb["value"] = 0
        self.v_status.set("開始しています…")
        jobs = list(self.jobs)

        def work():
            try:
                res = imp_run.run(target, jobs, opts, log=lambda s: self.q.put(("log", s)),
                                  progress=lambda f, t: self.q.put(("prog", f, t)), cancel=self.cancel_ev.is_set)
                self.q.put(("done", res))
            except imp_run.Cancelled:
                self.q.put(("cancelled",))
            except KNOWN_ERRORS as e:
                self.q.put(("error", str(e)))
            except Exception:
                self.q.put(("error", "想定外のエラー:\n" + traceback.format_exc(limit=4)))
        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        try:
            while True:
                m = self.q.get_nowait()
                k = m[0]
                if k == "log":
                    self._log_line(m[1])
                elif k == "prog":
                    self.pb["value"] = int(m[1] * 1000)
                    self.v_status.set(f"{m[2]} ({m[1] * 100:.0f}%)")
                elif k == "checked":
                    self.running = False
                    self._set_busy()
                    self._show_check(m[1])
                elif k == "fixed":
                    res = m[1]
                    n = sum(1 for r in res if r["status"] == "fixed")
                    self.running = False
                    self._set_busy()
                    self.v_status.set(f"完了: {n} 件の索引に終端の目印を足しました")
                    if not getattr(self, "quiet", False):
                        messagebox.showinfo("完了", f"{n} 件の録画の索引を直しました。公式アプリは、開き直すと新しい総時間になります。\n\n"
                                            + "\n".join(f"・{r['rec_path']}  「{r['title']}」  {r['note']}" for r in res[:12]), parent=self)
                elif k == "check_err":
                    self.running = False
                    self._set_busy()
                    self.v_conn.set("接続できません")
                    self._log_line("接続確認: " + m[1])
                    messagebox.showwarning("接続確認", m[1], parent=self)
                elif k == "done":
                    res, only = m[1], self._run_only
                    sent = [r for r in res if r.get("rec_path")]
                    saved = [r for r in res if r.get("set_path")]
                    self.running = False
                    self._set_busy()
                    self.pb["value"] = 1000
                    self.v_status.set(f"完了: {len(saved)} 本のセットを保存しました" if only else f"完了: {len(sent)} 本を登録しました")
                    self.jobs = [j for j in self.jobs if j.is_set] if only else []        # 保存の対象外にしたセットは残す
                    self._refresh_videos()
                    self._log_line("完了:")
                    for r in res:
                        self._log_line((f"  {r['rec_path']}  " if r.get("rec_path") else "  ") + f"「{r['title']}」  {human_dur(r['duration'])}"
                                       + (f"  → セット: {r['set_path']}" if r.get("set_path") else ""))
                    if sent:
                        self.after(300, self._check)           # 登録済みの録画の一覧を読み直す
                    if not getattr(self, "quiet", False):
                        if only:
                            messagebox.showinfo("完了", "変換して、セット (zip) を保存しました:\n" + "\n".join(f"・{r['set_path']}" for r in saved)
                                                + "\n\nこの zip は「動画・セットを追加…」で選ぶと、変換を飛ばしてそのまま nasne に送れます。", parent=self)
                        else:
                            msg = "録画として登録しました:\n" + "\n".join(f"・{r['title']}" for r in sent)
                            if saved:
                                msg += "\n\nセットも保存しました:\n" + "\n".join(f"・{r['set_path']}" for r in saved)
                            messagebox.showinfo("完了", msg + "\n\n公式アプリ・HBe の録画一覧に出ます (出ないときはアプリを開き直してください)。", parent=self)
                elif k == "cancelled":
                    self.running = False
                    self._set_busy()
                    self.v_status.set("中止しました (送りかけのファイルと、書きかけのセットは消しました)")
                    self._log_line("中止しました")
                elif k == "error":
                    self.running = False
                    self._set_busy()
                    self.v_status.set("失敗しました")
                    self._log_line("エラー: " + m[1])
                    if not getattr(self, "quiet", False):
                        messagebox.showerror("失敗", m[1], parent=self)
        except queue.Empty:
            pass
        self.after(100, self._poll)


def main():
    app = ImportApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
