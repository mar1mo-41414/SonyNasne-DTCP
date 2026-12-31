"""録画 DB (バケット DB) の読み書きと、録画 1 件 (cont_inf) の組み立て。

形式は docs/58・59・62 (§5・§11)。DB のコンテナ (固定鍵の Blowfish 変種) は姉妹リポジトリ SonyNasne-debian の
``scripts/nasne_db.py`` が持つ。このツールは鍵を持たず、``--nasne-scripts DIR``、環境変数 ``NASNE_SCRIPTS``、
隣の ``../SonyNasne-debian/scripts`` の順に探す。

バケットの DB は 2 面ある (世代が大きい方が最新)。書くときは古い面に、世代 +1 で、DB 本体 → 世代ファイルの順に書く。
"""
import copy
import datetime
import os
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "dat-decrypt"))
import nasne_list_recordings as nlr        # noqa: E402  (DB モジュールの読み込み)

BUCKET = "00"
BUCKET_SIZE = 32        # 公式 FW が 1 バケットで扱う録画数 (番号 00〜31)。これを超えた分は一覧に出ない
FACE_GEN = ("000000010.dat", "000000110.dat")
FACE_DB = ("000000011.dat", "000000111.dat")
DB_SIZE = 51200

# ARIB の第 1 ジャンル (content_nibble_level_1)。選べるものだけ
GENRES = {"0": "ニュース／報道", "1": "スポーツ", "2": "情報／ワイドショー", "3": "ドラマ", "4": "音楽", "5": "バラエティ",
          "6": "映画", "7": "アニメ／特撮", "8": "ドキュメンタリー／教養", "9": "劇場／公演", "a": "趣味／教育",
          "b": "福祉", "f": "その他"}
MAX_GENRES = 3
MAX_DETAILS = 8
LIMITS = {"title": 128, "short": 512, "detail_name": 64, "detail": 2000, "channel": 32}


class DbError(Exception):
    """DB を読めない・書けない。メッセージは利用者にそのまま見せてよい。"""


# 実機 (公式 FW v2.60) で再生・音声・番組情報・サムネイルまで確認した録画エントリの形。番組と録画に固有の値は 0 か空にしてある。
# バケット、放送局の識別子 (nw_id / ts_id / svc_id は合成 TS の PAT・PMT と同じ)、映像・音声の形式などの定数は、確認した値のまま。
ENTRY_SKELETON = '''<cont_inf><cont_id /><rec_result>Success</rec_result><rec_stat>Idle</rec_stat><rec_path /><bc_type>100010078807fe8</bc_type><nw_id>7880</nw_id><ts_id>7880</ts_id><svc_id>de00</svc_id><svc_type>digital_tv</svc_type><ch_no>31</ch_no><br_no>0</br_no><one_touch>3</one_touch><contract>0</contract><ch_name /><r_start>0</r_start><r_end>0</r_end><r_mode>1</r_mode><r_title /><user_data /><actual_evt_id>0</actual_evt_id><mobile_bitrate>0</mobile_bitrate><st_num>2</st_num><st_q1>1</st_q1><st_c_size1>0</st_c_size1><st_i_size1>0</st_i_size1><st_dur1>0</st_dur1><st_st_time1>0</st_st_time1><st_end_time1>0</st_end_time1><st_st_overlap_time1>1</st_st_overlap_time1><st_end_overlap_time1>0</st_end_overlap_time1><st_q2>4</st_q2><st_c_size2>0</st_c_size2><st_i_size2>0</st_i_size2><st_dur2>0</st_dur2><st_st_time2>0</st_st_time2><st_end_time2>0</st_end_time2><st_st_overlap_time2>1</st_st_overlap_time2><st_end_overlap_time2>0</st_end_overlap_time2><st_q3>0</st_q3><st_c_size3>0</st_c_size3><st_i_size3>0</st_i_size3><st_dur3>0</st_dur3><st_st_time3>0</st_st_time3><st_end_time3>0</st_end_time3><st_st_overlap_time3>0</st_st_overlap_time3><st_end_overlap_time3>0</st_end_overlap_time3><thumb_size>0</thumb_size><has_chapter>0</has_chapter><chapter_size>0</chapter_size><r_pos>0</r_pos><r_up_time>0</r_up_time><p_cnt>0</p_cnt><title_new_flag>0</title_new_flag><protect>0</protect><parental>0</parental><s_scheme>2000</s_scheme><s_dow>0</s_dow><s_start>0</s_start><s_end>0</s_end><c_avl_desc>0</c_avl_desc><e_mode>0</e_mode><cp_r_mode>0</cp_r_mode><d_cp_desc>1</d_cp_desc><dr_c_data>2</dr_c_data><cp_ctrl_type>1</cp_ctrl_type><rest_copy_cnt>10</rest_copy_cnt><aps_c_data>0</aps_c_data><cp_ctrl>1</cp_ctrl><evt_inf_tbl><evt_inf><evt_id>0</evt_id><evt_name /><evt_desc_short /><evt_dl_inf_tbl /><evt_start>0</evt_start><evt_dur>0</evt_dur><evt_gnr_num>1</evt_gnr_num><evt_gnr_tbl><evt_gnr><evt_gnr_c_1>4</evt_gnr_c_1><evt_gnr_c_2>f</evt_gnr_c_2><evt_gnr_u_1>f</evt_gnr_u_1><evt_gnr_u_2>f</evt_gnr_u_2></evt_gnr><evt_gnr><evt_gnr_c_1>0</evt_gnr_c_1><evt_gnr_c_2>0</evt_gnr_c_2><evt_gnr_u_1>0</evt_gnr_u_1><evt_gnr_u_2>0</evt_gnr_u_2></evt_gnr><evt_gnr><evt_gnr_c_1>0</evt_gnr_c_1><evt_gnr_c_2>0</evt_gnr_c_2><evt_gnr_u_1>0</evt_gnr_u_1><evt_gnr_u_2>0</evt_gnr_u_2></evt_gnr><evt_gnr><evt_gnr_c_1>0</evt_gnr_c_1><evt_gnr_c_2>0</evt_gnr_c_2><evt_gnr_u_1>0</evt_gnr_u_1><evt_gnr_u_2>0</evt_gnr_u_2></evt_gnr><evt_gnr><evt_gnr_c_1>0</evt_gnr_c_1><evt_gnr_c_2>0</evt_gnr_c_2><evt_gnr_u_1>0</evt_gnr_u_1><evt_gnr_u_2>0</evt_gnr_u_2></evt_gnr><evt_gnr><evt_gnr_c_1>0</evt_gnr_c_1><evt_gnr_c_2>0</evt_gnr_c_2><evt_gnr_u_1>0</evt_gnr_u_1><evt_gnr_u_2>0</evt_gnr_u_2></evt_gnr><evt_gnr><evt_gnr_c_1>0</evt_gnr_c_1><evt_gnr_c_2>0</evt_gnr_c_2><evt_gnr_u_1>0</evt_gnr_u_1><evt_gnr_u_2>0</evt_gnr_u_2></evt_gnr></evt_gnr_tbl><evt_f_ca_mode>0</evt_f_ca_mode><evt_c_desc_tbl><evt_c_desc><evt_c_tag>0</evt_c_tag><evt_c_type>b1</evt_c_type></evt_c_desc></evt_c_desc_tbl><evt_a_c_desc_tbl><evt_a_c_desc><evt_a_c_tag>10</evt_a_c_tag><evt_a_c_type>3</evt_a_c_type><evt_a_c_qi>2</evt_a_c_qi></evt_a_c_desc></evt_a_c_desc_tbl><evt_d_c_desc_tbl /><evt_d_c_desc_tbl><evt_c_grp_desc><evt_c_grp_type>ff</evt_c_grp_type></evt_c_grp_desc></evt_d_c_desc_tbl></evt_inf></evt_inf_tbl></cont_inf>'''


def load_module(hint=None):
    """録画 DB の入れ物 (SonyNasne-debian の nasne_db) を読み込む。見つからなければ DbError。"""
    try:
        return nlr.load_db_module(hint)
    except nlr.DbModuleError as e:
        raise DbError(str(e))


@dataclass(frozen=True)
class Station:
    """放送局 (地上波のサービス)。録画 DB の nw_id / ts_id / svc_id / ch_no / one_touch (リモコンのキー) に入る値。
    本体のチャンネル一覧 (チャンネルスキャンの結果) にある値を使う。"""
    nw_id: int
    ts_id: int
    svc_id: int
    ch_no: int
    one_touch: int
    name: str = ""

    def label(self):
        return f"{self.ch_no:03d}  {self.name}".rstrip()

    def ids(self):
        return (self.nw_id, self.ts_id, self.svc_id)


# 放送局を指定しないときの値。最初の実録画 (NHK 総合) の値で、本体のチャンネル一覧が他の局でも、この値で登録する (従来の動作)
DEFAULT_STATION = Station(0x7880, 0x7880, 0xDE00, 31, 3, "")


def stations_from_db(db, default_name="PC取り込み"):
    """録画 DB の既存の録画から、放送局の一覧を作る (本体のチャンネル一覧が取れないときの代わり)。
    取り込みの録画が付けたチャンネル名 (既定 'PC取り込み') は、実際の放送局名ではないので使わない。"""
    seen = {}
    for ci in db.entries():
        try:
            st = Station(int(ci.findtext("nw_id"), 16), int(ci.findtext("ts_id"), 16), int(ci.findtext("svc_id"), 16),
                         int(ci.findtext("ch_no")), int(ci.findtext("one_touch")), (ci.findtext("ch_name") or "").strip())
        except (TypeError, ValueError):
            continue
        old = seen.get(st.ids())
        if old is None or (old.name in ("", default_name) and st.name not in ("", default_name)):
            seen[st.ids()] = st
    return sorted(seen.values(), key=lambda s: (s.ch_no, s.svc_id))


def merge_stations(api, from_db):
    """本体のチャンネル一覧 (api) を主にして、録画 DB 由来の値を足す。同じ局 (nw/ts/svc が同じ) の one_touch は、
    実際に公式 FW が書いた録画 DB の値を使う。"""
    dbs = {s.ids(): s for s in from_db}
    out = {}
    for s in api:
        d = dbs.get(s.ids())
        out[s.ids()] = Station(s.nw_id, s.ts_id, s.svc_id, s.ch_no, d.one_touch if d else s.one_touch, s.name or (d.name if d else ""))
    for s in from_db:
        out.setdefault(s.ids(), s)
    return sorted(out.values(), key=lambda s: (s.ch_no, s.svc_id))


@dataclass
class Program:
    """タイトル設定画面で入力する、番組の情報。"""
    title: str
    short: str = ""                                    # 番組概要 (一覧・詳細の短い説明)
    details: list = field(default_factory=list)        # [(見出し, 本文)] 番組詳細。見出しは「番組内容」「出演者」など
    genres: list = field(default_factory=lambda: [("f", "f")])      # [(大分類, 中分類)] 16 進 1 桁。最大 3
    channel: str = "PC取り込み"                          # チャンネル名 (一覧の放送局名)
    start: int = 0                                     # 放送開始の日時 (UNIX 秒)。0 なら呼び出し側が決める
    wide: bool = True                                  # 映像の縦横比 16:9 (False は 4:3)
    station: object = None                             # 放送局 (Station)。None なら DEFAULT_STATION


_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def clean(text, limit, multiline=False):
    """XML に入れられない文字を除き、長さを切る。"""
    t = _BAD.sub("", text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not multiline:
        t = " ".join(t.split("\n"))
    return t.strip()[:limit]


def validate(prog):
    """Program を検査して整えたものを返す。問題があれば ValueError (メッセージは利用者向け)。"""
    p = copy.deepcopy(prog)
    p.title = clean(p.title, LIMITS["title"])
    if not p.title:
        raise ValueError("番組名 (タイトル) を入力してください")
    p.short = clean(p.short, LIMITS["short"])
    p.channel = clean(p.channel, LIMITS["channel"]) or "PC取り込み"
    st = p.station
    if st is not None and not (isinstance(st, Station) and all(0 <= v <= 0xFFFF for v in st.ids()) and 1 <= st.ch_no <= 999
                               and 0 <= st.one_touch <= 12):
        raise ValueError("放送局の指定が正しくありません")
    det = []
    for name, body in p.details:
        name, body = clean(name, LIMITS["detail_name"]), clean(body, LIMITS["detail"], multiline=True)
        if name or body:
            det.append((name or "番組内容", body))
    if len(det) > MAX_DETAILS:
        raise ValueError(f"番組詳細は {MAX_DETAILS} 項目までです")
    p.details = det
    gn = []
    for c1, c2 in p.genres:
        c1, c2 = str(c1).lower(), str(c2).lower()
        if not (re.fullmatch("[0-9a-f]", c1) and re.fullmatch("[0-9a-f]", c2)):
            raise ValueError("ジャンルは 16 進 1 桁で指定してください")
        gn.append((c1, c2))
    if len(gn) > MAX_GENRES:
        raise ValueError(f"ジャンルは {MAX_GENRES} 個までです")
    p.genres = gn
    if p.start and not (946684800 <= p.start <= 4102444800):          # 2000-01-01 〜 2100-01-01
        raise ValueError("放送日時は 2000 年から 2100 年の間にしてください")
    return p


JST = datetime.timezone(datetime.timedelta(hours=9))      # nasne の時刻は日本時間で見せる


def parse_start(text):
    """「2026-12-29 20:00」(日本時間) → UNIX 秒。ValueError は利用者向けのメッセージ。"""
    t = (text or "").strip().replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.datetime.strptime(t, fmt).replace(tzinfo=JST).timestamp())
        except ValueError:
            pass
    raise ValueError("放送日時は「2026-12-29 20:00」の形で入力してください (日本時間)")


def fmt_start(ts):
    return datetime.datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d %H:%M")


_TEXT_RE = re.compile(rb">([^<>]*)(?=<)")


def xml_bytes(root, quot=True):
    """公式 FW の書き方に合わせる: 空の文字列要素は <x></x>、空のテーブル要素 (…_tbl) は <x/>、
    本文中の ``"`` は ``&quot;`` (FW が書き直した DB で確かめた。属性の引用符は変えない)。
    quot=False は、``"`` をそのまま書く (このツールの以前の版が書いた形。読み込みの確認だけに使う)。"""
    body = ET.tostring(root, encoding="utf-8")
    if quot:
        body = _TEXT_RE.sub(lambda m: b">" + m.group(1).replace(b'"', b"&quot;"), body)

    def fix(m):
        name = m.group(1)
        return b"<%s/>" % name if name.endswith(b"_tbl") else b"<%s></%s>" % (name, name)

    body = re.sub(rb"<(\w+) />", fix, body)
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + body + b"\n"


def make_entry(prog, rec_path, cont_id, evt_id, start, dr, mo, thumb_size):
    """録画 1 件分の cont_inf を作る。

    prog: validate 済みの Program。dr / mo: {"size": 本体のバイト数, "index": 索引の合計 (st_i_size に入れる値), "dur": 秒}。
    start: 開始時刻 (UNIX 秒)。終了は DR の長さから決める。
    """
    ci = ET.fromstring(ENTRY_SKELETON)
    end = start + dr["dur"]

    def setv(tag, val):
        e = ci.find(tag)
        if e is None:
            raise DbError(f"雛形に {tag} が無い")
        e.text = str(val)

    setv("cont_id", cont_id)
    setv("rec_path", rec_path)
    st = prog.station or DEFAULT_STATION
    setv("nw_id", f"{st.nw_id:x}"); setv("ts_id", f"{st.ts_id:x}"); setv("svc_id", f"{st.svc_id:x}")
    setv("ch_no", st.ch_no); setv("one_touch", st.one_touch)
    setv("ch_name", prog.channel)
    setv("actual_evt_id", evt_id)
    setv("r_start", start); setv("r_end", end + 1)
    setv("s_start", start); setv("s_end", end)
    setv("st_num", 2)
    setv("st_q1", 1); setv("st_c_size1", dr["size"]); setv("st_i_size1", dr["index"]); setv("st_dur1", dr["dur"])
    setv("st_st_time1", start); setv("st_end_time1", end)
    setv("st_q2", 4); setv("st_c_size2", mo["size"]); setv("st_i_size2", mo["index"]); setv("st_dur2", mo["dur"])
    setv("st_st_time2", start); setv("st_end_time2", end)
    setv("thumb_size", thumb_size)
    setv("has_chapter", 0); setv("chapter_size", 0)
    setv("r_pos", 0); setv("r_up_time", end + 1); setv("p_cnt", 0); setv("title_new_flag", 1)
    evt = ci.find("evt_inf_tbl/evt_inf")
    for tag, val in (("evt_id", evt_id), ("evt_name", prog.title), ("evt_desc_short", prog.short),
                     ("evt_start", start), ("evt_dur", dr["dur"])):
        e = evt.find(tag)
        if e is None:
            raise DbError(f"雛形に {tag} が無い")
        e.text = str(val)
    dl = evt.find("evt_dl_inf_tbl")
    for x in list(dl):
        dl.remove(x)
    for name, body in prog.details:
        e1 = ET.SubElement(dl, "evt_dl_inf")
        ET.SubElement(e1, "evt_dl_name").text = name
        ET.SubElement(e1, "evt_dl_detail").text = body
    evt.find("evt_gnr_num").text = str(len(prog.genres))
    for k, g in enumerate(evt.find("evt_gnr_tbl")):
        if k < len(prog.genres):
            vals = (prog.genres[k][0], prog.genres[k][1], "f", "f")
        else:
            vals = ("0", "0", "0", "0")
        for tag, val in zip(("evt_gnr_c_1", "evt_gnr_c_2", "evt_gnr_u_1", "evt_gnr_u_2"), vals):
            g.find(tag).text = val
    evt.find("evt_c_desc_tbl/evt_c_desc/evt_c_type").text = "b3" if prog.wide else "b1"
    evt.find("evt_a_c_desc_tbl/evt_a_c_desc/evt_a_c_type").text = "3"            # ステレオ
    return ci


def group_file(db_root, entry):
    """その録画の ffffffff.dat の中身 (XML)。DB と同じ枠で、録画 1 件だけを入れる。"""
    root = copy.deepcopy(db_root)
    tbl = root.find("cont_inf_tbl")
    for x in list(tbl):
        tbl.remove(x)
    tbl.append(copy.deepcopy(entry))
    return xml_bytes(root)


class BucketDb:
    """バケット DB (<ルート>/00/ の 2 面)。読んだ時点の状態を持ち、新しい録画を足して書き出す。"""

    def __init__(self, mod, root, gens, newest, raw_gens):
        self.mod, self.root, self.gens, self.newest, self.raw_gens = mod, root, gens, newest, raw_gens
        self.bucket, self.verified = BUCKET, False

    @staticmethod
    def read_gens(target, bucket=BUCKET):
        gens = []
        for g in FACE_GEN:
            try:
                b = target.read(f"{bucket}/{g}")
            except OSError as e:
                raise DbError(f"世代ファイル {g} を読めません: {e}")
            if len(b) != 8:
                raise DbError(f"世代ファイル {g} の大きさが想定と違います")
            gens.append(int.from_bytes(b[4:8], "little"))
        return gens

    @classmethod
    def load(cls, target, mod, bucket=BUCKET, verify=True):
        gens = cls.read_gens(target, bucket)
        if gens[0] == gens[1]:
            raise DbError("2 面の世代が同じです (想定外)")
        newest = 0 if gens[0] > gens[1] else 1
        try:
            raw = target.read(f"{bucket}/{FACE_DB[newest]}")
        except OSError as e:
            raise DbError(f"DB を読めません: {e}")
        try:
            xml, ok, _ = mod.parse(raw)
        except ValueError as e:
            raise DbError(f"DB を復号できません: {e}")
        if not ok:
            raise DbError("DB の CRC が合いません")
        root = ET.fromstring(xml)
        # 往復の確認: 書き直しても元と同じになる形式だけを扱う (想定外の FW・形式で壊さないため)
        if xml != xml_bytes(root) and xml != xml_bytes(root, quot=False):          # FW の書き方か、このツールの以前の版の書き方
            raise DbError("この DB の XML は想定した書き方ではありません (対応外の FW かもしれません)")
        if verify and mod.build(xml, level=9, pad=DB_SIZE) != raw:       # 遅いので、書き込むバケットだけで確かめる
            raise DbError("この DB は、再暗号化しても元と一致しません (対応外の FW かもしれません)")
        if root.find("cont_inf_tbl") is None:
            raise DbError("DB に cont_inf_tbl がありません")
        db = cls(mod, root, gens, newest, list(gens))
        db.bucket, db.verified = bucket, verify
        return db

    @property
    def table(self):
        return self.root.find("cont_inf_tbl")

    def entries(self):
        return list(self.table)

    def listing(self):
        """[(rec_path, 番組名, 開始 UNIX 秒, 長さ秒)] — 画面の「既存の録画」表示用。"""
        out = []
        for ci in self.entries():
            out.append((ci.findtext("rec_path") or "", ci.findtext("evt_inf_tbl/evt_inf/evt_name") or "",
                        int(ci.findtext("r_start") or 0), int(ci.findtext("st_dur1") or 0)))
        return out

    def used_paths(self):
        return {ci.findtext("rec_path") for ci in self.entries()}

    def free_group(self, existing_dirs=()):
        """空いている番号 (00〜31) の最小値。このバケットに空きが無ければ None。ディスク上に残るフォルダも避ける。"""
        if len(self.entries()) >= BUCKET_SIZE:
            return None
        taken = set(existing_dirs)
        for p in self.used_paths():
            m = re.fullmatch(self.bucket + r"/(\d\d)", p or "")
            if m:
                taken.add(m.group(1))
        return next((f"{n:02d}" for n in range(BUCKET_SIZE) if f"{n:02d}" not in taken), None)

    def next_group(self, existing_dirs=()):
        g = self.free_group(existing_dirs)
        if g is None:
            raise DbError(f"バケット {self.bucket} に空きがありません")
        return g

    def clone(self):
        c = BucketDb(self.mod, copy.deepcopy(self.root), self.gens, self.newest, self.raw_gens)
        c.bucket, c.verified = self.bucket, self.verified
        return c

    def next_cont_id(self, start):
        used = {ci.findtext("cont_id") for ci in self.entries()}
        seq = 1
        while f"{start:08x}{seq:08x}" in used:
            seq += 1
        return f"{start:08x}{seq:08x}"

    def next_evt_id(self):
        used = set()
        for ci in self.entries():
            for t in ("actual_evt_id", "evt_inf_tbl/evt_inf/evt_id"):
                v = ci.findtext(t)
                if v:
                    used.add(v.lower())
        n = 0x1001
        while f"{n:04x}" in used:
            n += 1
        return f"{n:04x}"

    def add(self, entry):
        self.table.append(entry)

    def check_fit(self, programs):
        """これから足す番組を全部入れても、DB の容量 (51200 バイト) に収まるか。変換を始める前に確かめる (収まらなければ DbError)。"""
        trial = self.clone()
        size = dict(size=1, index=1, dur=1)
        for i, prog in enumerate(programs):
            trial.add(make_entry(prog, f"{BUCKET}/99", trial.next_cont_id(1000 + i), trial.next_evt_id(), 1000 + i, size, size, 1))
        trial.serialize()

    def serialize(self):
        """書き出すもの: (面の番号, DB 本体のバイト列, 世代ファイルのバイト列)。古い面に、世代 +1 で書く。"""
        face = 1 - self.newest
        new_gen = max(self.gens) + 1
        try:
            db = self.mod.build(xml_bytes(self.root), level=9, pad=DB_SIZE)
        except ValueError:
            raise DbError("録画 DB の容量の上限を超えます (録画の件数が多すぎます)")
        return face, db, b"\x00\x00\x00\x00" + new_gen.to_bytes(4, "little")


class Library:
    """全バケットをまとめて扱う。録画があるバケットを読み込み、空きのあるバケットを若い順に選ぶ。"""

    def __init__(self, target, mod):
        self.target, self.mod = target, mod
        self.dirs = target.bucket_dirs()
        self.dirs.setdefault(BUCKET, set())
        self.dbs = {b: BucketDb.load(target, mod, b, verify=False) for b in sorted(self.dirs) if b == BUCKET or self.dirs[b]}

    def entries(self):
        return [e for b in sorted(self.dbs) for e in self.dbs[b].entries()]

    def listing(self):
        return [x for b in sorted(self.dbs) for x in self.dbs[b].listing()]

    def next_cont_id(self, start):
        used = {ci.findtext("cont_id") for ci in self.entries()}        # 録画の ID はバケットをまたいで重ならないようにする
        seq = 1
        while f"{start:08x}{seq:08x}" in used:
            seq += 1
        return f"{start:08x}{seq:08x}"

    def next_evt_id(self):
        used = {(ci.findtext(t) or "").lower() for ci in self.entries() for t in ("actual_evt_id", "evt_inf_tbl/evt_inf/evt_id")}
        n = 0x1001
        while f"{n:04x}" in used:
            n += 1
        return f"{n:04x}"

    def allocate(self):
        """(バケット DB, 番号) を返し、その番号を使用中にする。"""
        for b in sorted(self.dirs):
            db = self.dbs.get(b) or BucketDb.load(self.target, self.mod, b, verify=False)
            g = db.free_group(self.dirs[b])
            if g is not None:
                if not db.verified:                                      # 書き込むバケットは、往復の確認までする
                    db = BucketDb.load(self.target, self.mod, b)
                self.dbs[b] = db
                self.dirs[b].add(g)
                return db, g
        raise DbError("どのバケットにも空きがありません (録画の上限)")

    def check_fit(self, programs):
        """BucketDb.check_fit の全バケット版。実際と同じ順に割り当てて、書き出せるかを確かめる。"""
        trial = copy.copy(self)
        trial.dirs = {b: set(d) for b, d in self.dirs.items()}
        trial.dbs = {b: d.clone() for b, d in self.dbs.items()}
        size = dict(size=1, index=1, dur=1)
        used = {}
        for i, prog in enumerate(programs):
            db, g = trial.allocate()
            db.add(make_entry(prog, f"{db.bucket}/{g}", trial.next_cont_id(1000 + i), trial.next_evt_id(), 1000 + i, size, size, 1))
            used[db.bucket] = db
        for db in used.values():
            db.serialize()
