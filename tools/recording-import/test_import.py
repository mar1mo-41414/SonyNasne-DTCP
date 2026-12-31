#!/usr/bin/env python3
"""recording-import のテスト (unittest。ffmpeg と、姉妹リポジトリ SonyNasne-debian の scripts/ が要る)。

    python -m unittest -v test_import        # この場所で

実機・実 HDD・本物の機器 ID・サムネイル鍵は使わない。合成した DB と、乱数の ID・鍵で、擬似 HDD (一時フォルダ) に登録して
復号まで確かめる。姉妹リポジトリが見つからないテストは skip する。
"""
import datetime
import hashlib
import os
import re
import shutil
import io
import json
import pwd
import struct
import subprocess
import sys
import tempfile
import unittest
import unittest.mock as mock
import xml.etree.ElementTree as ET
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "dat-decrypt"))
sys.path.insert(0, os.path.join(HERE, "..", "recording-index"))
import imp_db       # noqa: E402
import imp_log      # noqa: E402
import imp_media    # noqa: E402
import imp_run      # noqa: E402
import imp_set      # noqa: E402
import imp_target   # noqa: E402
import nasne_dat_decrypt as dd   # noqa: E402
import nasne_index as ni   # noqa: E402
import nasne_thumb as nt   # noqa: E402
import ts_stream    # noqa: E402
import fix_ts       # noqa: E402

imp_log.LOG_DIR = tempfile.mkdtemp(prefix="imp-test-logs-")     # テストで、利用者のログを押し出さない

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


class TestLog(unittest.TestCase):
    def test_keeps_newest_five(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i in range(7):
                log = imp_log.LogFile(d)
                log.write(f"run {i}")
                paths.append(log.path)
            self.assertEqual(sorted(os.listdir(d)), sorted(os.path.basename(p) for p in paths[-5:]))
            with open(paths[-1], encoding="utf-8") as f:
                self.assertTrue(f.read().endswith("run 6\n"))


class TestListFolder(unittest.TestCase):
    def test_only_top_level_videos_and_sets(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("b.zip", "a.MP4", "memo.txt", "c.zip.part", "._b.zip"):
                open(os.path.join(d, n), "w").close()
            os.mkdir(os.path.join(d, "sub.zip"))
            self.assertEqual([os.path.basename(p) for p in imp_run.list_folder(d)], ["a.MP4", "b.zip"])

    def test_empty(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(imp_run.RunError):
                imp_run.list_folder(d)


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
class TestTailIndex(Base):
    """モバイル画質の索引の末尾に足す、終端の目印 (公式アプリの総時間を実際の終わりまで延ばす。docs/62 §15.11)。"""

    PMT = bytes(range(40))

    def make(self, n=200, start_pts=130000, step=135000, first_pkt=100, pkts=3000):
        """キーフレーム n 個 (1.5 秒間隔) の索引。パケット番号が 2^17 の境界を、PTS が 2^19 の境界を何度もまたぐ。"""
        kf = [(first_pkt + i * pkts, start_pts + i * step) for i in range(n)]
        files = ni.build_tables(kf, self.PMT, "mobile")
        return kf, files, kf[-1][0] + 1000          # 最後のキーフレームの後に 1000 パケットある

    def test_decode_gives_back_the_same_tables(self):
        kf, files, _ = self.make()
        got = ni.decode_keyframes(files)
        self.assertEqual([p for p, _ in got], [p for p, _ in kf])
        self.assertEqual([t >> 9 for _, t in got], [t >> 9 for _, t in kf])
        again = ni.build_tables(got, self.PMT, "mobile")
        self.assertTrue(all(again[n] == files[n] for n in ni.TABLE_FILES))

    def test_two_marks_after_the_real_end(self):
        kf, files, total = self.make()
        end = (kf[-1][1] - kf[0][1]) / 90000 + 0.4              # 最後のキーフレームの 0.4 秒後が実際の終わり
        out, added = ni.extend_tail(files, "mobile", total, end)
        self.assertTrue(added)
        got = ni.decode_keyframes(out)
        self.assertEqual(len(got), len(kf) + 2)
        self.assertEqual([p for p, _ in got[:-2]], [p for p, _ in kf])                     # 本物は変わらない
        self.assertEqual([p for p, _ in got[-3:]], [kf[-1][0], kf[-1][0] + 1, kf[-1][0] + 2])      # 位置は 1 つずつ増える (重ならない)
        t = [(x - kf[0][1]) / 90000 for _, x in got]
        self.assertGreaterEqual(t[-2], end)                                                # 後ろから 2 番目 (= 公式の総時間) が実際の終わり以降
        self.assertAlmostEqual(t[-2], end + ni.TAIL_MARGIN, places=1)
        self.assertAlmostEqual(t[-1] - t[-2], ni.TAIL_STEP, places=1)
        # 表以外 (PMT・005) は変えない。表の大きさは足した 2 個ぶん
        self.assertTrue(all(out[n] == files[n] for n in files if n not in ni.TABLE_FILES))
        self.assertEqual(len(out["001_5_0.dat"]), len(files["001_5_0.dat"]) + 8)
        self.assertEqual(out["001.dat"][:16], out["001_3.dat"])
        self.assertEqual(ni.index_size(out), ni.index_size(files) + len(out["001.dat"]) - len(files["001.dat"]) + len(out["001_3.dat"]) - len(files["001_3.dat"])
                         + len(out["001_4_0.dat"]) - len(files["001_4_0.dat"]) + len(out["001_5_0.dat"]) - len(files["001_5_0.dat"]))

    def test_mark_is_after_the_last_keyframe_even_if_end_is_early(self):
        kf, files, total = self.make()
        out, added = ni.extend_tail(files, "mobile", total, 0.0)
        got = ni.decode_keyframes(out)
        self.assertTrue(added)
        self.assertGreater(got[-2][1], kf[-1][1])

    def test_not_added_twice(self):
        _, files, total = self.make()
        once, a1 = ni.extend_tail(files, "mobile", total, 297.0)
        twice, a2 = ni.extend_tail(once, "mobile", total, 297.0)
        self.assertTrue(a1)
        self.assertFalse(a2)
        self.assertEqual(twice, once)

    def test_left_alone_when_there_is_no_room_or_the_tables_do_not_round_trip(self):
        kf, files, _ = self.make()
        out, added = ni.extend_tail(files, "mobile", kf[-1][0] + 2, 297.0)           # 位置を 2 つ足せない
        self.assertFalse(added)
        self.assertEqual(out, files)
        bad = dict(files)
        bad["001_5_0.dat"] = files["001_5_0.dat"][:-4] + b"\xff\xff\xff\xff"          # 作り直しても一致しない表
        out, added = ni.extend_tail(bad, "mobile", kf[-1][0] + 1000, 297.0)
        self.assertFalse(added)
        self.assertIs(out, bad)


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

    def test_quotes_are_written_like_the_firmware(self):
        """FW は本文中の " を &quot; と書く (属性の引用符は別)。FW が書き直した DB も、このツールの以前の版 (" のまま) の DB も読める。"""
        prog = imp_db.validate(imp_db.Program(title='彼は "やあ" と言った & <b>', short='"引用" と \'単引用\'', genres=[("3", "f")]))
        dbs = []
        for name in ("fw", "old"):
            root = make_hdd(os.path.join(self.tmp, name))
            t = imp_target.LocalTarget(root)
            db = imp_db.BucketDb.load(t, MOD)
            db.add(imp_db.make_entry(prog, "00/00", db.next_cont_id(1000), db.next_evt_id(), 1798545600,
                                     dict(size=192, index=1884, dur=10), dict(size=192, index=1672, dur=10), 0))
            dbs.append((t, db))
        t, db = dbs[0]
        xml = imp_db.xml_bytes(db.root)
        self.assertIn("&quot;やあ&quot;".encode(), xml)
        self.assertNotIn('"やあ"'.encode(), xml)
        self.assertIn(b'format_version="1"', xml)                                          # 属性の引用符は変えない
        face, dbb, gen = db.serialize()                                                    # FW の書き方で書いた DB
        t.write(f"00/{imp_db.FACE_DB[face]}", dbb)
        t.write(f"00/{imp_db.FACE_GEN[face]}", gen)
        got = imp_db.BucketDb.load(t, MOD).entries()[0]
        self.assertEqual(got.findtext("evt_inf_tbl/evt_inf/evt_name"), '彼は "やあ" と言った & <b>')
        self.assertEqual(got.findtext("evt_inf_tbl/evt_inf/evt_desc_short"), '"引用" と \'単引用\'')
        t2, db2 = dbs[1]                                                                   # 以前の版の書き方 (" のまま) の DB
        old = imp_db.xml_bytes(db2.root, quot=False)
        self.assertIn('"やあ"'.encode(), old)
        face, _, gen = db2.serialize()
        t2.write(f"00/{imp_db.FACE_DB[face]}", MOD.build(old, level=9, pad=imp_db.DB_SIZE))
        t2.write(f"00/{imp_db.FACE_GEN[face]}", gen)
        again = imp_db.BucketDb.load(t2, MOD)
        self.assertEqual(again.entries()[0].findtext("evt_inf_tbl/evt_inf/evt_name"), '彼は "やあ" と言った & <b>')
        _, dbb2, _ = again.serialize()                                                     # 書き直すと FW の書き方になる
        self.assertIn("&quot;やあ&quot;".encode(), MOD.parse(dbb2)[0])
        with self.assertRaises(imp_db.DbError):                                            # 想定外の書き方 (&apos; など) は、従来どおり断る
            bad = old.replace('"やあ"'.encode(), "&apos;やあ&apos;".encode())
            t2.write(f"00/{imp_db.FACE_DB[face]}", MOD.build(bad, level=9, pad=imp_db.DB_SIZE))
            imp_db.BucketDb.load(t2, MOD)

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
        self.assertEqual(db.next_group(["05"]), "06")                 # ディスク上に残るフォルダも避ける
        self.assertIsNone(db.free_group([f"{n:02d}" for n in range(32)]))

    def test_full_bucket_moves_to_next(self):
        root = make_hdd(self.tmp)
        base = os.path.join(root, imp_target.ROOT_DIR)
        shutil.copytree(os.path.join(base, "00"), os.path.join(base, "01"))
        for n in range(33):                                     # 00 は 32 件を超えるフォルダがある (実機で起きた状態)
            os.makedirs(os.path.join(base, "00", f"{n:02d}"))
        lib = imp_db.Library(imp_target.LocalTarget(root), MOD)
        db, g = lib.allocate()
        self.assertEqual((db.bucket, g), ("01", "00"))
        self.assertEqual(lib.allocate()[1], "01")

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
            imp_run.run(t, [self.job()], self.opts(tail_pad=0), log=lambda s: None)       # 分け方がファイル数に出るように、余白は足さない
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

    def test_tail_pad_is_frozen_picture_and_silence(self):
        """公式アプリは末尾を約 2 秒短く再生するので、変換のとき末尾に余白 (最後の映像を止めた絵と無音) を足す。
        長さ・DB の長さ・映像の静止・音声の無音を、DR・モバイルの両方で確かめる。足さない指定 (0) なら足さない。"""
        j = self.job(seconds=4)
        self.assertAlmostEqual(j.info.duration, 4.0, delta=0.1)
        imp_run.run(self.hdd(), [j], self.opts(tail_pad=imp_media.TAIL_PAD), log=lambda s: None)
        self.assertEqual(j.info.tail_pad, imp_media.TAIL_PAD)
        e = imp_db.BucketDb.load(imp_target.LocalTarget(self.root), MOD).entries()[0]
        want = j.info.duration + imp_media.TAIL_PAD
        for q, f in (("0001", "st_dur1"), ("0004", "st_dur2")):
            self.assertAlmostEqual(int(e.findtext(f)), want, delta=1.0, msg=f)             # DB の長さも余白ぶん長い (整数秒)
        for q in ("0001", "0004"):
            ts = self.decrypt("00", q)
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", ts],
                                       capture_output=True, text=True).stdout)
            self.assertAlmostEqual(dur, want, delta=0.3, msg=q)
            # 余白は、最初の 4 秒は動き、そのあと止まった絵・無音
            fz = subprocess.run(["ffmpeg", "-v", "info", "-i", ts, "-map", "0:v:0", "-vf", "freezedetect=n=-45dB:d=1.5", "-f", "null", "-"],
                                capture_output=True, text=True).stderr
            starts = [float(x) for x in re.findall(r"freeze_start: ([0-9.]+)", fz)]
            self.assertEqual(len(starts), 1, f"{q}: {fz[-400:]}")
            self.assertAlmostEqual(starts[0], 4.0, delta=0.6, msg=q)                          # 止まった絵は、元の動画の終わり (4 秒) から
            vol = subprocess.run(["ffmpeg", "-v", "info", "-ss", "4.6", "-i", ts, "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"],
                                 capture_output=True, text=True).stderr
            self.assertRegex(vol, r"max_volume: -(\d+\.\d) dB", q)
            self.assertGreater(float(re.search(r"max_volume: -(\d+\.\d) dB", vol).group(1)), 60, f"{q}: 余白の音声が無音ではない")
            head = subprocess.run(["ffmpeg", "-v", "info", "-t", "3", "-i", ts, "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"],
                                  capture_output=True, text=True).stderr
            self.assertLess(float(re.search(r"max_volume: (-?\d+\.\d) dB", head).group(1)), -3, q)     # 前半は音がある (無音ではない)
            self.assertGreater(float(re.search(r"max_volume: (-?\d+\.\d) dB", head).group(1)), -40, q)

    def test_tail_pad_is_off_by_default(self):
        """既定では、映像を変えない (余白を足さない)。"""
        j = self.job(seconds=4)
        imp_run.run(self.hdd(), [j], self.opts(), log=lambda s: None)
        e = imp_db.BucketDb.load(imp_target.LocalTarget(self.root), MOD).entries()[0]
        self.assertEqual((j.info.tail_pad, j.info.out_duration), (0.0, j.info.duration))
        self.assertAlmostEqual(int(e.findtext("st_dur1")), j.info.duration, delta=1.0)
        self.assertNotIn("tpad", " ".join(imp_media.build_cmd(j.info, "dr", "o.ts", imp_media.dr_plan(j.info.duration))))

    def test_tail_pad_in_ffmpeg_command(self):
        j = self.job(seconds=4)
        j.info.tail_pad = 2.5
        for kind in ("dr", "mobile"):
            cmd = imp_media.build_cmd(j.info, kind, "o.ts", imp_media.dr_plan(j.info.out_duration))
            self.assertEqual(cmd[cmd.index("-t") + 1], f"{j.info.duration + 2.5:.3f}")
            vf = cmd[cmd.index("-vf") + 1]
            self.assertIn("tpad=stop_mode=clone:stop_duration=2.500,format=yuv420p", vf)
            self.assertEqual(cmd[cmd.index("-af") + 1], "apad")
        j.info.has_audio = False                                                           # 音声の無い動画は、無音を足す側で長さが決まる
        cmd = imp_media.build_cmd(j.info, "dr", "o.ts", imp_media.dr_plan(j.info.out_duration))
        self.assertNotIn("-af", cmd)
        self.assertIn("-shortest", cmd)

    def mobile_index(self, group="00"):
        d = os.path.join(self.root, imp_target.ROOT_DIR, "00", group, "0004", "0001")
        files = self.read_dir(d)
        return files, ni.decode_keyframes(files)

    @staticmethod
    def read_dir(d):
        out = {}
        for n in os.listdir(d):
            with open(os.path.join(d, n), "rb") as f:
                out[n] = f.read()
        return out

    def test_tail_index_is_on_by_default_and_only_for_mobile(self):
        t = self.hdd()
        logs = []
        imp_run.run(t, [self.job(seconds=6)], self.opts(), log=logs.append)
        files, kf = self.mobile_index()
        self.assertEqual([p for p, _ in kf[-3:]], [kf[-3][0], kf[-3][0] + 1, kf[-3][0] + 2])
        self.assertGreaterEqual((kf[-2][1] - kf[0][1]) / 90000, 6.0)             # 公式の総時間 (後ろから 2 番目) が、動画の長さ以上
        self.assertTrue(any("終端の目印" in x for x in logs))
        dr_dir = os.path.join(self.root, imp_target.ROOT_DIR, "00", "00", "0001", "0001")
        dr = self.read_dir(dr_dir)
        dkf = ni.decode_keyframes(dr)
        self.assertGreater(dkf[-1][0] - dkf[-2][0], 1)                           # DR は変えない
        # DB の索引の大きさは、足した後の索引の合計
        e = imp_db.BucketDb.load(t, MOD).entries()[0]
        self.assertEqual(int(e.findtext("st_i_size2")), ni.index_size(files))

    def test_tail_index_can_be_turned_off(self):
        t = self.hdd()
        imp_run.run(t, [self.job(seconds=6)], self.opts(tail_index=False), log=lambda s: None)
        _, kf = self.mobile_index()
        self.assertGreater(kf[-1][0] - kf[-2][0], 1)
        self.assertLess((kf[-2][1] - kf[0][1]) / 90000, 6.0)

    def fix_opts(self, backup):
        return imp_run.Options(dtcp_id=FAKE_ID, work_dir=self.tmp, backup_dir=os.path.join(self.tmp, backup))

    def old_style(self, t, **kw):
        """目印の機能が入る前の形 (索引に目印なし) で登録した録画を 1 本作る。戻り値: 索引ファイルの辞書。"""
        imp_run.run(t, [self.job(seconds=6, **kw)], self.opts(tail_index=False), log=lambda s: None)
        return self.mobile_index()[0]

    def test_fix_tail_adds_marks_to_existing_recording(self):
        t = self.hdd()
        before = self.old_style(t)
        mk = lambda: self.fix_opts("bk2")
        logs = []
        res = imp_run.fix_tail(t, mk(), log=logs.append, dry_run=True)
        self.assertEqual([r["status"] for r in res], ["would"])
        self.assertEqual(self.mobile_index()[0], before)                       # 確認だけでは書かない
        res = imp_run.fix_tail(t, mk(), log=logs.append)
        self.assertEqual([(r["rec_path"], r["status"]) for r in res], [("00/00", "fixed")])
        after, kf = self.mobile_index()
        self.assertTrue(ni.has_tail(after))
        self.assertGreaterEqual((kf[-2][1] - kf[0][1]) / 90000, 6.0)
        self.assertEqual({n: v for n, v in after.items() if n not in ni.TABLE_FILES}, {n: v for n, v in before.items() if n not in ni.TABLE_FILES})
        # 新しく登録したときと同じ索引になる
        t2 = self.hdd_second()
        imp_run.run(t2, [self.job(seconds=6)], self.opts(), log=lambda s: None)
        self.assertEqual(self.mobile_index_of(self.root2)[0], after)
        # 書く前の索引が控えてある
        saved = [os.path.join(dp, n) for dp, _, fn in os.walk(os.path.join(self.tmp, "bk2")) for n in fn]
        self.assertEqual(sorted(os.path.basename(x) for x in saved), sorted(ni.TABLE_FILES))
        for x in saved:
            with open(x, "rb") as f:
                self.assertEqual(f.read(), before[os.path.basename(x)])
        # 2 回目は何もしない
        res = imp_run.fix_tail(t, mk(), log=logs.append)
        self.assertEqual([r["status"] for r in res], ["done"])
        self.assertEqual(self.mobile_index()[0], after)

    def hdd_second(self):
        self.root2 = make_hdd(os.path.join(self.tmp, "hdd2"))
        return imp_target.LocalTarget(self.root2)

    def mobile_index_of(self, root):
        d = os.path.join(root, imp_target.ROOT_DIR, "00", "00", "0004", "0001")
        files = self.read_dir(d)
        return files, ni.decode_keyframes(files)

    def test_fix_tail_leaves_other_recordings_alone(self):
        """放送を録画したもの (長さが 2.4 Mbps の換算と合わない)・録画中のものは触らない。"""
        t = self.hdd()
        imp_run.run(t, [self.job(seconds=6), self.job("d.mp4", seconds=6, title="別の動画"), self.job("e.mp4", seconds=6, title="三本目")],
                    self.opts(tail_index=False), log=lambda s: None)
        db = imp_db.BucketDb.load(t, MOD)
        es = {c.findtext("rec_path"): c for c in db.entries()}
        es["00/01"].find("st_dur2").text = "123"                               # 長さが合わない = 取り込んだものではない
        es["00/02"].find("rec_stat").text = "Recording"                        # 録画中
        face, dbb, genb = db.serialize()
        t.write(f"00/{imp_db.FACE_DB[face]}", dbb)
        t.write(f"00/{imp_db.FACE_GEN[face]}", genb)
        snap = tree_hash(self.root)
        res = imp_run.fix_tail(t, self.fix_opts("bk3"), log=lambda s: None, dry_run=True)
        self.assertEqual({r["rec_path"]: r["status"] for r in res}, {"00/00": "would", "00/01": "skip", "00/02": "busy"})
        imp_run.fix_tail(t, self.fix_opts("bk3"), log=lambda s: None)
        changed = [g for g in ("00", "01", "02") if not ni.has_tail(self.read_dir(os.path.join(self.root, imp_target.ROOT_DIR, "00", g, "0004", "0001")))]
        self.assertEqual(changed, ["01", "02"])                                # 足したのは 00 だけ
        self.assertNotEqual(tree_hash(self.root), snap)

    def test_fix_tail_restores_when_write_fails(self):
        t = self.hdd()
        before = self.old_style(t)
        real_write = t.write
        calls = []

        def flaky(rel, data):
            calls.append(rel)
            if rel.endswith("001_3.dat") and len(calls) <= 3:                       # 3 つ目の書き込み (001_3) で失敗させる
                raise imp_target.TargetError("書けない")
            return real_write(rel, data)
        t.write = flaky
        with self.assertRaises(imp_target.TargetError):
            imp_run.fix_tail(t, self.fix_opts("bk4"), log=lambda s: None)
        self.assertEqual(self.mobile_index()[0], before)                        # 元に戻っている

    def test_quotes_in_program_survive_two_runs(self):
        """" や & を含む番組情報を登録して、続けてもう 1 本登録できる (2 回目は、1 回目が書いた DB を読む)。"""
        t = self.hdd()
        j1 = self.job(title='"引用" & <符号>')
        j1.program.short = '概要の "引用"'
        imp_run.run(t, [j1], self.opts(), log=lambda s: None)
        imp_run.run(t, [self.job("d.mp4", title="二本目")], self.opts(), log=lambda s: None)
        db = imp_db.BucketDb.load(t, MOD)
        self.assertEqual([x[1] for x in db.listing()], ['"引用" & <符号>', "二本目"])
        self.assertEqual(db.entries()[0].findtext("evt_inf_tbl/evt_inf/evt_desc_short"), '概要の "引用"')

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


# --------------------------------------------------------------------------- sudo で起動したときの ssh

class TestSudo(Base):
    """sudo の下の root は、起動した本人の ssh の鍵を使えない。ssh だけは本人として動かす (HDD への書き込みは root のまま)。"""

    def setUp(self):
        super().setUp()
        self.pw = pwd.getpwuid(os.getuid())

    def test_invoker_only_for_root_started_by_sudo(self):
        self.assertIsNone(imp_target.invoker())                                   # 普通の起動 (このテストは root では動かさない前提)
        with mock.patch.object(imp_target.os, "geteuid", return_value=1000):
            self.assertIsNone(imp_target.invoker())
        for sudo_uid in (None, "0", "abc"):
            with mock.patch.object(imp_target.os, "geteuid", return_value=0), mock.patch.dict(os.environ):
                os.environ.pop("SUDO_UID", None)
                if sudo_uid is not None:
                    os.environ["SUDO_UID"] = sudo_uid
                self.assertIsNone(imp_target.invoker(), sudo_uid)                  # root で直接 / SUDO_UID が root・不正
        with mock.patch.object(imp_target.os, "geteuid", return_value=0), mock.patch.dict(os.environ, {"SUDO_UID": str(os.getuid())}):
            self.assertEqual(imp_target.invoker().pw_name, self.pw.pw_name)

    def test_ssh_is_run_as_the_invoker(self):
        self.assertEqual(imp_target.ssh_user_kwargs(), {})
        with mock.patch.object(imp_target.os, "geteuid", return_value=0), mock.patch.dict(os.environ, {"SUDO_UID": str(os.getuid()), "HOME": "/root"}):
            kw = imp_target.ssh_user_kwargs()
        self.assertEqual((kw["user"], kw["group"]), (self.pw.pw_uid, self.pw.pw_gid))
        self.assertEqual((kw["env"]["HOME"], kw["env"]["USER"]), (self.pw.pw_dir, self.pw.pw_name))   # 本人の ~/.ssh を見る
        self.assertIn(self.pw.pw_gid, kw["extra_groups"])

    def test_every_ssh_process_gets_it(self):
        kh = os.path.join(self.tmp, "kh")
        t = imp_target.SshTarget("host", known_hosts=kh)
        for sudo in (False, True):
            with mock.patch.object(imp_target.subprocess, "run") as run, mock.patch.object(imp_target.subprocess, "Popen") as popen, \
                    mock.patch.object(imp_target.os, "geteuid", return_value=0 if sudo else os.geteuid()), \
                    mock.patch.dict(os.environ, {"SUDO_UID": str(os.getuid())} if sudo else {}):
                run.return_value = mock.Mock(returncode=0, stdout=b"", stderr=b"")
                popen.return_value = mock.Mock(stdin=io.BytesIO(), stderr=io.BytesIO(), wait=lambda: 0)
                t._run("true")
                t.put_tree(self.tmp, [])
                for call in (run.call_args, popen.call_args):
                    self.assertEqual(call.kwargs.get("user"), self.pw.pw_uid if sudo else None, (sudo, call))

    def test_give_back_only_inside_data_dir(self):
        data, other = os.path.join(self.tmp, "data"), os.path.join(self.tmp, "other")
        os.makedirs(os.path.join(data, "backup", "x"))
        os.makedirs(other)
        open(os.path.join(data, "known_hosts"), "w").close()
        open(os.path.join(data, "backup", "x", "a.dat"), "w").close()
        os.symlink(other, os.path.join(data, "link"))                              # data/ の中から外へのリンクは、たどらない
        done = []
        with mock.patch.object(imp_target, "DATA_DIR", data), mock.patch.object(imp_target.os, "geteuid", return_value=0), \
                mock.patch.dict(os.environ, {"SUDO_UID": str(os.getuid())}), \
                mock.patch.object(imp_target.os, "lchown", side_effect=lambda p, u, g: done.append((p, u, g))):
            imp_target.give_to_invoker(os.path.join(data, "backup"))
            imp_target.give_to_invoker(other)                                      # data/ の外
            imp_target.give_to_invoker(os.path.join(data, "..", "other"))          # ".." でも外
            self.assertEqual({p for p, _, _ in done}, {os.path.join(data, "backup"), os.path.join(data, "backup", "x"),
                                                        os.path.join(data, "backup", "x", "a.dat")})
            done.clear()
            imp_target.give_to_invoker(data)
            paths = {p for p, _, _ in done}
            self.assertIn(os.path.join(data, "link"), paths)                       # リンク自体は戻す
            self.assertFalse(any(p.startswith(other) for p in paths))              # リンク先には触れない
            self.assertEqual({(u, g) for _, u, g in done}, {(self.pw.pw_uid, self.pw.pw_gid)})
        done.clear()
        with mock.patch.object(imp_target, "DATA_DIR", data), mock.patch.object(imp_target.os, "lchown", side_effect=lambda *a: done.append(a)):
            imp_target.give_to_invoker(data)                                       # sudo でなければ何もしない
        self.assertEqual(done, [])


# --------------------------------------------------------------------------- 変換済みのセット (zip)

def fake_ts(packets, seed=0):
    return b"".join(bytes([0x47, (i + seed) & 0xFF]) + bytes([(i * 7 + seed) & 0xFF]) * 186 for i in range(packets))


def make_set(tmp, dest, title="試験の番組", packets=(40, 10), thumbs=2, station=None):
    """imp_set.SetWriter で、中身が作り物のセットを書く。戻り値: (zip のパス, Program, SourceInfo, {画質: TS の bytes})"""
    w = imp_set.SetWriter(dest, title)
    raw = {}
    for kind, n, mux in (("dr", packets[0], 12_000_000), ("mobile", packets[1], 2_400_000)):
        raw[kind] = fake_ts(n, 3 if kind == "dr" else 5)
        ts = os.path.join(tmp, f"{kind}.ts")
        with open(ts, "wb") as f:
            f.write(raw[kind])
        w.add_quality(kind, ts, mux, {"000.dat": b"index-" + kind.encode(), "005.dat": bytes(range(20))})
    if thumbs:
        m = struct.pack(">I", thumbs) + b"".join(struct.pack(">I", 0x03000000 + k) for k in range(thumbs))
        w.add_thumbs(m, [bytes([k + 1]) * nt.FRAME for k in range(thumbs)], thumbs)
    prog = imp_db.Program(title=title, short="概要", details=[("番組内容", "詳細"), ("出演者", "誰か")], genres=[("7", "f"), ("1", "f")],
                          channel="チャンネル", start=imp_db.parse_start("2026-12-29 20:00"), wide=False, station=station)
    info = imp_media.SourceInfo("/元の場所/動画.mp4", 12.5, 640, 360, (1, 1), True, 1700000000, title)
    return w.close(prog, info), prog, info, raw


class TestSetFormat(Base):
    def setUp(self):
        super().setUp()
        self.dest = os.path.join(self.tmp, "sets")

    def rewrite(self, src, dst, drop=(), change=None, add=None):
        """zip の項目を 1 つ消す・書き換える・足して別の zip にする (壊れたセットを作る)。"""
        with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w") as zo:
            for it in zi.infolist():
                if it.filename in drop:
                    continue
                data = zi.read(it.filename)
                if change and it.filename in change:
                    data = change[it.filename](data)
                zo.writestr(it.filename, data)
            for k, v in (add or {}).items():
                zo.writestr(k, v)
        return dst

    @staticmethod
    def write_text(path, text):
        with open(path, "w") as f:
            f.write(text)

    def manifest(self, fn):
        def edit(data):
            m = json.loads(data.decode("utf-8"))
            fn(m)
            return json.dumps(m, ensure_ascii=False).encode("utf-8")
        return {imp_set.MANIFEST: edit}

    def test_roundtrip(self):
        st = imp_db.Station(0x7881, 0x7881, 0xDE08, 21, 2, "教育")
        path, prog, info, raw = make_set(self.tmp, self.dest, station=st, packets=(30000, 10))      # 30000 パケット = 4 MiB の塊をまたぐ
        self.assertEqual(os.listdir(self.dest), [os.path.basename(path)])                        # .part は残らない
        self.assertEqual(os.path.basename(path), "試験の番組.zip")
        with zipfile.ZipFile(path) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.getinfo("dr/video.ts").compress_type, zipfile.ZIP_STORED)           # TS は圧縮しない
            self.assertEqual(sorted(z.namelist()), sorted([
                imp_set.MANIFEST, "dr/video.ts", "dr/index/000.dat", "dr/index/005.dat", "mobile/video.ts", "mobile/index/000.dat",
                "mobile/index/005.dat", "thumb/002.dat", "thumb/frames.bin"]))
        s = imp_set.read_set(path)
        self.assertEqual(s.program, imp_db.validate(prog))                                          # 局・詳細・ジャンル・日時まで同じ
        self.assertEqual((s.info.duration, s.info.width, s.info.height, s.info.sar, s.info.has_audio, s.info.mtime),
                         (12.5, 640, 360, (1, 1), True, 1700000000))
        self.assertEqual((s.dr["mux"], s.dr["packets"], s.mobile["mux"], s.mobile["packets"]), (12_000_000, 30000, 2_400_000, 10))
        self.assertEqual(s.body_size(), 30010 * 192)
        with imp_set.open_set(path) as f:
            seen = []
            for kind in ("dr", "mobile"):
                out = os.path.join(self.tmp, f"out_{kind}.ts")
                f.extract_ts(kind, out, progress=seen.append)
                with open(out, "rb") as g:
                    self.assertEqual(g.read(), raw[kind])
                self.assertEqual(f.index_files(kind), {"000.dat": b"index-" + kind.encode(), "005.dat": bytes(range(20))})
            self.assertEqual(seen[-1], 1.0)
            m, frames, n = f.thumbs()
            self.assertEqual((n, len(m)), (2, 12))
            self.assertEqual([bytes(x) for x in frames], [bytes([1]) * nt.FRAME, bytes([2]) * nt.FRAME])

    def test_without_thumbs_and_names_do_not_collide(self):
        p1 = make_set(self.tmp, self.dest, thumbs=0)[0]
        p2 = make_set(self.tmp, self.dest, thumbs=0)[0]
        self.assertEqual((os.path.basename(p1), os.path.basename(p2)), ("試験の番組.zip", "試験の番組 (2).zip"))
        with imp_set.open_set(p1) as f:
            self.assertIsNone(f.info.thumb)
            self.assertIsNone(f.thumbs())

    def test_safe_name(self):
        self.assertEqual(imp_set.safe_name('a/b\\c:d*e?f"g<h>i|j'), "a_b_c_d_e_f_g_h_i_j")
        self.assertEqual(imp_set.safe_name("  ..  "), "nasne-set")
        self.assertEqual(imp_set.safe_name("CON"), "_CON")
        self.assertEqual(imp_set.safe_name("あ" * 200), "あ" * 80)
        self.assertEqual(imp_set.safe_name("外字\ue0b0入り"), "外字_入り")

    def test_program_dict_roundtrip(self):
        st = imp_db.Station(0x7880, 0x7880, 0xDE00, 31, 3, "総合")
        p = imp_db.validate(imp_db.Program("名", "概要", [("見出し", "本文")], [("3", "f")], "局", 1800000000, False, st))
        self.assertEqual(imp_set.program_from_dict(json.loads(json.dumps(imp_set.program_to_dict(p)))), p)
        q = imp_db.validate(imp_db.Program("駅なし"))
        self.assertIsNone(imp_set.program_from_dict(imp_set.program_to_dict(q)).station)
        with self.assertRaises(imp_set.SetError):
            imp_set.program_from_dict({"title": "", "start": 5})                 # 番組名なし
        with self.assertRaises(imp_set.SetError):
            imp_set.program_from_dict({"title": "x", "start": "あした"})

    def test_rejects_broken_sets(self):
        good = make_set(self.tmp, self.dest)[0]
        bad = os.path.join(self.tmp, "bad.zip")
        cases = {
            "zip でない": lambda: self.write_text(bad, "zip ではない"),
            "manifest なし": lambda: self.rewrite(good, bad, drop={imp_set.MANIFEST}),
            "manifest が JSON でない": lambda: self.rewrite(good, bad, change={imp_set.MANIFEST: lambda d: "{ぶっ壊れ".encode()}),
            "別の形式": lambda: self.rewrite(good, bad, change=self.manifest(lambda m: m.update(format="他のもの"))),
            "新しすぎる版": lambda: self.rewrite(good, bad, change=self.manifest(lambda m: m.update(version=99))),
            "パケット数と TS の大きさが合わない": lambda: self.rewrite(good, bad, change=self.manifest(lambda m: m["dr"].update(packets=41))),
            "TS が無い": lambda: self.rewrite(good, bad, drop={"mobile/video.ts"}),
            "索引が無い": lambda: self.rewrite(good, bad, drop={"dr/index/005.dat"}),
            "索引の名前がパスをたどる": lambda: self.rewrite(good, bad, change=self.manifest(lambda m: m["dr"].update(index=["../../x"])),
                                                           add={"dr/index/../../x": b"x"}),
            "muxrate が範囲外": lambda: self.rewrite(good, bad, change=self.manifest(lambda m: m["dr"].update(mux=10 ** 12))),
            "サムネイルの画像が足りない": lambda: self.rewrite(good, bad, change={"thumb/frames.bin": lambda d: d[:-1]}),
            "元動画の長さが負": lambda: self.rewrite(good, bad, change=self.manifest(lambda m: m["source"].update(duration=-3))),
            "番組名が空": lambda: self.rewrite(good, bad, change=self.manifest(lambda m: m["program"].update(title=""))),
            "manifest が大きすぎる": lambda: self.rewrite(good, bad, change={imp_set.MANIFEST: lambda d: d + b" " * (imp_set.MAX_MANIFEST + 1)}),
        }
        for name, make in cases.items():
            with self.subTest(name):
                make()
                with self.assertRaises(imp_set.SetError):
                    imp_set.read_set(bad)
                if os.path.exists(bad):
                    os.remove(bad)
        with self.assertRaises(imp_set.SetError):
            imp_set.read_set(os.path.join(self.tmp, "無い.zip"))
        self.assertIsNotNone(imp_set.read_set(good))                              # 元のセットは無傷

    def test_corrupt_ts_is_detected_on_extract(self):
        path = make_set(self.tmp, self.dest, packets=(300, 10))[0]
        with zipfile.ZipFile(path) as z:
            zi = z.getinfo("dr/video.ts")
        with open(path, "rb") as f:
            f.seek(zi.header_offset + 26)
            nlen, xlen = struct.unpack("<HH", f.read(4))
        with open(path, "r+b") as f:
            f.seek(zi.header_offset + 30 + nlen + xlen + 1000)
            f.write(b"\x99")                                                      # TS の途中の 1 バイトを壊す
        self.assertEqual(imp_set.read_set(path).dr["packets"], 300)               # 読むだけなら気づかない (CRC は取り出すときに見る)
        with imp_set.open_set(path) as f:
            with self.assertRaises(imp_set.SetError):
                f.extract_ts("dr", os.path.join(self.tmp, "x.ts"))

    def test_abort_cancel_and_incomplete(self):
        ts = os.path.join(self.tmp, "t.ts")
        with open(ts, "wb") as f:
            f.write(fake_ts(30000))
        w = imp_set.SetWriter(self.dest, "途中でやめる")
        self.assertEqual(os.listdir(self.dest), ["途中でやめる.zip.part"])
        w.add_quality("dr", ts, 12_000_000, {"000.dat": b"x"})
        with self.assertRaises(imp_set.Cancelled):
            w.add_quality("mobile", ts, 2_400_000, {"000.dat": b"x"}, cancel=lambda: True)
        w.abort()
        w.abort()                                                                 # 何度呼んでもよい
        self.assertEqual(os.listdir(self.dest), [])
        w = imp_set.SetWriter(self.dest, "足りない")
        w.add_quality("dr", ts, 12_000_000, {"000.dat": b"x"})
        with self.assertRaises(imp_set.SetError):                                 # モバイル画質が無いまま閉じられない
            w.close(imp_db.Program("足りない"), imp_media.SourceInfo("x", 5, 2, 2, (1, 1), True, 0, ""))
        w.abort()
        self.assertEqual(os.listdir(self.dest), [])

    def test_writer_rejects_bad_input(self):
        ts = os.path.join(self.tmp, "t.ts")
        with open(ts, "wb") as f:
            f.write(b"\x47" * 189)
        w = imp_set.SetWriter(self.dest, "x")
        with self.assertRaises(imp_set.SetError):
            w.add_quality("dr", ts, 12_000_000, {"000.dat": b"x"})                 # 188 の倍数でない
        with open(ts, "wb") as f:
            f.write(b"\x47" * 188)
        with self.assertRaises(imp_set.SetError):
            w.add_quality("dr", ts, 12_000_000, {"../evil": b"x"})                 # 索引の名前が不正
        with self.assertRaises(imp_set.SetError):
            w.add_thumbs(b"\0" * 8, [bytes(nt.FRAME)], 2)                         # 個数と合わない
        w.abort()

    def test_unwritable_destination(self):
        blocker = os.path.join(self.tmp, "ファイル")
        open(blocker, "w").close()
        with self.assertRaises(imp_set.SetError):
            imp_set.SetWriter(os.path.join(blocker, "下"), "x")                    # フォルダを作れない


@unittest.skipUnless(HAVE_FFMPEG and MOD is not None, "ffmpeg か SonyNasne-debian が無い")
class TestSetEndToEnd(unittest.TestCase):
    """実際に変換して、セットの保存と取り込みを通しで確かめる。変換は 1 回で、結果を各テストで使い回す。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="imp-set-")
        cls.sets = os.path.join(cls.tmp, "sets")
        cls.clip = os.path.join(cls.tmp, "c.mp4")
        make_clip(cls.clip, 4)
        cls.station = TestStation.E
        # 変換して送りながら保存する (A)
        cls.root_a = make_hdd(os.path.join(cls.tmp, "hddA"))
        cls.log_a = []
        cls.res_a = imp_run.run(imp_target.LocalTarget(cls.root_a), [cls.video_job()], cls.opts(save_dir=cls.sets), log=cls.log_a.append)
        cls.zip = cls.res_a[0]["set_path"]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    @classmethod
    def opts(cls, **kw):
        return imp_run.Options(dtcp_id=FAKE_ID, work_dir=cls.tmp, backup_dir=os.path.join(cls.tmp, "bk"), **kw)

    @classmethod
    def video_job(cls, title="セットの通し試験"):
        info = imp_media.probe(cls.clip)
        return imp_run.Job(cls.clip, imp_db.Program(title=title, short="概要", details=[("番組内容", "詳細"), ("出演者", "誰か")],
                                                    genres=[("7", "f")], channel=cls.station.name, start=imp_db.parse_start("2026-12-29 20:00"),
                                                    wide=info.wide, station=cls.station), info)

    def hdd(self, name):
        root = make_hdd(os.path.join(self.tmp, name))
        self.addCleanup(shutil.rmtree, root, True)
        return root, imp_target.LocalTarget(root)

    def dir_of(self, root, *parts):
        return os.path.join(root, imp_target.ROOT_DIR, "00", *parts)

    def test_saved_while_sending(self):
        self.assertEqual([r["rec_path"] for r in self.res_a], ["00/00"])
        self.assertEqual(os.listdir(self.sets), ["セットの通し試験.zip"])
        self.assertEqual([d for d in os.listdir(self.tmp) if d.startswith("nasne-import-")], [])        # 作業フォルダは消える
        self.assertTrue(any("セットを保存しました" in x for x in self.log_a))
        self.assertEqual([x[1] for x in imp_db.BucketDb.load(imp_target.LocalTarget(self.root_a), MOD).listing()], ["セットの通し試験"])

    def test_set_content(self):
        s = imp_set.read_set(self.zip)
        self.assertEqual(s.program.title, "セットの通し試験")
        self.assertEqual(s.program.station, self.station)
        self.assertEqual((s.dr["mux"], s.mobile["mux"]), (12_000_000, imp_media.MUX_MOBILE))
        self.assertGreaterEqual(s.thumb["count"], 1)
        with imp_set.open_set(self.zip) as f:
            for kind, video in (("dr", "mpeg2video,1440,1080"), ("mobile", "h264,720,480")):
                out = os.path.join(self.tmp, f"c_{kind}.ts")
                f.extract_ts(kind, out)
                r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "csv=p=0", out],
                                   capture_output=True, text=True)
                self.assertTrue(any(x.startswith(video) for x in r.stdout.split()), r.stdout)
                self.assertTrue(any(x.startswith("aac") for x in r.stdout.split()), r.stdout)
                self.assertEqual(TestEndToEnd.ts_ids(out), (0x7881, 0xDE08, 0xDE08))               # 局の指定が TS に入っている
                with open(out, "rb") as g:                                                       # 暗号化されていない (同期バイトが並ぶ)
                    d = g.read(188 * 50)
                self.assertTrue(all(d[i] == 0x47 for i in range(0, len(d), 188)))

    def test_import_matches_direct_registration(self):
        """セットから取り込んだ録画は、変換して直接登録した録画と、本体・索引・サムネイル・DB のエントリまで同じ。"""
        root_b, tb = self.hdd("hddB")
        imp_run.run(tb, [imp_run.Job.from_set(self.zip)], self.opts(), log=lambda s: None)
        for sub in ("0001", "0004", "0000"):
            self.assertEqual(tree_hash(self.dir_of(self.root_a, "00", sub)), tree_hash(self.dir_of(root_b, "00", sub)), sub)
        a = imp_db.BucketDb.load(imp_target.LocalTarget(self.root_a), MOD).entries()[0]
        b = imp_db.BucketDb.load(tb, MOD).entries()[0]
        self.assertEqual(ET.tostring(a), ET.tostring(b))
        # 復号した DR は、セットの TS と一致する
        out = os.path.join(self.tmp, "dec_b.ts")
        with open(out, "wb") as o:
            dd.decrypt_file(os.path.join(self.dir_of(root_b, "00", "0001", "0000", "000.dat")), o, dd.base_key(FAKE_ID), fb=None, strip_ts=True)
        ref = os.path.join(self.tmp, "ref_dr.ts")
        with imp_set.open_set(self.zip) as f:
            f.extract_ts("dr", ref)
        with open(out, "rb") as x, open(ref, "rb") as y:
            self.assertEqual(x.read(), y.read())

    def test_import_to_other_unit_uses_its_id(self):
        """暗号化は取り込む側の個体 ID で行う (セットは個体に依らない)。"""
        other = bytes.fromhex("a1b2c3d4e5")
        root_c, tc = self.hdd("hddC")
        o = self.opts()
        o.dtcp_id = other
        imp_run.run(tc, [imp_run.Job.from_set(self.zip)], o, log=lambda s: None)
        path = self.dir_of(root_c, "00", "0001", "0000", "000.dat")
        same = os.path.join(self.tmp, "same.ts")
        with open(same, "wb") as w:
            dd.decrypt_file(path, w, dd.base_key(other), fb=None, strip_ts=True)
        with open(same, "rb") as f:
            self.assertEqual(f.read(1), b"\x47")
        self.assertNotEqual(tree_hash(self.dir_of(self.root_a, "00", "0001")), tree_hash(self.dir_of(root_c, "00", "0001")))

    def test_edit_program_before_import(self):
        root_d, td = self.hdd("hddD")
        j = imp_run.Job.from_set(self.zip)
        j.program.title, j.program.short, j.program.genres = "取り込み時に直した名前", "直した概要", [("3", "f")]
        j.program.station, j.program.channel = None, "PC取り込み"
        imp_run.run(td, [j], self.opts(), log=lambda s: None)
        e = imp_db.BucketDb.load(td, MOD).entries()[0]
        self.assertEqual(e.findtext("evt_inf_tbl/evt_inf/evt_name"), "取り込み時に直した名前")
        self.assertEqual(e.findtext("evt_inf_tbl/evt_inf/evt_desc_short"), "直した概要")
        self.assertEqual((e.findtext("nw_id"), e.findtext("svc_id"), e.findtext("ch_name")), ("7880", "de00", "PC取り込み"))
        self.assertEqual(tree_hash(self.dir_of(self.root_a, "00", "0004")), tree_hash(self.dir_of(root_d, "00", "0004")))   # 映像は同じ

    def test_import_without_thumbnail_key(self):
        root_e, te = self.hdd("hddE")
        os.environ.pop("NASNE_THUMB_KEY")
        saved = imp_run.nt.DART_REL
        imp_run.nt.DART_REL = os.path.join(self.tmp, "none.dart")
        try:
            logs = []
            imp_run.run(te, [imp_run.Job.from_set(self.zip)], self.opts(), log=logs.append)
        finally:
            imp_run.nt.DART_REL = saved
            os.environ["NASNE_THUMB_KEY"] = FAKE_KEY
        self.assertEqual(imp_db.BucketDb.load(te, MOD).entries()[0].findtext("thumb_size"), "0")
        self.assertFalse(os.path.exists(self.dir_of(root_e, "00", "0000")))
        self.assertTrue(any("鍵が無い" in x for x in logs))

    def test_set_only_needs_no_target(self):
        sets2 = os.path.join(self.tmp, "sets2")
        logs, prog, texts = [], [], []
        res = imp_run.run(None, [self.video_job("送らない保存")], self.opts(save_dir=sets2, send=False), log=logs.append,
                          progress=lambda f, t: (prog.append(f), texts.append(t)))
        self.assertEqual([(r["rec_path"], r["cont_id"], r["api_id"]) for r in res], [(None, None, None)])
        self.assertEqual(os.listdir(sets2), ["送らない保存.zip"])
        s = imp_set.read_set(res[0]["set_path"])
        self.assertEqual((s.program.title, s.dr["mux"]), ("送らない保存", 12_000_000))
        self.assertEqual(res[0]["dr_size"], s.dr["packets"] * 192)
        self.assertEqual(prog, sorted(prog))                                       # 進み具合が戻らない
        self.assertEqual(prog[-1], 1.0)
        first_save = next(f for f, t in zip(prog, texts) if "セットを保存" in t)
        self.assertLess(first_save, 0.8)                                            # DR の保存で終わりの方まで跳ばない (まだモバイルの変換がある)
        self.assertFalse(any("DB" in x for x in logs))                              # DB にも nasne にも触れない
        self.assertEqual([d for d in os.listdir(self.tmp) if d.startswith("nasne-import-")], [])
        # 作った zip は、そのまま別の HDD に取り込める
        root_f, tf = self.hdd("hddF")
        imp_run.run(tf, [imp_run.Job.from_set(res[0]["set_path"])], self.opts(), log=lambda s: None)
        self.assertEqual([x[1] for x in imp_db.BucketDb.load(tf, MOD).listing()], ["送らない保存"])

    def test_set_only_skips_sets_and_needs_something_to_save(self):
        sets3 = os.path.join(self.tmp, "sets3")
        with self.assertRaises(imp_run.RunError):                                   # セットだけ → 保存するものがない
            imp_run.run(None, [imp_run.Job.from_set(self.zip)], self.opts(save_dir=sets3, send=False), log=lambda s: None)
        self.assertEqual(os.listdir(sets3) if os.path.isdir(sets3) else [], [])
        for kw in (dict(send=False), dict(save_dir=sets3, send=True)):
            with self.assertRaises(imp_run.RunError):                               # 保存先なし / 送り先なし
                imp_run.run(None, [self.video_job()], self.opts(**kw), log=lambda s: None)

    def test_failed_import_leaves_target_untouched(self):
        root_g, _ = self.hdd("hddG")
        before = tree_hash(root_g)

        class BadMd5(imp_target.LocalTarget):
            def md5s(self, rels, cancel=None):
                return {r: "0" * 32 for r in rels}

        with self.assertRaises(imp_run.RunError):
            imp_run.run(BadMd5(root_g), [imp_run.Job.from_set(self.zip)], self.opts(), log=lambda s: None)
        self.assertEqual(tree_hash(root_g), before)
        self.assertEqual([d for d in os.listdir(self.tmp) if d.startswith("nasne-import-")], [])

    def test_corrupt_set_is_refused_without_touching_target(self):
        bad = os.path.join(self.tmp, "壊れ.zip")
        shutil.copy(self.zip, bad)
        self.addCleanup(os.remove, bad)
        with zipfile.ZipFile(bad) as z:
            zi = z.getinfo("dr/video.ts")
        with open(bad, "rb") as f:
            f.seek(zi.header_offset + 26)
            nlen, xlen = struct.unpack("<HH", f.read(4))
        with open(bad, "r+b") as f:
            f.seek(zi.header_offset + 30 + nlen + xlen + 5000)
            f.write(b"\x00\x00\x00\x00")
        root_h, th = self.hdd("hddH")
        before = tree_hash(root_h)
        with self.assertRaises(imp_run.RunError) as cm:
            imp_run.run(th, [imp_run.Job.from_set(bad)], self.opts(), log=lambda s: None)
        self.assertIn("壊れて", str(cm.exception))
        self.assertEqual(tree_hash(root_h), before)

    def test_failed_save_leaves_no_zip_but_keeps_finished_ones(self):
        sets4 = os.path.join(self.tmp, "sets4")
        orig = imp_set.SetWriter.add_quality

        def broken(self_, kind, *a, **k):
            if kind == "mobile" and self_.path.endswith("二本目.zip"):
                raise imp_set.SetError("セットを書けません: No space left on device")
            return orig(self_, kind, *a, **k)

        imp_set.SetWriter.add_quality = broken
        self.addCleanup(setattr, imp_set.SetWriter, "add_quality", orig)
        logs = []
        with self.assertRaises(imp_run.RunError) as cm:
            imp_run.run(None, [self.video_job("一本目"), self.video_job("二本目")], self.opts(save_dir=sets4, send=False), log=logs.append)
        self.assertIn("No space left", str(cm.exception))
        self.assertEqual(os.listdir(sets4), ["一本目.zip"])                         # 書きかけは消え、終わった 1 本は残る
        self.assertIsNotNone(imp_set.read_set(os.path.join(sets4, "一本目.zip")))
        self.assertTrue(any("保存済みのセットは残してあります" in x for x in logs))

    def test_failed_save_while_sending_leaves_target_untouched(self):
        """送りつつ保存で、保存が失敗したら、送り先には何も残さず、書きかけの zip も残さない。"""
        root_j, tj = self.hdd("hddJ")
        before = tree_hash(root_j)
        sets6 = os.path.join(self.tmp, "sets6")
        orig = imp_set.SetWriter.add_quality

        def broken(self_, kind, *a, **k):
            if kind == "mobile":
                raise imp_set.SetError("セットを書けません: No space left on device")
            return orig(self_, kind, *a, **k)

        imp_set.SetWriter.add_quality = broken
        self.addCleanup(setattr, imp_set.SetWriter, "add_quality", orig)
        with self.assertRaises(imp_run.RunError):
            imp_run.run(tj, [self.video_job("保存で失敗")], self.opts(save_dir=sets6), log=lambda s: None)
        self.assertEqual(tree_hash(root_j), before)
        self.assertEqual(os.listdir(sets6), [])
        self.assertEqual([d for d in os.listdir(self.tmp) if d.startswith("nasne-import-")], [])

    def test_cancel_while_saving(self):
        sets5 = os.path.join(self.tmp, "sets5")
        flag = []
        with self.assertRaises(imp_run.Cancelled):
            imp_run.run(None, [self.video_job("中止する")], self.opts(save_dir=sets5, send=False), log=lambda s: None,
                        progress=lambda f, t: flag.append(1) if "セットを保存" in t else None, cancel=lambda: bool(flag))
        self.assertEqual(os.listdir(sets5), [])
        self.assertEqual([d for d in os.listdir(self.tmp) if d.startswith("nasne-import-")], [])

    def test_mixed_video_and_set(self):
        root_i, ti = self.hdd("hddI")
        logs, prog = [], []
        res = imp_run.run(ti, [imp_run.Job.from_set(self.zip), self.video_job("動画も一緒")], self.opts(), log=logs.append,
                          progress=lambda f, t: prog.append(f))
        self.assertEqual([r["rec_path"] for r in res], ["00/00", "00/01"])
        self.assertEqual([r["set_path"] for r in res], [None, None])
        self.assertEqual([x[1] for x in imp_db.BucketDb.load(ti, MOD).listing()], ["セットの通し試験", "動画も一緒"])
        self.assertEqual(prog, sorted(prog))


if __name__ == "__main__":
    unittest.main(verbosity=2)
