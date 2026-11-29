"""USB/IP の公開・接続監視を systemd に登録する。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
COMMON_FILES = ("usbip_auto.py", "usbip_state.py")
KEEPALIVE = "Environment=LD_PRELOAD=/opt/remote-usb/usbip_keepalive.so"


def service(description: str, start: str, extra: str = "", before: str = "") -> str:
    """プロセス異常や起動失敗から再試行するユニットを作る。"""
    return f"""[Unit]
Description={description}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0
{before}
[Service]
Type=exec
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WorkingDirectory=/opt/remote-usb
{extra}
ExecStart={start}
Restart=always
RestartSec=3
TimeoutStopSec=5

[Install]
WantedBy=multi-user.target
"""


def units(role: str, virtual_devices: bool = False) -> dict[str, str]:
    """入力は引き続き標準 USB/IP と HID を使い、監視だけを常駐化する。"""
    python = "/usr/bin/python3 /opt/remote-usb/"
    if role == "client":
        return {
            "remote-usb-import.service": service(
                "Remote USB reconnect",
                python + "usbip_auto.py import",
                "ExecStartPre=/usr/sbin/modprobe vhci_hcd\n"
                "RuntimeDirectory=remote-usb\nRuntimeDirectoryPreserve=yes",
            )
        }
    definitions = {
        "remote-usb-physical.service": service(
            "Remote USB physical device server",
            "/usr/bin/env usbipd --tcp-port=3240",
            "ExecStartPre=/usr/sbin/modprobe usbip_host\n" + KEEPALIVE,
            "Conflicts=usbipd.service",
        ),
        "remote-usb-export.service": service(
            "Remote USB physical device publishing",
            python + "usbip_auto.py export",
            "ExecStartPre=/usr/sbin/modprobe usbip_host",
            "Wants=remote-usb-physical.service\nAfter=remote-usb-physical.service",
        ),
    }
    if virtual_devices:
        definitions["remote-usb-virtual.service"] = service(
            "Remote USB virtual device server",
            "/usr/bin/env usbipd --device --tcp-port=3242",
            "ExecStartPre=/usr/sbin/modprobe usbip_vudc\n" + KEEPALIVE,
        )
    return definitions


def install(role: str, root: Path, configuration: Path | None = None) -> list[str]:
    """既存の利用者設定を保持し、コードと専用サービスを配置する。"""
    destination = root / "opt/remote-usb"
    config = root / "etc/remote-usb/config.toml"
    systemd = root / "etc/systemd/system"
    if not config.exists() and configuration is None:
        raise ValueError("初回導入には --config で実環境の設定ファイルを指定してください")
    if role == "server":
        build_keepalive(root)
    for directory in (destination, config.parent, systemd):
        directory.mkdir(parents=True, exist_ok=True)
    for name in COMMON_FILES:
        shutil.copyfile(SOURCE / name, destination / name)
    if not config.exists():
        shutil.copyfile(str(configuration), config)
    settings = tomllib.loads(config.read_text())
    definitions = units(role, settings.get("server", {}).get("virtual_devices", False) is True)
    for name, text in definitions.items():
        (systemd / name).write_text(text)
    return list(definitions)


def build_keepalive(root: Path) -> None:
    """公開元の CPU 向けに接続設定ライブラリを構築し、成功後に置換する。"""
    destination = root / "opt/remote-usb"
    destination.mkdir(parents=True, exist_ok=True)
    source = destination / "usbip_keepalive.c"
    shutil.copyfile(SOURCE / source.name, source)
    temporary = destination / "usbip_keepalive.so.tmp"
    subprocess.run(
        ["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
         str(source), "-o", str(temporary), "-ldl"],
        check=True,
    )
    temporary.replace(destination / "usbip_keepalive.so")


def main(argv: list[str] | None = None) -> None:
    """自動起動を登録し、手動プロセスと衝突しないよう初回起動は再起動後とする。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["server", "client"])
    parser.add_argument("--config", type=Path, help="初回導入時の実環境の設定ファイル")
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error("sudo python3 install.py server または client で実行してください")
    try:
        names = install(args.role, Path("/"), args.config)
    except (ValueError, FileNotFoundError) as error:
        parser.error(str(error))
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", *names], check=True)
    print("自動起動を登録しました。手動起動したプロセスとの競合を避けるため、この Pi を再起動してください。")


if __name__ == "__main__":
    main()
