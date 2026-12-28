#!/usr/bin/env python3
"""00110022.dlm (HDD と本体の紐付けファイル) から、本体の DTCP 機器 ID を取り出して表示する。

``00110022.dlm`` は内蔵 HDD の sys1 (p1。本体上では /disk0) の直下にある 148 バイトのファイルで、本体のチップ個体 ID
(8 バイト) が入っている。その先頭 5 バイトが、本体裏面の DTCP ラベルの値と同じ DTCP 機器 ID で、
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
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DLM_NAME = "00110022.dlm"
ID_BYTES = 5


def load_dlm_mng(hint: str | None):
    """姉妹リポジトリの scripts/dlm_mng.py を読み込む。見つからなければ SystemExit。"""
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
    sys.exit("姉妹リポジトリ SonyNasne-debian の scripts/ (dlm_mng.py と dlm_crypto.py) が見つかりません。"
             "--nasne-scripts DIR か環境変数 NASNE_SCRIPTS で場所を指定してください。")


def read_dtcp_id(path: str, mod) -> bytes:
    """.dlm を復号して CRC を確かめ、DTCP 機器 ID (5 バイト) を返す。"""
    if os.path.isdir(path):
        path = os.path.join(path, DLM_NAME)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        sys.exit(f"読めません: {e}")
    try:
        r = mod.parse(data)
    except Exception as e:  # サイズ違い・形式違いなど (dlm_mng 側の例外の種類に依存しない)
        sys.exit(f"{DLM_NAME} として読めません ({len(data)} バイト): {e}")
    if not r["crc_ok"]:
        sys.exit("CRC が合いません。壊れた / 別形式のファイルなので、中の ID は信用できません。")
    return bytes(r["chipid"][:ID_BYTES])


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

    dtcp_id = read_dtcp_id(a.dlm, load_dlm_mng(a.nasne_scripts))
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
