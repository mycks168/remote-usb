"""vhci_hcd の sysfs を操作して、ソケットを仮想 USB ポートにつなぐ・外す。"""

from __future__ import annotations

import logging
import socket
import threading
from pathlib import Path

DEFAULT_VHCI_PATH = Path("/sys/devices/platform/vhci_hcd.0")
VDEV_STATUS_FREE = 4
HIGH_SPEED_HUB = "hs"
STATUS_HEADER_LINES = 1

LOGGER = logging.getLogger(__name__)


class VhciController:
    """vhci_hcd の空きポートを探し、接続と切り離しを行う。複数スレッドから使ってよい。"""

    def __init__(self, path: Path = DEFAULT_VHCI_PATH) -> None:
        """sysfs の場所を受け取る。空きポートの検索と接続は排他にする。"""
        self.path = path
        self.lock = threading.Lock()

    def free_port(self) -> int:
        """USB 2.0 側で空いているポート番号を探す。"""
        status_path = self.path / "status"
        for line in status_path.read_text().splitlines()[STATUS_HEADER_LINES:]:
            columns = line.split()
            if columns[0] == HIGH_SPEED_HUB and int(columns[2]) == VDEV_STATUS_FREE:
                return int(columns[1])
        raise RuntimeError(f"{status_path} に空きポートがありません")

    def attach(self, kernel_side: socket.socket, devid: int, speed: int) -> int:
        """ソケットを空きポートにつなぎ、使ったポート番号を返す。"""
        with self.lock:
            port = self.free_port()
            request = f"{port} {kernel_side.fileno()} {devid} {speed}"
            try:
                (self.path / "attach").write_text(request)
            except OSError as error:
                raise RuntimeError(
                    f"{self.path}/attach への書き込みに失敗しました（{request}）: {error}"
                ) from error
        return port

    def detach(self, port: int) -> None:
        """ポートを切り離す。既に外れていた場合は記録だけ残す。"""
        try:
            (self.path / "detach").write_text(str(port))
        except OSError as error:
            LOGGER.info("vhci ポート %d は既に外れています: %s", port, error)
