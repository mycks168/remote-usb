"""device_physical の試験。libusb は fakes の部品で代用する。"""

from __future__ import annotations

import pytest
import usb1
from fakes import FakeContext, FakeHandle, FakeTransfer, FakeUsbDevice, microphone
from usbip_helpers import GET_DESCRIPTOR, SET_INTERFACE_ALT_3

import usbip_wire as wire
from device_physical import ISO_TRANSFERS, PhysicalDevice
from stream_protocol import DeviceId, IsoPackets, Message, RequestId, TransferRequest, TransferResult

DEVICE = DeviceId(1)
SET_CONFIGURATION = bytes.fromhex("0009010000000000")
CLEAR_HALT_0X84 = bytes.fromhex("0201000084000000")
VENDOR_OUT = bytes.fromhex("4001000000000300")
SET_INTERFACE_ALT_0 = bytes.fromhex("010b000001000000")


def open_device(device: FakeUsbDevice | None = None) -> tuple[PhysicalDevice, FakeHandle, list[Message]]:
    """試験用の機器を開く。"""
    usb_device = device or microphone()
    context = FakeContext([usb_device])
    sent: list[Message] = []
    physical = PhysicalDevice(DEVICE, context, usb_device.open(), sent.append)
    return physical, usb_device.handle, sent


def request(
    request_id: int, endpoint: int, setup: bytes = bytes(8), length: int = 0, data: bytes = b""
) -> TransferRequest:
    """接続側からの依頼を作る。"""
    return TransferRequest(DEVICE, RequestId(request_id), endpoint, setup, length, data)


def last_transfer(handle: FakeHandle) -> FakeTransfer:
    """最後に作られた転送を返す。"""
    return handle.transfers[-1]


def test_open_claims_all_interfaces() -> None:
    """開くと全インタフェースを確保し、速度を USB/IP の値で返す。"""
    physical, handle, _sent = open_device()
    assert [call for call in handle.calls if call[0] == "claim"] == [("claim", (n,)) for n in range(4)]
    assert physical.usbip_speed() == wire.USB_SPEED_FULL


def test_unsupported_speed_is_rejected() -> None:
    """SuperSpeed の機器は扱わない。"""
    physical, _handle, _sent = open_device(FakeUsbDevice([], speed=usb1.SPEED_SUPER))
    with pytest.raises(RuntimeError, match="速度"):
        physical.usbip_speed()


def test_standard_requests_use_libusb_api() -> None:
    """SET_CONFIGURATION・SET_INTERFACE・CLEAR_FEATURE は libusb の API で行い、すぐ答える。"""
    physical, handle, sent = open_device()
    physical.on_request(request(1, 0x00, SET_CONFIGURATION))
    physical.on_request(request(2, 0x00, CLEAR_HALT_0X84))
    physical.on_request(request(3, 0x00, SET_INTERFACE_ALT_3))
    assert [message.status for message in sent if isinstance(message, TransferResult)] == [0, 0, 0]
    assert ("clear_halt", (0x84,)) in handle.calls
    assert ("alt", (1, 3)) in handle.calls
    assert len(physical.streams[1][0].transfers) == ISO_TRANSFERS


def test_failed_standard_request_returns_errno() -> None:
    """libusb の例外は errno にして返す。"""
    physical, handle, sent = open_device()
    handle.errors["alt"] = usb1.USBErrorPipe()
    physical.on_request(request(1, 0x00, SET_INTERFACE_ALT_3))
    handle.errors["clear_halt"] = usb1.USBErrorIO()
    physical.on_request(request(2, 0x00, CLEAR_HALT_0X84))
    assert [message.status for message in sent if isinstance(message, TransferResult)] == [
        wire.STATUS_STALL,
        wire.STATUS_PROTOCOL,
    ]


def test_control_in_returns_received_data() -> None:
    """その他の制御 IN は非同期に実行し、受け取ったデータを返す。"""
    physical, handle, sent = open_device()
    physical.on_request(request(5, 0x80, GET_DESCRIPTOR, 18))
    transfer = last_transfer(handle)
    assert transfer.setup_kind == "control"
    assert transfer.setup_arguments == (0x80, 0x06, 0x0100, 0, 18)
    transfer.complete(data=b"\x12\x01")
    assert sent == [TransferResult(DEVICE, RequestId(5), 0, 2, b"\x12\x01")]


def test_control_out_sends_data_and_reports_stall() -> None:
    """制御 OUT はデータを渡し、STALL は -EPIPE で返す。"""
    physical, handle, sent = open_device()
    physical.on_request(request(6, 0x00, VENDOR_OUT, 3, b"abc"))
    transfer = last_transfer(handle)
    assert transfer.setup_arguments[-1] == b"abc"
    transfer.complete(usb1.TRANSFER_STALL)
    assert sent == [TransferResult(DEVICE, RequestId(6), wire.STATUS_STALL, 0, b"")]


def test_bulk_and_interrupt_transfers() -> None:
    """バルクとインタラプトは記述子の種類に合わせて投入し、終わった転送は再利用する。"""
    physical, handle, sent = open_device()
    physical.on_request(request(7, 0x84, length=64))
    bulk_in = last_transfer(handle)
    assert (bulk_in.setup_kind, bulk_in.setup_arguments) == ("bulk", (0x84, 64))
    bulk_in.complete(data=b"$GPGGA")
    physical.on_request(request(8, 0x04, length=2, data=b"hi"))
    assert last_transfer(handle) is bulk_in
    assert bulk_in.setup_arguments == (0x04, b"hi")
    bulk_in.complete(data=b"")
    physical.on_request(request(9, 0x83, length=8))
    assert last_transfer(handle).setup_kind == "interrupt"
    assert sent[0] == TransferResult(DEVICE, RequestId(7), 0, 6, b"$GPGGA")


def test_unknown_or_iso_endpoint_is_rejected() -> None:
    """現在の代替設定に無いエンドポイントやアイソクロナスへの依頼は失敗で返す。"""
    physical, _handle, sent = open_device()
    physical.on_request(request(1, 0x81, length=248))
    physical.on_request(request(2, 0x05, length=64))
    assert [message.status for message in sent if isinstance(message, TransferResult)] == [
        wire.STATUS_PROTOCOL,
        wire.STATUS_PROTOCOL,
    ]


def test_submit_failure_is_reported() -> None:
    """投入に失敗したらすぐ errno を返し、転送は再利用に回す。"""
    physical, handle, sent = open_device()
    physical.on_request(request(1, 0x84, length=64))
    transfer = last_transfer(handle)
    transfer.complete(data=b"")
    transfer.submit_error = usb1.USBErrorNoDevice()
    physical.on_request(request(2, 0x84, length=64))
    assert sent[-1] == TransferResult(DEVICE, RequestId(2), wire.STATUS_NO_DEVICE, 0, b"")
    assert physical.idle_transfers == [transfer]


def test_cancel_drops_the_result() -> None:
    """取り消した転送の結果は送らない。終わった依頼の取り消しは何もしない。"""
    physical, handle, sent = open_device()
    physical.on_request(request(1, 0x84, length=64))
    physical.cancel(RequestId(1))
    physical.cancel(RequestId(99))
    last_transfer(handle).complete(usb1.TRANSFER_CANCELLED)
    assert sent == []


def test_cancel_failure_is_tolerated() -> None:
    """取り消しに失敗しても例外を出さない。"""
    physical, handle, _sent = open_device()
    physical.on_request(request(1, 0x84, length=64))
    last_transfer(handle).cancel_error = usb1.USBErrorNotFound()
    physical.cancel(RequestId(1))


def test_iso_stream_sends_packets_and_resubmits() -> None:
    """アイソクロナス IN は届いたパケットだけを送り、すぐ再投入する。"""
    physical, _handle, sent = open_device()
    physical.on_request(request(1, 0x00, SET_INTERFACE_ALT_3))
    stream = physical.streams[1][0]
    transfer = stream.transfers[0]
    assert transfer.setup_arguments == (0x81, 248 * 8, (248,) * 8)
    transfer.iso_results = [
        (usb1.TRANSFER_COMPLETED, b"pcm"),
        (usb1.TRANSFER_COMPLETED, b""),
        (usb1.TRANSFER_ERROR, b""),
    ]
    transfer.complete()
    assert sent[-1] == IsoPackets(DEVICE, 0x81, (b"pcm",))
    assert transfer.is_submitted
    assert stream.failed_packets == 1
    transfer.iso_results = [(usb1.TRANSFER_COMPLETED, b"")]
    transfer.complete()
    assert isinstance(sent[-1], IsoPackets)
    transfer.complete(usb1.TRANSFER_ERROR)
    assert not transfer.is_submitted
    stream.cancel()
    assert transfer.status == usb1.TRANSFER_ERROR


def test_set_interface_back_to_zero_stops_stream() -> None:
    """代替設定 0 に戻すと読み取りを止め、転送が戻るまで待つ。"""
    physical, _handle, _sent = open_device()
    physical.on_request(request(1, 0x00, SET_INTERFACE_ALT_3))
    stream = physical.streams[1][0]
    physical.on_request(request(2, 0x00, SET_INTERFACE_ALT_0))
    assert stream.is_drained()
    assert 1 not in physical.streams


def test_close_releases_everything() -> None:
    """閉じると、読み取りと依頼を止め、代替設定を戻してインタフェースを解放する。"""
    physical, handle, _sent = open_device()
    physical.on_request(request(1, 0x00, SET_INTERFACE_ALT_3))
    physical.on_request(request(2, 0x84, length=64))
    handle.errors["release"] = usb1.USBErrorNoDevice()
    physical.close()
    assert ("alt", (1, 0)) in handle.calls
    assert handle.calls[-1] == ("close", ())
    assert physical.pending == {}
