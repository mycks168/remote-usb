"""libusb（python-libusb1）の代わりに使う試験用の部品。

実機が無くても、転送の投入・完了・取り消しの流れを再現できるようにする。
python-libusb1 のメソッド名は camelCase なので、同じ名前をインスタンス属性として公開する。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import usb1

Callback = Callable[["FakeTransfer"], None]


def fake_endpoint(address: int, transfer_type: int, max_packet_bytes: int) -> FakeDescriptor:
    """記述子のエンドポイントを作る。"""
    return FakeDescriptor(
        {"getAddress": address, "getAttributes": transfer_type, "getMaxPacketSize": max_packet_bytes}
    )


class FakeDescriptor:
    """値を返すだけのメソッドを持つ記述子。"""

    def __init__(self, values: dict[str, int]) -> None:
        """メソッド名と返す値の組を受け取る。"""
        for name, value in values.items():
            setattr(self, name, lambda value=value: value)


class FakeSetting:
    """インタフェースの代替設定1つ。"""

    def __init__(self, number: int, alt_setting: int, endpoints: list[FakeDescriptor]) -> None:
        """番号とエンドポイントを受け取る。"""
        self.endpoints = endpoints
        self.getNumber = lambda: number
        self.getAlternateSetting = lambda: alt_setting

    def __iter__(self) -> Iterator[FakeDescriptor]:
        """エンドポイントを順に返す。"""
        return iter(self.endpoints)


@dataclass
class FakeTransfer:
    """投入と完了を手で進められる転送。"""

    iso_packets: int = 0
    is_submitted: bool = False
    submit_error: usb1.USBError | None = None
    cancel_error: usb1.USBError | None = None
    status: int = usb1.TRANSFER_COMPLETED
    actual_length: int = 0
    buffer: bytes = b""
    iso_results: list[tuple[int, bytes]] = field(default_factory=list)
    callback: Callback | None = None
    user_data: object = None
    setup_kind: str = ""
    setup_arguments: tuple[object, ...] = ()

    def __post_init__(self) -> None:
        """python-libusb1 と同じ名前のメソッドを用意する。"""
        self.setBulk = self.set_bulk
        self.setInterrupt = self.set_interrupt
        self.setControl = self.set_control
        self.setIsochronous = self.set_isochronous
        self.isSubmitted = lambda: self.is_submitted
        self.getStatus = lambda: self.status
        self.getActualLength = lambda: self.actual_length
        self.getBuffer = lambda: memoryview(self.buffer)
        self.getUserData = lambda: self.user_data
        self.iterISO = lambda: iter(self.iso_results)

    def set_bulk(self, *arguments: object, callback: Callback, user_data: object, **_options: int) -> None:
        """バルク転送として準備する。"""
        self.prepare("bulk", arguments, callback, user_data)

    def set_interrupt(
        self, *arguments: object, callback: Callback, user_data: object, **_options: int
    ) -> None:
        """インタラプト転送として準備する。"""
        self.prepare("interrupt", arguments, callback, user_data)

    def set_control(self, *arguments: object, callback: Callback, user_data: object, **_options: int) -> None:
        """制御転送として準備する。"""
        self.prepare("control", arguments, callback, user_data)

    def set_isochronous(
        self, endpoint: int, length: int, callback: Callback, iso_transfer_length_list: list[int]
    ) -> None:
        """アイソクロナス転送として準備する。"""
        self.prepare("iso", (endpoint, length, tuple(iso_transfer_length_list)), callback, None)

    def prepare(
        self, kind: str, arguments: tuple[object, ...], callback: Callback, user_data: object
    ) -> None:
        """準備した内容を覚える。"""
        self.setup_kind = kind
        self.setup_arguments = arguments
        self.callback = callback
        self.user_data = user_data

    def submit(self) -> None:
        """投入する。失敗を指定されていれば例外にする。"""
        if self.submit_error is not None:
            raise self.submit_error
        self.is_submitted = True

    def cancel(self) -> None:
        """取り消す。完了は FakeContext のイベント処理で起きる。"""
        if self.cancel_error is not None:
            raise self.cancel_error
        self.status = usb1.TRANSFER_CANCELLED

    def complete(self, status: int = usb1.TRANSFER_COMPLETED, data: bytes = b"") -> None:
        """完了させてコールバックを呼ぶ。"""
        self.is_submitted = False
        self.status = status
        self.buffer = data
        self.actual_length = len(data)
        assert self.callback is not None
        self.callback(self)


class FakeUsbDevice:
    """libusb の USBDevice。"""

    def __init__(
        self,
        settings: list[FakeSetting],
        speed: int = usb1.SPEED_FULL,
        usb_id: tuple[int, int] = (0x03F0, 0x0FBF),
        location: tuple[int, int] = (1, 9),
    ) -> None:
        """記述子・速度・ID・位置を受け取る。"""
        self.handle = FakeHandle(self)
        self.open_error: usb1.USBError | None = None
        self.iterSettings = lambda: iter(settings)
        self.getDeviceSpeed = lambda: speed
        self.getVendorID = lambda: usb_id[0]
        self.getProductID = lambda: usb_id[1]
        self.getBusNumber = lambda: location[0]
        self.getDeviceAddress = lambda: location[1]

    def open(self) -> FakeHandle:
        """機器を開く。"""
        if self.open_error is not None:
            raise self.open_error
        return self.handle


class FakeHandle:
    """libusb の USBDeviceHandle。呼ばれた操作を記録する。"""

    def __init__(self, device: FakeUsbDevice) -> None:
        """対応する機器を受け取る。"""
        self.device = device
        self.transfers: list[FakeTransfer] = []
        self.calls: list[tuple[str, tuple[int, ...]]] = []
        self.errors: dict[str, usb1.USBError] = {}
        self.getDevice = lambda: device
        self.setAutoDetachKernelDriver = lambda _is_enabled: None
        self.claimInterface = lambda number: self.record("claim", number)
        self.releaseInterface = lambda number: self.record("release", number)
        self.setInterfaceAltSetting = lambda number, alt: self.record("alt", number, alt)
        self.clearHalt = lambda endpoint: self.record("clear_halt", endpoint)
        self.getTransfer = self.get_transfer

    def record(self, name: str, *arguments: int) -> None:
        """操作を記録する。失敗を指定されていれば例外にする。"""
        if name in self.errors:
            raise self.errors[name]
        self.calls.append((name, arguments))

    def get_transfer(self, iso_packets: int = 0) -> FakeTransfer:
        """新しい転送を作る。"""
        transfer = FakeTransfer(iso_packets)
        self.transfers.append(transfer)
        return transfer

    def close(self) -> None:
        """閉じたことを記録する。"""
        self.calls.append(("close", ()))


class FakeContext:
    """libusb の USBContext。イベント処理で取り消し済みの転送を完了させる。"""

    def __init__(self, devices: list[FakeUsbDevice] | None = None) -> None:
        """列挙される機器を受け取る。"""
        self.devices = devices or []
        self.is_interrupted = False
        self.getDeviceIterator = lambda **_options: iter(self.devices)
        self.handleEventsTimeout = self.handle_events

    def handle_events(self, _timeout_s: float) -> None:
        """取り消された転送を TRANSFER_CANCELLED で完了させる。中断を指定されていれば一度だけ例外にする。"""
        if self.is_interrupted:
            self.is_interrupted = False
            raise usb1.USBErrorInterrupted()
        for device in self.devices:
            for transfer in device.handle.transfers:
                if transfer.is_submitted and transfer.status == usb1.TRANSFER_CANCELLED:
                    transfer.complete(usb1.TRANSFER_CANCELLED)


def microphone(location: tuple[int, int] = (1, 9)) -> FakeUsbDevice:
    """制御・アイソクロナス IN・インタラプト IN・バルクを持つ試験用の機器を作る。"""
    iso_in = fake_endpoint(0x81, usb1.TRANSFER_TYPE_ISOCHRONOUS, 248)
    sync_out = fake_endpoint(0x02, usb1.TRANSFER_TYPE_ISOCHRONOUS, 4)
    settings = [
        FakeSetting(0, 0, []),
        FakeSetting(1, 0, []),
        FakeSetting(1, 3, [iso_in, sync_out]),
        FakeSetting(2, 0, [fake_endpoint(0x83, usb1.TRANSFER_TYPE_INTERRUPT, 8)]),
        FakeSetting(
            3,
            0,
            [
                fake_endpoint(0x84, usb1.TRANSFER_TYPE_BULK, 64),
                fake_endpoint(0x04, usb1.TRANSFER_TYPE_BULK, 64),
                fake_endpoint(0x05, usb1.TRANSFER_TYPE_ISOCHRONOUS, 64),
            ],
        ),
    ]
    return FakeUsbDevice(settings, location=location)
