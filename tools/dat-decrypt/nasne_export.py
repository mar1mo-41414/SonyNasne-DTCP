#!/usr/bin/env python3
"""HDD の録画を PC だけで復号し、dtcpip-rescue と同じ out/ に同じ形で置く。

``nasne_list_recordings.py`` が読んだ録画の一覧から、選んだ録画の本体 (.dat) を ``nasne_dat_decrypt.py`` の
鍵で復号し、``tools/dtcpip-rescue`` が DTCP-IP 経由で救出したものと同じ場所・同じ名前・同じ記録で保存する:

    out/<content_id>-<タイトル>.ts        復号済みの TS (192 バイト単位のタイムスタンプ付き。救出物とバイト単位で同じ)
    out/<content_id>-<タイトル>.ts.json   録画の情報 + 復号の記録 (SHA-256 つき)
    out/manifest.json, SHA256SUMS.txt     救出物と共通の記録 (どちらの経路で取った録画も 1 つにまとまる)
    out/fixed/                            ``--fix`` で番組情報を読める TS に変換したもの (ts_fix.py)

既にある出力 (DTCP-IP 経由で取ったものを含む) はスキップする。復号した TS は、DTCP-IP 経由で救出した同じ録画と
SHA-256 が一致することを確認している (docs/60)。機器 ID は、このプログラムの出力・ログ・記録のどこにも書かない。

使い方:
    python nasne_export.py --external /path/to/external_disk --dtcp-id-file id.txt            # 一覧を表示
    python nasne_export.py --external /path/to/external_disk --dtcp-id-file id.txt --content-id <ID>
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
ROLE_LABEL = {"original": "原本", "mobile": "モバイル"}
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
        raise ValueError("DTCP 機器 ID は 16 進 10 桁 (本体裏面の DTCP ラベルの値) です")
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


def exported_ids(config: rescue.Config) -> set[str]:
    """out/ の manifest にあり、ファイルも残っている録画の id。"""
    try:
        entries = rescue.read_manifest(config)
    except (OSError, ValueError, KeyError):
        return set()
    return {e["id"] for e in entries if (config.out_dir / e.get("file", "")).is_file()}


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
                     role: str = "original", fix: bool = False, force: bool = False,
                     progress=None, cancel=None, emit=print) -> bool:
    """1 録画を復号して out/ に置く。成功 (スキップを含む) なら True。

    progress(処理済みバイト, 全体バイト) と cancel (``is_set()`` を持つもの) は任意。失敗・中止のときの
    途中データは ``out/.<ファイル名>.partial`` に残す (救出ツールと同じ作法)。
    """
    title = recording.get("title") or content_key(recording)
    mid, filename = manifest_id(recording, role), output_name(recording, role)
    final = config.out_dir / filename
    partial = config.out_dir / f".{filename}.partial"
    config.out_dir.mkdir(parents=True, exist_ok=True)

    if final.exists() and not force:
        try:
            with rescue.output_update(config) as work:
                rescue.entries_for_output(config, filename, mid)
                if fix:
                    rescue.convert_fetched(config, filename, work, emit=emit)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            emit(f"FAILED: {title} (出力または記録: {error})")
            return False
        emit(f"skip (既にあります): {filename}")
        return True

    stream = stream_of(recording, role)
    if stream is None or not stream.get("files"):
        emit(f"FAILED: {title} (画質 {ROLE_LABEL.get(role, role)} の本体ファイルが見つからない)")
        return False
    if not stream.get("files_ok"):
        emit(f"FAILED: {title} (本体ファイルの合計が録画 DB の記録と合わない。録画が途中で終わった可能性がある)")
        return False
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
        if writer.n != stream["cleartext_size"]:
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
        entry = {"id": mid, "title": recording.get("title", ""), "file": filename, "bytes": size,
                 "sha256": digest, "fetched_at": fetched_at, "route": "hdd"}
        with rescue.output_update(config) as work:
            entries = rescue.entries_for_output(config, filename, mid)
            if final.exists() and not force:
                raise FileExistsError(f"復号中に出力ができた: {filename}")
            updates = {config.out_dir / f"{filename}.json": json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n",
                       **rescue.manifest_updates(config, entries, entry)}
            rescue.publish_output(work / "fetch", partial, final, updates)
            published = True
            if fix:
                rescue.convert_fetched(config, filename, work, source_digest=digest, emit=emit)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        emit(f"FAILED: {title} (出力または記録: {error})")
        emit(f"  復号した録画を残しました: {final}" if published else f"  途中データを残しました: {partial}")
        return False
    emit(f"OK: {filename} ({size} バイト, sha256 {digest})")
    return True


# --------------------------------------------------------------------------- CLI

def _fmt_size(n: int | None) -> str:
    return "-" if n is None else f"{n / 1024 ** 3:.2f} GiB"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="HDD の録画を PC だけで復号し、dtcpip-rescue と同じ out/ に置く。")
    ap.add_argument("--internal", metavar="DIR", help="内蔵 HDD のデータ区画 (00000015/ を含むディレクトリ)")
    ap.add_argument("--external", metavar="DIR", help="外付けのマウント先 (00000015/ を含むディレクトリ)")
    ap.add_argument("--nasne-scripts", metavar="DIR", help="姉妹リポジトリの scripts/ (既定: 環境変数 NASNE_SCRIPTS)")
    ap.add_argument("--dtcp-id-file", metavar="FILE", help="機器 ID (16 進 10 桁) を書いたファイル。環境変数 NASNE_DTCP_ID でも渡せる")
    ap.add_argument("--dtcp-id", metavar="HEX10", help="機器 ID を直接渡す (プロセス一覧に見えるので、通常は --dtcp-id-file)")
    ap.add_argument("--content-id", action="append", metavar="ID", help="復号する録画 (複数指定可)")
    ap.add_argument("--all-recordings", action="store_true", help="一覧にある録画をすべて復号する")
    ap.add_argument("--role", choices=ROLES, default="original", help="復号する画質 (既定: original)")
    ap.add_argument("--out-dir", metavar="DIR", help="出力先 (既定: dtcpip-rescue と同じ out/)")
    ap.add_argument("--fix", action="store_true", help="復号後に ts_fix で番組情報を読める TS も作る (out/fixed/)")
    ap.add_argument("--force", action="store_true", help="既にある出力も作り直す")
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
    config = rescue.resolve_config(out_dir=a.out_dir)
    if not a.content_id and not a.all_recordings:
        done = exported_ids(config)
        for r in recs:
            s = stream_of(r, "original")
            flag = "出力済み" if manifest_id(r) in done else ("要確認" if not r["files_ok"] else "")
            print(f"{r['content_id']}  {(r['date'] or '')[:16].replace('T', ' ')}  {r['duration'] or '-':>8}  "
                  f"{_fmt_size(s['cleartext_size'] if s else None):>9}  {r['disk']:<8} {flag:<6} {r['title']}")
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
        ok += bool(export_recording(config, listing, r, base, role=a.role, fix=a.fix, force=a.force,
                                    progress=prog, emit=lambda m: print(m, file=sys.stderr)))
    print(f"{ok}/{len(wanted)} 件成功", file=sys.stderr)
    return 0 if ok == len(wanted) and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
