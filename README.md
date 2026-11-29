# remote-usb

別の Linux マシンに接続した USB 機器を、標準 USB/IP で利用するアプリです。
公開・接続・自動再接続を管理し、機器のデータは標準ドライバと利用アプリで扱います。

- サーバー：指定した物理 USB を公開します。
- クライアント：設定した公開元から USB を接続します。
- 任意の仮想公開：別のプログラムが生成した USB gadget を公開します。

## 設定

```bash
cp config.example.toml config.local.toml
```

`config.local.toml` を環境に合わせて編集します。実環境の設定は Git や配布物に含めません。

| 設定 | 用途 |
|---|---|
| `interval` | 監視周期の終了後に待つ秒数 |
| `server.virtual_devices` | 外部で生成した仮想 USB の公開を有効化 |
| `export.ids` | 公開する物理 USB の VID:PID。`lsusb` で確認 |
| `source.host` | 公開元のホスト名または IP |
| `source.port` | 公開元の TCP ポート |
| `source.ids` | 接続する USB の VID:PID |

`usb-server.example` は説明用です。実際の接続先に変更してください。
許可リストは初期状態では空です。同じ VID:PID の機器が複数ある場合はすべて対象になります。
設定と手動接続ではホスト名・IP の表記を統一してください。
仮想機器の入力動作・記述子・製品 ID は生成元のプログラムで定義します。

## 導入・更新

Python 3.11 以上、uv、USB/IP カーネルモジュールが必要です。
サーバーでは接続監視ライブラリを構築するため C コンパイラも必要です。
配布ファイルを対象マシンの `~/remote-usb` に展開して実行します。

サーバー：

```bash
cd ~/remote-usb
sudo apt install usbip build-essential
uv sync
uv run sudo .venv/bin/python install.py server --config config.local.toml
```

クライアント：

```bash
cd ~/remote-usb
sudo apt install usbip
uv sync
uv run sudo .venv/bin/python install.py client --config config.local.toml
```

初回導入には `--config` が必要です。更新時は既存の `/etc/remote-usb/config.toml` を保持します。
コードは `/opt/remote-usb`、ユニットは `/etc/systemd/system` に配置します。
初回はインストール後に再起動してください。更新後は対象サービスを再起動します。

```bash
# サーバー。仮想公開を利用する場合は remote-usb-virtual も再起動する。
sudo systemctl restart remote-usb-physical remote-usb-export
# クライアント。
sudo systemctl restart remote-usb-import
```

設定を変更したら監視サービスを再起動してください。仮想公開の有効・無効を変えたら再インストールも必要です。
不要になった旧ユニットは利用者が停止・無効化します。同じ接続先に対して別の接続ループや `usbipd` を起動しないでください。

## サービスと自動復旧

| サービス | 用途 |
|---|---|
| `remote-usb-physical` | 物理 USB 公開、TCP 3240 |
| `remote-usb-export` | 物理 USB の検出・公開 |
| `remote-usb-virtual` | 任意の仮想 USB 公開、TCP 3242 |
| `remote-usb-import` | 接続・切断・再接続の監視 |

USB 不在時は待機し、挿入後に製品 ID で再検出します。
公開元への問い合わせが3回連続で失敗すると管理対象だけを切断し、通信回復後に再接続します。

**クライアント再起動・突然の停止への対策はサーバー側の更新が必要です。**
公開サーバー専用の `LD_PRELOAD` ライブラリで、受け付けた TCP 接続に生存確認を設定します。
無通信15秒後から5秒間隔で確認し、応答しない接続には30秒のユーザータイムアウトを適用します。
正常に応答するアイドル接続は維持します。OS 全体の TCP 設定は変更しません。
復旧時間は最後の通信、未確認データの再送、ネットワーク、監視周期に左右されます。
既存接続には遡及適用されないため、更新後の再接続が必要です。`usbipd` の再起動だけでは既存のカーネル接続は解放されません。
古い接続がすでに残っている場合は、対象 USB を一度抜き差ししてください。
接続は維持されていても機器がデータを生成しない障害は、この監視では検出できません。
USB/IP は認証・暗号化を備えていないため、信頼する LAN または VPN 内で使用してください。

## 確認

```bash
# クライアント
sudo usbip port
systemctl status remote-usb-import --no-pager
sudo journalctl -u remote-usb-import -n 40 --no-pager
# サーバー
systemctl status remote-usb-physical remote-usb-export --no-pager
sudo journalctl -u remote-usb-export -n 40 --no-pager
```

再起動、USB 抜き差し、ネットワーク断と復旧に加え、利用アプリが機器を開き直せることも確認してください。
検証方法と制限は [docs/validation.md](docs/validation.md)、設計は [docs/basic-design.md](docs/basic-design.md) を参照してください。

## 開発

```bash
uv sync
uv run pytest
uv run ruff check *.py tests
uv run mypy *.py tests
uv run vulture *.py tests --min-confidence 60
uv run deptry .
```

TCP 無応答試験は実時間で最大50秒待機します。テストには C コンパイラが必要です。
