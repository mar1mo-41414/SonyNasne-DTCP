#!/usr/bin/env python3
"""HDD の録画を PC だけで復号する GUI (Tkinter。Windows / Linux / macOS)。

dtcpip-rescue の GUI と同じ使い方で、DTCP-IP も本体も使わず、PC につないだ HDD から録画を選んで復号する:
  1. 内蔵 HDD (p3) / 外付けのマウント先を選ぶ (「自動検出」もある)
  2. 基板裏面のシールの DTCP 機器 ID を入れる
  3. 出力先 (動画を置く場所) を選ぶ
  4. 「録画一覧を読む」→ 録画を選ぶ → 「選択した録画を復号」

出力先には、復号した動画 (``<content_id>-<タイトル>.ts``) と、その録画情報の JSON (同名の ``.ts.json``。番組名・日時・
ジャンル・サイズ・復号の記録) を並べて置く。復号元のディスクには書き込まない (元のディスクは保全対象。出力先が
復号元のディスク上なら断る)。ファイルの扱いは nasne_export.py にあり、この GUI はその上の画面だけである。
出力先に dtcpip-rescue の out/ を選べば、DTCP-IP 経由で救出した録画 (同じ名前・同じ形) と並ぶ。

機器 ID は個体を特定する値。画面では伏せ字にし、ログ・記録・出力のどこにも書かない。「この PC に保存」を選んだときだけ、
data/dtcp_id.txt に (所有者のみ読める権限で) 書く。
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import nasne_export as ex  # noqa: E402  (nasne_dat_decrypt / nasne_list_recordings / rescue も読み込まれる)
import rescue  # noqa: E402
import rescue_gui as rg  # noqa: E402  (表の並べ替え・サイズ表記は救出 GUI のものを使う)
import dtcp_id_from_dlm as dlm  # noqa: E402  (00110022.dlm から機器 ID を取り出す)

DATA_DIR = HERE / "data"
SETTINGS = DATA_DIR / "gui_settings.json"
ID_FILE = DATA_DIR / "dtcp_id.txt"
ROLE_BY_LABEL = {ex.ROLE_LABEL[r]: r for r in ex.ROLES}
nlr_describe = ex.nlr.describe_stream


# --------------------------------------------------------------------------- 設定・ディスク検出

def load_settings() -> dict:
    try:
        d = json.loads(SETTINGS.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_settings(d: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass  # 保存は利便のため。作業は止めない


def load_saved_id() -> str:
    try:
        return ID_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def write_saved_id(text: str | None) -> None:
    """機器 ID を data/dtcp_id.txt に書く (所有者のみ読める権限)。None なら消す。"""
    try:
        if text is None:
            ID_FILE.unlink(missing_ok=True)
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(ID_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text.strip() + "\n")
        os.chmod(ID_FILE, 0o600)
    except OSError:
        pass


def _fs_types() -> dict[str, str]:
    """Linux: マウント先 → ファイルシステムの種類。他の OS は空。"""
    out: dict[str, str] = {}
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    out[parts[1].replace("\\040", " ")] = parts[2]
    except OSError:
        pass
    return out


def detect_disks() -> list[tuple[str, str | None]]:
    """録画 DB (00000015/) のあるマウント先を探す。(パス, 'internal' / 'external' / None)。

    内蔵 HDD の p3 は XFS、外付けは FAT なので、Linux ではファイルシステムの種類から推測する。
    判別できない (他の OS など) ときは None を返し、利用者に選んでもらう。
    """
    roots: list[Path] = []
    for base in dlm.media_roots():                         # sudo で起動しても、元のユーザーの /media/<ユーザー>/ を見る
        try:
            roots += [p for p in Path(base).iterdir() if p.is_dir()]
        except OSError:
            pass
    roots += [Path(m) for m in dlm.block_mounts()]         # 場所を問わない: /proc/mounts のブロックデバイスのマウント先
    if sys.platform == "win32":
        roots += [Path(f"{c}:\\") for c in "DEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{c}:\\").exists()]
    fs = _fs_types()
    found = []
    seen = set()
    for p in roots:
        real = os.path.realpath(p)
        if real in seen:
            continue
        seen.add(real)
        try:
            if not (p / ex.nlr.DB_DIR).is_dir():
                continue
        except OSError:
            continue
        kind = fs.get(str(p))
        guess = "internal" if kind in ("xfs", "ext2", "ext3", "ext4") else \
            "external" if kind in ("vfat", "msdos", "fat", "exfat", "fuseblk", "ntfs") else None
        found.append((str(p), guess))
    return found


def open_folder(folder: Path) -> None:
    if sys.platform == "win32":
        os.startfile(folder)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


# --------------------------------------------------------------------------- 画面

class DecryptApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("nasne 録画復号ツール (HDD → PC)")
        self.geometry("1120x760")
        self.settings = load_settings()
        self.config_rescue = rescue.resolve_config(out_dir=self.settings.get("out_dir") or str(ex.DEFAULT_OUT))
        self.events: queue.Queue = queue.Queue()
        self.listing: dict | None = None
        self.recordings: dict[str, dict] = {}
        self.busy = False
        self.cancel = threading.Event()
        self.prog = (0, 0, 0.0)             # (処理済み, 全体, 開始 monotonic)
        self.prog_samples: list[tuple[float, int]] = []
        self.prog_title = ""

        self._build()
        self._refresh_outputs()
        self.after(120, self._drain)
        self.after(300, self._poll_progress)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- 部品
    def _build(self) -> None:
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        s = self.settings
        self.internal_var = tk.StringVar(value=s.get("internal", ""))
        self.external_var = tk.StringVar(value=s.get("external", ""))
        self.out_var = tk.StringVar(value=str(self.config_rescue.out_dir))
        self.scripts_var = tk.StringVar(value=s.get("scripts", ""))
        saved_id = load_saved_id()
        self.id_var = tk.StringVar(value=saved_id)
        self.remember_var = tk.BooleanVar(value=bool(saved_id))
        self.show_id_var = tk.BooleanVar(value=False)

        def row(r, label, var, browse, extra=None):
            ttk.Label(top, text=label).grid(row=r, column=0, sticky="w", pady=2)
            e = ttk.Entry(top, textvariable=var, width=70)
            e.grid(row=r, column=1, sticky="ew", padx=4)
            ttk.Button(top, text="参照…", command=browse).grid(row=r, column=2)
            if extra:
                extra.grid(row=r, column=3, padx=(4, 0))
            return e

        auto = ttk.Button(top, text="自動検出", command=self._detect)
        row(0, "内蔵 HDD (データ区画のマウント先):", self.internal_var, lambda: self._pick(self.internal_var, "内蔵 HDD のマウント先"), auto)
        row(1, "外付け HDD/SSD (マウント先):", self.external_var, lambda: self._pick(self.external_var, "外付けのマウント先"))

        ttk.Label(top, text="DTCP 機器 ID (基板裏面の DTCP シール、16 進 10 桁):").grid(row=2, column=0, sticky="w", pady=2)
        idf = ttk.Frame(top)
        idf.grid(row=2, column=1, columnspan=2, sticky="w", padx=4)
        ttk.Button(top, text="dlm から読み込む", command=self._load_id_from_dlm).grid(row=2, column=3, padx=(4, 0))
        self.id_entry = ttk.Entry(idf, textvariable=self.id_var, width=22, show="•")
        self.id_entry.pack(side="left")
        ttk.Checkbutton(idf, text="表示", variable=self.show_id_var, command=self._toggle_id).pack(side="left", padx=(8, 0))
        ttk.Checkbutton(idf, text="この PC に保存 (data/dtcp_id.txt)", variable=self.remember_var).pack(side="left", padx=(8, 0))
        ttk.Label(idf, text="(共有しない)").pack(side="left", padx=(12, 0))

        row(3, "出力先 (動画と録画情報 JSON を置く場所):", self.out_var, lambda: self._pick(self.out_var, "出力先 (動画を置く場所)"),
            ttk.Button(top, text="フォルダを開く", command=self._open_out))
        row(4, "録画 DB の復号に使う scripts/:", self.scripts_var, lambda: self._pick(self.scripts_var, "SonyNasne-debian の scripts/"))
        ttk.Label(top, text="空欄 = 隣の SonyNasne-debian/scripts か環境変数 NASNE_SCRIPTS").grid(row=5, column=1, sticky="w", padx=4)
        top.columnconfigure(1, weight=1)

        bar = ttk.Frame(self, padding=(8, 2, 8, 4))
        bar.pack(fill="x")
        self.list_button = ttk.Button(bar, text="録画一覧を読む", command=self._start_list)
        self.list_button.pack(side="left")
        self.run_button = ttk.Button(bar, text="選択した録画を復号", command=self._start_run)
        self.run_button.pack(side="left", padx=(6, 0))
        self.stop_button = ttk.Button(bar, text="中止", command=self.cancel.set, state="disabled")
        self.stop_button.pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="詳細", command=self._show_details).pack(side="left", padx=(6, 0))
        ttk.Label(bar, text="画質:").pack(side="left", padx=(14, 2))
        self.role_var = tk.StringVar(value=ex.ROLE_LABEL["original"])
        role_box = ttk.Combobox(bar, textvariable=self.role_var, values=[ex.ROLE_LABEL[r] for r in ex.ROLES],
                                width=12, state="readonly")
        role_box.pack(side="left")
        role_box.bind("<<ComboboxSelected>>", lambda _e: self._refresh_states())
        self.fix_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="番組情報を読める TS にも変換する", variable=self.fix_var).pack(side="left", padx=(12, 0))
        self.all_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="正常に終わっていない録画も表示", variable=self.all_var).pack(side="left", padx=(12, 0))
        bar2 = ttk.Frame(self, padding=(8, 0, 8, 4))
        bar2.pack(fill="x")
        self.manifest_var = tk.BooleanVar(value=bool(self.settings.get("manifest", False)))
        ttk.Checkbutton(bar2, text="救出ツールの manifest.json / SHA256SUMS.txt にも記録する (既定では作らない。動画と同名の .ts.json は常に作る)",
                        variable=self.manifest_var).pack(side="left")
        self.incomplete_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar2, text="本体ファイルが足りなくても、見つかった分だけ復号する", variable=self.incomplete_var).pack(side="left", padx=(16, 0))

        cols = ("title", "date", "channel", "duration", "quality", "size", "disk", "state")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", height=9, selectmode="extended")
        labels = {}
        for c, t, w in (("title", "タイトル", 290), ("date", "日時", 130), ("channel", "チャンネル", 130),
                        ("duration", "長さ", 70), ("quality", "画質", 50), ("size", "サイズ", 80), ("disk", "ディスク", 60),
                        ("state", "状態", 250)):
            labels[c] = t
            self.tree.column(c, width=w, anchor="w")
        self.sorter = rg.SortableTree(self.tree, labels, column="date", reverse=True)
        self.tree.pack(fill="both", expand=True, padx=8)
        self.tree.bind("<Double-1>", lambda _e: self._show_details())

        pf = ttk.Frame(self, padding=(8, 4))
        pf.pack(fill="x")
        self.progress = ttk.Progressbar(pf, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        self.progress_var = tk.StringVar()
        ttk.Label(pf, textvariable=self.progress_var).pack(side="left", padx=(8, 0))

        mf = ttk.LabelFrame(self, text="出力済み (出力先の .ts.json から。DTCP-IP 経由の救出物も並ぶ)", padding=4)
        mf.pack(fill="both", expand=True, padx=8, pady=(2, 4))
        mcols = ("mtitle", "mfile", "mbytes", "msha", "mroute", "mverify")
        self.mtree = ttk.Treeview(mf, columns=mcols, show="headings", height=5)
        mlabels = {}
        for c, t, w in (("mtitle", "タイトル", 260), ("mfile", "ファイル", 240), ("mbytes", "サイズ", 80),
                        ("msha", "SHA-256 (先頭16桁)", 130), ("mroute", "経路", 100), ("mverify", "検証", 60)):
            mlabels[c] = t
            self.mtree.column(c, width=w, anchor="w")
        self.msorter = rg.SortableTree(self.mtree, mlabels)
        self.mtree.pack(side="left", fill="both", expand=True)
        ttk.Button(mf, text="ハッシュ検証", command=self._start_verify).pack(side="left", padx=(6, 0), anchor="n")

        lf = ttk.LabelFrame(self, text="ログ", padding=4)
        lf.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.log_text = tk.Text(lf, height=7, wrap="word")
        self.log_text.pack(fill="both", expand=True)

    def _log(self, m: str) -> None:
        self.log_text.insert("end", m + "\n")
        self.log_text.see("end")

    def _toggle_id(self) -> None:
        self.id_entry.config(show="" if self.show_id_var.get() else "•")

    def _pick(self, var: tk.StringVar, title: str) -> None:
        d = filedialog.askdirectory(title=title, initialdir=var.get() or str(Path.home()), mustexist=True)
        if d:
            var.set(d)

    def _load_id_from_dlm(self) -> None:
        """機器 ID を 00110022.dlm から取り込む。内蔵 HDD があればその sys1 から、無ければ (または見つからなければ) 選んでもらう。"""
        internal = self.internal_var.get().strip()
        path = None
        if internal and os.path.isdir(internal):
            path = dlm.find_sys1_dlm(internal)
            if path:
                self._log(f"内蔵 HDD の sys1 で {dlm.DLM_NAME} を見つけました: {path}")
            else:
                self._log(f"内蔵 HDD と同じディスクの sys1 が見つかりません (マウントされていない等)。{dlm.DLM_NAME} を選んでください")
        if path is None:
            found = dlm.candidate_dirs()
            path = filedialog.askopenfilename(
                title=f"{dlm.DLM_NAME} を選択 (内蔵 HDD の sys1 の直下にあります)",
                initialdir=found[0] if found else (internal or str(Path.home())),
                filetypes=[("dlm ファイル", "*.dlm"), ("すべてのファイル", "*")])
            if not path:
                return
        try:
            dtcp_id = dlm.read_dtcp_id(path, dlm.load_dlm_mng(self.scripts_var.get().strip() or None))
        except dlm.DlmIdError as e:
            self._log(f"機器 ID を読み込めませんでした: {e}")
            messagebox.showerror("機器 ID", str(e))
            return
        self.id_var.set(dtcp_id.hex())
        self._log(f"機器 ID を {path} から読み込みました (値は表示しません。「表示」で確認できます)")

    def _open_out(self) -> None:
        try:
            folder = Path(self.out_var.get().strip() or ex.DEFAULT_OUT)
            folder.mkdir(parents=True, exist_ok=True)
            open_folder(folder)
        except Exception as e:
            self._log(f"フォルダを開けませんでした: {e}")

    def _detect(self) -> None:
        found = detect_disks()
        if not found:
            self._log("録画 DB (00000015/) のあるディスクが見つかりません。マウントして、手でパスを入れてください")
            return
        unknown = []
        for path, guess in found:
            if guess == "internal":
                self.internal_var.set(path)
            elif guess == "external":
                self.external_var.set(path)
            else:
                unknown.append(path)
            self._log(f"検出: {path} → " + {"internal": "内蔵 HDD", "external": "外付け", None: "種別不明 (手で入れてください)"}[guess])
        if unknown and not self.internal_var.get() and not self.external_var.get():
            self.external_var.set(unknown[0])

    def _on_close(self) -> None:
        if self.busy and not messagebox.askyesno("復号中", "復号の途中です。中止して終了しますか?"):
            return
        self.cancel.set()
        self._save_settings()
        self.destroy()

    def _save_settings(self) -> None:
        save_settings({"internal": self.internal_var.get().strip(), "external": self.external_var.get().strip(),
                       "out_dir": self.out_var.get().strip(), "scripts": self.scripts_var.get().strip(),
                       "manifest": self.manifest_var.get()})

    # ---- 設定の確定
    def _config(self) -> rescue.Config:
        out = self.out_var.get().strip()
        self.config_rescue = rescue.resolve_config(out_dir=out or str(ex.DEFAULT_OUT))
        return self.config_rescue

    def _disks(self) -> tuple[str | None, str | None]:
        return (self.internal_var.get().strip() or None, self.external_var.get().strip() or None)

    # ---- 一覧
    def _start_list(self) -> None:
        if self.busy:
            return
        internal, external = self._disks()
        if not internal and not external:
            messagebox.showinfo("録画一覧", "内蔵 HDD か外付けのマウント先を入れてください (「自動検出」も使えます)")
            return
        self._save_settings()
        self.busy = True
        self.list_button.config(state="disabled")
        self.run_button.config(state="disabled")
        self._log("録画一覧を読んでいます…")
        scripts = self.scripts_var.get().strip() or None
        include_all = self.all_var.get()

        def worker() -> None:
            try:
                self.events.put(("listing", ex.nlr.list_recordings(internal, external, scripts, include_all)))
            except (ex.nlr.DbModuleError, ValueError) as e:
                self.events.put(("error", f"一覧を読めませんでした: {e}"))
            except Exception as e:  # 想定外もログに出す
                self.events.put(("error", f"一覧を読めませんでした: {e!r}"))

        threading.Thread(target=worker, daemon=True).start()

    def _state_text(self, r: dict) -> str:
        role = ROLE_BY_LABEL.get(self.role_var.get(), "original")
        if ex.is_exported(self._config(), r, role):
            return "出力済み"
        if not r["recording"]["complete"]:
            return "録画が正常に終わっていない"
        s = ex.stream_of(r, role)
        if s is None:
            return "この画質は無い"
        if s["files_ok"]:
            return "未出力"
        c = s.get("files_check") or {}
        if c.get("status") == "no_dir" and c.get("rec_dir_exists") is False:
            return "本体ファイルが無い (録画フォルダごと無い)"
        if c.get("status") in ("no_dir", "no_files"):
            return "本体ファイルが無い"
        if c.get("status") == "short":
            return f"ファイル不足 ({rg.format_bytes(c.get('total'))} / {rg.format_bytes(s['cleartext_size'])})"
        if c.get("status") == "long":
            return "ファイルが DB の記録より多い"
        return "ファイルが不足/不一致"

    def _show_details(self) -> None:
        """選んだ録画の、本体ファイルと録画 DB の突き合わせをログに出す (「ファイル不足」の原因を見るため)。"""
        sel = [self.recordings[i] for i in self.tree.selection() if i in self.recordings]
        if not sel:
            messagebox.showinfo("詳細", "録画を選択してください (「ファイル不足」などの原因が分かります)")
            return
        for r in sel:
            rec = r["recording"]
            self._log(f"== {r.get('title')} (ディスク {r['disk']} / rec_path {r['rec_path']} / 結果 {rec['result']}・{rec['state']} / "
                      f"DB の出どころ {r['sources'].get('used')})")
            for st in r["resources"]:
                self._log("  " + (nlr_describe(st, r["rec_path"]) if not st["files_ok"] else f"{st['quality_label']}: 本体ファイルは DB の記録と一致 "
                                                                                             f"({len(st['files'])} 本・{st['files_total_size']} バイト)"))
                c = st.get("files_check") or {}
                if not st["files_ok"] and c.get("other_dirs"):
                    self._log(f"    画質フォルダの並び: {', '.join(c['other_dirs'])}")

    def _refresh_states(self) -> None:
        for iid, r in self.recordings.items():
            self.tree.set(iid, "state", self._state_text(r))

    def _show_listing(self, listing: dict, quiet: bool = False) -> None:
        self.listing = listing
        self.tree.delete(*self.tree.get_children())
        self.sorter.clear()
        self.recordings.clear()
        for r in listing["recordings"]:
            iid = r["content_id"] or r["cont_id"]
            self.recordings[iid] = r
            main = ex.stream_of(r, "original") or (r["resources"][0] if r["resources"] else None)
            size = main["cleartext_size"] if main else None
            date = (r["date"] or "").replace("T", " ")[:16]
            disk = {"internal": "内蔵", "external": "外付け"}.get(r["disk"], r["disk"])
            self.tree.insert("", "end", iid=iid, values=(r["title"], date, r["channel_name"], r["duration"] or "",
                                                         r.get("quality") or "", rg.format_bytes(size), disk, self._state_text(r)))
            self.sorter.set_keys(iid, {"title": rg.text_key(r["title"]), "date": date or None,
                                       "channel": rg.text_key(r["channel_name"]), "duration": rg.duration_key(r["duration"]),
                                       "quality": rg.text_key(r.get("quality") or ""),
                                       "size": rg.number_key(size), "disk": rg.text_key(disk), "state": None})
        self.sorter.apply()
        self._refresh_outputs()           # 出力先を変えた場合も、一覧を読んだ時点で表を合わせる
        if quiet:
            return
        self._log(f"録画 {len(self.recordings)} 件を読みました" +
                  (f" (正常に終わっていない {listing['hidden_incomplete']} 件は非表示)" if listing.get("hidden_incomplete") else ""))
        for w in listing.get("warnings", []):
            self._log(f"警告: {w}")

    # ---- 復号
    def _start_run(self) -> None:
        if self.busy:
            return
        if self.listing is None:
            messagebox.showinfo("復号", "先に「録画一覧を読む」を実行してください")
            return
        selected = [self.recordings[i] for i in self.tree.selection()]
        if not selected:
            messagebox.showinfo("復号", "復号する録画を選択してください")
            return
        try:
            base = ex.dd.base_key(ex.parse_dtcp_id(self.id_var.get()))
            ex.dd.require_crypto()
        except (ValueError, RuntimeError) as e:
            messagebox.showerror("復号", str(e))
            return
        write_saved_id(self.id_var.get() if self.remember_var.get() else None)
        self._save_settings()
        config = self._config()
        conflict = ex.source_conflict(config.out_dir, self.listing)
        if conflict:
            messagebox.showerror("復号", conflict)
            return
        listing, role, fix = self.listing, ROLE_BY_LABEL.get(self.role_var.get(), "original"), self.fix_var.get()
        manifest, allow_incomplete = self.manifest_var.get(), self.incomplete_var.get()
        self.cancel.clear()
        self.busy = True
        self.run_button.config(state="disabled")
        self.list_button.config(state="disabled")
        self.stop_button.config(state="normal")

        def emit(m: str) -> None:
            self.events.put(("log", m))

        def worker() -> None:
            ok = 0
            for r in selected:
                if self.cancel.is_set():
                    break
                self.events.put(("begin", r.get("title") or ""))
                self.prog = (0, 0, time.monotonic())
                try:
                    good = ex.export_recording(config, listing, r, base, role=role, fix=fix, manifest=manifest,
                                               allow_incomplete=allow_incomplete,
                                               progress=lambda d, t: setattr(self, "prog", (d, t, self.prog[2])),
                                               cancel=self.cancel, emit=emit)
                except Exception as e:
                    emit(f"FAILED: {r.get('title')} ({e!r})")
                    good = False
                ok += bool(good)
            self.events.put(("done", (ok, len(selected))))

        threading.Thread(target=worker, daemon=True).start()

    def _rate(self, now: float, done: int) -> str:
        base = next((s for s in self.prog_samples if s[0] >= now - 5), self.prog_samples[0] if self.prog_samples else None)
        if base and now - base[0] >= 1 and done > base[1]:
            return f" — {(done - base[1]) / (now - base[0]) / 1e6:.0f} MB/s"
        return ""

    def _poll_progress(self) -> None:
        if self.busy:
            done, total, _ = self.prog
            if total:
                now = time.monotonic()
                self.prog_samples.append((now, done))
                self.prog_samples = [s for s in self.prog_samples if s[0] >= now - 10]
                pct = min(100.0, 100.0 * done / total)
                self.progress["value"] = pct
                title = self.prog_title if len(self.prog_title) <= 18 else self.prog_title[:18] + "…"
                self.progress_var.set(f"{rg.format_bytes(done)} / {rg.format_bytes(total)} ({pct:.0f}%){self._rate(now, done)}  {title}")
        self.after(300, self._poll_progress)

    # ---- 出力済み (出力先の .ts.json から)
    def _refresh_outputs(self, results: dict[str, str] | None = None) -> None:
        self.mtree.delete(*self.mtree.get_children())
        self.msorter.clear()
        for e in ex.list_outputs(self._config().out_dir):
            res = (results or {}).get(e["json"], "")
            route = ("HDD" if e["route"] == "hdd" else "DTCP-IP") + (" (不完全)" if e.get("incomplete") else "")
            self.mtree.insert("", "end", iid=e["json"], values=(e["title"], e["file"], rg.format_bytes(e["bytes"]),
                                                                e["sha256"][:16], route, res))
            self.msorter.set_keys(e["json"], {"mtitle": rg.text_key(e["title"]), "mfile": rg.text_key(e["file"]),
                                              "mbytes": rg.number_key(e["bytes"]), "msha": rg.text_key(e["sha256"]),
                                              "mroute": rg.text_key(route), "mverify": rg.text_key(res)})
        self.msorter.apply()

    def _start_verify(self) -> None:
        out_dir = self._config().out_dir

        def worker() -> None:
            out: dict[str, str] = {}
            for e in ex.list_outputs(out_dir):
                p = out_dir / e["file"]
                out[e["json"]] = "ファイルなし" if not p.exists() else ("OK" if rescue.sha256_of(p) == e["sha256"] else "不一致")
            self.events.put(("verified", out))

        threading.Thread(target=worker, daemon=True).start()
        self._log("出力済みファイルのハッシュを検証しています…")

    # ---- イベント
    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "listing":
                    self.busy = False
                    self._show_listing(payload)
                    self.list_button.config(state="normal")
                    self.run_button.config(state="normal")
                elif kind == "error":
                    self.busy = False
                    self._log(payload)
                    self.list_button.config(state="normal")
                    self.run_button.config(state="normal")
                    messagebox.showerror("録画復号", payload)
                elif kind == "begin":
                    self.prog_title = payload
                    self.prog_samples = []
                    self.progress["value"] = 0
                    self.progress_var.set(f"復号中: {payload}")
                elif kind == "done":
                    ok, total = payload
                    self.busy = False
                    self.run_button.config(state="normal")
                    self.list_button.config(state="normal")
                    self.stop_button.config(state="disabled")
                    self.progress["value"] = 100 if ok == total else 0
                    self.progress_var.set("")
                    self._log(("中止: " if self.cancel.is_set() else "完了: ") + f"{ok}/{total} 件成功")
                    self._refresh_outputs()
                    self._refresh_states()
                elif kind == "verified":
                    self._refresh_outputs(payload)
                    self._log("ハッシュ検証が終わりました")
        except queue.Empty:
            pass
        self.after(120, self._drain)


def main() -> int:
    DecryptApp().mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
