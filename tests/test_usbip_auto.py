"""抜き差しと通信障害に対する標準 USB/IP の再接続を検証する。"""

from __future__ import annotations

import json
import os
import runpy
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import install
import usbip_auto as auto
import usbip_state as state

GPS = "1234:0001"
MIC = "1234:0002"
SOURCE = state.Source("usb-server.example", 3240, frozenset([GPS, MIC]))


@pytest.fixture
def fake_sysfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """カーネルの状態ファイルと管理記録を一時領域へ分離する。"""
    for module, attribute in [
        (state, "USB_DEVICES"),
        (state, "VHCI"),
        (state, "RECORDS"),
        (auto, "USB_DEVICES"),
    ]:
        monkeypatch.setattr(module, attribute, tmp_path)
    monkeypatch.setattr(auto, "STATE", tmp_path / "owned.json")
    return tmp_path


def device(root: Path, busid: str, device_id: str = GPS) -> Path:
    """USB デバイス属性を作る。"""
    path = root / busid
    path.mkdir()
    vendor, product = device_id.split(":")
    (path / "idVendor").write_text(vendor)
    (path / "idProduct").write_text(product)
    return path


def port(status: int = 6, device_id: str | None = GPS, number: int = 0) -> state.Port:
    """対象となるローカルポートを表す。"""
    return state.Port(number, status, ("usb-server.example", 3240), "1-1.5", device_id)


def test_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """コマンド失敗を再試行できる例外にする。"""
    result = MagicMock(returncode=0, stdout="output", stderr="error")
    runner = MagicMock(return_value=result)
    monkeypatch.setattr(subprocess, "run", runner)
    assert state.command(["usbip", "port"]) == "output"
    assert runner.call_args.kwargs["timeout"] == 5
    result.returncode = 1
    with pytest.raises(OSError, match="error"):
        state.command(["usbip", "port"])


def test_exported_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """製品名不明・仮想 UDC も製品 ID で識別する。"""
    text = (
        " - usb-server.example\n 1-1.5: Example Vendor : GPS receiver (1234:0001)\n"
        " usbip-vudc.0: unknown (1234:0004)\n"
    )
    runner = MagicMock(return_value=text)
    monkeypatch.setattr(state, "command", runner)
    assert state.remote_list(SOURCE) == {"1-1.5": GPS, "usbip-vudc.0": "1234:0004"}
    assert "--tcp-port=3240" in runner.call_args.args[0]


def test_local_ports(fake_sysfs: Path) -> None:
    """空きポートの古い記録を接続済みと誤認しない。"""
    device(fake_sysfs, "5-1")
    (fake_sysfs / "port0").write_text("usb-server.example 3240 1-1.5\n")
    (fake_sysfs / "status").write_text(
        "hub port sta spd dev sock busid\nhs 0 6 2 00010007 3 5-1\nhs 1 4 0 0 0 0-0\n"
        "hs 2 5 0 0 0 0-0\nshort\n"
    )
    assert state.local_ports() == [port()]
    assert state.read_port(["hs", "0", "6", "0", "0"]) == port(device_id=None)
    (fake_sysfs / "port0").write_text("malformed")
    assert state.local_ports() == []
    assert state.identifier(fake_sysfs / "absent") is None


def test_export_filter_and_rebind(fake_sysfs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GPS とマイクだけを公開し、キーボード・NIC は対象外にする。"""
    gps = device(fake_sysfs, "1-1.5")
    keyboard = device(fake_sysfs, "1-1.2", "1234:0003")
    imported = device(fake_sysfs, "vhci_hcd-device")
    driver = fake_sysfs / "usbip-host"
    driver.mkdir()
    runner = MagicMock()
    monkeypatch.setattr(auto, "command", runner)
    auto.bind_device(keyboard, SOURCE.ids)
    auto.bind_device(imported, SOURCE.ids)
    assert runner.call_count == 0
    auto.bind_device(gps, SOURCE.ids)
    assert runner.call_args.args[0] == ["usbip", "bind", "--busid=1-1.5"]
    (gps / "driver").symlink_to(driver)
    (gps / "usbip_status").write_text("2")
    auto.bind_device(gps, SOURCE.ids)
    assert runner.call_count == 1
    (gps / "usbip_status").write_text("3")
    auto.bind_device(gps, SOURCE.ids)
    assert [call.args[0][1] for call in runner.call_args_list] == ["bind", "unbind", "bind"]


def test_unplug_during_export(fake_sysfs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """公開中に抜かれても残りのデバイスを処理する。"""
    device(fake_sysfs, "a")
    device(fake_sysfs, "b", MIC)
    binder = MagicMock(side_effect=[FileNotFoundError(), None])
    monkeypatch.setattr(auto, "bind_device", binder)
    auto.export_once(SOURCE.ids)
    assert binder.call_count == 2


@pytest.mark.usefixtures("fake_sysfs")
def test_owned_file() -> None:
    """接続所有情報を保存し、破損は黙って上書きしない。"""
    assert auto.load_owned() == {}
    auto.save_owned({port().key(): GPS})
    assert auto.load_owned() == {port().key(): GPS}
    for invalid in [[], {"key": 1}]:
        auto.STATE.write_text(json.dumps(invalid))
        with pytest.raises(ValueError):
            auto.load_owned()


@pytest.mark.usefixtures("fake_sysfs")
def test_attach_absent_then_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """起動時に USB がなくても、後の挿入で接続する。"""
    monkeypatch.setattr(auto, "local_ports", lambda: [])
    listing = MagicMock(side_effect=[{}, {"1-1.9": GPS, "1-1.2": "1234:0003"}])
    monkeypatch.setattr(auto, "remote_list", listing)
    runner = MagicMock()
    monkeypatch.setattr(auto, "command", runner)
    connector = auto.Connector()
    connector.refresh(SOURCE)
    assert runner.call_count == 0
    connector.refresh(SOURCE)
    assert runner.call_args.args[0][-1] == "--busid=1-1.9"
    assert auto.load_owned() == {"usb-server.example:3240/1-1.9": GPS}


@pytest.mark.usefixtures("fake_sysfs")
def test_active_not_in_export_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """公開一覧から使用中デバイスが除外されても正常な接続を維持する。"""
    monkeypatch.setattr(auto, "local_ports", lambda: [port()])
    monkeypatch.setattr(auto, "remote_list", lambda _source: {})
    runner = MagicMock()
    monkeypatch.setattr(auto, "command", runner)
    connector = auto.Connector()
    connector.refresh(SOURCE)
    saved = auto.STATE.stat().st_mtime_ns
    connector.refresh(SOURCE)
    assert auto.STATE.stat().st_mtime_ns == saved
    runner.assert_not_called()


@pytest.mark.usefixtures("fake_sysfs")
def test_busy_port_not_attached_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """使用中の機器を返すサーバーでも attach を重複させない。"""
    monkeypatch.setattr(auto, "local_ports", lambda: [port()])
    monkeypatch.setattr(auto, "remote_list", lambda _source: {"1-1.5": GPS})
    runner = MagicMock()
    monkeypatch.setattr(auto, "command", runner)
    auto.Connector().refresh(SOURCE)
    runner.assert_not_called()


@pytest.mark.usefixtures("fake_sysfs")
def test_network_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """到達不能が三回続いたときだけ管理対象を detach する。"""
    other = state.Port(1, 6, ("other-server.example", 3240), "1-2", GPS)
    unrelated = state.Port(2, 6, ("usb-server.example", 3240), "1-3", "1234:0003")
    monkeypatch.setattr(auto, "local_ports", lambda: [port(), other, unrelated])
    monkeypatch.setattr(auto, "remote_list", MagicMock(side_effect=OSError("offline")))
    runner = MagicMock()
    monkeypatch.setattr(auto, "command", runner)
    connector = auto.Connector()
    for _ in range(2):
        with pytest.raises(OSError):
            connector.refresh(SOURCE)
    runner.assert_not_called()
    with pytest.raises(OSError):
        connector.refresh(SOURCE)
    runner.assert_called_once_with(["usbip", "detach", "--port=0"])
    monkeypatch.setattr(auto, "remote_list", lambda _source: {})
    connector.refresh(SOURCE)
    assert connector.failures[SOURCE] == 0


@pytest.mark.usefixtures("fake_sysfs")
@pytest.mark.parametrize("waiting_status", [5, 6])
def test_pending_and_error_recovery(monkeypatch: pytest.MonkeyPatch, waiting_status: int) -> None:
    """列挙中は待ち、二十秒超過と異常状態では解放する。"""
    connector = auto.Connector(owned={port().key(): GPS})
    assert connector.managed(port(device_id=None), SOURCE)
    assert not connector.managed(port(device_id="1234:0003"), SOURCE)
    monkeypatch.setattr(time, "monotonic", MagicMock(side_effect=[10, 31, 32]))
    runner = MagicMock()
    monkeypatch.setattr(auto, "command", runner)
    assert connector.reconcile_ports([port(waiting_status, None)]) == {"1-1.5"}
    assert connector.reconcile_ports([port(waiting_status, None)]) == set()
    assert connector.reconcile_ports([port(7, None)]) == set()
    assert runner.call_count == 2


def test_hotplug_network_restore_and_monitor_restart(
    fake_sysfs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """実形式の状態ファイルで抜き差し・監視再起動・通信復旧を連続試験する。"""
    status = fake_sysfs / "status"
    header = "hub port sta spd dev sock busid\n"
    status.write_text(header + "hs 0 4 0 0 0 0-0\n")
    imported = device(fake_sysfs, "5-1")
    available = {"1-9": GPS}
    monkeypatch.setattr(auto, "remote_list", lambda _source: available)
    commands: list[list[str]] = []

    def kernel(arguments: list[str]) -> str:
        """attach/detach に応じてカーネル側の接続状態を更新する。"""
        commands.append(arguments)
        if arguments[1] == "detach":
            status.write_text(header + "hs 0 4 0 0 0 0-0\n")
        else:
            busid = arguments[-1].split("=", 1)[1]
            (fake_sysfs / "port0").write_text(f"usb-server.example 3240 {busid}\n")
            status.write_text(header + "hs 0 6 2 00010007 3 5-1\n")
        return ""

    monkeypatch.setattr(auto, "command", kernel)
    connector = auto.Connector()
    connector.refresh(SOURCE)
    available.clear()
    connector.refresh(SOURCE)
    assert len(commands) == 1
    status.write_text(header + "hs 0 4 0 0 0 0-0\n")
    (imported / "idVendor").unlink()
    connector.refresh(SOURCE)
    available["1-10"] = GPS
    (imported / "idVendor").write_text(GPS.split(":")[0])
    connector.refresh(SOURCE)
    assert commands[-1][-1] == "--busid=1-10"
    connector = auto.Connector(auto.load_owned())
    monkeypatch.setattr(auto, "remote_list", MagicMock(side_effect=OSError("network down")))
    for _ in range(3):
        with pytest.raises(OSError):
            connector.refresh(SOURCE)
    assert commands[-1] == ["usbip", "detach", "--port=0"]
    monkeypatch.setattr(auto, "remote_list", lambda _source: available)
    connector.refresh(SOURCE)
    assert commands[-1][-1] == "--busid=1-10"
    assert len(commands) == 4


def config(path: Path) -> Path:
    """実際の配布設定を試験用にコピーする。"""
    target = path / "config.toml"
    target.write_text(install.SOURCE.joinpath("config.example.toml").read_text())
    return target


@pytest.mark.parametrize("role", ["export", "import"])
def test_watch_loop(fake_sysfs: Path, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """不在と接続失敗を常駐監視の終了理由にしない。"""
    target = config(fake_sysfs)
    exporter = MagicMock()
    connector = MagicMock(side_effect=[OSError(), None])
    monkeypatch.setattr(auto, "export_once", exporter)
    monkeypatch.setattr(auto.Connector, "refresh", connector)
    monkeypatch.setattr(time, "sleep", MagicMock(side_effect=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        auto.watch(target, role)
    assert (exporter.call_count, connector.call_count) == ((1, 0) if role == "export" else (0, 2))


def test_invalid_interval(fake_sysfs: Path) -> None:
    """誤設定で高速ループしない。"""
    target = config(fake_sysfs)
    target.write_text(target.read_text().replace("interval = 3", "interval = 0"))
    with pytest.raises(ValueError):
        auto.watch(target, "export")


def test_auto_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """監視サービスを通常停止できる。"""
    monkeypatch.setattr(auto, "watch", MagicMock(side_effect=KeyboardInterrupt()))
    monkeypatch.setattr(signal, "signal", MagicMock())
    auto.main(["import"])
    with pytest.raises(KeyboardInterrupt):
        auto.stop(15, None)


@pytest.mark.parametrize("role", ["server", "client"])
def test_install_layout(tmp_path: Path, role: str) -> None:
    """実機を変更せず配置と既存設定の保持を確認する。"""
    names = install.install(role, tmp_path, install.SOURCE / "config.example.toml")
    assert len(names) == (2 if role == "server" else 1)
    saved = tmp_path / "etc/remote-usb/config.toml"
    preserved = saved.read_text() + "\n# preserved configuration\n"
    saved.write_text(preserved)
    install.install(role, tmp_path)
    assert saved.read_text() == preserved
    expected = {"usbip_auto.py", "usbip_state.py"}
    if role == "server":
        expected.update({"usbip_keepalive.c", "usbip_keepalive.so"})
    assert {p.name for p in (tmp_path / "opt/remote-usb").iterdir()} == expected
    for name in names:
        text = (tmp_path / "etc/systemd/system" / name).read_text()
        assert "Restart=always" in text
        assert "WantedBy=multi-user.target" in text


@pytest.mark.parametrize("role", ["server", "client"])
def test_install_cli(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """サービスは登録だけを行い、既存の手動プロセスと競合させない。"""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(install, "install", lambda _role, _root, _config: ["remote-usb-test.service"])
    runner = MagicMock()
    monkeypatch.setattr(subprocess, "run", runner)
    install.main([role])
    assert runner.call_args.args[0] == ["systemctl", "enable", "remote-usb-test.service"]


def test_install_requires_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """権限不足で部分的な配置をしない。"""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(SystemExit):
        install.main(["server"])


def test_install_requires_configuration(tmp_path: Path) -> None:
    """実接続先を指定しない初回導入を変更前に拒否する。"""
    with pytest.raises(ValueError, match="--config"):
        install.install("server", tmp_path)
    assert not (tmp_path / "opt").exists()


@pytest.mark.parametrize("error", [ValueError("missing configuration"), FileNotFoundError("missing file")])
def test_install_reports_configuration_error(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    """設定の指定漏れ・ファイル不在を CLI エラーとして報告する。"""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(install, "install", MagicMock(side_effect=error))
    with pytest.raises(SystemExit):
        install.main(["server"])


@pytest.mark.parametrize("script,args", [("usbip_auto.py", ["import"]), ("install.py", ["client"])])
def test_entrypoints(monkeypatch: pytest.MonkeyPatch, script: str, args: list[str]) -> None:
    """配布ファイルを直接実行できる。"""
    monkeypatch.setattr(sys, "argv", [script, *args])
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(signal, "signal", MagicMock())
    original = Path.read_text

    def interrupt(path: Path) -> str:
        """設定読込の時点で監視を止める。"""
        if str(path) == "/etc/remote-usb/config.toml":
            raise KeyboardInterrupt
        return original(path)

    monkeypatch.setattr(Path, "read_text", interrupt)
    if script == "install.py":
        with pytest.raises(SystemExit):
            runpy.run_path(script, run_name="__main__")
    else:
        runpy.run_path(script, run_name="__main__")


def test_optional_virtual_devices(tmp_path: Path) -> None:
    """外部で作成した仮想 USB の公開だけを追加できる。"""
    configuration = tmp_path / "source.toml"
    configuration.write_text(
        install.SOURCE.joinpath("config.example.toml")
        .read_text()
        .replace("virtual_devices = false", "virtual_devices = true")
    )
    names = install.install("server", tmp_path / "target", configuration)
    assert "remote-usb-virtual.service" in names
    assert len(names) == 3
    for name in ("remote-usb-physical.service", "remote-usb-virtual.service"):
        text = (tmp_path / "target/etc/systemd/system" / name).read_text()
        assert install.KEEPALIVE in text
    assert install.KEEPALIVE not in install.units("client")["remote-usb-import.service"]


def test_failed_keepalive_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """構築失敗で既存のライブラリとユニットを置き換えない。"""
    destination = tmp_path / "opt/remote-usb"
    destination.mkdir(parents=True)
    library = destination / "usbip_keepalive.so"
    library.write_bytes(b"previous")
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=subprocess.CalledProcessError(1, "cc")))
    with pytest.raises(subprocess.CalledProcessError):
        install.install("server", tmp_path, install.SOURCE / "config.example.toml")
    assert library.read_bytes() == b"previous"
    assert not (tmp_path / "etc/systemd/system").exists()
