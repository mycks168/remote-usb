"""公開側と接続側の間（Wi-Fi 上）に流すフレームの形式。

USB/IP と違い、アイソクロナス IN は公開側が実機から読み続けて押し出す。
接続側はその蓄えから vhci_hcd の要求に即答するので、往復時間の揺らぎが音の欠落にならない。
それ以外の転送は要求と結果を1対1で中継する。

フレーム: 種別(1バイト) + 本体長(4バイト) + 本体。整数はすべてビッグエンディアン。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import NewType

PROTOCOL_VERSION = 1

# 本体長の上限。壊れたデータで巨大なメモリ確保をしないための安全弁
MAX_FRAME_BODY_BYTES = 1 << 20

DeviceId = NewType("DeviceId", int)
RequestId = NewType("RequestId", int)

FRAME_HEADER = struct.Struct(">BI")
HELLO = struct.Struct(">H")
DEVICE_ADDED = struct.Struct(">HB?IHH")
DEVICE_REMOVED = struct.Struct(">H")
TRANSFER_REQUEST = struct.Struct(">HIB8sI")
TRANSFER_RESULT = struct.Struct(">HIiI")
CANCEL_REQUEST = struct.Struct(">HI")
ISO_PACKETS = struct.Struct(">HBH")
PACKET_LENGTH = struct.Struct(">H")
TUNNEL = struct.Struct(">H")

KIND_HELLO = 1
KIND_DEVICE_ADDED = 2
KIND_DEVICE_REMOVED = 3
KIND_TRANSFER_REQUEST = 4
KIND_TRANSFER_RESULT = 5
KIND_CANCEL_REQUEST = 6
KIND_ISO_PACKETS = 7
KIND_TUNNEL = 8
KIND_HEARTBEAT = 9


class ProtocolError(ValueError):
    """相手から解釈できないフレームが届いた。"""


@dataclass(frozen=True)
class Hello:
    """公開側 → 接続側: 接続直後に送るプロトコルの版。"""

    version: int


@dataclass(frozen=True)
class DeviceAdded:
    """公開側 → 接続側: 機器が使えるようになった。speed は USB/IP の速度値。

    is_virtual が真の機器は、公開側の usbipd との USB/IP をそのまま Tunnel で運ぶ。
    """

    device_id: DeviceId
    speed: int
    is_virtual: bool
    devid: int
    vendor_id: int
    product_id: int


@dataclass(frozen=True)
class DeviceRemoved:
    """公開側 → 接続側: 機器が外れた。"""

    device_id: DeviceId


@dataclass(frozen=True)
class TransferRequest:
    """接続側 → 公開側: アイソクロナス以外の転送の依頼。endpoint_address は方向ビット付き。"""

    device_id: DeviceId
    request_id: RequestId
    endpoint_address: int
    setup: bytes
    buffer_length_bytes: int
    out_data: bytes


@dataclass(frozen=True)
class TransferResult:
    """公開側 → 接続側: 転送の結果。status は Linux の errno（負値）か 0。"""

    device_id: DeviceId
    request_id: RequestId
    status: int
    actual_length_bytes: int
    in_data: bytes


@dataclass(frozen=True)
class CancelRequest:
    """接続側 → 公開側: 依頼済みの転送の取り消し。結果はもう返さなくてよい。"""

    device_id: DeviceId
    request_id: RequestId


@dataclass(frozen=True)
class IsoPackets:
    """公開側 → 接続側: 実機から読んだアイソクロナス IN のパケット列（境界を保つ）。"""

    device_id: DeviceId
    endpoint_address: int
    packets: tuple[bytes, ...]


@dataclass(frozen=True)
class Tunnel:
    """双方向: 仮想機器（usbip-vudc）との USB/IP のバイト列をそのまま運ぶ。"""

    device_id: DeviceId
    data: bytes


@dataclass(frozen=True)
class Heartbeat:
    """双方向: 通信が止まっていないことを知らせる。"""


Message = (
    Hello
    | DeviceAdded
    | DeviceRemoved
    | TransferRequest
    | TransferResult
    | CancelRequest
    | IsoPackets
    | Tunnel
    | Heartbeat
)


def encode_iso_packets(message: IsoPackets) -> bytes:
    """パケット列を、長さ付きで連結した本体にする。"""
    parts = [ISO_PACKETS.pack(message.device_id, message.endpoint_address, len(message.packets))]
    for packet in message.packets:
        parts += [PACKET_LENGTH.pack(len(packet)), packet]
    return b"".join(parts)


def encode_device_added(message: DeviceAdded) -> bytes:
    """機器の追加通知の本体を作る。"""
    return DEVICE_ADDED.pack(
        message.device_id,
        message.speed,
        message.is_virtual,
        message.devid,
        message.vendor_id,
        message.product_id,
    )


def encode_transfer_request(message: TransferRequest) -> bytes:
    """転送の依頼の本体を作る。"""
    header = TRANSFER_REQUEST.pack(
        message.device_id,
        message.request_id,
        message.endpoint_address,
        message.setup,
        message.buffer_length_bytes,
    )
    return header + message.out_data


def encode_transfer_result(message: TransferResult) -> bytes:
    """転送の結果の本体を作る。"""
    header = TRANSFER_RESULT.pack(
        message.device_id, message.request_id, message.status, message.actual_length_bytes
    )
    return header + message.in_data


def encode_body(message: Message) -> tuple[int, bytes]:
    """メッセージの種別と本体を作る。"""
    match message:
        case DeviceAdded():
            return KIND_DEVICE_ADDED, encode_device_added(message)
        case TransferRequest():
            return KIND_TRANSFER_REQUEST, encode_transfer_request(message)
        case TransferResult():
            return KIND_TRANSFER_RESULT, encode_transfer_result(message)
        case IsoPackets():
            return KIND_ISO_PACKETS, encode_iso_packets(message)
        case Tunnel():
            return KIND_TUNNEL, TUNNEL.pack(message.device_id) + message.data
    return encode_small_message(message)


def encode_small_message(message: Hello | DeviceRemoved | CancelRequest | Heartbeat) -> tuple[int, bytes]:
    """固定長の小さなメッセージの種別と本体を作る。"""
    match message:
        case Hello():
            return KIND_HELLO, HELLO.pack(message.version)
        case DeviceRemoved():
            return KIND_DEVICE_REMOVED, DEVICE_REMOVED.pack(message.device_id)
        case CancelRequest():
            return KIND_CANCEL_REQUEST, CANCEL_REQUEST.pack(message.device_id, message.request_id)
    return KIND_HEARTBEAT, b""


def encode(message: Message) -> bytes:
    """メッセージを1フレームのバイト列にする。"""
    kind, body = encode_body(message)
    return FRAME_HEADER.pack(kind, len(body)) + body


def decode_iso_packets(body: bytes) -> IsoPackets:
    """長さ付きで連結されたパケット列を復元する。"""
    device_id, endpoint_address, count = ISO_PACKETS.unpack_from(body)
    position = ISO_PACKETS.size
    packets = []
    for _ in range(count):
        (length,) = PACKET_LENGTH.unpack_from(body, position)
        position += PACKET_LENGTH.size
        packets.append(body[position : position + length])
        position += length
    return IsoPackets(DeviceId(device_id), endpoint_address, tuple(packets))


def decode_transfer_request(body: bytes) -> TransferRequest:
    """転送の依頼を復元する。"""
    device_id, request_id, endpoint_address, setup, length = TRANSFER_REQUEST.unpack_from(body)
    out_data = body[TRANSFER_REQUEST.size :]
    return TransferRequest(
        DeviceId(device_id), RequestId(request_id), endpoint_address, setup, length, out_data
    )


def decode_transfer_result(body: bytes) -> TransferResult:
    """転送の結果を復元する。"""
    device_id, request_id, status, actual_length = TRANSFER_RESULT.unpack_from(body)
    in_data = body[TRANSFER_RESULT.size :]
    return TransferResult(DeviceId(device_id), RequestId(request_id), status, actual_length, in_data)


def decode_device_added(body: bytes) -> DeviceAdded:
    """機器の追加通知を復元する。"""
    device_id, speed, is_virtual, devid, vendor_id, product_id = DEVICE_ADDED.unpack(body)
    return DeviceAdded(DeviceId(device_id), speed, is_virtual, devid, vendor_id, product_id)


def decode_small_message(kind: int, body: bytes) -> Message:
    """固定長の小さなメッセージを復元する。"""
    if kind == KIND_HELLO:
        return Hello(HELLO.unpack(body)[0])
    if kind == KIND_DEVICE_REMOVED:
        return DeviceRemoved(DeviceId(DEVICE_REMOVED.unpack(body)[0]))
    if kind == KIND_CANCEL_REQUEST:
        device_id, request_id = CANCEL_REQUEST.unpack(body)
        return CancelRequest(DeviceId(device_id), RequestId(request_id))
    if kind == KIND_HEARTBEAT:
        return Heartbeat()
    raise ProtocolError(f"未知のフレーム種別です: {kind}")


def decode(kind: int, body: bytes) -> Message:
    """フレームの本体をメッセージに戻す。長さが合わないときは ProtocolError にする。"""
    try:
        if kind == KIND_DEVICE_ADDED:
            return decode_device_added(body)
        if kind == KIND_TRANSFER_REQUEST:
            return decode_transfer_request(body)
        if kind == KIND_TRANSFER_RESULT:
            return decode_transfer_result(body)
        if kind == KIND_ISO_PACKETS:
            return decode_iso_packets(body)
        if kind == KIND_TUNNEL:
            return Tunnel(DeviceId(TUNNEL.unpack_from(body)[0]), body[TUNNEL.size :])
        return decode_small_message(kind, body)
    except struct.error as error:
        raise ProtocolError(
            f"フレーム種別 {kind} の本体（{len(body)} バイト）を解釈できません: {error}"
        ) from error


class FrameReader:
    """受信したバイト列を貯め、完成したフレームだけをメッセージにして取り出す。"""

    def __init__(self) -> None:
        """空の受信バッファを用意する。"""
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[Message]:
        """受信データを追加し、完成したメッセージを返す。"""
        self.buffer += data
        messages = []
        while len(self.buffer) >= FRAME_HEADER.size:
            kind, length = FRAME_HEADER.unpack_from(self.buffer)
            if length > MAX_FRAME_BODY_BYTES:
                raise ProtocolError(f"フレームが大きすぎます: {length} バイト")
            end = FRAME_HEADER.size + length
            if len(self.buffer) < end:
                break
            messages.append(decode(kind, bytes(self.buffer[FRAME_HEADER.size : end])))
            del self.buffer[:end]
        return messages
