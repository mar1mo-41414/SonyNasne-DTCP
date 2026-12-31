# recording-import

動画ファイルを、公式 FW の nasne の**録画として登録**する GUI (と、同じことをするコマンド)。
登録した録画は、公式アプリ・HBe の録画一覧に並び、DR 画質・モバイル画質のどちらでも再生できる。
タイトル設定画面で、番組名・番組概要・番組詳細・ジャンル・チャンネル名・放送日時を入れられる。

登録先は次のどちらか。

- **sshd を入れた nasne** (公式 FW に dropbear などの sshd を入れたもの)。ssh で読み書きし、DB の反映に本体を再起動する (約 30 秒)。
- **PC にマウントした nasne の内蔵 HDD** (データ区画 = XFS)。直接書き込む。再起動は不要で、HDD を本体に戻せば反映される。XFS は root の所有なので、**管理者権限で実行する** (コマンドラインなら `sudo python3 tools/recording-import/imp_run.py --hdd …`、GUI なら `sudo python3 tools/recording-import/import_gui.py`)。読み取り専用でマウントしたままでは書けない。

仕組みと検証は [docs/62](../../docs/62_arbitrary_video_recording_import.md) (§11 登録、§12 索引、§13 音声、§14 サムネイル、§15 このアプリ)。

## 必要なもの

- Python 3.10 以上 (Tkinter 付き)、`cryptography` (`python -m pip install cryptography`)
- `ffmpeg` / `ffprobe` (libx264・mpeg2video・aac が使えるもの)
- 姉妹リポジトリ **SonyNasne-debian** の `scripts/` (録画 DB の入れ物の形式を扱う。固定鍵を含むため、このリポジトリには入れていない)。
  `../SonyNasne-debian/scripts` に置くか、環境変数 `NASNE_SCRIPTS` / GUI の「姉妹リポジトリ」欄で場所を指定する。
- ssh で登録するときは OpenSSH のクライアント (`ssh`)。鍵認証で入れること (パスワード認証は使えない)。
- サムネイルを付けるには、公式アプリ共通の AES 鍵 (TorneMobileHomeBrew の `thumbnail.dart`) が要る。隣のディレクトリに
  `TorneMobileHomeBrew/` があれば自動で読む。環境変数 `NASNE_THUMB_KEY` (16 進 32 桁)、`NASNE_THUMB_KEY_FILE`、GUI の「サムネイルの鍵」欄でも指定できる。
  無ければサムネイル無しで登録する (再生には影響せず、一覧にサムネイルが出ないだけ)。**鍵はこのリポジトリに含めていない。**

## 使い方 (GUI)

```bash
python3 -m venv .venv && source .venv/bin/activate && python -m pip install cryptography
python tools/recording-import/import_gui.py
```

1. **登録先**を選ぶ。ssh ならアドレス (必要なら鍵)、内蔵 HDD なら「データ区画」(直下に `00000015/` があるマウント先。「自動検出」は `/media/<ユーザー>/` などの自動マウント先と、マウント中のディスクから探す。`sudo` で起動しても、起動した人の分が見つかる) と、機器 ID の出どころ (sys1 の場所。HDD を挿しただけなら通常は自動で見つかる。無ければ DTCP ID を直接入力)。「接続確認」で、登録済みの録画の一覧と空き容量が出る。
2. **動画を追加**する (複数可)。追加するとタイトル設定画面が開く。
3. **タイトル設定**: 番組名、番組概要、番組詳細 (見出しと本文の組を最大 8)、ジャンル (最大 3)、放送局 (本体のチャンネル一覧から選ぶ。torne の一覧に出るロゴとチャンネル番号が変わる。「接続確認」のあとに選べる)、チャンネル名 (一覧の放送局名)、放送日時 (日本時間。初期値はファイルの更新日時)、画面の縦横比。「放送局・チャンネル名・ジャンルを全動画に適用」もある。動画の一覧をダブルクリックで開き直せる。
4. **登録を開始**。変換 → 暗号化 → 送信 → MD5 照合 → DB 書き込み (→ ssh のときは再起動) の順に進み、進み具合とログが出る。「中止」で止められる (DB を書く前に止めれば、送りかけのファイルは消える)。

## 使い方 (コマンドライン)

```bash
python tools/recording-import/imp_run.py --ssh 192.168.x.x --check                  # 接続・DB・機器 ID の確認だけ
python tools/recording-import/imp_run.py --ssh 192.168.x.x --title "番組名" --desc "番組概要" \
    --detail "出演者=誰か" --genre 7:f --start "2026-12-29 20:00" 動画.mp4
python tools/recording-import/imp_run.py --hdd /mnt/nasne-data --dtcp-id 0123456789 動画.mp4   # マウントした HDD
python tools/recording-import/imp_run.py --ssh 192.168.x.x --list-stations           # 選べる放送局の一覧
python tools/recording-import/imp_run.py --ssh 192.168.x.x --station 21 動画.mp4      # チャンネル番号で放送局を指定
```

`--station` を省略すると、放送局は 031 (NHK 総合) で登録する。
`--genre` は ARIB の大分類 (16 進 1 桁。`3`=ドラマ、`4`=音楽、`7`=アニメ／特撮 など)。`--no-restart` で ssh のときも再起動しない (DB は次の起動で反映される)。

## 何をするか

動画ごとに、実機の公式 FW・公式アプリで再生・音声・シークまで確かめた形を作る ([docs/62 §2・§11・§13](../../docs/62_arbitrary_video_recording_import.md))。

| 画質 | 映像 | 音声 | 多重化 |
|---|---|---|---|
| DR | MPEG-2 Main 1440x1080 (インターレース、29.97fps、GOP 15)。元の縦横比は黒帯で保つ | AAC LC 48kHz ステレオ 256kbps | CBR 12 Mbps |
| モバイル | H.264 Main 3.0 720x480 (29.97fps、GOP 45) | AAC LC 160kbps | CBR 2.4 Mbps |

- 音声の無い動画には、無音の音声を付ける。
- PMT を実録画と同じ構成に差し替え、AAC の ADTS ヘッダの ID ビットを 1 にする (公式アプリで音を出すのに必須。`ts_stream.py`)。
- 192 バイトのパケット (4 バイトのタイムスタンプ + TS) にして、本体の DTCP 機器 ID から導いた鍵で AES-128-CBC 暗号化する。
- 時刻シークのための索引 (`nasne_index.py`)、サムネイル (`nasne_thumb.py`)、`ffffffff.dat`、録画 DB のエントリを作る。
- 録画 DB は 2 面あり、世代の大きい方が最新。**古い面に、世代 +1 で、DB 本体 → 世代ファイルの順に書く。** 書く前に世代が変わっていないか再確認する (公式 FW は再生などで DB を書き換える)。変わっていれば読み直して足す。

## 所要時間の目安

26 分の動画 (1080p) を ssh で登録して**約 28 分**、3 時間 (2 時間 56 分) の動画で**約 3 時間 27 分**だった (変換・暗号化などの準備が約 14 分、nasne への転送が約 9 分 (約 5 MiB/s)、残りが照合・DB・再起動)。内蔵 HDD を直接書く場合は転送が無い。変換の速さは PC による。ログの各行の先頭に開始からの経過時間が付き、最後に開始・終了時刻、合計、段階ごとの内訳が出る。

## 安全のために

- 登録の前に、DB の 4 ファイルを `data/backup/<日時>/` に控える。
- DB を書く前に失敗・中止したら、この実行で作ったフォルダは消す。
- DB は、読み直して書き直しても元とバイト一致する形式だけを扱う (対応外の FW を壊さないため)。DB の容量 (51200 バイト) に収まるかは、変換を始める前に確かめる。
- nasne の録画中は ssh での再起動を断る。録画予約の時間帯・ダビング中も避けること。
- DTCP 機器 ID は保存せず、ログにも出さない。サムネイルの鍵も保存しない。GUI の設定 (`data/gui_settings.json`) には ID を書かない。
- ssh のホスト鍵は、このツール専用の `data/known_hosts` に初回接続で記録する (利用者の `~/.ssh/known_hosts` は触らない)。
- `data/` はコミットしない (`.gitignore`)。

## 制限

- 本体は約 2GiB ごとに `000.dat`・`001.dat`… に分けて書く。長さの制限はほぼ無く、3 時間の動画 (DR の本体が約 15GiB、8 ファイル) も実機で登録・取得できた。実際の上限は、nasne の HDD の空きと、作業フォルダの空き (動画の長さの数倍)。
- 章 (チャプター) は付けない。
- 録画 DB は先頭バケット (`00`) だけを扱う。
- 公式 FW (v2.60) の機体で確認している。ほかの版は未確認 (DB の形式が違えば、読み込みの段階で止まる)。
- 放送局は、地上波のものだけ選べる (BS・CS は未対応)。選べる局は、本体のチャンネル一覧 (ssh のとき) と録画 DB の既存の録画から作る。取り込んだ録画の番組表の情報は、本体が録画したものと違い、番組情報のうち放送局の種別 (`bc_type`) などは固定の値になる。

## テスト

```bash
cd tools/recording-import && python test_import.py        # ffmpeg と姉妹リポジトリが要る。実機・実 HDD・本物の ID は使わない
```

合成した DB と乱数の ID・鍵で擬似 HDD (一時フォルダ) を作り、変換 → 登録 → 復号 → DB の確認までを通す。DB の書き込み失敗・中止・途中の DB 更新・長すぎる動画の扱いも確かめる。

## ファイル

| ファイル | 役割 |
|---|---|
| `import_gui.py` | GUI (Tkinter)。タイトル設定画面 |
| `imp_run.py` | 進行役 + コマンドライン |
| `imp_media.py` | 動画の調査、ffmpeg での変換、本体の暗号化 |
| `imp_db.py` | 録画 DB の読み書き、録画 1 件 (`cont_inf`) の組み立て、番組情報の検査 |
| `imp_target.py` | 登録先 (ssh の nasne / マウントした HDD) |
| `../recording-index/` | 索引 (`nasne_index.py`)、サムネイル (`nasne_thumb.py`)、TS の下ごしらえ (`ts_stream.py`、`fix_ts.py`、`mimic_ts.py`) |
| `../dat-decrypt/` | 本体の鍵の導出 (`nasne_dat_decrypt.py`)、`00110022.dlm` からの機器 ID (`dtcp_id_from_dlm.py`) |
