"""host_bridge の試験。vhci 側は socketpair で演じる。"""

from __future__ import annotations

import socket
from collections.abc import Iterator

import pytest
from usbip_helpers import (
    GET_DESCRIPTOR,
    SET_INTERFACE_ALT_3,
    cmd_iso_submit,
    cmd_submit,
    cmd_unlink,
    read_reply,
)

import usbip_wire as wire
from host_bridge import MAX_BACKLOG_PACKETS, PhysicalBridge, VirtualBridge
from stream_protocol import (
    CancelRequest,
    DeviceId,
    IsoPackets,
    Message,
    RequestId,
    TransferRequest,
    TransferResult,
    Tunnel,
)

DEVICE = DeviceId(1)


@pytest.fixture
def kernel() -> Iterator[tuple[socket.socket, socket.socket]]:
    """vhci 側と中継側のソケットの組。"""
    kernel_side, agent_side = socket.socketpair()
    kernel_side.settimeout(2)
    yield kernel_side, agent_side
    kernel_side.close()
    agent_side.close()


def physical(agent_side: socket.socket) -> tuple[PhysicalBridge, list[Message]]:
    """送ったメッセージを記録する中継役を作る。"""
    sent: list[Message] = []
    return PhysicalBridge(DEVICE, agent_side, sent.append), sent


def test_control_round_trip(kernel: tuple[socket.socket, socket.socket]) -> None:
    """制御 IN を公開側に依頼し、結果を要求長に切り詰めて返す。"""
    kernel_side, agent_side = kernel
    bridge, sent = physical(agent_side)
    kernel_side.sendall(cmd_submit(5, 0x80, 4, GET_DESCRIPTOR))
    bridge.on_vhci_readable()
    assert sent == [TransferRequest(DEVICE, RequestId(5), 0x80, GET_DESCRIPTOR, 4, b"")]
    bridge.on_result(TransferResult(DEVICE, RequestId(5), 0, 6, b"123456"))
    assert read_reply(kernel_side) == (wire.RET_SUBMIT, 5, 0, 4, 0)
    assert wire.recv_exact(kernel_side, 4) == b"1234"
    assert "依頼 1" in bridge.describe()


def test_out_result_uses_reported_length(kernel: tuple[socket.socket, socket.socket]) -> None:
    """OUT の結果は公開側が実際に送った長さを返す。"""
    kernel_side, agent_side = kernel
    bridge, _sent = physical(agent_side)
    kernel_side.sendall(cmd_submit(6, 0x04, 3, out_data=b"abc"))
    bridge.on_vhci_readable()
    bridge.on_result(TransferResult(DEVICE, RequestId(6), 0, 3, b""))
    assert read_reply(kernel_side) == (wire.RET_SUBMIT, 6, 0, 3, 0)


def test_unlink_pending_request(kernel: tuple[socket.socket, socket.socket]) -> None:
    """未応答の依頼の取り消しは即答し、後から届いた結果は捨てる。"""
    kernel_side, agent_side = kernel
    bridge, sent = physical(agent_side)
    kernel_side.sendall(cmd_submit(5, 0x83, 8))
    bridge.on_vhci_readable()
    kernel_side.sendall(cmd_unlink(6, 5))
    bridge.on_vhci_readable()
    assert sent[-1] == CancelRequest(DEVICE, RequestId(5))
    assert read_reply(kernel_side)[:3] == (wire.RET_UNLINK, 6, wire.STATUS_UNLINKED)
    bridge.on_result(TransferResult(DEVICE, RequestId(5), 0, 1, b"x"))
    kernel_side.settimeout(0.1)
    with pytest.raises(TimeoutError):
        kernel_side.recv(1)


def test_unlink_finished_request(kernel: tuple[socket.socket, socket.socket]) -> None:
    """応答済みの要求の取り消しは状態 0 で答える。"""
    kernel_side, agent_side = kernel
    bridge, _sent = physical(agent_side)
    kernel_side.sendall(cmd_unlink(9, 5))
    bridge.on_vhci_readable()
    assert read_reply(kernel_side)[:3] == (wire.RET_UNLINK, 9, wire.STATUS_OK)


def test_iso_in_is_answered_from_backlog(kernel: tuple[socket.socket, socket.socket]) -> None:
    """アイソクロナス IN は蓄えたパケットから記述子ごとに返す。"""
    kernel_side, agent_side = kernel
    bridge, sent = physical(agent_side)
    bridge.on_iso_packets(IsoPackets(DEVICE, 0x81, (b"a" * 300,)))
    kernel_side.sendall(cmd_iso_submit(7, 0x81, (248, 248)))
    bridge.on_vhci_readable()
    assert sent == []
    assert read_reply(kernel_side) == (wire.RET_SUBMIT, 7, 0, 248, 2)
    wire.recv_exact(kernel_side, 248 + 2 * wire.ISO_DESCRIPTOR.size)
    assert bridge.stats.delivered_packets == 2


def test_iso_request_waits_for_packets(kernel: tuple[socket.socket, socket.socket]) -> None:
    """蓄えが無ければ要求を保留し、パケットが届いたら返す。取り消しもできる。"""
    kernel_side, agent_side = kernel
    bridge, _sent = physical(agent_side)
    kernel_side.sendall(cmd_iso_submit(7, 0x81, (248,)))
    bridge.on_vhci_readable()
    kernel_side.sendall(cmd_iso_submit(8, 0x81, (248,)))
    bridge.on_vhci_readable()
    bridge.on_iso_packets(IsoPackets(DEVICE, 0x81, (b"b" * 10,)))
    assert read_reply(kernel_side) == (wire.RET_SUBMIT, 7, 0, 10, 1)
    wire.recv_exact(kernel_side, 10 + wire.ISO_DESCRIPTOR.size)
    kernel_side.sendall(cmd_unlink(9, 8))
    bridge.on_vhci_readable()
    assert read_reply(kernel_side)[:3] == (wire.RET_UNLINK, 9, wire.STATUS_UNLINKED)


def test_backlog_is_bounded_and_cleared_on_set_interface(kernel: tuple[socket.socket, socket.socket]) -> None:
    """溢れた古いパケットは捨て、代替設定の変更で蓄えを空にする。"""
    kernel_side, agent_side = kernel
    bridge, _sent = physical(agent_side)
    bridge.on_iso_packets(IsoPackets(DEVICE, 0x81, (b"c",) * (MAX_BACKLOG_PACKETS + 3)))
    assert bridge.stats.dropped_packets == 3
    kernel_side.sendall(cmd_submit(5, 0x00, 0, SET_INTERFACE_ALT_3))
    bridge.on_vhci_readable()
    assert len(bridge.backlog[0x81]) == 0


def test_iso_out_is_rejected(kernel: tuple[socket.socket, socket.socket]) -> None:
    """アイソクロナス OUT は扱わず、失敗として返す。"""
    kernel_side, agent_side = kernel
    bridge, sent = physical(agent_side)
    kernel_side.sendall(cmd_iso_submit(7, 0x02, (4,), out_data=b"abcd"))
    bridge.on_vhci_readable()
    assert sent == []
    assert read_reply(kernel_side) == (wire.RET_SUBMIT, 7, wire.STATUS_PROTOCOL, 0, 1)


def test_virtual_bridge_relays_both_ways(kernel: tuple[socket.socket, socket.socket]) -> None:
    """仮想機器の中継は、バイト列をそのまま両方向に運ぶ。"""
    kernel_side, agent_side = kernel
    sent: list[Message] = []
    bridge = VirtualBridge(DEVICE, agent_side, sent.append)
    kernel_side.sendall(b"from vhci")
    bridge.on_vhci_readable()
    assert sent == [Tunnel(DEVICE, b"from vhci")]
    bridge.on_tunnel(Tunnel(DEVICE, b"to vhci"))
    assert wire.recv_exact(kernel_side, 7) == b"to vhci"
    assert "16 バイト" in bridge.describe()
    kernel_side.close()
    with pytest.raises(ConnectionError):
        bridge.on_vhci_readable()
