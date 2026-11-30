"""device_virtual の試験。usbipd は試験側が演じる。"""

from __future__ import annotations

import socket
import struct
import threading
import time

import pytest
from usbip_helpers import FakeUsbipd

from device_virtual import VirtualDevice, import_virtual_device, list_virtual_devices
from stream_protocol import DeviceId, Message, Tunnel

DEVICE = DeviceId(3)


def test_list_import_and_relay() -> None:
    """一覧を取って取り込み、両方向にバイト列を運ぶ。usbipd が閉じたら本体に知らせる。"""
    usbipd = FakeUsbipd(["usbip-vudc.0"])
    try:
        assert [device.busid for device in list_virtual_devices(usbipd.port)] == ["usbip-vudc.0"]
        sock, exported = import_virtual_device(usbipd.port, "usbip-vudc.0")
        sent: list[Message] = []
        closed = threading.Event()
        virtual = VirtualDevice(DEVICE, sock, exported, sent.append, lambda _device_id: closed.set())
        usbipd.imported[0].sendall(b"from usbipd")
        virtual.on_tunnel(Tunnel(DEVICE, b"to usbipd"))
        assert usbipd.imported[0].recv(9) == b"to usbipd"
        usbipd.imported[0].close()
        assert closed.wait(2)
        assert sent == [Tunnel(DEVICE, b"from usbipd")]
        virtual.close()
    finally:
        usbipd.close()


def test_rejected_import_closes_socket() -> None:
    """取り込みを拒否されたら例外を伝える。"""
    usbipd = FakeUsbipd(["usbip-vudc.0"], import_status=1)
    try:
        with pytest.raises(ConnectionError):
            import_virtual_device(usbipd.port, "usbip-vudc.0")
    finally:
        usbipd.close()


def test_write_failure_and_close_are_quiet() -> None:
    """閉じた後の書き込み失敗は本体に知らせ、二重に閉じても例外を出さない。"""
    usbipd = FakeUsbipd(["usbip-vudc.0"])
    try:
        sock, exported = import_virtual_device(usbipd.port, "usbip-vudc.0")
        closed: list[DeviceId] = []
        virtual = VirtualDevice(DEVICE, sock, exported, lambda _message: None, closed.append)
        virtual.close()
        virtual.close()
        virtual.on_tunnel(Tunnel(DEVICE, b"late"))
        assert closed == [DEVICE]
    finally:
        usbipd.close()


def test_reset_by_usbipd_is_reported() -> None:
    """usbipd 側から強制的に切られても、本体に知らせる。"""
    usbipd = FakeUsbipd(["usbip-vudc.0"])
    try:
        sock, exported = import_virtual_device(usbipd.port, "usbip-vudc.0")
        closed = threading.Event()
        virtual = VirtualDevice(
            DEVICE, sock, exported, lambda _message: None, lambda _device_id: closed.set()
        )
        imported = usbipd.imported[0]
        imported.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        virtual.sock.sendall(b"unread")
        time.sleep(0.05)
        imported.close()
        assert closed.wait(2)
        virtual.close()
    finally:
        usbipd.close()
