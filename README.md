# remote-usb

別の Linux マシンに挿した USB 機器（マイク・GPS・HID など）を、Wi-Fi 越しに手元の機械の USB 機器として使えるようにするアプリです。
使う側の機械では標準ドライバがそのまま機器を認識するので、録音アプリや GPS アプリは直結のときと同じように使えます。
接続が切れても自動でつなぎ直します。

- 公開側（機器を挿す側）：許可した USB 機器を提供します。
- 接続側（機器を使う側）：公開側に接続し、機器を仮想 USB ポートにつなぎます。

## 使い方

### 必要なもの

- 両側：Linux、Python 3.11 以上、`usbip` パッケージ
- 公開側：`python3-usb1`
- 接続側：`vhci_hcd` カーネルモジュール

```bash
sudo apt install usbip            # 両側
sudo apt install python3-usb1     # 公開側だけ
```

### 設定

```bash
cp config.example.toml config.local.toml
```

`config.local.toml` を編集します。実環境の設定は Git に含めません。

| 設定 | 使う側 | 用途 |
|---|---|---|
| `interval` | 両側 | 機器の抜き差しの確認と、再接続の間隔（秒）。既定は 3 |
| `export.ids` | 公開側 | 提供する USB 機器の VID:PID。`lsusb` で確認する |
| `export.port` | 公開側 | 接続を待ち受ける TCP ポート。既定は 3250 |
| `server.virtual_devices` | 公開側 | 別のプログラムが `usbip-vudc` に作った仮想 USB 機器（例：ptt-hid）も提供するなら `true` |
| `[[source]]` の `host` / `port` | 接続側 | 公開側のホスト名とポート。複数書くと、つながる公開側すべてに接続を試み続ける |

同じ VID:PID の機器が複数あれば、すべて提供します。
仮想機器は `export.ids` に書かなくても、`usbip-vudc` にあるものをすべて提供します。

公開側の例：

```toml
interval = 3

[server]
virtual_devices = true

[export]
ids = ["1546:01a7", "03f0:0fbf"]
```

接続側の例（家では usb-server-home、車では usb-server-car につながる）：

```toml
interval = 3

[[source]]
host = "usb-server-home.example"

[[source]]
host = "usb-server-car.example"
```

### インストール

リポジトリを取得し、公開側では次を実行します。

```bash
git clone https://github.com/mycks168/remote-usb.git ~/remote-usb
cd ~/remote-usb
sudo python3 install.py server --config ./config.local.toml
sudo reboot
```

接続側では `server` を `client` に変えて同じように実行します。

```bash
sudo python3 install.py client --config ./config.local.toml
sudo reboot
```

コードは `/opt/remote-usb`、設定は `/etc/remote-usb/config.toml` に置かれます。
`--config` は初回だけ必要です。再インストールしても既存の設定は上書きしません。設定を変えるときは `/etc/remote-usb/config.toml` を直接編集し、サービスを再起動します。
インストーラーは、標準 USB/IP で中継する構成のサービス（`remote-usb-physical`、`remote-usb-export`、`remote-usb-import`）を無効にして削除します。

### 更新

```bash
cd ~/remote-usb
git pull
sudo python3 install.py server     # 接続側は client
sudo reboot
```

### サービス

| ユニット | 動く側 | 働き |
|---|---|---|
| `remote-usb-stream-export` | 公開側 | 機器を確保し、TCP 3250 で接続側に提供する |
| `remote-usb-virtual` | 公開側（`virtual_devices = true` のとき） | `usbip-vudc` の仮想機器を、同じ機械の `remote-usb-stream-export` に公開する（TCP 3242） |
| `remote-usb-stream-import` | 接続側 | 公開側に接続し、機器を仮想 USB ポートにつなぐ |

### 動作の確認

接続側：

```bash
systemctl status remote-usb-stream-import --no-pager
sudo journalctl -u remote-usb-stream-import -n 40 --no-pager
lsusb
arecord -l
```

公開側：

```bash
systemctl status remote-usb-stream-export --no-pager
sudo journalctl -u remote-usb-stream-export -n 40 --no-pager
```

接続中は、接続側のログに 60 秒ごとに機器ごとの状況が出ます。音声の行の「破棄」が増えていれば、Wi-Fi の遅れが大きすぎて音を捨てています。

### 接続が切れたとき

- 公開側から 5 秒以上何も届かなければ、接続側は機器を切り離し、`interval` 秒ごとに再接続を試みます。
- 公開側は、接続側が切断すると機器を解放し、公開側のドライバに戻します。新しい接続が来たら古い接続は閉じます。
- 機器を抜くと接続側からも外れ、挿し直すと再びつながります。
- 再接続の後、アプリが機器を開き直せるかは確かめてください。

通信には認証も暗号化もありません。信頼できる LAN の中だけで使ってください。

### 開発

```bash
uv sync
uv run pytest
uv run ruff check *.py tests
uv run mypy *.py tests
uv run vulture *.py tests --min-confidence 60
uv run deptry .
```

試験では、libusb・vhci_hcd・usbipd を代わりの部品で置き換えています。実機での認識や再起動後の動作は、別に実機で確かめます。
