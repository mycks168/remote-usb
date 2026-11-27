"""USB/IP と sysfs の状態を副作用なしで読み取る。"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

USB_DEVICES = Path("/sys/bus/usb/devices")
VHCI = Path("/sys/devices/platform/vhci_hcd.0")
RECORDS = Path("/run/vhci_hcd")


@dataclass(frozen=True)
class Source:
    """同じ公開元の機器を一組として監視する。"""

    host: str
    port: int
    ids: frozenset[str]


@dataclass(frozen=True)
class Port:
    """接続先記録と現在のカーネル状態を組み合わせる。"""

    number: int
    status: int
    source: tuple[str, int]
    busid: str
    identifier: str | None

    def key(self) -> str:
        """仮想ポートが再利用されても公開元を区別できるキーを返す。"""
        return f"{self.source[0]}:{self.source[1]}/{self.busid}"


def command(arguments: list[str]) -> str:
    """通信コマンドが固まっても監視全体を停止させない。"""
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=5, check=False)
    if result.returncode:
        raise OSError(f"{' '.join(arguments)}: {result.stderr.strip()}")
    return result.stdout


def identifier(device: Path) -> str | None:
    """抜き差し中の消失を未検出として扱う。"""
    try:
        vendor = (device / "idVendor").read_text().strip()
        product = (device / "idProduct").read_text().strip()
        return f"{vendor}:{product}".lower()
    except FileNotFoundError:
        return None


def exported(text: str) -> dict[str, str]:
    """製品名に依存せず公開された busid と VID:PID を読む。"""
    matches = re.findall(r"^\s*([^\s:]+):[^\n]*\(([0-9a-fA-F]{4}:[0-9a-fA-F]{4})\)\s*$", text, re.M)
    return {busid: device_id.lower() for busid, device_id in matches}


def read_port(fields: list[str]) -> Port | None:
    """空きポートの古い接続記録を無視する。"""
    number, status = int(fields[1]), int(fields[2])
    if status == 4:
        return None
    try:
        host, service, busid = (RECORDS / f"port{number}").read_text().split()
    except (FileNotFoundError, ValueError):
        return None
    device_id = identifier(USB_DEVICES / fields[6]) if len(fields) >= 7 else None
    return Port(number, status, (host, int(service)), busid, device_id)


def status_ports(text: str) -> list[Port]:
    """ヘッダと短い行を除き、使用中のポートを取り出す。"""
    ports = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 5:
            port = read_port(fields)
            if port is not None:
                ports.append(port)
    return ports


def local_ports() -> list[Port]:
    """status と status.N を読み、接続済み・列挙中・異常を区別する。"""
    return [port for path in sorted(VHCI.glob("status*")) for port in status_ports(path.read_text())]


def remote_list(source: Source) -> dict[str, str]:
    """専用プロトコルを増やさず標準の usbip list を使う。"""
    return exported(command(["usbip", f"--tcp-port={source.port}", "list", f"--remote={source.host}"]))
