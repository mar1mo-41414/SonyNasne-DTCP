"""動画 → nasne の録画の部品 (DR 画質・モバイル画質の TS、索引、サムネイル、暗号化した本体) を作る。

変換の仕様は、実機の公式 FW・公式アプリで再生・音声・シークまで確かめたもの (docs/62 §2・§11.2・§13):
  DR      MPEG-2 Main 1440x1080 (SAR 4:3、インターレース tt、29.97fps、GOP 15) + AAC LC 48kHz ステレオ 256kbps、muxrate 12Mbps
  モバイル  H.264 Main 3.0 720x480 (SAR 40:33、29.97fps プログレッシブ、GOP 45) + AAC LC 160kbps、muxrate 2.4Mbps
TS は映像 PID 0x100・音声 PID 0x110・PMT PID 0x1F0 で多重化し、PMT を実録画と同じ構成に差し替え、
音声の ADTS ヘッダの ID ビットを 1 にする (公式アプリで音を出すのに必須)。
"""
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "recording-index"))
sys.path.insert(0, os.path.join(HERE, "..", "dat-decrypt"))
import ts_stream                       # noqa: E402
import nasne_dat_decrypt as dd         # noqa: E402
from imp_target import Cancelled       # noqa: E402,F401  (中止の例外は 1 つにそろえる)

SPLIT_SIZE = 0x7FFFFF80                # 本体 1 ファイルの大きさ (2GiB − 128B)。これを超えると 001.dat に続く (docs/58 §2.2・docs/62 §15)
SPLIT_PACKETS = SPLIT_SIZE // 192      # 1 ファイルのパケット数 (11,184,810)
MAX_FILES = (1296 - 0x20) // 4         # 1 画質の本体のファイル数の上限 (999 に書けるパケット数の欄の数。316 本 = 約 630GiB)
MUX_MOBILE = 2_400_000
MUX_DR_MAX = 12_000_000
MUX_DR_MIN = 3_000_000                 # これより低いと画質が実用にならないので、長すぎる動画は断る
AUDIO_DR, AUDIO_MOBILE = 256_000, 160_000
VERBOSE_SEC = 30          # 詳しいログで、途中経過を書く間隔 (秒)
TAIL_PAD = 2.5            # 末尾に足す余白 (秒)。公式アプリは、本物の録画も含め、末尾を約 2 秒短く再生する (docs/62 §15.11)


class MediaError(Exception):
    """変換などの失敗。メッセージは利用者にそのまま見せてよい。"""


def _tool(name):
    p = shutil.which(name)
    if not p:
        raise MediaError(f"{name} が見つかりません (ffmpeg を入れて PATH を通してください)")
    return p


def nvidia_available():
    """NVIDIA GPU で H.264 の変換 (NVENC) ができるか。一覧にあるだけでは使えないことがあるので、実際に少しだけ変換する。"""
    try:
        return subprocess.run([_tool("ffmpeg"), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=size=320x240:duration=0.2",
                               "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True, timeout=30).returncode == 0
    except (MediaError, OSError, subprocess.TimeoutExpired):
        return False


# --------------------------------------------------------------------------- 入力動画の調査

class SourceInfo:
    def __init__(self, path, duration, width, height, sar, has_audio, mtime, title):
        self.path, self.duration, self.width, self.height = path, duration, width, height
        self.sar, self.has_audio, self.mtime, self.title = sar, has_audio, mtime, title
        self.tail_pad = 0.0                                # 変換するときに末尾へ足す余白 (秒)。登録の実行時に決まる

    @property
    def out_duration(self):
        """変換後の長さ (秒): 動画の長さ + 末尾の余白。"""
        return self.duration + self.tail_pad

    @property
    def dar(self):
        return self.width * self.sar[0] / (self.height * self.sar[1])

    @property
    def wide(self):
        return self.dar >= (16 / 9 + 4 / 3) / 2          # 16:9 と 4:3 の中間より横長なら 16:9 扱い


def probe(path):
    if not os.path.isfile(path):
        raise MediaError(f"ファイルがありません: {path}")
    p = subprocess.run([_tool("ffprobe"), "-v", "error", "-show_entries",
                        "format=duration:format_tags=title:stream=index,codec_type,width,height,sample_aspect_ratio,duration:stream_side_data=rotation:stream_tags=rotate",
                        "-of", "json", path], capture_output=True, text=True)
    if p.returncode != 0:
        raise MediaError(f"動画として読めません: {p.stderr.strip()[-200:] or path}")
    j = json.loads(p.stdout)
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video" and s.get("width")), None)
    if v is None:
        raise MediaError("映像が見つかりません")
    w, h = int(v["width"]), int(v["height"])
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    rot = rot or int(float((v.get("tags") or {}).get("rotate", 0) or 0))
    if abs(rot) % 180 == 90:
        w, h = h, w
    sar = (1, 1)
    s = v.get("sample_aspect_ratio")
    if s and s not in ("N/A", "0:1"):
        a, _, b = s.partition(":")
        if a.isdigit() and b.isdigit() and int(a) and int(b):
            sar = (int(a), int(b))
    dur = None
    try:
        dur = float(j.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        pass
    if not dur:
        for st in j.get("streams", []):
            try:
                dur = max(dur or 0, float(st.get("duration")))
            except (TypeError, ValueError):
                pass
    if not dur or dur < 1:
        raise MediaError("動画の長さが分かりません (または短すぎます)")
    has_audio = any(s.get("codec_type") == "audio" for s in j.get("streams", []))
    title = ((j.get("format", {}).get("tags") or {}).get("title") or (j.get("format", {}).get("tags") or {}).get("TITLE") or "")
    return SourceInfo(path, dur, w, h, sar, has_audio, int(os.path.getmtime(path)), title)


# --------------------------------------------------------------------------- 変換の計画

def _even(x):
    return max(2, int(round(x / 2.0)) * 2)


def fit(dar, box_w, box_h, sar):
    """16:9 の表示領域 (保存上 box_w x box_h、SAR = sar) に、縦横比 dar の映像を収める保存サイズ (偶数) を返す。"""
    disp_w, disp_h = box_w * sar, float(box_h)
    if dar >= disp_w / disp_h:
        w_disp, h_disp = disp_w, disp_w / dar
    else:
        w_disp, h_disp = disp_h * dar, disp_h
    return min(box_w, _even(w_disp / sar)), min(box_h, _even(h_disp))


def body_limit():
    """録画 1 画質の本体の大きさの上限 (バイト)。"""
    return MAX_FILES * SPLIT_PACKETS * 192


def dr_plan(duration):
    """DR の muxrate と映像ビットレート。本体が上限を超えない範囲で、12Mbps から必要なだけ下げる (通常は下げない)。"""
    limit = body_limit() * 0.99 * 8 * 188 / 192 / duration           # 本体が上限を超えない muxrate の上限
    mux = int(min(MUX_DR_MAX, limit) // 100_000 * 100_000)
    if mux < MUX_DR_MIN:
        raise MediaError(f"動画が長すぎます (約 {int(max_duration() // 60)} 分まで)")
    return dict(mux=mux, vbr=int(mux * 0.80), vmax=int(mux * 0.90), audio=AUDIO_DR)


def max_duration():
    return body_limit() * 0.99 * 8 * 188 / 192 / MUX_DR_MIN


def estimate(duration):
    """作業フォルダに要る領域の見積もり (バイト)。DR の変換中 (ffmpeg の出力 + 後処理の出力) と、
    モバイルの変換中 (DR の本体 + モバイルの 2 つ) の大きい方。送り終えたら消すので、複数本でも 1 本分でよい。"""
    plan = dr_plan(duration)
    dr = plan["mux"] / 8 * duration
    mo = MUX_MOBILE / 8 * duration
    return int(max(dr * 2.1, dr * 1.03 + mo * 2.2) + (1 << 28))


# --------------------------------------------------------------------------- ffmpeg

def mpegts_args(station=None):
    """TS の PID と、PAT のサービス ID・TS ID。放送局を指定しなければ、実録画 (NHK 総合) と同じ 0xDE00 / 0x7880。"""
    svc, ts = (station.svc_id, station.ts_id) if station is not None else (0xDE00, 0x7880)
    return ["-streamid", "0:256", "-streamid", "1:272", "-mpegts_pmt_start_pid", "0x1f0",
            "-mpegts_service_id", f"0x{svc:04x}", "-mpegts_transport_stream_id", f"0x{ts:04x}"]


def build_cmd(info, kind, out_ts, plan=None, station=None, gpu=False):
    """ffmpeg のコマンドを作る。kind: 'dr' | 'mobile'。station: 放送局 (imp_db.Station)。
    gpu: NVIDIA GPU を使う (入力のデコードと、モバイルの H.264。DR の MPEG-2 は NVENC に無いので CPU)。
    info.tail_pad が正なら、末尾に、最後の映像を止めた絵と無音の余白を足す。"""
    pad = f"tpad=stop_mode=clone:stop_duration={info.tail_pad:.3f}," if info.tail_pad > 0 else ""
    if kind == "dr":
        w, h = fit(info.dar, 1440, 1080, 4 / 3)
        vf = (f"scale={w}:{h}:flags=lanczos,pad=1440:1080:(ow-iw)/2:(oh-ih)/2:black,setsar=4/3,"
              f"fps=30000/1001,{pad}format=yuv420p,setfield=tff")        # 放送と同じトップフィールド先行
        venc = ["-c:v", "mpeg2video", "-profile:v", "main", "-b:v", str(plan["vbr"]), "-maxrate", str(plan["vmax"]),
                "-bufsize", str(plan["vmax"] * 2 // 3), "-g", "15", "-bf", "2", "-flags", "+ildct+ilme"]
        aud, mux = AUDIO_DR, plan["mux"]
    else:
        w, h = fit(info.dar, 704, 480, 40 / 33)
        vf = (f"scale={w}:{h}:flags=lanczos,pad=720:480:(ow-iw)/2:(oh-ih)/2:black,setsar=40/33,"
              f"fps=30000/1001,{pad}format=yuv420p")
        venc = ["-c:v", "libx264", "-profile:v", "main", "-level", "3.0", "-preset", "medium", "-b:v", "1500k",
                "-maxrate", "1800k", "-bufsize", "2400k", "-g", "45", "-keyint_min", "45", "-sc_threshold", "0", "-bf", "2"]
        if gpu:                                            # 上の libx264 と同じ形 (45 フレームごとの IDR、同じレート)
            venc = ["-c:v", "h264_nvenc", "-profile:v", "main", "-level", "3.0", "-preset", "p5", "-rc", "vbr", "-b:v", "1500k",
                    "-maxrate", "1800k", "-bufsize", "2400k", "-g", "45", "-bf", "2", "-b_ref_mode", "0",
                    "-no-scenecut", "1", "-forced-idr", "1", "-strict_gop", "1"]
        aud, mux = AUDIO_MOBILE, MUX_MOBILE
    cmd = [_tool("ffmpeg"), "-nostdin", "-y", "-v", "error", "-nostats", "-progress", "pipe:1"]
    cmd += (["-hwaccel", "cuda"] if gpu else []) + ["-i", info.path]    # 非対応の形式は、ffmpeg が CPU でのデコードに切り替える
    if not info.has_audio:                                         # 音声の無い動画には、無音の音声を足す
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        maps = ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    else:
        maps = ["-map", "0:v:0", "-map", "0:a:0"]
    cmd += maps + ["-vf", vf] + (["-af", "apad"] if info.tail_pad > 0 and info.has_audio else []) + venc \
        + ["-c:a", "aac", "-b:a", str(aud), "-ar", "48000", "-ac", "2"]
    cmd += ["-t", f"{info.out_duration:.3f}", "-f", "mpegts", "-muxrate", str(mux)] + mpegts_args(station) + [out_ts]
    return cmd


def run_ffmpeg(cmd, duration, progress=None, cancel=None, vlog=None):
    """ffmpeg を走らせ、進み具合 (0〜1) を progress に渡す。
    vlog (詳しいログ) があれば、コマンド、30 秒ごとの変換速度、ffmpeg の出力も記録する。"""
    if vlog:
        cmd = list(cmd)
        cmd[cmd.index("-v") + 1] = "info"
        vlog("ffmpeg: " + shlex.join(cmd))
    said = time.time()
    errf = tempfile.TemporaryFile()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, text=True, bufsize=1)
    try:
        for line in p.stdout:
            if cancel is not None and cancel():
                p.kill()
                raise Cancelled("中止しました")
            if vlog and line.startswith("speed=") and time.time() - said >= VERBOSE_SEC:
                said = time.time()
                vlog(f"ffmpeg の変換速度: {line[6:].strip()}")
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    us = int(line.split("=")[1])
                except ValueError:
                    continue
                if progress and us > 0:
                    progress(min(1.0, us / 1e6 / duration))
    finally:
        p.stdout.close()
        rc = p.wait()
    if vlog:
        errf.seek(0)
        for s in errf.read().decode("utf-8", "replace").strip().splitlines()[-200:]:
            vlog("  | " + s)
    if rc != 0:
        errf.seek(0)
        tail = errf.read().decode("utf-8", "replace").strip().splitlines()[-3:]
        raise MediaError("ffmpeg が失敗しました: " + " / ".join(tail))
    errf.close()


def make_ts(info, kind, out_ts, plan=None, progress=None, cancel=None, station=None, gpu=False, vlog=None):
    """動画から、公式アプリで音が出る形の 188 バイト TS を作る (ffmpeg → PMT 差し替え + ADTS ID)。"""
    raw = out_ts + ".raw"
    program = station.svc_id if station is not None else ts_stream.fix_ts.PROGRAM
    try:
        run_ffmpeg(build_cmd(info, kind, raw, plan, station, gpu), info.out_duration, (lambda f: progress(f * 0.9)) if progress else None, cancel, vlog)
        try:
            ts_stream.process(raw, out_ts, kind, progress=(lambda a, b: progress(0.9 + 0.1 * a / b)) if progress else None, cancel=cancel,
                              program=program)
        except InterruptedError:
            raise Cancelled("中止しました")
    finally:
        if os.path.exists(raw):
            os.remove(raw)


# --------------------------------------------------------------------------- 本体 (192 バイト化 + 暗号化)

def write_body(ts_path, disk_dir, muxrate, dtcp_id, out_dir, progress=None, cancel=None):
    """188 バイト TS → 4 バイトの 27MHz タイムスタンプを前に付けた 192 バイトのパケット列 → 区間ごとに AES-128-CBC。

    SPLIT_PACKETS パケット (約 2GiB) ごとに 000.dat, 001.dat … へ分ける。鍵の区間番号と、ファイルごとの fb は、
    ファイルごとに数え直す (docs/58 §2.2)。disk_dir: 本体から見たこの置き場のパス (/disk0/00000015/NN/GG/QQQQ/0000)。
    戻り値: {"packets": 総数, "size": 総バイト数, "files": [{"name", "packets", "size"}]}
    """
    size = os.path.getsize(ts_path)
    if size % 188:
        raise MediaError("TS の大きさが 188 バイトの倍数ではない")
    n = size // 188
    if n * 192 > body_limit():
        raise MediaError("録画の本体が、ファイル数の上限を超えます")
    base = dd.base_key(dtcp_id)
    delta = 27_000_000 * 188 * 8 / muxrate
    os.makedirs(out_dir, exist_ok=True)
    state = dict(g=None, name=None, fb=0, seg=0, pk=0)
    files = []
    buf = bytearray()

    def flush(data):
        enc = dd.Cipher(dd.algorithms.AES(dd.segment_key(base, state["fb"], state["seg"])), dd.modes.CBC(bytes(16))).encryptor()
        state["g"].write(enc.update(data) + enc.finalize())
        state["seg"] += 1

    def drain(final):
        while len(buf) >= dd.SEGMENT:
            flush(bytes(buf[:dd.SEGMENT]))
            del buf[:dd.SEGMENT]
        if final and buf:
            flush(bytes(buf))
            buf.clear()

    def close_file():
        if state["g"] is not None:
            drain(True)
            state["g"].close()
            files.append(dict(name=state["name"], packets=state["pk"], size=state["pk"] * 192))
            with open(os.path.join(out_dir, state["name"]), "rb") as f:        # 自己検証: 先頭の自動判別 fb がパス計算値と一致する
                if dd.detect_fb(base, f.read(4096)) != state["fb"]:
                    raise MediaError("暗号化の自己検証に失敗しました (鍵の判別が一致しない)")

    def open_file(k):
        state.update(name=f"{k:03d}.dat", seg=0, pk=0)
        state["fb"] = dd.path_fb(f"{disk_dir}/{state['name']}")
        state["g"] = open(os.path.join(out_dir, state["name"]), "wb")

    idx = 0
    try:
        with open(ts_path, "rb") as f:
            while True:
                if cancel is not None and cancel():
                    raise Cancelled("中止しました")
                blk = f.read(188 * 8192)
                if not blk:
                    break
                for o in range(0, len(blk), 188):
                    if blk[o] != 0x47:
                        raise MediaError(f"TS の同期が取れない (パケット {idx})")
                    if idx % SPLIT_PACKETS == 0:
                        close_file()
                        open_file(idx // SPLIT_PACKETS)
                    buf += struct.pack(">I", int(round(idx * delta)) & 0xFFFFFFFF)
                    buf += blk[o:o + 188]
                    idx += 1
                    state["pk"] += 1
                drain(False)
                if progress:
                    progress(idx / n)
        close_file()
    finally:
        if state["g"] is not None and not state["g"].closed:
            state["g"].close()
    return {"packets": n, "size": n * 192, "files": files}


def make_999(parts, out_path):
    """本体と同じ場所の ``999`` (1296 バイト、平文)。+0x00 = 本体の総バイト数、+0x08 = ファイルの数、
    +0x20 から、ファイルごとのパケット数 (u32)。実機の 2 ファイル録画 (総計 3.1GB) と、1 ファイルの録画で確かめた形 (docs/62 §15)。
    総バイト数は 8 バイト (リトルエンディアン) で書く。4GiB 未満では上位 4 バイトが 0 で、実録画の 32 ビットの値と同じ並びになる。"""
    files = parts["files"]
    if len(files) > MAX_FILES:
        raise MediaError("999 に書けない大きさの録画です")
    buf = bytearray(1296)
    struct.pack_into("<Q", buf, 0, parts["size"])
    struct.pack_into("<I", buf, 8, len(files))
    for i, fl in enumerate(files):
        struct.pack_into("<I", buf, 0x20 + 4 * i, fl["packets"])
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(buf)


def write_files(base_dir, rel_dir, files):
    """{名前: bytes} を base_dir/rel_dir/ に書き、相対パスの一覧を返す。"""
    out = []
    os.makedirs(os.path.join(base_dir, rel_dir), exist_ok=True)
    for name, data in files.items():
        with open(os.path.join(base_dir, rel_dir, name), "wb") as f:
            f.write(data)
        out.append(f"{rel_dir}/{name}")
    return out
