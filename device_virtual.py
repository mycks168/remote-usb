"""公開側で、同じ機械の usbipd が公開する仮想機器（usbip-vudc）を取り込み、USB/IP をそのまま運ぶ。

仮想機器は USB gadget なので libusb では開けない。usbipd との往復は機械の中だけで完結し、
Wi-Fi 上は自前プロトコルの Tunnel として他の機器と同じ接続に乗せる。
"""

from __future__ import annotations

import logging
import socket
import threading
from collections.abc import Callable

import usbip_wire as wire
from stream_protocol import DeviceId, Message, Tunnel

LOCAL_HOST = "127.0.0.1"
CONNECT_TIMEOUT_S = 2.0
RECEIVE_SIZE_BYTES = 65536

Sender = Callable[[Message], None]
LOGGER = logging.getLogger(__name__)


def list_virtual_devices(port: int) -> list[wire.ExportedDevice]:
    """usbipd に公開中の仮想機器を問い合わせる。"""
    with socket.create_connection((LOCAL_HOST, port), timeout=CONNECT_TIMEOUT_S) as sock:
        return wire.request_device_list(sock)


def import_virtual_device(port: int, busid: str) -> tuple[socket.socket, wire.ExportedDevice]:
    """仮想機器を取り込み、その機器の USB/IP が流れるソケットを返す。"""
    sock = socket.create_connection((LOCAL_HOST, port), timeout=CONNECT_TIMEOUT_S)
    try:
        exported = wire.request_import(sock, busid)
    except (OSError, ConnectionError):
        sock.close()
        raise
    sock.settimeout(None)
    return sock, exported


class VirtualDevice:
    """取り込んだ仮想機器1台。usbipd からのバイト列は別スレッドで読んで送る。"""

    def __init__(
        self,
        device_id: DeviceId,
        sock: socket.socket,
        exported: wire.ExportedDevice,
        send: Sender,
        on_closed: Callable[[DeviceId], None],
    ) -> None:
        """取り込み済みのソケットを受け取り、読み取りスレッドを始める。"""
        self.device_id = device_id
        self.sock = sock
        self.exported = exported
        self.send = send
        self.on_closed = on_closed
        self.is_closing = False
        self.reader = threading.Thread(
            target=self.relay_from_usbipd, name=f"virtual-{exported.busid}", daemon=True
        )
        self.reader.start()

    def relay_from_usbipd(self) -> None:
        """（別スレッド）usbipd からのバイト列を接続側へ送る。閉じたら本体に知らせる。"""
        try:
            while data := self.sock.recv(RECEIVE_SIZE_BYTES):
                self.send(Tunnel(self.device_id, data))
        except OSError as error:
            LOGGER.info("仮想機器 %s の読み取りが止まりました: %s", self.exported.busid, error)
        if not self.is_closing:
            self.on_closed(self.device_id)

    def on_tunnel(self, message: Tunnel) -> None:
        """接続側からのバイト列を usbipd へ渡す。"""
        try:
            self.sock.sendall(message.data)
        except OSError as error:
            LOGGER.info("仮想機器 %s への書き込みに失敗しました: %s", self.exported.busid, error)
            self.on_closed(self.device_id)

    def close(self) -> None:
        """usbipd との接続を閉じる。usbipd は仮想機器を次の取り込みに備えて戻す。"""
        self.is_closing = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError as error:
            LOGGER.debug("仮想機器 %s は既に閉じています: %s", self.exported.busid, error)
        self.sock.close()
        self.reader.join(CONNECT_TIMEOUT_S)
