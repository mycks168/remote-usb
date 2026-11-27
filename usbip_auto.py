"""指定した USB 機器の公開と再接続を標準 USB/IP で維持する。"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from usbip_state import USB_DEVICES, Port, Source, command, identifier, local_ports, remote_list

LOG = logging.getLogger("remote-usb.auto")
STATE = Path("/run/remote-usb/owned.json")


def bind_device(device: Path, allowed: frozenset[str]) -> None:
    """許可した物理機器だけを公開し、エラー状態は再 bind する。"""
    if identifier(device) not in allowed or "vhci_hcd" in str(device.resolve()):
        return
    driver = device / "driver"
    if driver.exists() and driver.resolve().name == "usbip-host":
        if (device / "usbip_status").read_text().strip() != "3":
            return
        command(["usbip", "unbind", f"--busid={device.name}"])
    command(["usbip", "bind", f"--busid={device.name}"])
    LOG.info("USB を公開しました: %s (%s)", device.name, identifier(device))


def export_once(allowed: frozenset[str]) -> None:
    """未接続の機器を待ち、抜き差し時の競合は次の周期で再試行する。"""
    for device in sorted(USB_DEVICES.iterdir()):
        try:
            bind_device(device, allowed)
        except (OSError, subprocess.TimeoutExpired) as error:
            LOG.warning("USB 公開を再試行します: %s: %s", device.name, error)


def load_owned() -> dict[str, str]:
    """プロセス再起動後も自分で管理していた接続だけを回復する。"""
    if not STATE.exists():
        return {}
    data = json.loads(STATE.read_text())
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        raise ValueError("接続管理ファイルが不正です")
    return dict(data)


def save_owned(owned: dict[str, str]) -> None:
    """中断時に管理ファイルが途中の状態にならないよう置換する。"""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(owned))
    temporary.replace(STATE)


@dataclass
class Connector:
    """接続先ごとの障害回数と列挙待ち時間を管理する。"""

    owned: dict[str, str] = field(default_factory=dict)
    failures: dict[Source, int] = field(default_factory=dict)
    pending: dict[str, float] = field(default_factory=dict)

    def managed(self, port: Port, source: Source) -> bool:
        """同じ公開元の管理対象外の機器には触れない。"""
        known_id = port.identifier if port.identifier is not None else self.owned.get(port.key())
        return port.source == (source.host, source.port) and known_id in source.ids

    def detach(self, port: Port) -> None:
        """異常または到達不能になった管理対象の接続を解放する。"""
        command(["usbip", "detach", f"--port={port.number}"])
        self.pending.pop(port.key(), None)
        LOG.warning("USB を切断して再接続に備えます: %s", port.key())

    def remember(self, key: str, device_id: str) -> None:
        """変化があるときだけ保存し、SD カードへの定期書込みを避ける。"""
        if self.owned.get(key) != device_id:
            self.owned[key] = device_id
            save_owned(self.owned)

    def refresh(self, source: Source) -> None:
        """公開一覧にないだけの使用中機器を切断しない。"""
        ports = [port for port in local_ports() if self.managed(port, source)]
        try:
            available = remote_list(source)
        except (OSError, subprocess.TimeoutExpired):
            self.failures[source] = self.failures.get(source, 0) + 1
            if self.failures[source] >= 3:
                for port in ports:
                    self.detach(port)
            raise
        self.failures[source] = 0
        active = self.reconcile_ports(ports)
        for busid, device_id in available.items():
            if device_id in source.ids and busid not in active:
                command(
                    [
                        "usbip",
                        f"--tcp-port={source.port}",
                        "attach",
                        f"--remote={source.host}",
                        f"--busid={busid}",
                    ]
                )
                key = f"{source.host}:{source.port}/{busid}"
                self.remember(key, device_id)
                self.pending.pop(key, None)
                LOG.info("USB を接続しました: %s (%s)", key, device_id)

    def reconcile_ports(self, ports: list[Port]) -> set[str]:
        """異常ポートと長時間の列挙待ちだけを解放する。"""
        active = set()
        now = time.monotonic()
        for port in ports:
            if port.status == 6 and port.identifier is not None:
                self.pending.pop(port.key(), None)
                self.remember(port.key(), port.identifier)
                active.add(port.busid)
            elif port.status in (5, 6) and now - self.pending.setdefault(port.key(), now) < 20:
                active.add(port.busid)
            else:
                self.detach(port)
        return active

    def refresh_all(self, sources: list[Source]) -> None:
        """一つの公開元の失敗で別の公開元の監視を止めない。"""
        for source in sources:
            try:
                self.refresh(source)
            except (OSError, subprocess.TimeoutExpired) as error:
                LOG.warning("接続待ち: %s:%d: %s", source.host, source.port, error)


def watch(config: Path, role: str) -> None:
    """USB 不在・起動順序・通信断によらず監視を続ける。"""
    data = tomllib.loads(config.read_text())
    allowed = frozenset(value.lower() for value in data["export"]["ids"])
    sources = [
        Source(item["host"], int(item["port"]), frozenset(v.lower() for v in item["ids"]))
        for item in data["source"]
    ]
    interval = float(data.get("interval", 3))
    if interval < 1:
        raise ValueError("監視間隔は 1 秒以上にしてください")
    connector = Connector(load_owned()) if role == "import" else Connector()
    while True:
        if role == "export":
            export_once(allowed)
        else:
            connector.refresh_all(sources)
        time.sleep(interval)


def stop(_signum: int, _frame: object) -> None:
    """サービス停止を監視ループの正常終了として扱う。"""
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> None:
    """公開側・接続側の役割を選ぶ。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["export", "import"])
    parser.add_argument("--config", type=Path, default=Path("/etc/remote-usb/config.toml"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    signal.signal(signal.SIGTERM, stop)
    try:
        watch(args.config, args.role)
    except KeyboardInterrupt:
        LOG.info("USB/IP の監視を停止しました")


if __name__ == "__main__":
    main()
