"""usbip_wire の読み書きの試験。vhci_hcd と usbipd の側は試験側が演じる。"""

from __future__ import annotations

import socket
import struct
from collections.abc import Iterator

import pytest
from usbip_helpers import GET_DESCRIPTOR, FakeUsbipd, cmd_iso_submit, cmd_submit, cmd_unlink, read_reply

import usbip_wire as wire


@pytest.fixture
def pair() -> Iterator[tuple[socket.socket, socket.socket]]:
    """vhci 側と中継側のソケットの組。"""
    kernel_side, agent_side = socket.socketpair()
    yield kernel_side, agent_side
    kernel_side.close()
    agent_side.close()


def test_read_control_in(pair: tuple[socket.socket, socket.socket]) -> None:
    """制御 IN の要求を読む。"""
    kernel_side, agent_side = pair
    kernel_side.sendall(cmd_submit(5, 0x80, 18, GET_DESCRIPTOR))
    command = wire.read_command(agent_side)
    assert isinstance(command, wire.Submit)
    assert (command.seqnum, command.endpoint_address, command.buffer_length_bytes) == (5, 0x80, 18)
    assert command.setup == GET_DESCRIPTOR
    assert not command.is_iso


def test_read_bulk_out_with_data(pair: tuple[socket.socket, socket.socket]) -> None:
    """OUT の要求はデータまで読み切る。"""
    kernel_side, agent_side = pair
    kernel_side.sendall(cmd_submit(6, 0x04, 3, out_data=b"abc"))
    command = wire.read_command(agent_side)
    assert isinstance(command, wire.Submit)
    assert (command.endpoint_address, command.out_data, command.is_in) == (0x04, b"abc", False)


def test_read_iso_in_descriptors(pair: tuple[socket.socket, socket.socket]) -> None:
    """アイソクロナスの要求は記述子まで読む。"""
    kernel_side, agent_side = pair
    kernel_side.sendall(cmd_iso_submit(7, 0x81, (248, 248)))
    command = wire.read_command(agent_side)
    assert isinstance(command, wire.Submit)
    assert command.is_iso
    assert command.iso_descriptors == (wire.IsoDescriptor(0, 248), wire.IsoDescriptor(248, 248))


def test_read_zero_iso_packets(pair: tuple[socket.socket, socket.socket]) -> None:
    """パケット数 0 の要求は記述子なしとして扱う。"""
    kernel_side, agent_side = pair
    message = bytearray(cmd_submit(8, 0x81, 0))
    struct.pack_into(">I", message, 32, 0)
    kernel_side.sendall(bytes(message))
    command = wire.read_command(agent_side)
    assert isinstance(command, wire.Submit)
    assert not command.is_iso


def test_read_unlink(pair: tuple[socket.socket, socket.socket]) -> None:
    """取り消し要求を読む。"""
    kernel_side, agent_side = pair
    kernel_side.sendall(cmd_unlink(9, 5))
    assert wire.read_command(agent_side) == wire.Unlink(9, 5)


def test_unknown_command_is_rejected(pair: tuple[socket.socket, socket.socket]) -> None:
    """想定外の命令は接続エラーにする。"""
    kernel_side, agent_side = pair
    kernel_side.sendall(struct.pack(">I", 99) + bytes(44))
    with pytest.raises(ConnectionError, match="想定外の命令"):
        wire.read_command(agent_side)


def test_closed_socket_is_reported(pair: tuple[socket.socket, socket.socket]) -> None:
    """途中で閉じられたら接続エラーにする。"""
    kernel_side, agent_side = pair
    kernel_side.sendall(b"\x00" * 10)
    kernel_side.close()
    with pytest.raises(ConnectionError, match="閉じました"):
        wire.read_command(agent_side)


def test_ret_submit_carries_data(pair: tuple[socket.socket, socket.socket]) -> None:
    """RET_SUBMIT の見出しと IN のデータを返す。"""
    kernel_side, agent_side = pair
    wire.send_ret_submit(agent_side, 5, wire.STATUS_OK, b"xyz", 3)
    assert read_reply(kernel_side) == (wire.RET_SUBMIT, 5, 0, 3, 0)
    assert wire.recv_exact(kernel_side, 3) == b"xyz"


def test_iso_ret_submit_packs_data_then_descriptors(pair: tuple[socket.socket, socket.socket]) -> None:
    """アイソクロナスの結果は、詰めたデータの後に記述子を付ける。"""
    kernel_side, agent_side = pair
    results = [
        wire.IsoResult(wire.IsoDescriptor(0, 248), b"ab"),
        wire.IsoResult(wire.IsoDescriptor(248, 248), b""),
    ]
    wire.send_iso_ret_submit(agent_side, 7, wire.STATUS_OK, results)
    assert read_reply(kernel_side) == (wire.RET_SUBMIT, 7, 0, 2, 2)
    assert wire.recv_exact(kernel_side, 2) == b"ab"
    descriptors = wire.recv_exact(kernel_side, 2 * wire.ISO_DESCRIPTOR.size)
    assert list(wire.ISO_DESCRIPTOR.iter_unpack(descriptors)) == [(0, 248, 2, 0), (248, 248, 0, 0)]


def test_ret_unlink(pair: tuple[socket.socket, socket.socket]) -> None:
    """RET_UNLINK に状態を入れて返す。"""
    kernel_side, agent_side = pair
    wire.send_ret_unlink(agent_side, 9, wire.STATUS_UNLINKED)
    command, seqnum, status, _length, _packets = read_reply(kernel_side)
    assert (command, seqnum, status) == (wire.RET_UNLINK, 9, wire.STATUS_UNLINKED)


def test_device_list_and_import() -> None:
    """usbipd に一覧を問い合わせ、取り込む。"""
    usbipd = FakeUsbipd(["usbip-vudc.0"])
    try:
        with socket.create_connection(("127.0.0.1", usbipd.port)) as sock:
            devices = wire.request_device_list(sock)
        assert devices == [wire.ExportedDevice("usbip-vudc.0", (3 << 16) | 2, wire.USB_SPEED_HIGH, 0x1209, 1)]
        with socket.create_connection(("127.0.0.1", usbipd.port)) as sock:
            assert wire.request_import(sock, "usbip-vudc.0").busid == "usbip-vudc.0"
    finally:
        usbipd.close()


def test_rejected_import() -> None:
    """取り込みを拒否されたら接続エラーにする。"""
    usbipd = FakeUsbipd(["usbip-vudc.0"], import_status=1)
    try:
        with (
            socket.create_connection(("127.0.0.1", usbipd.port)) as sock,
            pytest.raises(ConnectionError, match="拒否"),
        ):
            wire.request_import(sock, "usbip-vudc.0")
    finally:
        usbipd.close()


def test_unexpected_reply_code(pair: tuple[socket.socket, socket.socket]) -> None:
    """要求と違う種類の応答は接続エラーにする。"""
    kernel_side, agent_side = pair
    kernel_side.sendall(wire.OP_HEADER.pack(wire.USBIP_VERSION, wire.OP_REP_IMPORT, 0))
    with pytest.raises(ConnectionError, match="想定外の応答"):
        wire.read_op_reply(agent_side, wire.OP_REP_DEVLIST)
