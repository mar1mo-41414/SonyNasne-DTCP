#!/usr/bin/env python3
"""recording-import のテスト (unittest。ffmpeg と、姉妹リポジトリ SonyNasne-debian の scripts/ が要る)。

    python -m unittest -v test_import        # この場所で

実機・実 HDD・本物の機器 ID・サムネイル鍵は使わない。合成した DB と、乱数の ID・鍵で、擬似 HDD (一時フォルダ) に登録して
復号まで確かめる。姉妹リポジトリが見つからないテストは skip する。
"""
import datetime
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "dat-decrypt"))
sys.path.insert(0, os.path.join(HERE, "..", "recording-index"))
import imp_db       # noqa: E402
import imp_media    # noqa: E402
import imp_run      # noqa: E402
import imp_target   # noqa: E402
import nasne_dat_decrypt as dd   # noqa: E402
import ts_stream    # noqa: E402
import fix_ts       # noqa: E402

FAKE_ID = bytes.fromhex("0123456789")
FAKE_KEY = "00112233445566778899aabbccddeeff"
os.environ["NASNE_THUMB_KEY"] = FAKE_KEY

try:
    MOD = imp_db.load_module()
except imp_db.DbError:
    MOD = None
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True)


def make_clip(path, seconds=4, audio=True, size="640x360"):
    a = ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"] if audio else []
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={seconds}", *a,
           "-c:v", "libx264", "-pix_fmt", "yuv420p", *(["-c:a", "aac"] if audio else ["-an"]), path)


def make_hdd(root, gens=(2, 1)):
    """合成した録画 DB (録画 0 件) だけを持つ、擬似の内蔵 HDD を作る。"""
    d = os.path.join(root, imp_target.ROOT_DIR, imp_db.BUCKET)
    os.makedirs(d)
    xml = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
           b'<pvr_db_manage format_version="1"><magic>7bfa748e</magic><cont_inf_tbl/></pvr_db_manage>\n')
    for face in (0, 1):
        with open(os.path.join(d, imp_db.FACE_DB[face]), "wb") as f:
            f.write(MOD.build(xml, level=9, pad=imp_db.DB_SIZE))
        with open(os.path.join(d, imp_db.FACE_GEN[face]), "wb") as f:
            f.write(b"\0\0\0\0" + gens[face].to_bytes(4, "little"))
    return root


def tree_hash(root):
    h = hashlib.md5()
    for dp, dn, fn in sorted(os.walk(root)):
        dn.sort()
        for n in sorted(fn):
            h.update(os.path.relpath(os.path.join(dp, n), root).encode())
            with open(os.path.join(dp, n), "rb") as f:
                h.update(f.read())
    return h.hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="imp-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)


# --------------------------------------------------------------------------- 部品

class TestPure(Base):
    def test_fit_keeps_aspect_and_is_even(self):
        self.assertEqual(imp_media.fit(16 / 9, 1440, 1080, 4 / 3), (1440, 1080))
        self.assertEqual(imp_media.fit(16 / 9, 704, 480, 40 / 33), (704, 480))
        w, h = imp_media.fit(4 / 3, 1440, 1080, 4 / 3)
        self.assertEqual((w, h), (1080, 1080))
        self.assertEqual(imp_media.fit(4 / 3, 704, 480, 40 / 33), (528, 480))
        for dar in (1.0, 0.5625, 2.39, 21 / 9):                       # 縦長・シネスコでも収まり、偶数
            for box in ((1440, 1080, 4 / 3), (704, 480, 40 / 33)):
                w, h = imp_media.fit(dar, *box)
                self.assertTrue(w % 2 == 0 and h % 2 == 0 and 2 <= w <= box[0] and 2 <= h <= box[1], (dar, box, w, h))

    def test_dr_plan_lowers_bitrate_for_long_videos(self):
        self.assertEqual(imp_media.dr_plan(600)["mux"], 12_000_000)
        self.assertEqual(imp_media.dr_plan(3 * 3600)["mux"], 12_000_000)      # 数時間の動画も 12Mbps のまま (本体は複数ファイル)
        saved = imp_media.MAX_FILES
        imp_media.MAX_FILES = 2                                                  # 本体を 2 ファイルまでに絞った場合
        self.addCleanup(setattr, imp_media, "MAX_FILES", saved)
        self.assertEqual(imp_media.dr_plan(40 * 60)["mux"], 12_000_000)
        mux = imp_media.dr_plan(60 * 60)["mux"]
        self.assertLess(mux, 12_000_000)
        self.assertLessEqual(mux / 8 * 3600 * 192 / 188, imp_media.body_limit())
        with self.assertRaises(imp_media.MediaError):
            imp_media.dr_plan(4 * 3600)

    def test_start_time_is_jst(self):
        t = imp_db.parse_start("2026-12-29 20:00")
        self.assertEqual(t, int(datetime.datetime(2026, 12, 29, 11, 0, tzinfo=datetime.timezone.utc).timestamp()))
        self.assertEqual(imp_db.fmt_start(t), "2026-12-29 20:00")
        self.assertEqual(imp_db.parse_start("2026/12/29 20:00:30"), t + 30)
        with self.assertRaises(ValueError):
            imp_db.parse_start("明日の夜")

    def test_validate(self):
        P = imp_db.Program
        with self.assertRaises(ValueError):
            imp_db.validate(P(title="  "))
        with self.assertRaises(ValueError):
            imp_db.validate(P(title="a", genres=[("1", "f")] * 4))
        with self.assertRaises(ValueError):
            imp_db.validate(P(title="a", genres=[("zz", "f")]))
        with self.assertRaises(ValueError):
            imp_db.validate(P(title="a", details=[("x", "y")] * 9))
        p = imp_db.validate(P(title="題\x00名\n二行目", short="a\x0bb", details=[("", "本文"), ("", "")], channel=""))
        self.assertEqual((p.title, p.short, p.channel, p.details), ("題名 二行目", "ab", "PC取り込み", [("番組内容", "本文")]))
        self.assertEqual(len(imp_db.validate(P(title="x" * 500)).title), imp_db.LIMITS["title"])

    def test_dtcp_id_parse(self):
        self.assertEqual(imp_run.parse_dtcp_id("01:23-45 67 89"), FAKE_ID)
        with self.assertRaises(imp_run.RunError):
            imp_run.parse_dtcp_id("0123")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg が無い")
class TestStation(Base):
    E = imp_db.Station(0x7881, 0x7881, 0xDE08, 21, 2, "ＮＨＫＥテレ１・試験")
    J = imp_db.Station(0x7C8F, 0x7C8F, 0xDC78, 111, 11, "Ｊ：ＣＯＭチャンネル")

    def test_label_and_validate(self):
        self.assertEqual(self.E.label(), "021  ＮＨＫＥテレ１・試験")
        self.assertEqual(imp_db.validate(imp_db.Program(title="t", station=self.E)).station, self.E)
        self.assertIsNone(imp_db.validate(imp_db.Program(title="t")).station)
        for bad in (imp_db.Station(1, 2, 0x10000, 21, 2), imp_db.Station(1, 2, 3, 0, 2), imp_db.Station(1, 2, 3, 21, 13), "x"):
            with self.assertRaises(ValueError):
                imp_db.validate(imp_db.Program(title="t", station=bad))

    def test_entry_fields(self):
        dr = mo = {"size": 1, "index": 1, "dur": 1}
        for st, want in ((None, ("7880", "7880", "de00", "31", "3")), (self.J, ("7c8f", "7c8f", "dc78", "111", "11"))):
            ci = imp_db.make_entry(imp_db.validate(imp_db.Program(title="t", station=st)), "00/00", "1", 1, 1000, dr, mo, 0)
            self.assertEqual(tuple(ci.findtext(t) for t in ("nw_id", "ts_id", "svc_id", "ch_no", "one_touch")), want)

    def test_from_db_and_merge(self):
        class Fake:
            def entries(self):
                out = []
                for st, name in ((TestStation.E, "ＮＨＫＥテレ１・試験"), (TestStation.J, "Ｊ：ＣＯＭチャンネル"),
                                 (imp_db.DEFAULT_STATION, "PC取り込み"), (imp_db.DEFAULT_STATION, "ＮＨＫ総合１・試験")):
                    ci = ET.fromstring("<cont_inf/>")
                    for tag, v in (("nw_id", f"{st.nw_id:x}"), ("ts_id", f"{st.ts_id:x}"), ("svc_id", f"{st.svc_id:x}"),
                                   ("ch_no", st.ch_no), ("one_touch", st.one_touch), ("ch_name", name)):
                        ET.SubElement(ci, tag).text = str(v)
                    out.append(ci)
                return out
        got = imp_db.stations_from_db(Fake())
        self.assertEqual([s.ch_no for s in got], [21, 31, 111])
        self.assertEqual(got[1].name, "ＮＨＫ総合１・試験")                       # 取り込みの名前 (PC取り込み) より、実際の局名を選ぶ
        api = [imp_db.Station(0x7881, 0x7881, 0xDE08, 21, 0, "ＮＨＫＥテレ１・試験"), imp_db.Station(0x7C82, 0x7C82, 0xDC10, 11, 1, "試験放送")]
        m = imp_db.merge_stations(api, got)
        self.assertEqual([(s.ch_no, s.one_touch) for s in m], [(11, 1), (21, 2), (31, 3), (111, 11)])      # 一覧の局に、録画 DB の実際のキー
        self.assertEqual(imp_run.pick_station(m, 21).svc_id, 0xDE08)
        with self.assertRaises(imp_run.RunError):
            imp_run.pick_station(m, 99)

    def test_ts_ids_follow_station(self):
        a = imp_media.mpegts_args(None)
        self.assertEqual((a[a.index("-mpegts_service_id") + 1], a[a.index("-mpegts_transport_stream_id") + 1]), ("0xde00", "0x7880"))
        a = imp_media.mpegts_args(self.E)
        self.assertEqual((a[a.index("-mpegts_service_id") + 1], a[a.index("-mpegts_transport_stream_id") + 1]), ("0xde08", "0x7881"))
        self.assertEqual(fix_ts.build_pmt("dr")[3:5], b"\xde\x00")                      # 従来と同じ
        self.assertEqual(fix_ts.build_pmt("dr", program=0xDE08)[3:5], b"\xde\x08")
        self.assertEqual(fix_ts.build_pmt("mobile", program=0xDC78)[3:5], b"\xdc\x78")


class TestTsStream(Base):
    def test_equals_two_step_tools(self):
        """ts_stream は、fix_ts → mimic_ts --flip-adts を順に掛けたものとバイト一致する (docs/62 §13)。"""
        clip = os.path.join(self.tmp, "c.mp4")
        make_clip(clip, 5)
        info = imp_media.probe(clip)
        raw = os.path.join(self.tmp, "raw.ts")
        imp_media.run_ffmpeg(imp_media.build_cmd(info, "mobile", raw), info.duration)
        idx = os.path.join(HERE, "..", "recording-index")
        a, b, c = (os.path.join(self.tmp, n) for n in ("a.ts", "b.ts", "c.ts"))
        subprocess.run([sys.executable, "-I", os.path.join(idx, "fix_ts.py"), raw, a, "mobile"], check=True, capture_output=True)
        subprocess.run([sys.executable, "-I", os.path.join(idx, "mimic_ts.py"), a, b, "mobile", "--flip-adts"], check=True, capture_output=True)
        r = ts_stream.process(raw, c, "mobile")
        with open(b, "rb") as f1, open(c, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())
        self.assertGreater(r["adts"], 100)

    def test_rejects_garbage(self):
        bad = os.path.join(self.tmp, "bad.ts")
        with open(bad, "wb") as f:
            f.write(b"\x00" * 188 * 4)
        with self.assertRaises(ts_stream.TsError):
            ts_stream.process(bad, os.path.join(self.tmp, "o.ts"), "dr")


class TestSplitBody(Base):
    """本体が約 2GiB ごとのファイルに分かれる場合 (分割の大きさを小さくして試す)。"""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, imp_media, "SPLIT_PACKETS", imp_media.SPLIT_PACKETS)     # 先に元の値を控える
        self.addCleanup(setattr, imp_media, "MAX_FILES", imp_media.MAX_FILES)
        imp_media.SPLIT_PACKETS = 30000                        # 5.76MB。鍵の区間 (5.23MB) を 1 つ超える大きさ
        imp_media.MAX_FILES = 3                                # 3 ファイル以上でも書けることを確かめるため

    def test_split_files_decrypt_and_999(self):
        import random
        rnd = random.Random(7)
        n = 70000                                              # 30000 + 30000 + 10000
        ts = os.path.join(self.tmp, "x.ts")
        with open(ts, "wb") as f:
            for _ in range(n):
                f.write(b"\x47" + rnd.randbytes(187))
        out = os.path.join(self.tmp, "body")
        r = imp_media.write_body(ts, "/disk0/00000015/00/00/0001/0000", 12_000_000, FAKE_ID, out)
        self.assertEqual([(x["name"], x["packets"]) for x in r["files"]], [("000.dat", 30000), ("001.dat", 30000), ("002.dat", 10000)])
        self.assertEqual(r["size"], n * 192)
        base = dd.base_key(FAKE_ID)
        got = bytearray()
        fbs = set()
        for fl in r["files"]:
            p = os.path.join(out, fl["name"])
            self.assertEqual(os.path.getsize(p), fl["size"])
            with open(p, "rb") as g:
                fbs.add(dd.detect_fb(base, g.read(4096)))
            with open(os.path.join(self.tmp, "d.ts"), "wb") as o:
                dd.decrypt_file(p, o, base, fb=None, strip_ts=True)
            with open(os.path.join(self.tmp, "d.ts"), "rb") as d:
                got += d.read()
        self.assertEqual(len(fbs), 3)                          # ファイルごとに fb が違う
        with open(ts, "rb") as f:
            self.assertEqual(bytes(got), f.read())
        # タイムスタンプはファイルをまたいで続く
        with open(os.path.join(out, "001.dat"), "rb") as g:
            head = g.read(4096)
        import struct
        dec = dd.Cipher(dd.algorithms.AES(dd.segment_key(base, dd.path_fb("/disk0/00000015/00/00/0001/0000/001.dat"), 0)),
                        dd.modes.CBC(bytes(16))).decryptor().update(head)
        self.assertEqual(struct.unpack(">I", dec[:4])[0], int(round(30000 * 27_000_000 * 188 * 8 / 12_000_000)) & 0xFFFFFFFF)
        # 999: 総バイト数 / ファイル数 / ファイルごとのパケット数
        p999 = os.path.join(self.tmp, "999")
        imp_media.make_999(r, p999)
        with open(p999, "rb") as f:
            d = f.read()
        self.assertEqual(len(d), 1296)
        self.assertEqual(struct.unpack_from("<QI", d, 0)[0], n * 192)
        self.assertEqual(struct.unpack_from("<II", d, 8)[0], 3)
        self.assertEqual(struct.unpack_from("<III", d, 0x20), (30000, 30000, 10000))

    def test_limit(self):
        ts = os.path.join(self.tmp, "big.ts")
        imp_media.MAX_FILES = 2
        with open(ts, "wb") as f:
            f.truncate(188 * (2 * 30000 + 1))
        with self.assertRaises(imp_media.MediaError):
            imp_media.write_body(ts, "/disk0/x", 12_000_000, FAKE_ID, os.path.join(self.tmp, "o"))


# --------------------------------------------------------------------------- DB

@unittest.skipIf(MOD is None, "SonyNasne-debian の scripts/ が見つからない")
class TestDb(Base):
    def test_roundtrip_and_new_face(self):
        root = make_hdd(self.tmp)
        t = imp_target.LocalTarget(root)
        t.check()
        db = imp_db.BucketDb.load(t, MOD)
        self.assertEqual((db.gens, db.newest, db.entries()), ([2, 1], 0, []))
        prog = imp_db.validate(imp_db.Program(title="試験", short="概要", details=[("出演者", "A")], genres=[("3", "f")]))
        e = imp_db.make_entry(prog, "00/00", db.next_cont_id(1000), db.next_evt_id(), 1798545600,
                              dict(size=192, index=1884, dur=10), dict(size=192, index=1672, dur=10), 0)
        db.add(e)
        face, dbb, gen = db.serialize()
        self.assertEqual((face, gen), (1, b"\0\0\0\0" + (3).to_bytes(4, "little")))        # 古い面に、世代 +1
        xml, ok, _ = MOD.parse(dbb)
        self.assertTrue(ok)
        again = ET.fromstring(xml)
        self.assertEqual(imp_db.xml_bytes(again), xml)
        got = again.find("cont_inf_tbl/cont_inf")
        self.assertEqual(got.findtext("evt_inf_tbl/evt_inf/evt_name"), "試験")
        self.assertEqual(got.findtext("rec_path"), "00/00")

    def test_ids_do_not_collide(self):
        t = imp_target.LocalTarget(make_hdd(self.tmp))
        db = imp_db.BucketDb.load(t, MOD)
        prog = imp_db.validate(imp_db.Program(title="x"))
        seen_c, seen_e, seen_g = set(), set(), set()
        for _ in range(5):
            g = db.next_group()
            cid, eid = db.next_cont_id(1798545600), db.next_evt_id()
            self.assertNotIn(cid, seen_c); self.assertNotIn(eid, seen_e); self.assertNotIn(g, seen_g)
            seen_c.add(cid); seen_e.add(eid); seen_g.add(g)
            db.add(imp_db.make_entry(prog, f"00/{g}", cid, eid, 1798545600, dict(size=1, index=1, dur=1), dict(size=1, index=1, dur=1), 0))
        self.assertEqual(sorted(seen_g), ["00", "01", "02", "03", "04"])
        self.assertEqual(db.next_group(["09"]), "10")                 # ディスク上に残るフォルダも避ける

    def test_check_fit_rejects_full_db(self):
        t = imp_target.LocalTarget(make_hdd(self.tmp))
        db = imp_db.BucketDb.load(t, MOD)
        db.check_fit([imp_db.validate(imp_db.Program(title="x"))] * 3)
        import random
        rnd = random.Random(1)
        big = imp_db.validate(imp_db.Program(title="t", details=[("見出し", "".join(chr(rnd.randrange(0x4e00, 0x9fff)) for _ in range(2000)))] * 8))
        with self.assertRaises(imp_db.DbError):                       # 圧縮の効かない最大長の詳細を詰めた録画を何本も
            db.check_fit([big] * 40)

    def test_refuses_unknown_format(self):
        root = make_hdd(self.tmp)
        d = os.path.join(root, imp_target.ROOT_DIR, imp_db.BUCKET)
        odd = b'<?xml version="1.0"?>\n<pvr_db_manage><magic>7bfa748e</magic><cont_inf_tbl></cont_inf_tbl></pvr_db_manage>'
        with open(os.path.join(d, imp_db.FACE_DB[0]), "wb") as f:
            f.write(MOD.build(odd, level=9, pad=imp_db.DB_SIZE))
        with self.assertRaises(imp_db.DbError):
            imp_db.BucketDb.load(imp_target.LocalTarget(root), MOD)


# --------------------------------------------------------------------------- 通し (擬似 HDD)

@unittest.skipUnless(HAVE_FFMPEG and MOD is not None, "ffmpeg か SonyNasne-debian が無い")
class TestDetect(unittest.TestCase):
    """HDD の自動検出。sudo で起動して $USER が root になっても、元のユーザーの /media/<ユーザー>/ を見る。"""

    def setUp(self):
        try:
            import import_gui
        except ImportError as e:                    # tkinter が無い環境
            self.skipTest(str(e))
        self.gui = import_gui
        self.dlm = imp_target.dlm_module()
        self.tmp = tempfile.mkdtemp(prefix="detect-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.media = os.path.join(self.tmp, "media")
        for u in ("alice", "bob"):                  # udisks の自動マウントと同じ並び: /media/<ユーザー>/{sys1,user}。録画 DB は user だけ
            os.makedirs(os.path.join(self.media, u, "user", imp_target.ROOT_DIR, "00"))
            os.makedirs(os.path.join(self.media, u, "sys1"))
        os.makedirs(os.path.join(self.media, "alice", "other"))     # 録画 DB の無いディスク

    def roots(self, env, is_root):
        rs = self.dlm.media_roots(tops=(self.media,), env=env, is_root=is_root)
        return [r for r in rs if r.startswith(self.tmp)]           # 実機の /mnt などは見ない

    def test_sudo_looks_at_the_original_user(self):
        roots = self.roots({"USER": "root", "SUDO_USER": "alice"}, False)
        self.assertIn(os.path.join(self.media, "alice"), roots)
        self.assertNotIn(os.path.join(self.media, "bob"), roots)
        self.assertEqual(self.gui.detect_disks(roots=roots, mounts=[]), [os.path.join(self.media, "alice", "user")])

    def test_root_sees_every_user(self):
        found = self.gui.detect_disks(roots=self.roots({"USER": "root"}, True), mounts=[])
        self.assertEqual(sorted(found), [os.path.join(self.media, u, "user") for u in ("alice", "bob")])

    def test_plain_user_sees_only_own_disks(self):
        found = self.gui.detect_disks(roots=self.roots({"USER": "bob"}, False), mounts=[])
        self.assertEqual(found, [os.path.join(self.media, "bob", "user")])

    def test_without_sudo_user_root_name_finds_nothing(self):
        # 修正前の動き: $USER が root だけだと /media/root を見て、何も見つからなかった。root なら全員分を見るので見つかる
        self.assertEqual(self.gui.detect_disks(roots=self.roots({"USER": "root"}, False), mounts=[]), [])

    def test_mount_table_finds_any_place_once(self):
        elsewhere = os.path.join(self.tmp, "srv", "nasne", imp_target.ROOT_DIR, "00")
        os.makedirs(elsewhere)
        mp = os.path.join(self.tmp, "srv", "nasne")
        roots = self.roots({"USER": "alice"}, False)
        found = self.gui.detect_disks(roots=roots, mounts=[mp, os.path.join(self.media, "alice", "user")])
        self.assertEqual(sorted(found), sorted([mp, os.path.join(self.media, "alice", "user")]))   # media と mounts の重複は 1 つ

    def test_candidate_dirs_uses_the_same_roots(self):
        d = os.path.join(self.media, "alice", "sys1")
        open(os.path.join(d, self.dlm.DLM_NAME), "wb").close()
        old = self.dlm.media_roots
        roots = self.roots({"USER": "root", "SUDO_USER": "alice"}, False)
        self.dlm.media_roots = lambda *a, **k: roots
        try:
            self.assertEqual(self.dlm.candidate_dirs(), [d])
        finally:
            self.dlm.media_roots = old


class TestEndToEnd(Base):
    def opts(self, **kw):
        return imp_run.Options(dtcp_id=FAKE_ID, work_dir=self.tmp, backup_dir=os.path.join(self.tmp, "bk"), **kw)

    def job(self, name="c.mp4", seconds=4, audio=True, title="通し試験", **kw):
        p = os.path.join(self.tmp, name)
        make_clip(p, seconds, audio, **({"size": kw.pop("size")} if "size" in kw else {}))
        info = imp_media.probe(p)
        return imp_run.Job(p, imp_db.Program(title=title, short="概要", details=[("番組内容", "詳細"), ("出演者", "誰か")],
                                             genres=[("7", "f")], start=imp_db.parse_start("2026-12-29 20:00"), wide=info.wide), info)

    def hdd(self):
        self.root = make_hdd(os.path.join(self.tmp, "hdd"))
        return imp_target.LocalTarget(self.root)

    def decrypt(self, group, q):
        path = os.path.join(self.root, imp_target.ROOT_DIR, "00", group, q, "0000", "000.dat")
        out = os.path.join(self.tmp, f"dec_{group}_{q}.ts")
        with open(out, "wb") as o:
            dd.decrypt_file(path, o, dd.base_key(FAKE_ID), fb=None, strip_ts=True)
        return out

    def probe(self, ts):
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "csv=p=0", ts], capture_output=True, text=True)
        return sorted(r.stdout.split())

    def test_register_and_decrypt(self):
        t = self.hdd()
        logs = []
        res = imp_run.run(t, [self.job(), self.job("d.mp4", audio=False, title="無音の動画")], self.opts(), log=logs.append)
        self.assertEqual([r["rec_path"] for r in res], ["00/00", "00/01"])
        d = os.path.join(self.root, imp_target.ROOT_DIR, "00")
        names = sorted(os.listdir(os.path.join(d, "00")))
        self.assertEqual(names, ["0000", "0001", "0004", "ffffffff.dat"])
        db = imp_db.BucketDb.load(t, MOD)
        self.assertEqual(db.gens, [2, 3])
        titles = [x[1] for x in db.listing()]
        self.assertEqual(titles, ["通し試験", "無音の動画"])
        # 本体: 復号でき、DR は MPEG-2 1440x1080、モバイルは H.264 720x480、どちらも音声 (無音の動画にも) がある
        for g in ("00", "01"):
            dr, mo = self.decrypt(g, "0001"), self.decrypt(g, "0004")
            for ts, video in ((dr, "mpeg2video,1440,1080"), (mo, "h264,720,480")):
                streams = self.probe(ts)
                self.assertTrue(any(x.startswith(video) for x in streams), streams)
                self.assertTrue(any(x.startswith("aac") for x in streams), streams)
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", dr, "-f", "null", "-"], capture_output=True, text=True)
            self.assertEqual(r.stderr.strip(), "")
            # 公式アプリで音を出すのに要る ADTS の ID ビットが立っている
            with open(mo, "rb") as f:
                data = f.read()
            n_bad = 0
            for off in range(0, len(data), 188):
                if ((data[off + 1] & 0x1F) << 8 | data[off + 2]) == 0x110 and data[off + 1] & 0x40:
                    o = off + 4 + (1 + data[off + 4] if data[off + 3] & 0x20 else 0)
                    o += 9 + data[o + 8]
                    if data[o] == 0xFF and not data[o + 1] & 0x08:
                        n_bad += 1
            self.assertEqual(n_bad, 0)
        # DB エントリの値
        e = [c for c in db.entries() if c.findtext("rec_path") == "00/00"][0]
        self.assertEqual(e.findtext("evt_inf_tbl/evt_inf/evt_name"), "通し試験")
        self.assertEqual(e.findtext("r_start"), str(imp_db.parse_start("2026-12-29 20:00")))
        self.assertGreater(int(e.findtext("thumb_size")), 0)
        self.assertTrue(os.path.isfile(os.path.join(d, "00", "0000", "0001", "002.dat")))
        body = os.path.join(d, "00", "0001", "0000", "000.dat")
        self.assertEqual(int(e.findtext("st_c_size1")), os.path.getsize(body))
        # ffffffff.dat はそのグループ 1 件だけの DB
        with open(os.path.join(d, "00", "ffffffff.dat"), "rb") as f:
            ff, ok, _ = MOD.parse(f.read())
        self.assertTrue(ok)
        self.assertEqual(len(ET.fromstring(ff).find("cont_inf_tbl")), 1)
        # 控えが取れている
        bk = os.path.join(self.tmp, "bk")
        self.assertEqual(len(os.listdir(os.path.join(bk, os.listdir(bk)[0], "00"))), 4)

    @staticmethod
    def ts_ids(path):
        """TS の最初の PAT と PMT から、(TS ID, PAT のプログラム番号, PMT のプログラム番号) を読む。"""
        with open(path, "rb") as f:
            data = f.read(188 * 4000)
        pat = pmt = None
        for off in range(0, len(data), 188):
            pid = (data[off + 1] & 0x1F) << 8 | data[off + 2]
            if not data[off + 1] & 0x40:
                continue
            sec = off + 5 + data[off + 4]
            if pid == 0 and pat is None:
                pat = (int.from_bytes(data[sec + 3:sec + 5], "big"), int.from_bytes(data[sec + 8:sec + 10], "big"))
            elif pid == 0x1F0 and pmt is None:
                pmt = int.from_bytes(data[sec + 3:sec + 5], "big")
        return pat[0], pat[1], pmt

    def test_register_with_station(self):
        t = self.hdd()
        st = TestStation.E
        j1 = self.job(title="局を指定")
        j1.program.station, j1.program.channel = st, st.name
        j2 = self.job("d.mp4", title="局を指定しない")
        imp_run.run(t, [j1, j2], self.opts(), log=lambda s: None)
        db = imp_db.BucketDb.load(t, MOD)
        by = {c.findtext("rec_path"): c for c in db.entries()}
        got = lambda ci: tuple(ci.findtext(x) for x in ("nw_id", "ts_id", "svc_id", "ch_no", "one_touch", "ch_name"))
        self.assertEqual(got(by["00/00"]), ("7881", "7881", "de08", "21", "2", st.name))
        self.assertEqual(got(by["00/01"]), ("7880", "7880", "de00", "31", "3", "PC取り込み"))
        # 本体の PAT / PMT も、DB と同じ局の値になっている (両方の画質)
        for g, want in (("00", (0x7881, 0xDE08, 0xDE08)), ("01", (0x7880, 0xDE00, 0xDE00))):
            for q in ("0001", "0004"):
                self.assertEqual(self.ts_ids(self.decrypt(g, q)), want, (g, q))

    def test_register_split_body(self):
        """DR の本体が 2 ファイルに分かれる録画 (分割の大きさを小さくして試す)。"""
        t = self.hdd()
        saved = imp_media.SPLIT_PACKETS
        imp_media.SPLIT_PACKETS = 20000
        try:
            imp_run.run(t, [self.job()], self.opts(), log=lambda s: None)
        finally:
            imp_media.SPLIT_PACKETS = saved
        d = os.path.join(self.root, imp_target.ROOT_DIR, "00", "00", "0001", "0000")
        self.assertEqual(sorted(os.listdir(d)), ["000.dat", "001.dat", "999"])
        e = imp_db.BucketDb.load(t, MOD).entries()[0]
        total = sum(os.path.getsize(os.path.join(d, n)) for n in ("000.dat", "001.dat"))
        self.assertEqual(int(e.findtext("st_c_size1")), total)
        import struct
        with open(os.path.join(d, "999"), "rb") as f:
            self.assertEqual(struct.unpack_from("<III", f.read(), 0)[::2], (total, 2))
        ts = os.path.join(self.tmp, "all.ts")
        with open(ts, "wb") as o:
            for n in ("000.dat", "001.dat"):
                dd.decrypt_file(os.path.join(d, n), o, dd.base_key(FAKE_ID), fb=None, strip_ts=True)
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", ts, "-f", "null", "-"], capture_output=True, text=True)
        self.assertEqual(r.stderr.strip(), "")
        self.assertIn("mpeg2video", subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", ts],
                                                   capture_output=True, text=True).stdout)

    def test_second_run_adds_after_first(self):
        t = self.hdd()
        imp_run.run(t, [self.job()], self.opts(), log=lambda s: None)
        res = imp_run.run(t, [self.job(title="二回目")], self.opts(), log=lambda s: None)
        self.assertEqual(res[0]["rec_path"], "00/01")
        self.assertEqual([x[1] for x in imp_db.BucketDb.load(t, MOD).listing()], ["通し試験", "二回目"])

    def test_no_thumbnail_key(self):
        t = self.hdd()
        os.environ.pop("NASNE_THUMB_KEY")
        try:
            saved = imp_run.nt.DART_REL
            imp_run.nt.DART_REL = os.path.join(self.tmp, "none.dart")
            imp_run.run(t, [self.job()], self.opts(), log=lambda s: None)
        finally:
            imp_run.nt.DART_REL = saved
            os.environ["NASNE_THUMB_KEY"] = FAKE_KEY
        e = imp_db.BucketDb.load(t, MOD).entries()[0]
        self.assertEqual(e.findtext("thumb_size"), "0")
        self.assertFalse(os.path.exists(os.path.join(self.root, imp_target.ROOT_DIR, "00", "00", "0000")))

    def test_failure_before_db_leaves_nothing(self):
        self.hdd()
        before = tree_hash(self.root)

        class BadMd5(imp_target.LocalTarget):
            def md5s(self, rels, cancel=None):
                return {r: "0" * 32 for r in rels}

        with self.assertRaises(imp_run.RunError):
            imp_run.run(BadMd5(self.root), [self.job()], self.opts(), log=lambda s: None)
        self.assertEqual(tree_hash(self.root), before)                 # 送りかけは消え、DB は無傷
        self.assertEqual(os.listdir(self.tmp).count("hdd"), 1)
        self.assertEqual([d for d in os.listdir(self.tmp) if d.startswith("nasne-import-")], [])     # 作業フォルダも消える

    def test_cancel_after_upload_leaves_nothing(self):
        self.hdd()
        before = tree_hash(self.root)
        flag = []

        class CancelLate(imp_target.LocalTarget):
            def md5s(self, rels, cancel=None):
                flag.append(1)
                return super().md5s(rels, cancel)

        with self.assertRaises(imp_run.Cancelled):
            imp_run.run(CancelLate(self.root), [self.job()], self.opts(), log=lambda s: None, cancel=lambda: bool(flag))
        self.assertEqual(tree_hash(self.root), before)

    def test_db_changed_during_run_is_merged(self):
        """変換している間に本体 (FW) が DB を書き換えた場合は、読み直して足す。"""
        self.hdd()
        root = self.root

        class Bump(imp_target.LocalTarget):
            def put_tree(self, *a, **k):
                super().put_tree(*a, **k)
                db = imp_db.BucketDb.load(self, MOD)               # FW が再生記録などで DB を書き直した想定
                face, dbb, gen = db.serialize()
                self.write(f"00/{imp_db.FACE_DB[face]}", dbb)
                self.write(f"00/{imp_db.FACE_GEN[face]}", gen)

        imp_run.run(Bump(root), [self.job()], self.opts(), log=lambda s: None)
        db = imp_db.BucketDb.load(imp_target.LocalTarget(root), MOD)
        self.assertEqual([x[1] for x in db.listing()], ["通し試験"])
        self.assertEqual(max(db.gens), 4)                              # 2,1 → (FW) 3 → (取り込み) 4

    def test_refuses_too_long(self):
        t = self.hdd()
        j = self.job()
        j.info.duration = 4 * 3600
        saved = imp_media.MAX_FILES
        imp_media.MAX_FILES = 2
        self.addCleanup(setattr, imp_media, "MAX_FILES", saved)
        with self.assertRaises(imp_media.MediaError):
            imp_run.run(t, [j], self.opts(), log=lambda s: None)
        self.assertEqual(imp_db.BucketDb.load(t, MOD).entries(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
