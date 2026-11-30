"""USB/IP 形式の読み書き。

接続側では vhci_hcd に渡したローカルソケットとの間で、公開側では同じ機械の usbipd（仮想機器）
との間でだけ使う。Wi-Fi 上には流さない。値は Linux drivers/usb/usbip/usbip_common.h に合わせている。
"""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass

CMD_SUBMIT = 1
CMD_UNLINK = 2
RET_SUBMIT = 3
RET_UNLINK = 4
DIR_IN = 1
HEADER_SIZE_BYTES = 48
ISO_DESCRIPTOR = struct.Struct(">IIIi")
NO_ISO_PACKETS = 0xFFFFFFFF
ENDPOINT_DIRECTION_IN = 0x80

# USB/IP（カーネルの usb_device_speed）の速度値
USB_SPEED_LOW = 1
USB_SPEED_FULL = 2
USB_SPEED_HIGH = 3

# Linux の errno（vhci には負値で返す）
STATUS_OK = 0
STATUS_NO_DEVICE = -19
STATUS_STALL = -32
STATUS_OVERFLOW = -75
STATUS_PROTOCOL = -71
STATUS_UNLINKED = -104
STATUS_TIMED_OUT = -110

# 機器一覧・取り込みの要求（usbipd との最初のやりとり）
USBIP_VERSION = 0x0111
OP_REQ_DEVLIST = 0x8005
OP_REP_DEVLIST = 0x0005
OP_REQ_IMPORT = 0x8003
OP_REP_IMPORT = 0x0003
OP_HEADER = struct.Struct(">HHI")
DEVLIST_COUNT = struct.Struct(">I")
BUSID_SIZE_BYTES = 32
# usbip_usb_device: path[256] busid[32] busnum devnum speed idVendor idProduct bcdDevice + 6バイト
USB_DEVICE = struct.Struct(">256s32sIIIHHHBBBBBB")
INTERFACE_SIZE_BYTES = 4
NUM_INTERFACES_INDEX = -1
DEVID_BUSNUM_SHIFT = 16


@dataclass(frozen=True)
class IsoDescriptor:
    """アイソクロナス転送の1パケット分の位置と長さ。"""

    offset: int
    length: int


@dataclass(frozen=True)
class Submit:
    """vhci から届いた CMD_SUBMIT。"""

    seqnum: int
    direction: int
    endpoint: int
    buffer_length_bytes: int
    setup: bytes
    out_data: bytes
    iso_descriptors: tuple[IsoDescriptor, ...]

    @property
    def is_iso(self) -> bool:
        """アイソクロナス転送かどうか。"""
        return bool(self.iso_descriptors)

    @property
    def is_in(self) -> bool:
        """機器からホストへの転送かどうか。"""
        return self.direction == DIR_IN

    @property
    def endpoint_address(self) -> int:
        """方向ビット付きのエンドポイント番号。"""
        return self.endpoint | (ENDPOINT_DIRECTION_IN if self.is_in else 0)


@dataclass(frozen=True)
class Unlink:
    """vhci から届いた CMD_UNLINK。"""

    seqnum: int
    target_seqnum: int


@dataclass(frozen=True)
class IsoResult:
    """アイソクロナス転送で返す1パケット分の結果。"""

    descriptor: IsoDescriptor
    data: bytes


@dataclass(frozen=True)
class ExportedDevice:
    """usbipd が公開している機器。"""

    busid: str
    devid: int
    speed: int
    vendor_id: int
    product_id: int


def recv_exact(sock: socket.socket, size_bytes: int) -> bytes:
    """指定バイト数を受け取るまで読む。相手が閉じたら ConnectionError にする。"""
    chunks = bytearray()
    while len(chunks) < size_bytes:
        chunk = sock.recv(size_bytes - len(chunks))
        if not chunk:
            raise ConnectionError("USB/IP のソケットが閉じました")
        chunks += chunk
    return bytes(chunks)


def read_iso_descriptors(sock: socket.socket, packets: int) -> tuple[IsoDescriptor, ...]:
    """CMD_SUBMIT の後ろに付くアイソクロナス記述子を読む。"""
    if packets in (0, NO_ISO_PACKETS):
        return ()
    raw = recv_exact(sock, packets * ISO_DESCRIPTOR.size)
    return tuple(
        IsoDescriptor(offset, length) for offset, length, _actual, _status in ISO_DESCRIPTOR.iter_unpack(raw)
    )


def read_command(sock: socket.socket) -> Submit | Unlink:
    """USB/IP の命令を1つ読む。OUT のデータとアイソクロナス記述子も読み切る。"""
    header = recv_exact(sock, HEADER_SIZE_BYTES)
    command, seqnum, _devid, direction, endpoint = struct.unpack(">IIIII", header[:20])
    if command == CMD_UNLINK:
        return Unlink(seqnum, struct.unpack(">I", header[20:24])[0])
    if command != CMD_SUBMIT:
        raise ConnectionError(f"vhci から想定外の命令が届きました: {command}")
    _flags, length, _start, packets, _interval = struct.unpack(">IiiIi", header[20:40])
    out_data = recv_exact(sock, length) if direction != DIR_IN and length > 0 else b""
    descriptors = read_iso_descriptors(sock, packets)
    return Submit(seqnum, direction, endpoint, length, header[40:48], out_data, descriptors)


def ret_submit_header(seqnum: int, status: int, actual_length: int, packets: int) -> bytes:
    """RET_SUBMIT の48バイトの見出しを作る。"""
    header = struct.pack(">IIIII", RET_SUBMIT, seqnum, 0, 0, 0)
    return header + struct.pack(">iiiii", status, actual_length, 0, packets, 0) + bytes(8)


def send_ret_submit(sock: socket.socket, seqnum: int, status: int, data: bytes, actual_length: int) -> None:
    """アイソクロナス以外の RET_SUBMIT を返す。IN の場合だけ data を後ろに付ける。"""
    sock.sendall(ret_submit_header(seqnum, status, actual_length, 0) + data)


def send_iso_ret_submit(sock: socket.socket, seqnum: int, status: int, results: list[IsoResult]) -> None:
    """アイソクロナスの RET_SUBMIT を返す。データは詰めて送り、vhci が記述子の位置へ並べ直す。"""
    data = b"".join(result.data for result in results)
    descriptors = b"".join(
        ISO_DESCRIPTOR.pack(result.descriptor.offset, result.descriptor.length, len(result.data), status)
        for result in results
    )
    sock.sendall(ret_submit_header(seqnum, status, len(data), len(results)) + data + descriptors)


def send_ret_unlink(sock: socket.socket, seqnum: int, status: int) -> None:
    """RET_UNLINK を返す。"""
    sock.sendall(struct.pack(">IIIIIi", RET_UNLINK, seqnum, 0, 0, 0, status) + bytes(24))


def read_op_reply(sock: socket.socket, expected_code: int) -> int:
    """usbipd からの応答の見出しを読み、状態値を返す。"""
    _version, code, status = OP_HEADER.unpack(recv_exact(sock, OP_HEADER.size))
    if code != expected_code:
        raise ConnectionError(f"usbipd から想定外の応答が届きました: 0x{code:04x}")
    return int(status)


def parse_usb_device(raw: bytes) -> ExportedDevice:
    """usbip_usb_device 構造体を読む。"""
    fields = USB_DEVICE.unpack(raw)
    busid = fields[1].split(b"\0", 1)[0].decode()
    busnum, devnum, speed, vendor_id, product_id = fields[2:7]
    return ExportedDevice(busid, (busnum << DEVID_BUSNUM_SHIFT) | devnum, speed, vendor_id, product_id)


def request_device_list(sock: socket.socket) -> list[ExportedDevice]:
    """usbipd に公開中の機器一覧を問い合わせる。"""
    sock.sendall(OP_HEADER.pack(USBIP_VERSION, OP_REQ_DEVLIST, 0))
    read_op_reply(sock, OP_REP_DEVLIST)
    (count,) = DEVLIST_COUNT.unpack(recv_exact(sock, DEVLIST_COUNT.size))
    devices = []
    for _ in range(count):
        raw = recv_exact(sock, USB_DEVICE.size)
        devices.append(parse_usb_device(raw))
        recv_exact(sock, raw[NUM_INTERFACES_INDEX] * INTERFACE_SIZE_BYTES)
    return devices


def request_import(sock: socket.socket, busid: str) -> ExportedDevice:
    """usbipd に機器の取り込みを申し込む。成功後のソケットはその機器の USB/IP の通り道になる。"""
    request = OP_HEADER.pack(USBIP_VERSION, OP_REQ_IMPORT, 0) + busid.encode().ljust(BUSID_SIZE_BYTES, b"\0")
    sock.sendall(request)
    status = read_op_reply(sock, OP_REP_IMPORT)
    if status != 0:
        raise ConnectionError(f"usbipd が {busid} の取り込みを拒否しました（状態 {status}）")
    return parse_usb_device(recv_exact(sock, USB_DEVICE.size))
