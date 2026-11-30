"""vhci_hcd や usbipd の側を演じる試験用の関数。"""

from __future__ import annotations

import contextlib
import socket
import struct
import threading

import usbip_wire as wire

SET_INTERFACE_ALT_3 = bytes.fromhex("010b030001000000")
GET_DESCRIPTOR = bytes.fromhex("8006000100001200")


def submit_header(seqnum: int, endpoint_address: int, length: int, packets: int, setup: bytes) -> bytes:
    """CMD_SUBMIT の48バイトの見出しを作る。"""
    direction = wire.DIR_IN if endpoint_address & wire.ENDPOINT_DIRECTION_IN else 0
    header = struct.pack(">IIIII", wire.CMD_SUBMIT, seqnum, 0, direction, endpoint_address & 0x0F)
    return header + struct.pack(">IiiIi", 0, length, 0, packets, 0) + setup


def cmd_submit(
    seqnum: int, endpoint_address: int, length: int, setup: bytes = bytes(8), out_data: bytes = b""
) -> bytes:
    """vhci が送るアイソクロナス以外の CMD_SUBMIT を作る。"""
    return submit_header(seqnum, endpoint_address, length, wire.NO_ISO_PACKETS, setup) + out_data


def cmd_iso_submit(
    seqnum: int, endpoint_address: int, iso_lengths: tuple[int, ...], out_data: bytes = b""
) -> bytes:
    """vhci が送るアイソクロナスの CMD_SUBMIT を作る。"""
    header = submit_header(seqnum, endpoint_address, sum(iso_lengths), len(iso_lengths), bytes(8))
    descriptors = b""
    offset = 0
    for iso_length in iso_lengths:
        descriptors += wire.ISO_DESCRIPTOR.pack(offset, iso_length, 0, 0)
        offset += iso_length
    return header + out_data + descriptors


def cmd_unlink(seqnum: int, target_seqnum: int) -> bytes:
    """vhci が送る CMD_UNLINK を作る。"""
    return struct.pack(">IIIIII", wire.CMD_UNLINK, seqnum, 0, 0, 0, target_seqnum) + bytes(24)


def read_reply(sock: socket.socket) -> tuple[int, int, int, int, int]:
    """RET_SUBMIT / RET_UNLINK の見出しを読み、（命令, seqnum, 状態, 長さ, パケット数）を返す。"""
    header = wire.recv_exact(sock, wire.HEADER_SIZE_BYTES)
    command, seqnum = struct.unpack(">II", header[:8])
    status, actual_length, _start, packets = struct.unpack(">iiiI", header[20:36])
    return command, seqnum, status, actual_length, packets


def usb_device_record(
    busid: str, location: tuple[int, int], usb_id: tuple[int, int], interfaces: int
) -> bytes:
    """usbip_usb_device 構造体を作る。"""
    return wire.USB_DEVICE.pack(
        b"/sys/devices/platform/usbip-vudc.0",
        busid.encode(),
        location[0],
        location[1],
        wire.USB_SPEED_HIGH,
        usb_id[0],
        usb_id[1],
        0x0100,
        0,
        0,
        0,
        1,
        1,
        interfaces,
    )


class FakeUsbipd:
    """機器一覧と取り込みに答える usbipd。取り込んだ接続は試験側へ渡す。"""

    def __init__(self, busids: list[str], import_status: int = 0) -> None:
        """公開する busid と、取り込み時に返す状態を受け取る。"""
        self.busids = busids
        self.import_status = import_status
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.imported: list[socket.socket] = []
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        """要求に1つずつ答える。"""
        while True:
            try:
                sock, _address = self.server.accept()
            except OSError:
                return
            self.answer(sock)

    def answer(self, sock: socket.socket) -> None:
        """一覧か取り込みの要求に答える。"""
        _version, code, _status = wire.OP_HEADER.unpack(wire.recv_exact(sock, wire.OP_HEADER.size))
        if code == wire.OP_REQ_DEVLIST:
            reply = wire.OP_HEADER.pack(wire.USBIP_VERSION, wire.OP_REP_DEVLIST, 0)
            reply += wire.DEVLIST_COUNT.pack(len(self.busids))
            for busid in self.busids:
                reply += usb_device_record(busid, (3, 2), (0x1209, 0x0001), 1) + bytes(4)
            sock.sendall(reply)
            sock.close()
            return
        busid = wire.recv_exact(sock, wire.BUSID_SIZE_BYTES).rstrip(b"\0").decode()
        reply = wire.OP_HEADER.pack(wire.USBIP_VERSION, wire.OP_REP_IMPORT, self.import_status)
        if self.import_status == 0:
            reply += usb_device_record(busid, (3, 2), (0x1209, 0x0001), 1)
        sock.sendall(reply)
        if self.import_status == 0:
            self.imported.append(sock)
        else:
            sock.close()

    def close(self) -> None:
        """待ち受けと取り込んだ接続を閉じる。accept で止まっているスレッドも shutdown で起こす。"""
        with contextlib.suppress(OSError):
            self.server.shutdown(socket.SHUT_RDWR)
        self.server.close()
        for sock in self.imported:
            sock.close()
