# remote-usb 検証結果

## 2026-11-29：クライアント単独再起動後の残留接続対策

開発環境は Python 3.12.13、Linux aarch64。実ライブラリを構築して試験した。

| 検証 | 結果 |
|---|---|
| `uv run pytest -q` | 34件成功、管理者権限が必要な1件はスキップ |
| Python 行・分岐カバレッジ | 100%（245文、66分岐） |
| 管理者権限での TCP 結合試験 | 6件成功、31秒 |
| C 行カバレッジ（gcov） | 100%（18行）。分岐実行100%、分岐方向66.67% |
| ruff / mypy / vulture / deptry | すべて合格 |
| `git diff --check` | 合格 |

管理者権限での試験コマンド：

```bash
uv run sudo .venv/bin/python -m pytest tests/test_keepalive.py -q --no-cov -p no:cacheprovider --basetemp=/tmp/remote-usb-root-tests
```

実際の LD_PRELOAD で accept/accept4、IPv4/IPv6、TCP 設定値、データ通信、無効なソケット、設定不能な接続の拒否を確認する。
管理者試験では受信フィルタで応答パケットを捨て、端末が無言で消失した状態を作る。
設定値を短縮せず、無応答接続が約30秒でカーネルの ETIMEDOUT になることを確認した。
並行する正常なアイドル接続は維持され、待機後のデータ受信にも成功した。
コンパイル失敗時に既存ライブラリ・ユニットを置換しないこと、クライアントに LD_PRELOAD を設定しないことも確認した。

## 実機確認の状態

修正前、ginger の物理 USB 3台が使用中のまま残り、chives に対応する TCP/VHCI 接続が存在しない状態を確認した。
抜き差しで自動再接続し、マイクの ALSA 登録、GPS の ttyACM0、複合機器を認識した。
修正後の公開元への反映、chives 単独再起動、強制停止からの復旧、録音・GPS データ取得は未実施。
TCP 結合試験は接続解放の検証であり、USB/IP カーネルドライバと実機再起動の受入試験を代替しない。

## 適用後の受入手順

1. サーバーで build-essential を導入し、修正版を取得する。
2. `uv sync` 後、`uv run sudo .venv/bin/python install.py server` で既存設定を保持して更新する。
3. remote-usb-physical と remote-usb-export を再起動する。仮想公開を使う場合は remote-usb-virtual も再起動する。
4. 既存接続には遡及適用されないので、物理 USB は一度抜き差しする。仮想接続はクライアントで対象ポートだけ detach して自動再接続させる。
5. `sudo usbip port`、マイク、GPS を確認する。
6. chives だけを再起動し、抜き差しなしで自動再接続することを確認する。
7. 可能なら突然の停止・通信遮断も試し、無応答接続が解放され、復帰後に再接続することを確認する。
8. 別端末の正常なアイドル接続が切断されないことも確認する。
