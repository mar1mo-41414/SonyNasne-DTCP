#!/usr/bin/env python3
"""HDD の録画を PC だけで復号し、指定した場所に「復号した動画」と「その録画情報の JSON」を並べて置く。

``nasne_list_recordings.py`` が読んだ録画の一覧から、選んだ録画の本体 (.dat) を ``nasne_dat_decrypt.py`` の
鍵で復号し、出力先 (``--out-dir``。GUI では画面で指定した場所) に置く:

    <出力先>/<content_id>-<タイトル>.ts        復号済みの TS (192 バイト単位のタイムスタンプ付き)
    <出力先>/<content_id>-<タイトル>.ts.json   録画の情報 (番組名・日時・ジャンル・サイズなど) + 復号の記録 (SHA-256 つき)

JSON は動画の隣に置く (動画と同じ場所)。復号元のディスクには書かない (元のディスクは保全対象。出力先が
復号元のディスク上なら、復号を始める前に断る)。

ファイル名と中身は、DTCP-IP 経由で救出した録画 (tools/dtcpip-rescue) と同じ作法で、復号した TS はそれと
バイト単位で同じ (docs/60)。出力先に dtcpip-rescue の ``out/`` を指定すれば、救出物と同じ場所に並ぶ。
``--manifest`` を付けると、救出ツールと共通の ``manifest.json`` / ``SHA256SUMS.txt`` にも記録する (既定では作らない)。
``--fix`` を付けると、番組情報を読める TS に変換したもの (``fixed/``) も作る。

機器 ID は、このプログラムの出力・ログ・記録のどこにも書かない。

使い方:
    python nasne_export.py --external /path/to/external_disk --dtcp-id-file id.txt            # 一覧を表示
    python nasne_export.py --external /path/to/external_disk --dtcp-id-file id.txt --content-id <ID> --out-dir /path/to/videos
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "dtcpip-rescue"))
import nasne_dat_decrypt as dd  # noqa: E402
import nasne_list_recordings as nlr  # noqa: E402
import rescue  # noqa: E402  (出力先・manifest・sidecar の作法は救出ツールのものをそのまま使う)

ROLES = ("original", "mobile")
# 「原本」は録画した画質 (DR の録画なら DR、3倍の録画なら 3倍)。救出ツール (DTCP-IP) の既定の取得対象と同じ
ROLE_LABEL = {"original": "原本 (DR/3倍)", "mobile": "モバイル"}
DEFAULT_OUT = HERE / "out"    # 出力先の既定 (GUI / CLI で変えられる)
MIN_SYNC_RATIO = 0.99        # TS 同期するパケットの割合。これ未満は失敗 (機器 ID の取り違えなど)
SPACE_MARGIN = 64 * 1024 * 1024


# --------------------------------------------------------------------------- 機器 ID

def parse_dtcp_id(text: str) -> bytes:
    """機器 ID の文字列 (16 進 10 桁。空白・コロン・ハイフン・0x は許す) → 5 バイト。"""
    t = text.strip().lower()
    if t.startswith("0x"):
        t = t[2:]
    t = "".join(ch for ch in t if ch not in " :-")
    if len(t) != 10 or any(ch not in "0123456789abcdef" for ch in t):
        raise ValueError("DTCP 機器 ID は 16 進 10 桁 (基板裏面の DTCP シールの値) です")
    return bytes.fromhex(t)


# --------------------------------------------------------------------------- 名前・記録

def content_key(recording: dict) -> str:
    return recording.get("content_id") or recording["cont_id"]


def output_name(recording: dict, role: str = "original") -> str:
    """救出ツールと同じ ``<content_id>-<タイトル>.ts``。原本以外は ``....<役割>.ts``。"""
    name = rescue.recording_filename({"content_id": content_key(recording), "title": recording.get("title") or ""})
    return name if role == "original" else name[:-3] + f".{role}.ts"


def manifest_id(recording: dict, role: str = "original") -> str:
    cid = content_key(recording)
    return cid if role == "original" else f"{cid}.{role}"


def stream_of(recording: dict, role: str) -> dict | None:
    return next((s for s in recording.get("resources", []) if s.get("role") == role), None)


def is_exported(config: rescue.Config, recording: dict, role: str = "original") -> bool:
    """出力先に、この録画の復号済みファイルがあるか。"""
    return (config.out_dir / output_name(recording, role)).is_file()


def list_outputs(out_dir: Path) -> list[dict]:
    """出力先の ``*.ts.json`` (録画情報 + 復号/救出の記録) から、出力済みの一覧を作る。

    manifest が無くても動く。DTCP-IP 経由の救出物 (同じ形の .ts.json) も拾い、``route`` で見分ける。
    """
    out = []
    try:
        names = sorted(n for n in os.listdir(out_dir) if n.endswith(".ts.json") and not n.startswith("."))
    except OSError:
        return out
    for n in names:
        try:
            d = json.loads((Path(out_dir) / n).read_text(encoding="utf-8"))
            f = d["fetched"]
            out.append({"title": d.get("title", ""), "file": f.get("file", n[:-5]), "bytes": f.get("bytes"),
                        "sha256": f.get("sha256", ""), "route": "hdd" if str(f.get("tool", "")).startswith("nasne_dat_decrypt") else "dtcpip",
                        "incomplete": bool(f.get("incomplete")), "json": n})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return out


def source_conflict(out_dir: Path, listing: dict) -> str | None:
    """出力先が復号元のディスク上なら、その説明を返す (元のディスクは保全対象で、書き込まない)。

    断るのは、(1) 出力先が復号元のディレクトリの中、(2) 復号元がディスクのマウントポイントそのもので、
    出力先が同じデバイス上 (別のパスから同じディスクに書く場合)。PC 上のバックアップのコピーを復号元にしたときは、
    コピーの外であれば同じファイルシステムに出力してよい (断らない)。
    """
    probe = Path(out_dir)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        out_real, out_dev = os.path.realpath(probe), os.stat(probe).st_dev
    except OSError:
        return None
    for d in listing.get("disks", []):
        try:
            root = os.path.realpath(d["root"])
            dev = os.stat(root).st_dev
        except (OSError, TypeError, KeyError):
            continue
        inside = out_real == root or out_real.startswith(root.rstrip(os.sep) + os.sep)
        if inside or (os.path.ismount(root) and out_dev == dev):
            label = {"internal": "内蔵", "external": "外付け"}.get(d.get("storage"), d.get("storage"))
            return (f"出力先が復号元のディスク ({label}) 上にあります。元のディスクには書き込まない設計です。"
                    "別のディスクか、PC 側のフォルダを選んでください")
    return None


class HashingWriter:
    """書き込みながら SHA-256 とバイト数を数える (復号した TS を後から読み直さない)。"""

    def __init__(self, f):
        self.f, self.sha, self.n = f, hashlib.sha256(), 0

    def write(self, b: bytes):
        self.sha.update(b)
        self.n += len(b)
        return self.f.write(b)


def source_path(listing: dict, recording: dict, rel: str) -> str:
    """一覧の ``files[].path`` (ディスクのルートからの相対) → 実際のパス。"""
    disk = next(d for d in listing["disks"] if d["storage"] == recording["disk"])
    return os.path.join(os.path.dirname(disk["db_root"]), *rel.split("/"))


# --------------------------------------------------------------------------- 1 録画の復号

def export_recording(config: rescue.Config, listing: dict, recording: dict, base_key: bytes, *,
                     role: str = "original", fix: bool = False, force: bool = False, manifest: bool = False,
                     allow_incomplete: bool = False, progress=None, cancel=None, emit=print) -> bool:
    """1 録画を復号して、出力先に動画と録画情報の JSON を並べて置く。成功 (スキップを含む) なら True。

    manifest: 救出ツールと共通の manifest.json / SHA256SUMS.txt にも記録する (既定では作らない)。
    allow_incomplete: 本体ファイルの合計が録画 DB の記録と合わなくても、見つかったファイルだけを復号する。
        足りない部分は抜け、再生できるのは見つかった範囲だけ。記録の JSON には ``fetched.incomplete`` を書く。
    progress(処理済みバイト, 全体バイト) と cancel (``is_set()`` を持つもの) は任意。失敗・中止のときの
    途中データは ``<出力先>/.<ファイル名>.partial`` に残す (救出ツールと同じ作法)。
    """
    title = recording.get("title") or content_key(recording)
    mid, filename = manifest_id(recording, role), output_name(recording, role)
    final = config.out_dir / filename
    partial = config.out_dir / f".{filename}.partial"
    conflict = source_conflict(config.out_dir, listing)
    if conflict:
        emit(f"FAILED: {title} ({conflict})")
        return False
    config.out_dir.mkdir(parents=True, exist_ok=True)

    if final.exists() and not force:
        try:
            with rescue.output_update(config) as work:
                if manifest:
                    rescue.entries_for_output(config, filename, mid)
                if fix:
                    rescue.convert_fetched(config, filename, work, emit=emit)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            emit(f"FAILED: {title} (出力または記録: {error})")
            return False
        emit(f"skip (既にあります): {filename}")
        return True

    stream = stream_of(recording, role)
    if stream is None:
        emit(f"FAILED: {title} (この録画に画質 {ROLE_LABEL.get(role, role)} は無い)")
        return False
    if not stream.get("files"):
        emit(f"FAILED: {title} (画質 {ROLE_LABEL.get(role, role)} の本体ファイルが見つからない。{nlr.describe_stream(stream, recording.get('rec_path', ''))})")
        return False
    incomplete = None
    if not stream.get("files_ok"):
        detail = nlr.describe_stream(stream, recording.get("rec_path", ""))
        if not allow_incomplete:
            emit(f"FAILED: {title} (本体ファイルが録画 DB の記録と合わない。{detail})")
            emit("  見つかったファイルだけでも復号したいときは「不完全でも復号する」(CLI は --allow-incomplete) を使う")
            return False
        incomplete = detail
        emit(f"注意: {title}: 本体ファイルが録画 DB の記録と合わない。見つかったファイルだけを復号する ({detail})")
    total = stream["files_total_size"]
    try:
        free = shutil.disk_usage(config.out_dir).free
    except OSError:
        free = None
    if free is not None and free < total + SPACE_MARGIN:
        emit(f"FAILED: {title} (出力先の空きが足りない: 必要 {total} バイト、空き {free} バイト)")
        return False

    if partial.exists() or partial.is_symlink():
        kept, n = partial.with_name(f"{partial.name}.{rescue.stamp()}"), 1
        while kept.exists() or kept.is_symlink():
            kept, n = partial.with_name(f"{partial.name}.{rescue.stamp()}-{n}"), n + 1
        try:
            os.rename(partial, kept)
        except OSError as error:
            emit(f"FAILED: {title} (前回の途中データを退避できない: {error})")
            return False
        emit(f"  前回の途中データを退避: {kept}")

    try:
        out = partial.open("xb")
    except OSError as error:
        emit(f"FAILED: {title} (途中データを作れない: {error})")
        return False

    writer = HashingWriter(out)
    pkts = sync = done = 0
    failure, cancelled = None, False
    try:
        with out:
            for item in stream["files"]:
                def step(pos, base=done):
                    if progress is not None:
                        progress(base + pos, total)
                fb, p, s, rest = dd.decrypt_file(source_path(listing, recording, item["path"]), writer, base_key,
                                                 None, strip_ts=False, progress=step, cancel=cancel)
                pkts, sync, done = pkts + p, sync + s, done + item["size"]
                emit(f"  {item['path']}: fb=0x{fb:02x}, {p} パケット中 {s} が TS 同期" + (f" (端数 {rest} バイト)" if rest else ""))
            out.flush()
    except dd.Cancelled:
        failure, cancelled = "中止しました", True
    except ValueError as error:
        failure = f"復号できない ({error})"
    except (OSError, RuntimeError) as error:
        failure = str(error)
    if failure is None:
        if incomplete is None and writer.n != stream["cleartext_size"]:
            failure = f"出力 {writer.n} バイトが録画 DB の記録 {stream['cleartext_size']} バイトと違う"
        elif pkts == 0 or sync < pkts * MIN_SYNC_RATIO:
            failure = f"TS 同期するパケットが {sync}/{pkts} しかない (機器 ID が違う録画かもしれない)"
    if failure is not None:
        emit(f"{'中止' if cancelled else 'FAILED'}: {title}" + ("" if cancelled else f" ({failure})"))
        if partial.exists() and partial.stat().st_size == 0:
            partial.unlink()
        else:
            emit(f"  途中データを残しました: {partial}")
        return False

    published = False
    try:
        digest, size = writer.sha.hexdigest(), writer.n
        fetched_at = datetime.now().isoformat(timespec="seconds")
        sidecar = dict(recording)
        sidecar["fetched"] = {
            "at": fetched_at, "file": filename, "bytes": size, "sha256": digest,
            "tool": "nasne_dat_decrypt (PC: HDD の .dat を AES-128-CBC で復号。DTCP-IP も本体も使わない)",
            "role": role, "source_files": [f["path"] for f in stream["files"]],
            "packets": pkts, "sync_packets": sync,
        }
        if incomplete is not None:
            sidecar["fetched"]["incomplete"] = incomplete
        entry = {"id": mid, "title": recording.get("title", ""), "file": filename, "bytes": size,
                 "sha256": digest, "fetched_at": fetched_at, "route": "hdd"}
        with rescue.output_update(config) as work:
            entries = rescue.entries_for_output(config, filename, mid) if manifest else []
            if final.exists() and not force:
                raise FileExistsError(f"復号中に出力ができた: {filename}")
            updates = {config.out_dir / f"{filename}.json": json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n"}
            if manifest:
                updates.update(rescue.manifest_updates(config, entries, entry))
            rescue.publish_output(work / "fetch", partial, final, updates)
            published = True
            if fix:
                rescue.convert_fetched(config, filename, work, source_digest=digest, emit=emit)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        emit(f"FAILED: {title} (出力または記録: {error})")
        emit(f"  復号した録画を残しました: {final}" if published else f"  途中データを残しました: {partial}")
        return False
    emit(f"OK: {filename} ({size} バイト, sha256 {digest})" + (" ※不完全 (本体ファイルが足りないぶん、再生できる範囲は短い)" if incomplete is not None else ""))
    return True


# --------------------------------------------------------------------------- CLI

def _fmt_size(n: int | None) -> str:
    return "-" if n is None else f"{n / 1024 ** 3:.2f} GiB"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="HDD の録画を PC だけで復号し、指定した場所に動画と録画情報の JSON を並べて置く。")
    ap.add_argument("--internal", metavar="DIR", help="内蔵 HDD のデータ区画 (00000015/ を含むディレクトリ)")
    ap.add_argument("--external", metavar="DIR", help="外付けのマウント先 (00000015/ を含むディレクトリ)")
    ap.add_argument("--nasne-scripts", metavar="DIR", help="姉妹リポジトリの scripts/ (既定: 環境変数 NASNE_SCRIPTS)")
    ap.add_argument("--dtcp-id-file", metavar="FILE", help="機器 ID (16 進 10 桁) を書いたファイル。環境変数 NASNE_DTCP_ID でも渡せる")
    ap.add_argument("--dtcp-id", metavar="HEX10", help="機器 ID を直接渡す (プロセス一覧に見えるので、通常は --dtcp-id-file)")
    ap.add_argument("--content-id", action="append", metavar="ID", help="復号する録画 (複数指定可)")
    ap.add_argument("--all-recordings", action="store_true", help="一覧にある録画をすべて復号する")
    ap.add_argument("--role", choices=ROLES, default="original", help="復号する画質 (既定: original)")
    ap.add_argument("--out-dir", metavar="DIR", help="出力先 (動画とその JSON を置く場所。既定: このツールの out/。復号元のディスク上は不可)")
    ap.add_argument("--manifest", action="store_true", help="救出ツールと共通の manifest.json / SHA256SUMS.txt にも記録する")
    ap.add_argument("--fix", action="store_true", help="復号後に ts_fix で番組情報を読める TS も作る (out/fixed/)")
    ap.add_argument("--force", action="store_true", help="既にある出力も作り直す")
    ap.add_argument("--allow-incomplete", action="store_true",
                    help="本体ファイルの合計が録画 DB の記録と合わない録画も、見つかったファイルだけで復号する (足りない部分は抜ける)")
    a = ap.parse_args()
    if not a.internal and not a.external:
        ap.error("--internal か --external のどちらかは必要です")

    try:
        listing = nlr.list_recordings(a.internal, a.external, a.nasne_scripts)
    except nlr.DbModuleError as e:
        sys.exit(str(e))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    recs = listing["recordings"]
    config = rescue.resolve_config(out_dir=a.out_dir or str(DEFAULT_OUT))
    if not a.content_id and not a.all_recordings:
        for r in recs:
            s = stream_of(r, "original")
            flag = "出力済み" if is_exported(config, r) else ("要確認" if not r["files_ok"] else "")
            print(f"{r['content_id']}  {(r['date'] or '')[:16].replace('T', ' ')}  {r['duration'] or '-':>8}  "
                  f"{_fmt_size(s['cleartext_size'] if s else None):>9}  {(r.get('quality') or '-'):<4} {r['disk']:<8} {flag:<6} {r['title']}")
            for problem in r.get("files_problems", []):
                print(f"    要確認: {problem}")
        print(f"\n{len(recs)} 件。復号するには --content-id <ID> か --all-recordings を付ける (出力先: {config.out_dir})", file=sys.stderr)
        return 0

    try:
        require = dd.require_crypto
        require()
        text = a.dtcp_id or os.environ.get("NASNE_DTCP_ID") or (Path(a.dtcp_id_file).read_text(encoding="utf-8") if a.dtcp_id_file else "")
        base = dd.base_key(parse_dtcp_id(text))
    except (RuntimeError, ValueError, OSError) as e:
        sys.exit(str(e) if str(e) else "機器 ID を --dtcp-id-file / NASNE_DTCP_ID / --dtcp-id で渡してください")
    wanted = recs if a.all_recordings else [r for r in recs if r["content_id"] in set(a.content_id)]
    missing = set(a.content_id or []) - {r["content_id"] for r in wanted}
    for m in sorted(missing):
        print(f"一覧に無い content_id: {m}", file=sys.stderr)
    ok = 0
    last = [0.0]

    def prog(done, total):
        now = time.monotonic()
        if now - last[0] >= 5 or done >= total:
            last[0] = now
            print(f"  {done * 100 // max(total, 1)}% ({done}/{total})", file=sys.stderr)

    for r in wanted:
        print(f"== {r['title']}", file=sys.stderr)
        ok += bool(export_recording(config, listing, r, base, role=a.role, fix=a.fix, force=a.force, manifest=a.manifest,
                                    allow_incomplete=a.allow_incomplete, progress=prog, emit=lambda m: print(m, file=sys.stderr)))
    print(f"{ok}/{len(wanted)} 件成功", file=sys.stderr)
    return 0 if ok == len(wanted) and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
