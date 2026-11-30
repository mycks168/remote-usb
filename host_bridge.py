"""接続側で、vhci_hcd の1ポートと公開側の1機器をつなぐ。"""

from __future__ import annotations

import socket
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import usbip_wire as wire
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

# 1パケット = フルスピードで 1ms。超えた分は古い方から捨て、遅れが溜まり続けないようにする
MAX_BACKLOG_PACKETS = 500
RECEIVE_SIZE_BYTES = 65536
SET_INTERFACE_SETUP_PREFIX = bytes([0x01, 0x0B])

Sender = Callable[[Message], None]


@dataclass
class BridgeStats:
    """機器ごとの中継の集計値。"""

    received_packets: int = 0
    delivered_packets: int = 0
    dropped_packets: int = 0
    max_backlog_packets: int = 0
    requests: int = 0


class PhysicalBridge:
    """実機を中継する。アイソクロナス IN は蓄えから即答し、それ以外は公開側に依頼する。"""

    def __init__(self, device_id: DeviceId, vhci: socket.socket, send: Sender) -> None:
        """vhci 側のソケットと、公開側へ送る関数を受け取る。"""
        self.device_id = device_id
        self.vhci = vhci
        self.send = send
        self.pending_remote: dict[int, wire.Submit] = {}
        self.pending_iso: dict[int, deque[wire.Submit]] = {}
        self.backlog: dict[int, deque[bytes]] = {}
        self.stats = BridgeStats()

    def on_vhci_readable(self) -> None:
        """vhci からの命令を1つ読み、転送の種類ごとに振り分ける。"""
        command = wire.read_command(self.vhci)
        if isinstance(command, wire.Unlink):
            self.unlink(command)
        elif command.is_iso and command.is_in:
            self.pending_iso.setdefault(command.endpoint_address, deque()).append(command)
            self.deliver_iso(command.endpoint_address)
        elif command.is_iso:
            self.reject_iso_out(command)
        else:
            self.forward(command)

    def reject_iso_out(self, command: wire.Submit) -> None:
        """アイソクロナス OUT（再生）は扱わないので、全パケットを失敗として返す。"""
        results = [wire.IsoResult(descriptor, b"") for descriptor in command.iso_descriptors]
        wire.send_iso_ret_submit(self.vhci, command.seqnum, wire.STATUS_PROTOCOL, results)

    def forward(self, command: wire.Submit) -> None:
        """公開側に転送を依頼する。代替設定が変わるときは古い音を捨てる。"""
        self.stats.requests += 1
        if command.endpoint == 0 and command.setup.startswith(SET_INTERFACE_SETUP_PREFIX):
            for packets in self.backlog.values():
                packets.clear()
        self.pending_remote[command.seqnum] = command
        self.send(
            TransferRequest(
                self.device_id,
                RequestId(command.seqnum),
                command.endpoint_address,
                command.setup,
                command.buffer_length_bytes,
                command.out_data,
            )
        )

    def unlink(self, command: wire.Unlink) -> None:
        """取り消しに答える。未応答なら即座に取り消し済みと返し、公開側にも取り消しを伝える。

        取り消し済みと返した要求に後から RET_SUBMIT を返すと vhci が接続を切るため、
        その後に届いた公開側の結果は捨てる。
        """
        target = command.target_seqnum
        is_found = False
        if self.pending_remote.pop(target, None) is not None:
            self.send(CancelRequest(self.device_id, RequestId(target)))
            is_found = True
        for waiting in self.pending_iso.values():
            for submit in [submit for submit in waiting if submit.seqnum == target]:
                waiting.remove(submit)
                is_found = True
        status = wire.STATUS_UNLINKED if is_found else wire.STATUS_OK
        wire.send_ret_unlink(self.vhci, command.seqnum, status)

    def on_result(self, message: TransferResult) -> None:
        """公開側の結果を vhci に返す。取り消し済みの要求の結果は捨てる。"""
        submit = self.pending_remote.pop(message.request_id, None)
        if submit is None:
            return
        if submit.is_in:
            data = message.in_data[: submit.buffer_length_bytes]
            wire.send_ret_submit(self.vhci, submit.seqnum, message.status, data, len(data))
        else:
            wire.send_ret_submit(self.vhci, submit.seqnum, message.status, b"", message.actual_length_bytes)

    def on_iso_packets(self, message: IsoPackets) -> None:
        """届いたパケットを蓄え、待っている要求に返す。溢れた分は古い方から捨てる。"""
        backlog = self.backlog.setdefault(message.endpoint_address, deque())
        backlog.extend(message.packets)
        self.stats.received_packets += len(message.packets)
        while len(backlog) > MAX_BACKLOG_PACKETS:
            backlog.popleft()
            self.stats.dropped_packets += 1
        self.stats.max_backlog_packets = max(self.stats.max_backlog_packets, len(backlog))
        self.deliver_iso(message.endpoint_address)

    def deliver_iso(self, endpoint_address: int) -> None:
        """蓄えがある限り、待っている要求の各記述子にパケットを1つずつ割り当てて返す。"""
        waiting = self.pending_iso.get(endpoint_address)
        backlog = self.backlog.get(endpoint_address)
        while waiting and backlog:
            submit = waiting.popleft()
            results = []
            for descriptor in submit.iso_descriptors:
                data = backlog.popleft()[: descriptor.length] if backlog else b""
                results.append(wire.IsoResult(descriptor, data))
            self.stats.delivered_packets += len(results)
            wire.send_iso_ret_submit(self.vhci, submit.seqnum, wire.STATUS_OK, results)

    def describe(self) -> str:
        """記録用に集計値を文字列にする。1パケット = 1ms。"""
        stats = self.stats
        current = sum(len(packets) for packets in self.backlog.values())
        return (
            f"音声パケット 受信 {stats.received_packets} 返却 {stats.delivered_packets}"
            f" 破棄 {stats.dropped_packets} 蓄え {current} ms（最大 {stats.max_backlog_packets} ms）"
            f" 依頼 {stats.requests}"
        )


class VirtualBridge:
    """仮想機器を中継する。USB/IP のバイト列を加工せずに運ぶ。"""

    def __init__(self, device_id: DeviceId, vhci: socket.socket, send: Sender) -> None:
        """vhci 側のソケットと、公開側へ送る関数を受け取る。"""
        self.device_id = device_id
        self.vhci = vhci
        self.send = send
        self.relayed_bytes = 0

    def on_vhci_readable(self) -> None:
        """vhci からのバイト列を公開側へ送る。"""
        data = self.vhci.recv(RECEIVE_SIZE_BYTES)
        if not data:
            raise ConnectionError("vhci 側のソケットが閉じました")
        self.relayed_bytes += len(data)
        self.send(Tunnel(self.device_id, data))

    def on_tunnel(self, message: Tunnel) -> None:
        """公開側からのバイト列を vhci へ渡す。"""
        self.relayed_bytes += len(message.data)
        self.vhci.sendall(message.data)

    def describe(self) -> str:
        """記録用に集計値を文字列にする。"""
        return f"中継 {self.relayed_bytes} バイト"


Bridge = PhysicalBridge | VirtualBridge
