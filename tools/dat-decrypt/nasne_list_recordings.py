#!/usr/bin/env python3
"""nasne の HDD (内蔵 / 外付け) から録画の一覧と番組情報を JSON で取り出す (本体を介さない)。

公式 FW は HDD の ``00000015/`` 以下に録画の索引 (DB コンテナ) を持っている。これを読み、
``tools/dtcpip-rescue/list_recordings.py`` (DTCP-IP 経由の列挙) と同じ形の JSON にする。
機器 ID も資格情報も要らない (録画本体 .dat の復号はしない。復号は ``nasne_dat_decrypt.py``)。
仕組みと項目の対応は docs/59_hdd_recording_db_and_listing.md にある。

使い方:
    python nasne_list_recordings.py --external /path/to/external_disk [--internal /path/to/internal_p3]

- ``--internal`` は内蔵 HDD のデータ区画 (XFS の p3)、``--external`` は外付け (FAT) のマウント先。
  どちらも ``00000015/`` を含むディレクトリ (または ``00000015`` そのもの) を渡す。両方渡すと 1 つの JSON にまとめる。
  内蔵は ``/disk0``、外付けは ``/disk1`` として本体が見るパスを組み立てる (鍵バイトの導出に効く)。
- 録画の索引 DB の暗号 (固定鍵の Blowfish 変種) の実装は、姉妹リポジトリ SonyNasne-debian の
  ``scripts/nasne_db.py`` と ``scripts/dlm_crypto.py`` を使う。置き場所は ``--nasne-scripts`` か
  環境変数 ``NASNE_SCRIPTS`` で教える。このツールは鍵を持たない。
- 既定では録画が正常に終わったもの (``rec_result`` が ``Success``) だけを出す。``--all`` で、録画中・中断・失敗も出す。
- 標準ライブラリだけで動く (Python 3.10+)。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

DB_DIR = "00000015"                      # 録画 DB のルート (本体のパス表記と同じ)
DISK_PREFIX = {"internal": "/disk0", "external": "/disk1"}
# 1 バケットに DB が 2 面ある (世代の新しい方が最新)。(世代ファイル 8 バイト, DB 本体)
BUCKET_COPIES = (("000000010.dat", "000000011.dat"), ("000000110.dat", "000000111.dat"))
GROUP_DB = "ffffffff.dat"                # 録画 (グループ) ごとの、録画終了時の完全な情報
JST = timezone(timedelta(hours=9))

# ARIB の第 1 ジャンル (content_nibble_level_1)
GENRES = ["ニュース／報道", "スポーツ", "情報／ワイドショー", "ドラマ", "音楽", "バラエティ", "映画",
          "アニメ／特撮", "ドキュメンタリー／教養", "劇場／公演", "趣味／教育", "福祉", "予備", "予備", "拡張", "その他"]

# 本体は ARIB の外字を私用領域 (U+E0xx) の文字で DB に入れている。DLNA 側で確認できた対応だけ置く
# (未確認のものは変換せず、``unmapped_private_use`` に出す)。
GAIJI = {"\ue0fd": "\U0001F210",         # 手
         "\ue0fe": "\U0001F211"}         # 字

# 画質コード。1 (DR) と 4 (モバイル) は実機のディスクで観測した。2 (3倍) は公式 FW (dtvtuner) の静的解析で、
# 録画の画質を URL の ``quality=`` と比べる処理が dr→1 / x3→2 / mobile→4 と対応づけていたことから (docs/61)。
# 3倍の録画の DB を実際に読んで確かめてはいない。コードが分からなくても使えるよう、役割は画質コードではなく
# 「モバイル以外で最初の画質 = 原本 (録画した画質)」で決める。
MOBILE_CODE = 4
QUALITY_LABEL = {1: "DR", 2: "3倍", 4: "モバイル"}
SPLIT_SIZE = 0x7FFFFF80                  # 本体ファイル 1 本の最大 (2GiB − 128B。これを超えると次の NNN.dat に分かれる)


# --------------------------------------------------------------------------- DB コンテナ

class DbModuleError(RuntimeError):
    """姉妹リポジトリの scripts/ (nasne_db.py) が見つからない。"""


def load_db_module(hint: str | None):
    """姉妹リポジトリの scripts/nasne_db.py を読み込む (固定鍵はそちらにあり、このツールは持たない)。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [hint, os.environ.get("NASNE_SCRIPTS"),
             os.path.join(here, "..", "..", "..", "SonyNasne-debian", "scripts")]
    for d in cands:
        if not d:
            continue
        p = os.path.join(d, "nasne_db.py")
        if os.path.isfile(p) and os.path.isfile(os.path.join(d, "dlm_crypto.py")):
            sys.path.insert(0, os.path.abspath(d))
            spec = importlib.util.spec_from_file_location("nasne_db", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise DbModuleError("録画 DB の復号に姉妹リポジトリ SonyNasne-debian の scripts/ (nasne_db.py と dlm_crypto.py) が要ります。"
                        "--nasne-scripts DIR か環境変数 NASNE_SCRIPTS で場所を指定してください。")


def read_container(path: str, mod) -> ET.Element:
    """DB コンテナ 1 ファイルを復号して XML の根を返す。CRC が合わなければ例外。"""
    with open(path, "rb") as f:
        data = f.read()
    xml, crc_ok, _ = mod.parse(data)
    if not crc_ok:
        raise ValueError("CRC が合わない")
    return ET.fromstring(xml)


def read_generation(path: str) -> int:
    """世代ファイル (8 バイト = LE32 ×2) の後半を世代番号として返す。読めなければ -1。"""
    try:
        with open(path, "rb") as f:
            b = f.read(8)
        return int.from_bytes(b[4:8], "little") if len(b) == 8 else -1
    except OSError:
        return -1


def cont_infs(root: ET.Element) -> list[ET.Element]:
    return root.findall("./cont_inf_tbl/cont_inf")


# --------------------------------------------------------------------------- 値の整形

def iso(ts) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), JST).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def hms(sec) -> str | None:
    try:
        s = int(sec)
    except (TypeError, ValueError):
        return None
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def to_int(s: str | None, base: int = 10) -> int | None:
    try:
        return int(s, base)
    except (TypeError, ValueError):
        return None


def clean_text(s: str | None, unmapped: set[str]) -> str:
    out = []
    for ch in s or "":
        if ch in GAIJI:
            out.append(GAIJI[ch])
            continue
        if 0xE000 <= ord(ch) <= 0xF8FF:
            unmapped.add(f"U+{ord(ch):04X}")
        out.append(ch)
    return "".join(out)


def long_description(items: list[dict]) -> str:
    """DLNA の ``long_description`` に倣った文字列 (先頭の 1 項目だけ。項目名を全角 8 字ぶんの幅にそろえる)。"""
    if not items:
        return ""
    n, d = items[0]["name"], items[0]["detail"]
    return n + " " * (3 * max(0, 8 - len(n))) + d


def content_id_of(cont_id: str) -> str | None:
    """DB の cont_id (16 進 8 桁の時刻 + 16 進 8 桁の連番) → DLNA の content_id (10 桁の時刻 + 10 桁の連番)。"""
    if len(cont_id) != 16:
        return None
    a, b = to_int(cont_id[:8], 16), to_int(cont_id[8:], 16)
    return None if a is None or b is None else f"{a}{b:010d}"


# --------------------------------------------------------------------------- 1 録画ぶんの組み立て

def list_dir(path: str, pattern: str) -> list[tuple[str, int]] | None:
    """``pattern`` に合う通常ファイルの (名前, サイズ) を名前順で返す。ディレクトリが無ければ None。"""
    try:
        names = sorted(n for n in os.listdir(path) if re.fullmatch(pattern, n))
    except OSError:
        return None
    out = []
    for n in names:
        try:
            out.append((n, os.stat(os.path.join(path, n)).st_size))
        except OSError:
            pass
    return out


def file_entry(db_root: str, rel: str, size: int, prefix: str) -> dict:
    return {"path": f"{DB_DIR}/{rel}", "disk_path": f"{prefix}/{DB_DIR}/{rel}", "size": size}


def side_files(db_root: str, prefix: str, rec_path: str, names: list[str], want) -> dict | None:
    """サムネイル / チャプターの付属ファイル。DB の申告サイズと、実ファイルの合計を並べる。"""
    files = []
    for rel in names:
        try:
            files.append(file_entry(db_root, f"{rec_path}/{rel}", os.stat(os.path.join(db_root, rec_path, rel)).st_size, prefix))
        except OSError:
            pass
    if not files and not want:
        return None
    total = sum(f["size"] for f in files)
    return {"size": want, "files": files, "size_matches": bool(files) and total == want}


def check_files(size: int | None, found: list[tuple[str, int]] | None, stream_dir: str, rec_dir: str = "") -> dict:
    """本体ファイルの実在と、DB の記録 (``st_c_size``) との突き合わせ。

    status: ok / no_dir (画質のフォルダが無い) / no_files (フォルダはあるが NNN.dat が無い) /
            short (合計が DB より小さい) / long (合計が DB より大きい) / no_size (DB に大きさが無い)
    """
    total = sum(sz for _, sz in (found or []))
    names = [n for n, _ in (found or [])]
    expected = -(-size // SPLIT_SIZE) if size else None
    have = {int(n[:3]) for n in names}
    out = {"total": total, "expected_files": expected, "missing_numbers": [], "extra_names": [], "other_files": [],
           "other_dirs": [], "rec_dir_exists": os.path.isdir(rec_dir) if rec_dir else None}
    if found is None:
        out["status"] = "no_dir"
    elif not found:
        out["status"] = "no_files"
    elif size is None:
        out["status"] = "no_size"
    elif total == size:
        out["status"] = "ok"
    else:
        out["status"] = "short" if total < size else "long"
    if expected is not None:
        out["missing_numbers"] = [i for i in range(expected) if i not in have]
        out["extra_names"] = [n for n in names if int(n[:3]) >= expected]
    # NNN.dat の形でないファイルと、画質フォルダの下のほかのフォルダ (どんな構成かを報告できるように)
    try:
        for n in sorted(os.listdir(stream_dir)):
            fp = os.path.join(stream_dir, n)
            if os.path.isfile(fp) and not re.fullmatch(r"\d{3}\.dat", n) and n != "999":   # 999 は全録画にある平文の疎な構造
                out["other_files"].append({"name": n, "size": os.stat(fp).st_size})
        parent = os.path.dirname(stream_dir)
        out["other_dirs"] = sorted(n for n in os.listdir(parent) if os.path.isdir(os.path.join(parent, n)))
    except OSError:
        pass
    return out


def build_streams(db_root: str, prefix: str, sc: dict, rec_path: str) -> list[dict]:
    streams = []
    main_seen = False
    for n in (1, 2, 3):
        q = to_int(sc.get(f"st_q{n}"))
        if not q:
            continue
        size = to_int(sc.get(f"st_c_size{n}"))
        stream_dir = os.path.join(db_root, rec_path, f"{q:04d}", "0000")
        found = list_dir(stream_dir, r"\d{3}\.dat")
        files = [file_entry(db_root, f"{rec_path}/{q:04d}/0000/{name}", sz, prefix) for name, sz in (found or [])]
        total = sum(f["size"] for f in files)
        if q == MOBILE_CODE:
            role = "mobile"
        elif not main_seen:
            role, main_seen = "original", True      # モバイル以外で最初の画質 = 録画した画質 (DR か 3倍)
        else:
            role = f"q{q}"
        streams.append({
            "quality_code": q,
            "quality_label": QUALITY_LABEL.get(q, f"画質{q}"),
            "role": role,
            "cleartext_size": size,
            "index_size": to_int(sc.get(f"st_i_size{n}")),
            "duration_seconds": to_int(sc.get(f"st_dur{n}")),
            "start": iso(sc.get(f"st_st_time{n}")),
            "end": iso(sc.get(f"st_end_time{n}")),
            "start_overlap_seconds": to_int(sc.get(f"st_st_overlap_time{n}")),
            "end_overlap_seconds": to_int(sc.get(f"st_end_overlap_time{n}")),
            "files": files,
            "files_total_size": total,
            "files_ok": bool(files) and total == size,
            "files_check": check_files(size, found, stream_dir, os.path.join(db_root, rec_path)),
            "packets_192": total // 192 if total % 192 == 0 else None,
        })
    return streams


def _gib(n: int) -> str:
    """バイト数 (1MiB 以上なら GiB 表記を添える)。"""
    return f"{n} バイト" + (f" ({n / 1024 ** 3:.2f} GiB)" if n >= 1024 ** 2 else "")


def describe_stream(stream: dict, rec_path: str = "") -> str:
    """``files_ok`` でない画質について、DB の記録と実ファイルの食い違いを 1 つの文章にする。"""
    c = stream.get("files_check") or {}
    label, size, total = stream.get("quality_label"), stream.get("cleartext_size"), c.get("total", 0)
    folder = f"{rec_path}/{stream['quality_code']:04d}/0000/" if rec_path else f"{stream['quality_code']:04d}/0000/"
    st = c.get("status")
    if st == "ok":
        return f"{label}: 本体ファイルは DB の記録と一致している"
    if st == "no_dir" and c.get("rec_dir_exists") is False:
        return (f"{label}: 録画のフォルダ ({rec_path or '…'}/) ごとディスクに無い。DB の索引にだけ録画が残っていて、本体は無い "
                "(削除の残骸。ディスクの故障や、公式 FW が本体だけを消した場合などに起きる)")
    if st == "no_dir":
        return f"{label}: 本体のフォルダ ({folder}) がディスクに無い。DB には載っているが、本体のファイルが無い"
    if st == "no_files":
        return f"{label}: 本体のフォルダ ({folder}) はあるが、NNN.dat が 1 本も無い"
    if st == "no_size":
        return f"{label}: DB に大きさの記録が無い (実ファイル合計 {total} バイト)"
    n = len(stream.get("files", []))
    gap = abs(size - total)
    miss = c.get("missing_numbers") or []
    parts = [f"{label}: DB の記録 {_gib(size)} に対し、実ファイルは {n} 本・合計 {_gib(total)} で、"
             f"{_gib(gap)} {'不足' if st == 'short' else '多い'}"]
    if c.get("expected_files"):
        parts.append(f"記録の大きさからは {c['expected_files']} 本のはず")
    if miss:
        parts.append("無い番号: " + ", ".join(f"{i:03d}.dat" for i in miss))
    if c.get("extra_names"):
        parts.append("想定より後ろの番号: " + ", ".join(c["extra_names"]))
    if c.get("other_files"):
        parts.append("NNN.dat 以外のファイル: " + ", ".join(f"{f['name']} ({f['size']} バイト)" for f in c["other_files"]))
    return "。".join(parts)


def build_event(ci: ET.Element, unmapped: set[str]) -> dict:
    actual = ci.findtext("actual_evt_id")
    evs = ci.findall("./evt_inf_tbl/evt_inf")
    ev = next((e for e in evs if e.findtext("evt_id") == actual), evs[0] if evs else None)
    if ev is None:
        return {"title": "", "description": "", "long_description_items": [], "genres": [], "genre_codes": []}
    items = [{"name": clean_text(x.findtext("evt_dl_name"), unmapped), "detail": clean_text(x.findtext("evt_dl_detail"), unmapped)}
             for x in ev.iter("evt_dl_inf")]
    num = to_int(ev.findtext("evt_gnr_num")) or 0
    codes = []
    for g in ev.findall("./evt_gnr_tbl/evt_gnr")[:num]:
        codes.append({k: to_int(g.findtext(f"evt_gnr_{t}"), 16)
                      for k, t in (("content_1", "c_1"), ("content_2", "c_2"), ("user_1", "u_1"), ("user_2", "u_2"))})
    names: list[str] = []
    for c in codes:
        c1 = c["content_1"]
        if c1 is not None and GENRES[c1] not in names:
            names.append(GENRES[c1])
    return {
        "event_id": to_int(ev.findtext("evt_id"), 16),
        "title": clean_text(ev.findtext("evt_name"), unmapped),
        "description": clean_text(ev.findtext("evt_desc_short"), unmapped),
        "long_description_items": items,
        "genres": names,
        "genre_codes": codes,
        "start": iso(ev.findtext("evt_start")),
        "duration_seconds": to_int(ev.findtext("evt_dur")),
    }


def build_recording(ci: ET.Element, disk: dict, sources: dict) -> dict:
    sc = {c.tag: (c.text or "") for c in ci if len(c) == 0}
    unmapped: set[str] = set()
    ev = build_event(ci, unmapped)
    rec_path = sc.get("rec_path", "")
    db_root, prefix = disk["db_root"], disk["disk_prefix"]
    streams = build_streams(db_root, prefix, sc, rec_path)
    main = next((s for s in streams if s["role"] == "original"), streams[0] if streams else None)
    dur = main["duration_seconds"] if main and main["duration_seconds"] is not None else None
    if dur is None and to_int(sc.get("r_end")) and to_int(sc.get("r_start")):
        dur = to_int(sc["r_end"]) - to_int(sc["r_start"])
    cid = sc.get("cont_id", "")
    state = sc.get("rec_stat", "")
    result = sc.get("rec_result", "")
    items = ev["long_description_items"]
    return {
        "content_id": content_id_of(cid),
        "cont_id": cid,
        "disk": disk["storage"],
        "rec_path": rec_path,
        "title": ev["title"],
        "date": iso(sc.get("r_start")),
        "duration": hms(dur),
        "channel_name": clean_text(sc.get("ch_name"), unmapped),
        "description": ev["description"],
        "long_description": long_description(items),
        "long_description_items": items,
        "genres": ev["genres"],
        "genre_codes": ev["genre_codes"],
        "remaining_copy_count": {"status": "known" if sc.get("rest_copy_cnt", "") != "" else "unknown",
                                 "value": to_int(sc.get("rest_copy_cnt"))},
        "recording": {
            "result": result,
            "state": state,
            "complete": result == "Success" and state == "Idle",
            "start": iso(sc.get("r_start")),
            "end": iso(sc.get("r_end")),
            "scheduled_start": iso(sc.get("s_start")),
            "scheduled_end": iso(sc.get("s_end")),
            "event_start": ev.get("start"),
            "event_duration_seconds": ev.get("duration_seconds"),
            "event_id": ev.get("event_id"),
            "network_id": to_int(sc.get("nw_id"), 16),
            "ts_id": to_int(sc.get("ts_id"), 16),
            "service_id": to_int(sc.get("svc_id"), 16),
            "service_type": sc.get("svc_type"),
            "protected": sc.get("protect") not in ("", "0", None),
            "play_count": to_int(sc.get("p_cnt")),
            "resume_position": to_int(sc.get("r_pos")),
        },
        "copy_control": {k: to_int(sc.get(k)) for k in
                         ("rest_copy_cnt", "cp_ctrl_type", "d_cp_desc", "dr_c_data", "aps_c_data", "cp_ctrl", "c_avl_desc", "cp_r_mode")},
        "resources": streams,
        "quality": main["quality_label"] if main else None,
        "files_ok": bool(streams) and all(s["files_ok"] for s in streams),
        "files_problems": [describe_stream(s, rec_path) for s in streams if not s["files_ok"]],
        "thumbnail": side_files(db_root, prefix, rec_path, ["0000/0001/002.dat", "0000/0003/004.dat"], to_int(sc.get("thumb_size"))),
        "chapter": side_files(db_root, prefix, rec_path, ["0000/0004/006.dat", "0000/0004/007.dat"], to_int(sc.get("chapter_size"))),
        "sources": sources,
        "unmapped_private_use": sorted(unmapped),
        "raw": sc,
    }


# --------------------------------------------------------------------------- ディスク走査

def find_db_root(path: str) -> str | None:
    p = os.path.abspath(path)
    if os.path.isdir(os.path.join(p, DB_DIR)):
        return os.path.join(p, DB_DIR)
    if os.path.basename(p) == DB_DIR and os.path.isdir(p):
        return p
    return None


def scan_disk(storage: str, root: str, mod) -> tuple[dict, list[dict]]:
    """1 台ぶんのディスクを走査する。戻り値は (ディスク情報, 録画のリスト)。"""
    db_root = find_db_root(root)
    warnings: list[str] = []
    disk = {"storage": storage, "disk_prefix": DISK_PREFIX[storage], "root": os.path.abspath(root),
            "db_root": db_root, "buckets": [], "warnings": warnings}
    if db_root is None:
        warnings.append(f"{DB_DIR}/ が見つからない: {root}")
        return disk, []

    found: dict[str, tuple[ET.Element, dict, ET.Element | None]] = {}   # cont_id -> (cont_inf, sources, もう一方の cont_inf)
    try:
        buckets = sorted(n for n in os.listdir(db_root) if re.fullmatch(r"\d\d", n)
                         and os.path.isdir(os.path.join(db_root, n)))
    except OSError as e:
        warnings.append(f"{DB_DIR}/ を読めない: {e}")
        return disk, []

    unreadable: list[str] = []
    for b in buckets:
        bdir = os.path.join(db_root, b)
        if not os.access(bdir, os.R_OK | os.X_OK):
            unreadable.append(b)                      # 読めないのに「録画 0 件」と出すと、録画が無いように見える
            disk["buckets"].append({"bucket": b, "copy": None, "generation": None, "previous_generation": None, "recordings": 0})
            continue
        copies = []
        for i, (meta, data) in enumerate(BUCKET_COPIES):
            if os.path.exists(os.path.join(bdir, data)):
                copies.append((read_generation(os.path.join(bdir, meta)), i, os.path.join(bdir, data)))
        copies.sort(key=lambda c: (-c[0], c[1]))       # 世代の新しい順 (同じなら 0 面を先に)
        current = None
        for gen, i, path in copies:
            try:
                current = (gen, i, read_container(path, mod))
                break
            except (OSError, ValueError, ET.ParseError) as e:
                warnings.append(f"バケット {b}: 面 {i} (世代 {gen}) を読めない: {e}")
        info = {"bucket": b, "copy": None, "generation": None, "previous_generation": None, "recordings": 0}
        if current is not None:
            gen, i, root_el = current
            info.update(copy=i, generation=gen)
            others = [c[0] for c in copies if c[1] != i]
            info["previous_generation"] = others[0] if others else None
            for ci in cont_infs(root_el):
                cid = ci.findtext("cont_id") or ""
                found[cid] = (ci, {"bucket_db": True, "group_db": False}, None)
                info["recordings"] += 1
        # 録画 (グループ) ごとの DB。索引に無い録画を拾う (索引が失われた場合の救済) 。
        try:
            groups = sorted(n for n in os.listdir(bdir) if re.fullmatch(r"\d\d", n))
        except OSError:
            groups = []
        for g in groups:
            gp = os.path.join(bdir, g, GROUP_DB)
            if not os.access(os.path.join(bdir, g), os.R_OK | os.X_OK):
                unreadable.append(f"{b}/{g}")
                continue
            if not os.path.isfile(gp):
                continue
            try:
                gr = read_container(gp, mod)
            except (OSError, ValueError, ET.ParseError) as e:
                warnings.append(f"グループ {b}/{g}: {GROUP_DB} を読めない: {e}")
                continue
            for ci in cont_infs(gr):
                cid = ci.findtext("cont_id") or ""
                if cid in found:
                    found[cid][1]["group_db"] = True
                    found[cid] = (found[cid][0], found[cid][1], ci)
                else:
                    found[cid] = (ci, {"bucket_db": False, "group_db": True}, None)
        disk["buckets"].append(info)

    if unreadable:
        warnings.append(f"読む権限が無いフォルダがある (バケット {', '.join(unreadable[:8])}{' ほか' if len(unreadable) > 8 else ''})。"
                        "録画が一覧に出ないのは、このためかもしれない。Linux では、内蔵 HDD の XFS 上の 00000015/ が root 専用になっていることがある "
                        "(管理者権限で実行するか、権限を確認する)")
    recs = []
    for ci, src, alt in found.values():
        rec = build_recording(ci, disk, {**src, "used": "bucket_db" if src["bucket_db"] else "group_db"})
        if alt is not None and not rec["files_ok"]:
            # バケットの索引と録画終了時の DB (ffffffff.dat) で大きさの記録が違う場合に備え、実ファイルと合う方を使う
            other = build_recording(alt, disk, {**src, "used": "group_db"})
            if other["files_ok"]:
                rec = other
        recs.append(rec)
    return disk, recs


# --------------------------------------------------------------------------- 公開 API / main

def list_recordings(internal: str | None = None, external: str | None = None, scripts: str | None = None,
                    include_all: bool = False, content_ids: list[str] | None = None) -> dict:
    """録画の一覧 (JSON にする辞書) を返す。GUI などから使う。

    DbModuleError: scripts/ が見つからない。ValueError: どのディスクにも 00000015/ が無い。
    正常に終わっていない録画を除いた件数は ``hidden_incomplete`` に入る。
    """
    mod = load_db_module(scripts)
    disks, recs, warnings = [], [], []
    for storage, root in (("internal", internal), ("external", external)):
        if root:
            d, r = scan_disk(storage, root, mod)
            disks.append(d)
            recs += r
            warnings += [f"{storage}: {w}" for w in d["warnings"]]
    if not any(d["db_root"] for d in disks):
        raise ValueError("どのディスクにも 00000015/ が見つからない")
    hidden = 0
    if not include_all:
        kept = [r for r in recs if r["recording"]["complete"]]
        hidden, recs = len(recs) - len(kept), kept
    if content_ids:
        recs = [r for r in recs if r["content_id"] in set(content_ids)]
    recs.sort(key=lambda r: (r["recording"]["start"] or "", r["cont_id"]))
    return {"source": {"type": "disk", "tool": "nasne_list_recordings.py"}, "disks": disks,
            "recordings": recs, "warnings": warnings, "hidden_incomplete": hidden}


def diagnose_text(result: dict, show_title: bool = False) -> str:
    """本体ファイルが DB の記録と合わない録画の診断 (他人に見せて相談できる形。既定ではタイトルを含めない)。"""
    recs = result["recordings"]
    bad = [r for r in recs if not r["files_ok"]]
    labels: dict[str, int] = {}
    for r in recs:
        labels[r.get("quality") or "不明"] = labels.get(r.get("quality") or "不明", 0) + 1
    lines = [f"録画 {len(recs)} 件 (本体ファイルが DB と合う {len(recs) - len(bad)} 件 / 合わない {len(bad)} 件)",
             "録画した画質の内訳: " + " / ".join(f"{k} {v} 件" for k, v in sorted(labels.items()))]
    if result.get("hidden_incomplete"):
        lines.append(f"(正常に終わっていない録画 {result['hidden_incomplete']} 件は、この集計に含まない。--all で含める)")
    for d in result.get("disks", []):
        lines.append(f"ディスク {d['storage']}: バケット {len(d['buckets'])} 個、DB を読めなかった箇所 {len(d['warnings'])} 件")
    if bad:
        gone = [r for r in bad if any((s["files_check"] or {}).get("rec_dir_exists") is False for s in r["resources"])]
        by_bucket: dict[str, int] = {}
        for r in bad:
            by_bucket[r["rec_path"].split("/")[0]] = by_bucket.get(r["rec_path"].split("/")[0], 0) + 1
        dates = sorted((r["date"] or "")[:10] for r in bad if r["date"])
        lines.append(f"合わない {len(bad)} 件のうち、録画のフォルダ (rec_path) ごと無い: {len(gone)} 件")
        lines.append("バケットごとの件数: " + ", ".join(f"{k}: {v}" for k, v in sorted(by_bucket.items())))
        if dates:
            lines.append(f"録画の日付の範囲: {dates[0]} 〜 {dates[-1]}")
    for i, r in enumerate(sorted(bad, key=lambda r: r["rec_path"]), 1):
        rec = r["recording"]
        head = (f"[{i}] ディスク {r['disk']} / rec_path {r['rec_path']} / 開始 {(r['date'] or '')[:16].replace('T', ' ')} / "
                f"長さ {r['duration']} / 結果 {rec['result']}・{rec['state']} / DB の出どころ {r['sources'].get('used')}")
        lines.append(head + (f" / {r['title']}" if show_title else ""))
        for s in r["resources"]:
            lines.append("    " + (describe_stream(s, r["rec_path"]) if not s["files_ok"] else f"{s['quality_label']}: 一致"))
            c = s["files_check"]
            if not s["files_ok"] and c.get("other_dirs"):
                lines.append(f"      画質フォルダの並び: {', '.join(c['other_dirs'])}")
    if not bad:
        lines.append("本体ファイルが DB の記録と合わない録画は無かった")
    return "\n".join(lines)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="nasne の HDD から録画の一覧を JSON で出す (機器 ID 不要)。")
    ap.add_argument("--internal", metavar="DIR", help="内蔵 HDD のデータ区画 (00000015/ を含むディレクトリ)")
    ap.add_argument("--external", metavar="DIR", help="外付け HDD/SSD のマウント先 (00000015/ を含むディレクトリ)")
    ap.add_argument("--nasne-scripts", metavar="DIR", help="姉妹リポジトリの scripts/ (既定: 環境変数 NASNE_SCRIPTS)")
    ap.add_argument("--all", action="store_true", help="正常に終わっていない録画 (録画中・中断・失敗) も出す")
    ap.add_argument("--content-id", action="append", metavar="ID", help="この content_id だけを出す (複数指定可)")
    ap.add_argument("-o", "--output", metavar="FILE", help="JSON の出力先 (既定: 標準出力)")
    ap.add_argument("--diagnose", action="store_true",
                    help="JSON の代わりに、本体ファイルが DB の記録と合わない録画の診断を出す (タイトルは出さない)")
    ap.add_argument("--show-title", action="store_true", help="--diagnose の出力にタイトルも含める")
    a = ap.parse_args()
    if not a.internal and not a.external:
        ap.error("--internal か --external のどちらかは必要です")

    try:
        result = list_recordings(a.internal, a.external, a.nasne_scripts, a.all, a.content_id)
    except DbModuleError as e:
        sys.exit(str(e))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    if a.diagnose:
        text = diagnose_text(result, a.show_title) + "\n"
        if a.output:
            with open(a.output, "w", encoding="utf-8") as f:
                f.write(text)
        else:
            sys.stdout.write(text)
        for w in result["warnings"]:
            print(f"警告: {w}", file=sys.stderr)
        return 0
    hidden = result.pop("hidden_incomplete")
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if a.output:
        with open(a.output, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    if hidden:
        print(f"{hidden} 件 (録画が正常に終わっていないもの) を除外しました。--all で出せます。", file=sys.stderr)
    for w in result["warnings"]:
        print(f"警告: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
