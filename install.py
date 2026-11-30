"""公開側・接続側のコードと systemd ユニットを配置する。"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from settings import SettingsError, load_document

SOURCE = Path(__file__).resolve().parent
CODE_DIRECTORY = "opt/remote-usb"
CONFIG_FILE = "etc/remote-usb/config.toml"
SYSTEMD_DIRECTORY = "etc/systemd/system"
COMMON_FILES = ("settings.py", "stream_protocol.py", "usbip_wire.py")
ROLE_FILES = {
    "server": ("device_physical.py", "device_virtual.py", "stream_export.py"),
    "client": ("host_bridge.py", "stream_import.py", "vhci.py"),
}
# 標準 USB/IP で中継していた構成のユニットとコード。新しい構成と同じ機器・ポートを奪い合うので外す
OBSOLETE_UNITS = ("remote-usb-physical.service", "remote-usb-export.service", "remote-usb-import.service")
OBSOLETE_FILES = ("usbip_auto.py", "usbip_state.py", "usbip_keepalive.c", "usbip_keepalive.so")
PYTHON = "/usr/bin/python3 /opt/remote-usb/"
LIBUSB_MODULE = "usb1"


@dataclass(frozen=True)
class InstallResult:
    """導入で有効にするユニットと、無効にする古いユニット。"""

    enabled_units: tuple[str, ...]
    obsolete_units: tuple[str, ...]


def service(description: str, start: str, extra: str = "", unit_extra: str = "") -> str:
    """プロセス異常や起動失敗から再試行するユニットを作る。"""
    return f"""[Unit]
Description={description}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0
{unit_extra}

[Service]
Type=exec
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=PYTHONUNBUFFERED=1
WorkingDirectory=/opt/remote-usb
{extra}
ExecStart={start}
Restart=always
RestartSec=3
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
"""


def units(role: str, has_virtual_devices: bool) -> dict[str, str]:
    """役割ごとのユニットを作る。"""
    if role == "client":
        return {
            "remote-usb-stream-import.service": service(
                "Remote USB import over stream protocol",
                PYTHON + "stream_import.py",
                "ExecStartPre=/usr/sbin/modprobe vhci_hcd",
            )
        }
    definitions = {
        "remote-usb-stream-export.service": service(
            "Remote USB export over stream protocol", PYTHON + "stream_export.py"
        )
    }
    if has_virtual_devices:
        # 仮想機器（usbip-vudc）は同じ機械の stream_export だけが取り込む
        definitions["remote-usb-virtual.service"] = service(
            "Remote USB virtual device server",
            "/usr/bin/env usbipd --device --tcp-port=3242",
            "ExecStartPre=/usr/sbin/modprobe usbip_vudc",
            "Conflicts=usbipd.service",
        )
    return definitions


def check_libusb(role: str) -> None:
    """公開側に必要な python3-usb1 が入っているか確かめる。"""
    if role == "server" and importlib.util.find_spec(LIBUSB_MODULE) is None:
        raise ValueError("公開側には python3-usb1 が必要です: sudo apt install python3-usb1")


def copy_code(role: str, destination: Path) -> None:
    """役割に必要なコードを置き、古い構成のコードを消す。"""
    destination.mkdir(parents=True, exist_ok=True)
    for name in COMMON_FILES + ROLE_FILES[role]:
        shutil.copyfile(SOURCE / name, destination / name)
    for name in OBSOLETE_FILES:
        (destination / name).unlink(missing_ok=True)


def install(role: str, root: Path, configuration: Path | None = None) -> InstallResult:
    """既存の利用者設定を保持し、コードとユニットを配置する。"""
    config = root / CONFIG_FILE
    systemd = root / SYSTEMD_DIRECTORY
    if not config.exists() and configuration is None:
        raise ValueError("初回導入には --config で実環境の設定ファイルを指定してください")
    check_libusb(role)
    copy_code(role, root / CODE_DIRECTORY)
    config.parent.mkdir(parents=True, exist_ok=True)
    if not config.exists():
        shutil.copyfile(str(configuration), config)
    document = load_document(config)
    server = document.get("server", {})
    has_virtual_devices = isinstance(server, dict) and server.get("virtual_devices", False) is True
    definitions = units(role, has_virtual_devices)
    systemd.mkdir(parents=True, exist_ok=True)
    for name, text in definitions.items():
        (systemd / name).write_text(text)
    obsolete = tuple(name for name in OBSOLETE_UNITS if (systemd / name).exists())
    return InstallResult(tuple(definitions), obsolete)


def remove_units(root: Path, names: tuple[str, ...]) -> None:
    """古い構成のユニットファイルを消す。無効化した後に呼ぶ。"""
    for name in names:
        (root / SYSTEMD_DIRECTORY / name).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> None:
    """自動起動を登録する。手動プロセスとの競合を避けるため、初回起動は再起動後とする。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["server", "client"])
    parser.add_argument("--config", type=Path, help="初回導入時の実環境の設定ファイル")
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error("sudo python3 install.py server または client で実行してください")
    try:
        result = install(args.role, Path("/"), args.config)
    except (ValueError, FileNotFoundError, SettingsError) as error:
        parser.error(str(error))
    if result.obsolete_units:
        subprocess.run(["systemctl", "disable", *result.obsolete_units], check=False)
        remove_units(Path("/"), result.obsolete_units)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", *result.enabled_units], check=True)
    print("自動起動を登録しました。手動起動したプロセスとの競合を避けるため、この Pi を再起動してください。")


if __name__ == "__main__":
    main()
