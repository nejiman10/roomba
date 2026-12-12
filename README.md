# roomba-raw

ルンバ（Roomba Combo j7 / 型番 RCA-Y1 など）のローカルMQTTから生データを読むツールです。
ロボットへは何も送信しない（読み取り専用）ので、設定や動作を変えることはありません。
Android の Termux で動かすことを想定しています。

## 仕組み

i/j シリーズのルンバは、自宅Wi-Fi上で MQTT（TLS, ポート8883）を待ち受けています。
ユーザー名は BLID（ロボットID）、パスワードはロボットから一度だけ取り出せるローカルパスワードです。
接続すると `$aws/things/<BLID>/shadow/update` に状態の差分JSONが流れてきます。

## Termux でのセットアップ

```sh
pkg update && pkg install python git
pip install paho-mqtt
git clone https://github.com/nejiman10/roomba && cd roomba
```

スマホはロボットと同じWi-Fiにつないでおいてください。

### 1. ロボットを探す

```sh
python roomba_raw.py discover
```

IP と BLID が `~/.config/roomba-raw/config.json` に保存されます。
見つからない場合はルーターの管理画面などでIPを調べ、`--ip 192.168.x.x` を付けて実行してください。

### 2. ローカルパスワードを取る（初回のみ）

1. ロボットをドックに載せた状態にする
2. **HOME ボタンを約2秒長押し**し、音が鳴ったら離す
3. すぐに次を実行して Enter

```sh
python roomba_raw.py password
```

`password only available from the iRobot cloud` と出た場合（Combo j7 はこちらのことが多い）は、
iRobot アプリのアカウントでログインして取得します。

```sh
python roomba_raw.py cloud-password
# iRobot account email / password を聞かれます
```

[dorita980](https://github.com/koalazak/dorita980) の get-roomba-password-cloud と同じ手順で、
クラウドにログインして BLID とローカルパスワードを受け取り、config.json に保存します。
アカウントのパスワードは保存しません。ログインできるのはこの1回だけで、以降の記録はローカル通信のみです。

#### クラウドのミッション履歴を読む（読み取り専用）

```sh
python roomba_raw.py cloud-history -o logs/cloud.json
```

同じ方法でログインし、iRobot クラウドの `missionhistory`（アプリの履歴の元データ）と `parts`（消耗品カウンタ）を
そのまま JSON に保存します。最後に、パッド・ポンプ・エラー関係に見えるフィールド名と値を一覧表示します。
署名方式（AWS SigV4）とエンドポイントは [roombapy-prime](https://pypi.org/project/roombapy-prime/) の Classic 用実装と同じです。
`pad_actuator_report` などのメーカー向け診断データは、このAPIには含まれていない可能性が高いです。
保存した JSON にはロボットの BLID が入るので、公開しないでください。

保存したファイルから、ミッションごとのタイムラインイベント（`wetOut`・`error`・`pause`）を表示するには（ログイン不要）:

```sh
python roomba_raw.py cloud-events logs/cloud.json --keys
python roomba_raw.py cloud-events logs/cloud.json --type ''   # 全イベント
```

### 3. 水拭き関連の値をライブで見る

```sh
python roomba_raw.py watch          # 変化した値だけ表示
python roomba_raw.py watch --pose   # 座標も表示
python roomba_raw.py watch --all    # 届いたメッセージを全部表示
```

### 4. 掃除1回ぶんを記録してレポートにする

```sh
termux-wake-lock                     # 画面オフでも止まらないように
python roomba_raw.py record -o logs/2026-12-12.jsonl
# アプリから水拭き掃除を開始し、終わったら Ctrl+C
python roomba_raw.py report logs/2026-12-12.jsonl
termux-open logs/2026-12-12.html     # ブラウザで開く
```

ターミナルだけで素早く確認するなら:

```sh
python roomba_raw.py diag logs/2026-12-12.jsonl
```

### 「水拭き中と表示されるのに濡れていない」の確認方法

`diag` とレポート冒頭の「水拭き診断」で、掃除中（`phase=run`）について次を判定します。

- `operatingMode` に水拭きビット(4)が立っているか … ロボット自身が水拭きしているつもりか
- `detectedPad` … パッドを認識しているか（`invalid` 等ならパッド未検知）
- `padWetness` … 水量設定が届いているか
- `tankLvl` が掃除中に減っているか … **実際に水が出たかの物理的な証拠**
- `mopReady` … タンク・フタの状態

ロボットは水拭きモードなのにタンクが減らない → ポンプ/ノズル詰まりなどハード寄り、
そもそも水拭きモードになっていない → アプリ表示と実際の指令のずれ、と切り分けられます。
`tankLvl` の分解能は粗い可能性があるので、掃除前後にタンクの水を計量して照合すると確実です。

### 「モップを下ろさなかった理由」の手がかり

`diag` とレポートの2つ目の表で、次を確認します。

| 見るもの | 意味 |
|---|---|
| `cleanMissionStatus.error` = 1011 / `notReady` = 271 | **カーペット検知の異常**。アプリ文言では「カーペットを拭かないよう吸引のみに切り替わることがある。再起動でリセット」 |
| error 1007 / 1008 | モップアームの不具合・引っかかり |
| error 35, notReady 34/35, error 73 | パッドを認識できない / パッド種別が変わった |
| error 37, notReady 31 | タンクの水が少ない |
| error 45, notReady 32 | フタが開いている |
| error 52 | パッドが汚れすぎ |
| error 1013-1015, notReady 72-74 | 水漏れ / 水位センサー異常 |
| `lastCommand` の `operatingMode`（部屋ごとの `params` も） | アプリが実際に送った指令。4のビットが無ければ最初から吸引のみの指令 |
| 掃除中の `operatingMode` の変化 | 6→2 のように変われば、途中で水拭きをやめた時刻が分かる |

コードの文言は iRobot (Classic) アプリ内の文字列を
[roombapy-prime](https://pypi.org/project/roombapy-prime/) が抽出したものを訳しています。
地図上のカーペット領域や「吸引のみ」の部屋設定はクラウド側の地図データにあり、
ローカルMQTTには出ないことがあります。その場合「理由が見当たらない」と表示されます。

テスト用の偽ロボットは `python tests/fake_robot.py c.pem k.pem 18883 carpet` で
カーペット検知異常のシナリオを再生します。

レポートには、水拭き関連フィールドの変化タイムライン、最終状態、走行軌跡（`pose` が届く場合）、
受信した全フィールドが入ります。

## 本体ブラックボックス（`bbpause` など）

ロボットは数分おきの全状態送信の中に、本体の累積カウンタを含めています。

- `bbpause.pauses`: 直近10回の一時停止理由（新しい順。先頭に追加され、末尾が押し出される）。1008 = モップアームのアクチュエーター停止
- `bbrun` / `bbmssn` / `bbrstinfo` / `bbchg` / `bbswitch`: 各種累積カウンタ（ミッション終了時に更新されるものが多い）

```sh
python roomba_raw.py snapshot -o logs/before.json   # 清掃前の全状態
# 清掃（record か send -o で記録）
python roomba_raw.py snapshot -o logs/after.json    # 帰還後の全状態
python roomba_raw.py diag logs/xxx.jsonl            # 記録中の変化（「本体ブラックボックスの変化」）
```

`diag` はリングバッファの押し出しを考慮して、新しく追加されたコードを表示します。
時刻は「変化を受信した時刻」で、実際に起きた時刻とは限りません。

## 水拭きのみで動かす（`send`）

このコマンドだけはロボットに指令を送ります（送信前に確認が出ます）。

```sh
# 前回アプリで開始したジョブと同じ地図・部屋で、モードだけ「水拭きのみ(4)」にして開始
python roomba_raw.py send start --from-log logs/前回の記録.jsonl -o logs/moponly.jsonl
python roomba_raw.py send start --mode 4 --wetness 3     # 水量多め
python roomba_raw.py send pause / resume / dock          # 一時停止・再開・帰還
```

- 地図ID・部屋IDは、アプリで開始したジョブの `lastCommand` から取ります。`record` / `watch` 中に見つけたものは config.json の `last_start` に覚えておくので、2回目以降は `--from-log` なしで使えます
- 送信後は `watch` と同じ表示になり、`-o` を付ければ同時に記録します。Ctrl+C でツールを止めても掃除は続きます
- `operatingMode: 4`（水拭きのみ）は、ロボットの機能表 `cap.oMode`（78 = 2+4+8+64）に含まれていますが、iRobotアプリから送られるのを確認した値ではありません。受け付けられない場合もあります

## 見ておくと良いフィールド

| フィールド | 意味（コミュニティでの解釈） |
|---|---|
| `detectedPad` | 装着を検知したパッド（`reusable`, `invalid`=パッドなし など） |
| `padWetness` | 水量設定。1=少なめ〜3=多め（`reusable` / `disposable` 別） |
| `rankOverlap` | 重なり幅（丁寧さ）。25 / 67 / 85 など |
| `tankLvl`, `tankPresent`, `lidOpen`, `mopReady` | タンク残量・有無・フタ・準備状態 |
| `cleanMissionStatus.phase` | `run`=掃除中, `hmMidMsn`=途中帰還, `hmPostMsn`=終了帰還, `stuck` など |
| `cleanMissionStatus.operatingMode` | ビットフラグ。2=吸引, 4=水拭き, 6=両方 |
| `lastCommand` | 掃除開始時にアプリが送ったパラメータ（水量・部屋など） |

意味はどれも公式ドキュメントではなく、[roombapy](https://github.com/pschmitt/roombapy) や
[ha_roomba_plus](https://github.com/johnnyh1975/ha_roomba_plus) などの解析結果に基づく推定です。

## 注意

- ロボットは同時に1つのローカル接続しか受け付けないことがあります。Home Assistant 等が接続中なら止めてください。
- `config.json` にはパスワードが入るので共有しないでください。記録した JSONL にも BLID が含まれます。

## テスト（ロボットなし）

```sh
openssl req -x509 -newkey rsa:2048 -nodes -keyout k.pem -out c.pem -days 1 -subj /CN=roomba
python tests/fake_robot.py c.pem k.pem 18883 &
export ROOMBA_RAW_CONFIG=/tmp/fake.json
python roomba_raw.py discover --ip 127.0.0.1
python roomba_raw.py password --port 18883 -y
python roomba_raw.py record --port 18883 --duration 3 -o fake.jsonl
python roomba_raw.py report fake.jsonl
```
