"""install の試験。配置先は一時ディレクトリにする。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

import install

SERVER_CONFIG = '[server]\nvirtual_devices = true\n[export]\nids = ["03f0:0fbf"]\n'


def write(path: Path, text: str) -> Path:
    """ファイルを書く。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_server_install_places_code_and_units(tmp_path: Path) -> None:
    """公開側のコードとユニットを置き、古い構成のコードを消して古いユニットを報告する。"""
    config = write(tmp_path / "config.local.toml", SERVER_CONFIG)
    write(tmp_path / "opt/remote-usb/usbip_auto.py", "old")
    write(tmp_path / "etc/systemd/system/remote-usb-physical.service", "old")
    result = install.install("server", tmp_path, config)
    assert result.enabled_units == ("remote-usb-stream-export.service", "remote-usb-virtual.service")
    assert result.obsolete_units == ("remote-usb-physical.service",)
    assert (tmp_path / "opt/remote-usb/stream_export.py").exists()
    assert not (tmp_path / "opt/remote-usb/usbip_auto.py").exists()
    virtual = (tmp_path / "etc/systemd/system/remote-usb-virtual.service").read_text()
    assert "Conflicts=usbipd.service" in virtual.split("[Service]")[0]
    install.remove_units(tmp_path, result.obsolete_units)
    assert not (tmp_path / "etc/systemd/system/remote-usb-physical.service").exists()


def test_client_install_keeps_existing_config(tmp_path: Path) -> None:
    """接続側は既存の設定を上書きしない。"""
    existing = write(tmp_path / "etc/remote-usb/config.toml", '[[source]]\nhost = "usb-server.example"\n')
    replacement = write(tmp_path / "other.toml", "interval = 9\n")
    result = install.install("client", tmp_path, replacement)
    assert result.enabled_units == ("remote-usb-stream-import.service",)
    assert "usb-server.example" in existing.read_text()
    unit = (tmp_path / "etc/systemd/system/remote-usb-stream-import.service").read_text()
    assert "modprobe vhci_hcd" in unit
    assert (tmp_path / "opt/remote-usb/stream_import.py").exists()


def test_first_install_requires_config(tmp_path: Path) -> None:
    """初回は設定ファイルの指定が必要。"""
    with pytest.raises(ValueError, match="--config"):
        install.install("client", tmp_path)


def test_server_requires_libusb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """公開側に python3-usb1 が無ければ導入方法を示して止める。"""
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    config = write(tmp_path / "config.local.toml", SERVER_CONFIG)
    with pytest.raises(ValueError, match="python3-usb1"):
        install.install("server", tmp_path, config)


def test_main_requires_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """管理者権限が無ければ止める。"""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(SystemExit):
        install.main(["client"])


def test_main_enables_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """古いユニットを無効にして消し、新しいユニットを有効にする。"""
    commands: list[list[str]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        install,
        "install",
        lambda _role, _root, _config: install.InstallResult(("new.service",), ("old.service",)),
    )
    monkeypatch.setattr(install, "remove_units", lambda _root, names: commands.append(["rm", *names]))

    def run(command: list[str], **_options: bool) -> subprocess.CompletedProcess[str]:
        """実行した命令を記録する。"""
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    install.main(["server"])
    assert commands == [
        ["systemctl", "disable", "old.service"],
        ["rm", "old.service"],
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "new.service"],
    ]


def test_main_reports_install_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """導入時のエラーは使い方の誤りとして示す。"""
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    def fail(_role: str, _root: Path, _config: Path | None) -> install.InstallResult:
        """設定が無いことを模す。"""
        raise ValueError("--config が必要")

    monkeypatch.setattr(install, "install", fail)
    with pytest.raises(SystemExit):
        install.main(["client"])


def test_server_without_virtual_devices(tmp_path: Path) -> None:
    """仮想機器を使わない公開側には usbipd のユニットを置かない。"""
    config = write(tmp_path / "config.local.toml", '[export]\nids = ["03f0:0fbf"]\n')
    assert install.install("server", tmp_path, config).enabled_units == ("remote-usb-stream-export.service",)


def test_main_without_obsolete_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """古いユニットが無ければ無効化を省く。"""
    commands: list[list[str]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        install, "install", lambda _role, _root, _config: install.InstallResult(("new.service",), ())
    )

    def run(command: list[str], **_options: bool) -> subprocess.CompletedProcess[str]:
        """実行した命令を記録する。"""
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    install.main(["client"])
    assert commands[0] == ["systemctl", "daemon-reload"]
