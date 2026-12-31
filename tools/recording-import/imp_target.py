"""録画を登録する先: sshd を入れた nasne、または PC にマウントした nasne の内蔵 HDD。

どちらも「内蔵 HDD のデータ区画 (XFS。本体上では /disk0) の ``00000015/`` 以下」を、相対パス ``rel`` で読み書きする。
``rel`` の例: ``00/000000010.dat`` (バケット DB の世代ファイル)、``05/0001/0000/000.dat`` (録画 05 の DR 本体)。

SSH の nasne (公式 FW + dropbear) には sftp-server が無い。読み書きは ``ssh host cat`` と、``tar`` をパイプで流す方式で行う。
SSH の鍵は ssh-agent か ``-i`` の鍵ファイル (パスフレーズ無し) を使い、パスワードは聞かない (BatchMode)。
利用者の ``~/.ssh/known_hosts`` は触らず、このツール専用の known_hosts を使う。
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")           # 実行時のデータ (コミットしない)
ROOT_DIR = "00000015"
DISK_PREFIX = "/disk0"            # 鍵の計算に使う、本体から見た内蔵 HDD のパス (PC にマウントしていても同じ)
DLM_NAME = "00110022.dlm"
GROUP_RE = re.compile(r"^\d\d/\d\d$")


def invoker():
    """``sudo`` で起動されたとき、起動した本人の passwd エントリ。root が直接動かしているとき・sudo でないときは None。

    HDD に直接書く (XFS は root の所有) には管理者権限が要るが、ssh の接続に root は要らない。sudo の下の root は、
    起動した本人の鍵 (``~/.ssh/id_*``) も ssh-agent も使えず、ssh の認証に失敗するので、ssh は本人として動かす。"""
    if os.name != "posix" or os.geteuid() != 0:
        return None
    try:
        uid = int(os.environ["SUDO_UID"])
    except (KeyError, ValueError):
        return None
    if uid == 0:
        return None
    import pwd
    try:
        return pwd.getpwuid(uid)
    except KeyError:
        return None


def ssh_user_kwargs():
    """ssh のプロセスを、sudo で起動した本人として動かすための subprocess の引数 (そうでなければ空)。"""
    pw = invoker()
    if pw is None:
        return {}
    env = dict(os.environ, HOME=pw.pw_dir, USER=pw.pw_name, LOGNAME=pw.pw_name)
    return dict(user=pw.pw_uid, group=pw.pw_gid, extra_groups=os.getgrouplist(pw.pw_name, pw.pw_gid), env=env)


def give_to_invoker(path):
    """sudo で起動したとき、root が作った data/ の下のもの (フォルダなら中身も) の所有者を、起動した本人に戻す。

    戻さないと、あとで普通に起動したときに設定や known_hosts を書けない。data/ の外は触らない。"""
    pw = invoker()
    if pw is None:
        return
    data = os.path.realpath(DATA_DIR)
    top = os.path.realpath(path)
    if top != data and not top.startswith(data + os.sep):
        return

    def ch(p):
        try:
            os.lchown(p, pw.pw_uid, pw.pw_gid)
        except OSError:
            pass
    if os.path.exists(top):
        ch(top)
        if os.path.isdir(top):
            for dp, dn, fn in os.walk(top):
                for n in dn + fn:
                    ch(os.path.join(dp, n))


def dlm_module():
    """機器 ID と sys1 の探索 (``tools/dat-decrypt/dtcp_id_from_dlm.py``)。"""
    d = os.path.join(HERE, "..", "dat-decrypt")
    if d not in sys.path:
        sys.path.insert(0, d)
    import dtcp_id_from_dlm
    return dtcp_id_from_dlm


class TargetError(Exception):
    """接続・読み書きの失敗。メッセージは利用者にそのまま見せてよい。"""


class Cancelled(Exception):
    pass


def _check_cancel(cancel):
    if cancel is not None and cancel():
        raise Cancelled("中止しました")


class Target:
    kind = ""
    disk_prefix = DISK_PREFIX

    def describe(self):
        raise NotImplementedError

    def bucket_dirs(self):
        """{バケット: そこにある番号フォルダの集合}。"""
        return {b: {d for d in self.listdir(b) if re.fullmatch(r"\d\d", d)} for b in self.listdir("") if re.fullmatch(r"\d\d", b)}

    def api_count(self):
        """公式 API の録画件数 (取れない対象は None)。"""
        return None

    def stations(self):
        """本体のチャンネル一覧 (地上波のデジタル TV)。[{"nw_id","ts_id","svc_id","ch_no","key","name"}]。取れない対象は []。"""
        return []


# --------------------------------------------------------------------------- PC にマウントした内蔵 HDD

class LocalTarget(Target):
    kind = "local"

    def __init__(self, root, sys1=None):
        self.root = os.path.abspath(root)             # データ区画のマウント先 (直下に 00000015/ がある)
        self.sys1 = sys1                              # .dlm のあるディレクトリ (sys1 のマウント先) か .dlm 自体。None なら自動探索
        self.base = os.path.join(self.root, ROOT_DIR)

    def describe(self):
        return f"内蔵 HDD (PC にマウント): {self.root}"

    def check(self):
        if not os.path.isdir(self.base):
            raise TargetError(f"{self.base} がありません。nasne の内蔵 HDD のデータ区画 (XFS) をマウントして、そのマウント先を選んでください。")
        if not os.path.isfile(os.path.join(self.base, "00", "000000010.dat")):
            raise TargetError("録画 DB (00000015/00/) がありません。録画が 1 件も無い HDD には未対応です。")
        if not os.access(os.path.join(self.base, "00"), os.W_OK):
            raise TargetError("書き込めません (権限)。XFS の HDD は root の所有なので、管理者権限で起動するか、書き込み可能な状態でマウントしてください。")

    def _p(self, rel):
        p = os.path.normpath(os.path.join(self.base, rel))
        if not p.startswith(self.base + os.sep):
            raise TargetError(f"不正なパス: {rel}")
        return p

    def read(self, rel):
        with open(self._p(rel), "rb") as f:
            return f.read()

    def write(self, rel, data):
        p = self._p(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

    def listdir(self, rel):
        try:
            return sorted(os.listdir(self._p(rel) if rel else self.base))
        except OSError:
            return []

    def exists(self, rel):
        return os.path.exists(self._p(rel))

    def put_tree(self, local_dir, rels, progress=None, cancel=None):
        """local_dir 以下の rels (相対パスの一覧) を、同じ相対パスで書く。progress(送ったバイト数)。"""
        done = 0
        for rel in rels:
            _check_cancel(cancel)
            if rel.endswith("/"):                          # 空のフォルダ
                os.makedirs(self._p(rel), exist_ok=True)
                continue
            dst = self._p(rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(os.path.join(local_dir, rel), "rb") as s, open(dst, "wb") as d:
                while True:
                    buf = s.read(1 << 22)
                    if not buf:
                        break
                    d.write(buf)
                    done += len(buf)
                    if progress:
                        progress(done)
                    _check_cancel(cancel)
                d.flush()
                os.fsync(d.fileno())

    def md5s(self, rels, cancel=None):
        out = {}
        for rel in rels:
            _check_cancel(cancel)
            h = hashlib.md5()
            with open(self._p(rel), "rb") as f:
                for blk in iter(lambda: f.read(1 << 22), b""):
                    h.update(blk)
            out[rel] = h.hexdigest()
        return out

    def remove_group(self, rel):
        if not GROUP_RE.match(rel):
            raise TargetError(f"消せない場所です: {rel}")
        shutil.rmtree(self._p(rel), ignore_errors=True)

    def free_bytes(self):
        st = os.statvfs(self.root)
        return st.f_bavail * st.f_frsize

    def read_dlm(self):
        """00110022.dlm のバイト列。見つからなければ None。"""
        cands = []
        if self.sys1:
            cands.append(self.sys1 if os.path.isfile(self.sys1) else os.path.join(self.sys1, DLM_NAME))
        else:
            p = dlm_module().find_sys1_dlm(self.root)
            if p:
                cands.append(p)
        for p in cands:
            try:
                with open(p, "rb") as f:
                    return f.read()
            except OSError:
                continue
        return None

    def finish(self, restart, log):
        try:
            os.sync()
        except AttributeError:
            pass
        log("書き込みを反映しました (HDD を本体に戻せます。本体の再起動は不要です)")


# --------------------------------------------------------------------------- sshd を入れた nasne

class _Counter(io.RawIOBase):
    """読んだバイト数を数える (tar に渡すファイルの包み)。"""

    def __init__(self, f, on_read):
        self.f, self.on_read = f, on_read

    def readable(self):
        return True

    def readinto(self, b):
        n = self.f.readinto(b)
        if n:
            self.on_read(n)
        return n


class SshTarget(Target):
    kind = "ssh"

    def __init__(self, host, user="root", key=None, port=22, known_hosts=None):
        self.host, self.user, self.key, self.port = host.strip(), user.strip() or "root", (key or None), int(port or 22)
        self.known_hosts = known_hosts or os.path.join(DATA_DIR, "known_hosts")
        os.makedirs(os.path.dirname(self.known_hosts), exist_ok=True)
        if known_hosts is None:
            give_to_invoker(DATA_DIR)                        # ssh は本人として動くので、known_hosts を本人が書けるようにする
        self.base = f"{DISK_PREFIX}/{ROOT_DIR}"

    def describe(self):
        return f"nasne (ssh): {self.user}@{self.host}"

    # ---- ssh の呼び出し
    def _argv(self, cmd):
        a = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
             "-o", f"UserKnownHostsFile={self.known_hosts}", "-o", "ConnectTimeout=10",
             "-o", "ServerAliveInterval=15", "-o", "LogLevel=ERROR", "-p", str(self.port)]
        if self.key:
            a += ["-i", self.key, "-o", "IdentitiesOnly=yes"]
        return a + [f"{self.user}@{self.host}", cmd]

    def _run(self, cmd, data=None, timeout=120, check=True):
        try:
            p = subprocess.run(self._argv(cmd), input=data, capture_output=True, timeout=timeout, **ssh_user_kwargs())
        except FileNotFoundError:
            raise TargetError("ssh コマンドが見つかりません (OpenSSH クライアントを入れてください)")
        except subprocess.TimeoutExpired:
            raise TargetError("ssh がタイムアウトしました")
        if check and p.returncode != 0:
            err = p.stderr.decode("utf-8", "replace").strip()
            if "Permission denied" in err:
                raise TargetError("ssh の認証に失敗しました (鍵で入れるようにしてください。パスワード認証は使いません)")
            if "REMOTE HOST IDENTIFICATION HAS CHANGED" in err or "Host key verification failed" in err:
                raise TargetError(f"ホスト鍵が前回と違います。本体を入れ替えたなら {self.known_hosts} の該当行を消してください")
            if p.returncode == 255:
                raise TargetError(f"ssh で接続できません: {err or '応答なし'}")
            raise TargetError(f"コマンドが失敗しました ({cmd[:60]}): {err or p.returncode}")
        return p

    def _q(self, rel):
        if not re.fullmatch(r"[0-9A-Za-z_./-]+", rel) or ".." in rel.split("/"):
            raise TargetError(f"不正なパス: {rel}")
        return f"{self.base}/{rel}"

    def check(self):
        p = self._run(f"test -d {self.base}/00 && test -f {self.base}/00/000000010.dat && echo ok", timeout=30, check=False)
        if p.returncode == 255 or (p.returncode not in (0, 1) and not p.stdout):
            self._run("true", timeout=30)                  # 接続の失敗を、分かりやすいメッセージで投げる
        if b"ok" not in p.stdout:
            raise TargetError(f"{self.base}/00/ がありません。公式 FW の nasne で、内蔵 HDD が /disk0 にマウントされている必要があります。")

    def read(self, rel):
        return self._run(f"cat {self._q(rel)}").stdout

    def write(self, rel, data):
        q = self._q(rel)
        self._run(f"mkdir -p \"$(dirname {q})\" && cat > {q}", data=data)

    def listdir(self, rel):
        p = self._run(f"ls -1 {self._q(rel) if rel else self.base} 2>/dev/null", check=False)
        return sorted(x for x in p.stdout.decode("utf-8", "replace").split("\n") if x)

    def bucket_dirs(self):
        """1 回の接続でまとめて調べる (バケットは 96 個あるので、1 個ずつ ls すると 1 分ほどかかる)。"""
        p = self._run(f"cd {self.base} && ls -d [0-9][0-9] [0-9][0-9]/[0-9][0-9] 2>/dev/null", check=False)
        out = {}
        for line in p.stdout.decode("utf-8", "replace").split():
            b, _, g = line.partition("/")
            out.setdefault(b, set()).update([g] if g else [])
        return out

    def exists(self, rel):
        return self._run(f"test -e {self._q(rel)}", check=False).returncode == 0

    def put_tree(self, local_dir, rels, progress=None, cancel=None):
        """tar をパイプで流して書く (1 回の接続で全部)。展開は root で行われ、所有者は root:root になる。"""
        proc = subprocess.Popen(self._argv(f"cd {self.base} && tar xf -"), stdin=subprocess.PIPE, stderr=subprocess.PIPE, **ssh_user_kwargs())
        sent = [0]
        err = None
        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.USTAR_FORMAT) as tf:
                made = set()
                now = int(time.time())
                for rel in rels:
                    _check_cancel(cancel)
                    parts = rel.rstrip("/").split("/")
                    top = len(parts) + 1 if rel.endswith("/") else len(parts)      # 空フォルダ指定は、自分自身も作る
                    for i in range(1, top):                       # 途中のフォルダを先に足す
                        d = "/".join(parts[:i])
                        if d not in made:
                            ti = tarfile.TarInfo(d)
                            ti.type, ti.mode, ti.mtime, ti.uid, ti.gid = tarfile.DIRTYPE, 0o755, now, 0, 0
                            tf.addfile(ti)
                            made.add(d)
                    if rel.endswith("/"):
                        continue
                    src = os.path.join(local_dir, rel)
                    ti = tarfile.TarInfo(rel)
                    ti.size, ti.mode, ti.mtime, ti.uid, ti.gid = os.path.getsize(src), 0o644, now, 0, 0

                    def on_read(n):
                        sent[0] += n
                        if progress:
                            progress(sent[0])
                        _check_cancel(cancel)

                    with open(src, "rb", buffering=0) as f:
                        tf.addfile(ti, io.BufferedReader(_Counter(f, on_read), 1 << 20))
        except BrokenPipeError:
            pass
        except Cancelled:
            proc.kill()
            proc.wait()
            raise
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
        err = proc.stderr.read().decode("utf-8", "replace").strip()
        if proc.wait() != 0:
            raise TargetError(f"転送に失敗しました: {err or proc.returncode}")

    def md5s(self, rels, cancel=None):
        out = {}
        for r in rels:
            self._q(r)                                       # パスの検査
        listing = "\n".join(rels) + "\n"
        p = self._run(f"cd {self.base} && xargs md5sum", data=listing.encode(), timeout=3600)
        for line in p.stdout.decode().splitlines():
            h, _, name = line.partition("  ")
            out[name.strip()] = h
        missing = [r for r in rels if r not in out]
        if missing:
            raise TargetError(f"書いたはずのファイルが見つかりません: {missing[0]}")
        return out

    def remove_group(self, rel):
        if not GROUP_RE.match(rel):
            raise TargetError(f"消せない場所です: {rel}")
        self._run(f"rm -rf {self._q(rel)}", check=False)

    def free_bytes(self):
        p = self._run(f"df -k {DISK_PREFIX} | tail -1", timeout=30)
        cols = p.stdout.decode().split()
        return int(cols[3]) * 1024

    def read_dlm(self):
        p = self._run(f"for m in $(awk '{{print $2}}' /proc/mounts); do [ -f \"$m/{DLM_NAME}\" ] && cat \"$m/{DLM_NAME}\" && break; done",
                      timeout=30, check=False)
        return p.stdout or None

    def api_count(self):
        try:
            with urllib.request.urlopen(f"http://{self.host}:64210/recorded/recordedContentCountGet", timeout=8) as r:
                return int(json.loads(r.read().decode())["count"])
        except Exception:
            return None

    def stations(self):
        try:
            with urllib.request.urlopen(f"http://{self.host}:64210/status/channelListGet?broadcastingType=2", timeout=8) as r:
                items = json.loads(r.read().decode())["channel"]
        except Exception:
            return []
        keys = {}                                           # リモコンのキーは、同じ TS の代表のサービスだけに付いている
        for c in items:
            if c.get("remoteControlKeyId"):
                keys.setdefault(c.get("transportStreamId"), c["remoteControlKeyId"])
        out = []
        for c in items:
            if c.get("serviceType") != 1:                   # デジタル TV のサービスだけ (データ放送などは除く)
                continue
            try:
                out.append({"nw_id": int(c["networkId"]), "ts_id": int(c["transportStreamId"]), "svc_id": int(c["serviceId"]),
                            "ch_no": int(c["channelNumber"]), "key": int(c.get("remoteControlKeyId") or keys.get(c.get("transportStreamId"), 0)),
                            "name": str(c.get("serviceName") or "")})
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def finish(self, restart, log):
        """録画 DB は本体の起動時に読み込まれる。反映するには再起動が要る (約 30 秒)。"""
        self._run("sync; sync", timeout=60, check=False)
        if not restart:
            log("再起動はしていません。DB の反映には本体の再起動が必要です (電源の入れ直し、または ssh で reboot)")
            return
        log("本体を再起動します (約 30 秒)")
        try:
            self._run("reboot -f", timeout=10, check=False)
        except TargetError:
            pass                                   # 再起動で接続が切れるので、応答が無いのは想定どおり
        time.sleep(15)
        t0 = time.time()
        while time.time() - t0 < 240:
            try:
                if self._run("true", timeout=10, check=False).returncode == 0:
                    break
            except TargetError:
                pass
            time.sleep(4)
        else:
            raise TargetError("再起動後に ssh へ戻ってきませんでした。本体の状態を確認してください")
        log("ssh に戻りました。サービスの起動を待ちます")
        while time.time() - t0 < 300:
            if self.api_count() is not None:
                return
            time.sleep(4)
        raise TargetError("再起動後に録画サービス (API) が応答しませんでした")
