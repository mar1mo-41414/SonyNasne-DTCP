#!/usr/bin/env python3
"""00110022.dlm (HDD と本体の紐付けファイル) から、本体の DTCP 機器 ID を取り出して表示する。

``00110022.dlm`` は内蔵 HDD の sys1 (p1。本体上では /disk0) の直下にある 148 バイトのファイルで、本体のチップ個体 ID
(8 バイト) が入っている。その先頭 5 バイトが、基板裏面の DTCP シールの値と同じ DTCP 機器 ID で、
``nasne_dat_decrypt.py`` / ``nasne_export.py`` / ``decrypt_gui.py`` の復号に使う (docs/58)。

.dlm の暗号は姉妹リポジトリ (SonyNasne-debian) の scripts/dlm_mng.py と dlm_crypto.py が持つ。このツールは鍵を持たず、
``--nasne-scripts DIR``、環境変数 ``NASNE_SCRIPTS``、隣の ``../SonyNasne-debian/scripts`` の順に探して読み込む。

機器 ID は個体を特定する値で、知っていれば誰でもその個体の録画を復号できる。表示や保存の扱いに注意すること
(共有・コミットしない)。

使い方:
    python3 dtcp_id_from_dlm.py /path/to/00110022.dlm            # 表示 (ファイルの代わりに、それがあるディレクトリでもよい)
    python3 dtcp_id_from_dlm.py /path/to/00110022.dlm -q         # 16 進 10 桁だけを出力 (他のコマンドに渡す用)
    python3 dtcp_id_from_dlm.py /path/to/00110022.dlm -o id.txt  # 10 桁をファイルに保存 (所有者のみ読める権限。--dtcp-id-file 用)
"""
import argparse
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DLM_NAME = "00110022.dlm"
ID_BYTES = 5


class DlmIdError(Exception):
    """.dlm を読めない・信用できない。メッセージは利用者にそのまま見せてよい (機器 ID の値は含めない)。"""


def load_dlm_mng(hint: str | None):
    """姉妹リポジトリの scripts/dlm_mng.py を読み込む。見つからなければ DlmIdError。"""
    cands = [hint, os.environ.get("NASNE_SCRIPTS"), os.path.join(HERE, "..", "..", "..", "SonyNasne-debian", "scripts")]
    for d in cands:
        if not d:
            continue
        p = os.path.join(d, "dlm_mng.py")
        if os.path.isfile(p) and os.path.isfile(os.path.join(d, "dlm_crypto.py")):
            sys.path.insert(0, os.path.abspath(d))
            spec = importlib.util.spec_from_file_location("dlm_mng", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise DlmIdError("姉妹リポジトリ SonyNasne-debian の scripts/ (dlm_mng.py と dlm_crypto.py) が見つかりません。"
                     "--nasne-scripts DIR (GUI は scripts/ の欄) か環境変数 NASNE_SCRIPTS で場所を指定してください。")


def read_dtcp_id(path: str, mod) -> bytes:
    """.dlm を復号して CRC を確かめ、DTCP 機器 ID (5 バイト) を返す。読めなければ DlmIdError。"""
    if os.path.isdir(path):
        path = os.path.join(path, DLM_NAME)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        raise DlmIdError(f"読めません: {e}") from None
    try:
        r = mod.parse(data)
    except Exception as e:  # サイズ違い・形式違いなど (dlm_mng 側の例外の種類に依存しない)
        raise DlmIdError(f"{DLM_NAME} として読めません ({len(data)} バイト): {e}") from None
    if not r["crc_ok"]:
        raise DlmIdError("CRC が合いません。壊れた / 別形式のファイルなので、中の ID は信用できません。")
    return bytes(r["chipid"][:ID_BYTES])


# --------------------------------------------------------------------------- sys1 の場所を探す (GUI 用。Linux のみ)

def _mounts() -> list[tuple[str, str]]:
    """/proc/mounts の (デバイス, マウント先)。マウント先の空白などの \\040 形式は戻す。"""
    out = []
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    out.append((parts[0], re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1])))
    except OSError:
        pass
    return out


def find_sys1_dlm(data_mount: str) -> str | None:
    """データ区画 (p3) のマウント先から、**同じディスクの**別の区画 (sys1 = p1 など) の直下にある 00110022.dlm を探す。

    マウント先そのもの (サブディレクトリは不可) を指定する。マウントされていない・Linux 以外・別のディスクなら None。
    PC 自身のディスクや、別の個体のディスクの .dlm を拾わないよう、同じディスクの区画だけを見る。
    """
    if not sys.platform.startswith("linux"):
        return None
    mounts = _mounts()
    real = os.path.realpath(data_mount)
    src = next((s for s, m in mounts if s.startswith("/dev/") and os.path.realpath(m) == real), None)
    if src is None:
        return None
    sysdir = os.path.realpath(f"/sys/class/block/{os.path.basename(os.path.realpath(src))}")
    if not os.path.isfile(os.path.join(sysdir, "partition")):
        return None                                       # 区画ではない (ディスク全体など)
    disk_dir = os.path.dirname(sysdir)
    parts = []
    for name in os.listdir(disk_dir):
        try:
            with open(os.path.join(disk_dir, name, "partition")) as f:
                parts.append((int(f.read().strip()), name))
        except (OSError, ValueError):
            continue
    mounted: dict[str, list[str]] = {}
    for s, m in mounts:
        if s.startswith("/dev/"):
            mounted.setdefault(os.path.basename(os.path.realpath(s)), []).append(m)
    for _num, name in sorted(parts):                      # p1 (sys1) から順に
        for m in mounted.get(name, []):
            path = os.path.join(m, DLM_NAME)
            if os.path.isfile(path):
                return path
    return None


def media_roots(tops: tuple[str, ...] = ("/media", "/run/media"), env=None, is_root: bool | None = None) -> list[str]:
    """外付けディスクが自動マウントされる場所 (その直下に、ディスクごとのマウント先が並ぶ)。実在するものだけ。

    udisks の自動マウントは ``/media/<ユーザー名>/<ラベル>`` (Ubuntu 系) か ``/run/media/<ユーザー名>/<ラベル>`` (Fedora 系)。
    ``sudo`` で起動すると ``$USER`` が root になるので、``sudo`` を起こした人 (``$SUDO_USER``) の分も見る。
    root で動いているときは、すべてのユーザーの分を見る。
    """
    env = os.environ if env is None else env
    if is_root is None:
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    users = []
    for k in ("USER", "LOGNAME", "SUDO_USER", "USERNAME"):
        v = env.get(k)
        if v and v not in users:
            users.append(v)
    out = []
    for top in tops:
        names = list(users)
        if is_root:
            try:
                names += [n for n in sorted(os.listdir(top)) if n not in names]
            except OSError:
                pass
        out += [os.path.join(top, n) for n in names] + [top]     # top 自身: /media/<ラベル> に直接マウントする古い方式
    out += ["/mnt", "/Volumes"]
    return [d for d in dict.fromkeys(out) if os.path.isdir(d)]


def block_mounts() -> list[str]:
    """/proc/mounts にある、ブロックデバイス (/dev/…) のマウント先。場所を問わず探すために使う (Linux 以外は空)。"""
    return [m for s, m in _mounts() if s.startswith("/dev/")]


def candidate_dirs() -> list[str]:
    """ファイル選択の開始位置の候補: 一般的なマウント先の直下で、00110022.dlm があるディレクトリ。"""
    found = []
    for base in media_roots():
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for n in names:
            d = os.path.join(base, n)
            if os.path.isfile(os.path.join(d, DLM_NAME)) and d not in found:
                found.append(d)
    return found


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="00110022.dlm から DTCP 機器 ID を取り出して表示する。")
    ap.add_argument("dlm", metavar="FILE_OR_DIR", help=f"{DLM_NAME}、またはそれがあるディレクトリ (内蔵 HDD の sys1 のマウント先)")
    ap.add_argument("-q", "--quiet", action="store_true", help="16 進 10 桁だけを出力する")
    ap.add_argument("-o", "--output", metavar="FILE", help="16 進 10 桁をファイルに保存する (所有者のみ読める権限。表示はしない)")
    ap.add_argument("--force", action="store_true", help="-o の保存先が既にあっても上書きする")
    ap.add_argument("--nasne-scripts", metavar="DIR", help="姉妹リポジトリの scripts/ (既定: 環境変数 NASNE_SCRIPTS)")
    a = ap.parse_args()

    try:
        dtcp_id = read_dtcp_id(a.dlm, load_dlm_mng(a.nasne_scripts))
    except DlmIdError as e:
        sys.exit(str(e))
    plain = dtcp_id.hex()

    if a.output:
        flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if a.force else os.O_EXCL)
        try:
            fd = os.open(a.output, flags, 0o600)
        except FileExistsError:
            sys.exit(f"{a.output} は既にあります。上書きするなら --force を付けてください。")
        except OSError as e:
            sys.exit(f"保存できません: {e}")
        with os.fdopen(fd, "w") as f:
            f.write(plain + "\n")
        print(f"DTCP 機器 ID を {a.output} に保存しました (所有者のみ読める権限)。共有・コミットしないでください。")
    elif a.quiet:
        print(plain)
    else:
        print(f"DTCP 機器 ID (16 進 10 桁): {plain}")
        print(f"  区切り表記:              {':'.join(f'{b:02x}' for b in dtcp_id)}")
        print("  (チップ個体 ID 8 バイトの先頭 5 バイト。個体を特定する値です。共有・コミットしないでください)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
