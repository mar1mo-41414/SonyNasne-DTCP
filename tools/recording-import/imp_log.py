"""実行ログをファイルに残す。data/logs/import-日時.log。新しい方から KEEP 個だけ残す。"""
import datetime
import glob
import os
import threading

import imp_target

LOG_DIR = os.path.join(imp_target.DATA_DIR, "logs")
KEEP = 5


class LogFile:
    """最初の 1 行を書くときにファイルを作る (何もしなかった起動で、古いログを押し出さない)。
    ログが書けなくても取り込みは止めない。"""

    def __init__(self, log_dir=None, keep=KEEP):
        self.log_dir, self.keep = log_dir or LOG_DIR, keep
        self.path, self._failed, self._lock = None, False, threading.Lock()

    def _open(self):
        os.makedirs(self.log_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.path = os.path.join(self.log_dir, f"import-{stamp}.log")
        open(self.path, "a", encoding="utf-8").close()
        for old in sorted(glob.glob(os.path.join(glob.escape(self.log_dir), "import-*.log")))[:-self.keep]:
            os.remove(old)
        imp_target.give_to_invoker(self.log_dir)          # sudo で動かしたとき、起動した本人のものにする

    def write(self, line):
        with self._lock:
            if self._failed:
                return
            try:
                new = self.path is None
                if new:
                    self._open()
                with open(self.path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
                if new:
                    imp_target.give_to_invoker(self.log_dir)
            except OSError:
                self._failed = True
