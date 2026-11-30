"""stream_protocol の符号化・復号の試験。"""

from __future__ import annotations

import pytest

from stream_protocol import (
    FRAME_HEADER,
    KIND_TRANSFER_RESULT,
    MAX_FRAME_BODY_BYTES,
    CancelRequest,
    DeviceAdded,
    DeviceId,
    DeviceRemoved,
    FrameReader,
    Heartbeat,
    Hello,
    IsoPackets,
    Message,
    ProtocolError,
    RequestId,
    TransferRequest,
    TransferResult,
    Tunnel,
    decode,
    encode,
)

DEVICE = DeviceId(7)
REQUEST = RequestId(0xDEADBEEF)

ALL_MESSAGES: list[Message] = [
    Hello(1),
    DeviceAdded(DEVICE, 2, False, (1 << 16) | 9, 0x03F0, 0x0FBF),
    DeviceAdded(DEVICE, 3, True, 3, 0x1209, 0x0001),
    DeviceRemoved(DEVICE),
    TransferRequest(DEVICE, REQUEST, 0x80, bytes.fromhex("8006000100001200"), 18, b""),
    TransferRequest(DEVICE, REQUEST, 0x04, bytes(8), 3, b"abc"),
    TransferResult(DEVICE, REQUEST, -32, 0, b""),
    TransferResult(DEVICE, REQUEST, 0, 4, b"data"),
    CancelRequest(DEVICE, REQUEST),
    IsoPackets(DEVICE, 0x81, (b"\x01" * 192, b"", b"\x02" * 3)),
    Tunnel(DEVICE, b"usbip bytes"),
    Heartbeat(),
]


@pytest.mark.parametrize("message", ALL_MESSAGES)
def test_encode_then_feed_restores_message(message: Message) -> None:
    """どのメッセージも、符号化して読み戻すと元に戻る。"""
    assert FrameReader().feed(encode(message)) == [message]


def test_feed_waits_for_complete_frames() -> None:
    """フレームが分割されて届いても、揃った分だけを取り出す。"""
    stream = b"".join(encode(message) for message in ALL_MESSAGES)
    reader = FrameReader()
    restored: list[Message] = []
    for index in range(0, len(stream), 5):
        restored += reader.feed(stream[index : index + 5])
    assert restored == ALL_MESSAGES
    assert reader.feed(b"\x01") == []


def test_unknown_kind_is_rejected() -> None:
    """未知の種別は ProtocolError にする。"""
    with pytest.raises(ProtocolError, match="未知のフレーム種別"):
        decode(99, b"")


def test_truncated_body_is_rejected() -> None:
    """本体が短すぎるフレームは ProtocolError にする。"""
    with pytest.raises(ProtocolError, match="解釈できません"):
        decode(KIND_TRANSFER_RESULT, b"\x00")


def test_oversized_frame_is_rejected() -> None:
    """上限を超える長さを名乗るフレームは、本体を待たずに拒否する。"""
    with pytest.raises(ProtocolError, match="大きすぎます"):
        FrameReader().feed(FRAME_HEADER.pack(1, MAX_FRAME_BODY_BYTES + 1))
