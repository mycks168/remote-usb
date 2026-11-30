"""公開側で、実機1台を libusb で開き、接続側からの転送依頼を実行する。

アイソクロナス IN は、代替設定で選ばれた時点から依頼を待たずに読み続けて送る。
状態を変える標準要求（SET_INTERFACE など）は libusb の API に置き換え、
libusb の管理と食い違わないようにする。
"""

from __future__ import annotations

import logging
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass

import usb1

import usbip_wire as wire
from stream_protocol import DeviceId, IsoPackets, Message, RequestId, TransferRequest, TransferResult

CONTROL_TIMEOUT_MS = 5000
NO_TIMEOUT_MS = 0
EVENT_TIMEOUT_S = 0.005
DRAIN_TIMEOUT_S = 1.0
TRANSFER_TYPE_MASK = 0x03
ENDPOINT_NUMBER_MASK = 0x0F
SETUP = struct.Struct("<BBHHH")

# 先行投入するアイソクロナス転送の量。8本 × 8パケット = 64ms 分を常に機器側に積んでおく
ISO_TRANSFERS = 8
ISO_PACKETS_PER_TRANSFER = 8

# 標準要求（bmRequestType, bRequest）
SET_CONFIGURATION = (0x00, 0x09)
SET_INTERFACE = (0x01, 0x0B)
CLEAR_ENDPOINT_FEATURE = (0x02, 0x01)

ERRNO_BY_TRANSFER_STATUS = {
    usb1.TRANSFER_COMPLETED: wire.STATUS_OK,
    usb1.TRANSFER_STALL: wire.STATUS_STALL,
    usb1.TRANSFER_TIMED_OUT: wire.STATUS_TIMED_OUT,
    usb1.TRANSFER_NO_DEVICE: wire.STATUS_NO_DEVICE,
    usb1.TRANSFER_OVERFLOW: wire.STATUS_OVERFLOW,
}
ERRNO_BY_ERROR: dict[type[usb1.USBError], int] = {
    usb1.USBErrorPipe: wire.STATUS_STALL,
    usb1.USBErrorTimeout: wire.STATUS_TIMED_OUT,
    usb1.USBErrorNoDevice: wire.STATUS_NO_DEVICE,
}

# libusb → USB/IP の速度値。SuperSpeed 以上は vhci の USB 3 側が必要なので扱わない
USBIP_SPEED_BY_LIBUSB_SPEED = {
    usb1.SPEED_LOW: wire.USB_SPEED_LOW,
    usb1.SPEED_FULL: wire.USB_SPEED_FULL,
    usb1.SPEED_HIGH: wire.USB_SPEED_HIGH,
}

Sender = Callable[[Message], None]
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Endpoint:
    """記述子から読んだエンドポイント。"""

    address: int
    transfer_type: int
    max_packet_bytes: int


def endpoints_by_setting(device: usb1.USBDevice) -> dict[tuple[int, int], tuple[Endpoint, ...]]:
    """（インタフェース, 代替設定）ごとのエンドポイントを記述子から集める。"""
    result: dict[tuple[int, int], tuple[Endpoint, ...]] = {}
    for setting in device.iterSettings():
        result[(setting.getNumber(), setting.getAlternateSetting())] = tuple(
            Endpoint(
                endpoint.getAddress(),
                endpoint.getAttributes() & TRANSFER_TYPE_MASK,
                endpoint.getMaxPacketSize(),
            )
            for endpoint in setting
        )
    return result


def is_in_request(request: TransferRequest) -> bool:
    """機器からホストへの転送かどうか。制御転送は setup の方向ビットで決まる。"""
    if request.endpoint_address & ENDPOINT_NUMBER_MASK == 0:
        return bool(request.setup[0] & usb1.ENDPOINT_IN)
    return bool(request.endpoint_address & usb1.ENDPOINT_IN)


def errno_of(error: usb1.USBError) -> int:
    """libusb の例外を Linux の errno にする。"""
    return ERRNO_BY_ERROR.get(type(error), wire.STATUS_PROTOCOL)


class IsoStream:
    """アイソクロナス IN エンドポイント1つを読み続け、完了ごとに接続側へ送る。"""

    def __init__(
        self, device_id: DeviceId, handle: usb1.USBDeviceHandle, endpoint: Endpoint, send: Sender
    ) -> None:
        """読み取りに必要な情報を受け取る。転送はまだ投入しない。"""
        self.device_id = device_id
        self.handle = handle
        self.endpoint = endpoint
        self.send = send
        self.transfers: list[usb1.USBTransfer] = []
        self.is_running = False
        self.failed_packets = 0

    def start(self) -> None:
        """転送を先行投入する。"""
        self.is_running = True
        lengths = [self.endpoint.max_packet_bytes] * ISO_PACKETS_PER_TRANSFER
        for _ in range(ISO_TRANSFERS):
            transfer = self.handle.getTransfer(iso_packets=ISO_PACKETS_PER_TRANSFER)
            transfer.setIsochronous(
                self.endpoint.address,
                sum(lengths),
                callback=self.on_complete,
                iso_transfer_length_list=lengths,
            )
            transfer.submit()
            self.transfers.append(transfer)

    def on_complete(self, transfer: usb1.USBTransfer) -> None:
        """届いたパケットを境界を保ったまま送り、すぐ再投入する。"""
        if not self.is_running or transfer.getStatus() != usb1.TRANSFER_COMPLETED:
            return
        packets = []
        for status, buffer in transfer.iterISO():
            if status != usb1.TRANSFER_COMPLETED:
                self.failed_packets += 1
            elif buffer:
                packets.append(bytes(buffer))
        if packets:
            self.send(IsoPackets(self.device_id, self.endpoint.address, tuple(packets)))
        transfer.submit()

    def cancel(self) -> None:
        """投入中の転送を取り消す。戻りは呼び出し側がイベント処理で待つ。"""
        self.is_running = False
        for transfer in self.transfers:
            if transfer.isSubmitted():
                transfer.cancel()

    def is_drained(self) -> bool:
        """全転送が戻ってきたかどうか。"""
        return not any(transfer.isSubmitted() for transfer in self.transfers)


class PhysicalDevice:
    """実機1台を確保して、接続側からの依頼を実行する。"""

    def __init__(
        self, device_id: DeviceId, context: usb1.USBContext, handle: usb1.USBDeviceHandle, send: Sender
    ) -> None:
        """全インタフェースを確保し、公開側のカーネルドライバを外す。"""
        self.device_id = device_id
        self.context = context
        self.handle = handle
        self.send = send
        self.endpoints = endpoints_by_setting(handle.getDevice())
        self.interfaces = sorted({number for number, _alt in self.endpoints})
        self.current_alt: dict[int, int] = dict.fromkeys(self.interfaces, 0)
        self.streams: dict[int, list[IsoStream]] = {}
        self.pending: dict[RequestId, usb1.USBTransfer] = {}
        self.idle_transfers: list[usb1.USBTransfer] = []
        handle.setAutoDetachKernelDriver(True)
        for interface in self.interfaces:
            handle.claimInterface(interface)

    def usbip_speed(self) -> int:
        """機器の速度を USB/IP の値で返す。"""
        speed = self.handle.getDevice().getDeviceSpeed()
        if speed not in USBIP_SPEED_BY_LIBUSB_SPEED:
            raise RuntimeError(f"この速度の機器には対応していません（libusb の速度値 {speed}）")
        return USBIP_SPEED_BY_LIBUSB_SPEED[speed]

    def endpoint(self, address: int) -> Endpoint | None:
        """現在の代替設定で、指定したアドレスのエンドポイントを探す。"""
        for interface, alt in self.current_alt.items():
            for endpoint in self.endpoints.get((interface, alt), ()):
                if endpoint.address == address:
                    return endpoint
        return None

    def reply(self, request: TransferRequest, status: int, data: bytes = b"", actual_length: int = 0) -> None:
        """結果を接続側へ送る。"""
        self.send(TransferResult(self.device_id, request.request_id, status, actual_length, data))

    def on_request(self, request: TransferRequest) -> None:
        """依頼を実行する。結果は完了時に送る。"""
        if request.endpoint_address & ENDPOINT_NUMBER_MASK == 0:
            self.run_control(request)
            return
        endpoint = self.endpoint(request.endpoint_address)
        if endpoint is None or endpoint.transfer_type == usb1.TRANSFER_TYPE_ISOCHRONOUS:
            LOGGER.warning("扱えないエンドポイントへの依頼です: 0x%02x", request.endpoint_address)
            self.reply(request, wire.STATUS_PROTOCOL)
            return
        transfer = self.take_transfer()
        buffer: int | bytes = request.buffer_length_bytes if is_in_request(request) else request.out_data
        if endpoint.transfer_type == usb1.TRANSFER_TYPE_BULK:
            transfer.setBulk(
                request.endpoint_address,
                buffer,
                callback=self.on_complete,
                user_data=request,
                timeout=NO_TIMEOUT_MS,
            )
        else:
            transfer.setInterrupt(
                request.endpoint_address,
                buffer,
                callback=self.on_complete,
                user_data=request,
                timeout=NO_TIMEOUT_MS,
            )
        self.submit(request, transfer)

    def run_control(self, request: TransferRequest) -> None:
        """制御転送を実行する。代替設定などの標準要求は libusb の API で行う。"""
        request_type, request_code, value, index, length = SETUP.unpack(request.setup)
        try:
            if (request_type, request_code) == SET_CONFIGURATION:
                self.reply(request, wire.STATUS_OK)
                return
            if (request_type, request_code) == SET_INTERFACE:
                self.set_interface(index, value)
                self.reply(request, wire.STATUS_OK)
                return
            if (request_type, request_code) == CLEAR_ENDPOINT_FEATURE:
                self.handle.clearHalt(index)
                self.reply(request, wire.STATUS_OK)
                return
        except usb1.USBError as error:
            LOGGER.info("標準要求 %s が失敗しました: %s", request.setup.hex(), error)
            self.reply(request, errno_of(error))
            return
        transfer = self.take_transfer()
        buffer: int | bytes = length if is_in_request(request) else request.out_data
        transfer.setControl(
            request_type,
            request_code,
            value,
            index,
            buffer,
            callback=self.on_complete,
            user_data=request,
            timeout=CONTROL_TIMEOUT_MS,
        )
        self.submit(request, transfer)

    def take_transfer(self) -> usb1.USBTransfer:
        """使い終わった転送を再利用する。無ければ新しく作る。"""
        return self.idle_transfers.pop() if self.idle_transfers else self.handle.getTransfer()

    def submit(self, request: TransferRequest, transfer: usb1.USBTransfer) -> None:
        """転送を投入する。投入できなければすぐに失敗を返す。"""
        try:
            transfer.submit()
        except usb1.USBError as error:
            self.idle_transfers.append(transfer)
            self.reply(request, errno_of(error))
            return
        self.pending[request.request_id] = transfer

    def on_complete(self, transfer: usb1.USBTransfer) -> None:
        """完了した転送の結果を送る。取り消した転送は、接続側が応答済みなので送らない。"""
        request: TransferRequest = transfer.getUserData()
        self.pending.pop(request.request_id, None)
        status = transfer.getStatus()
        self.idle_transfers.append(transfer)
        if status == usb1.TRANSFER_CANCELLED:
            return
        errno = ERRNO_BY_TRANSFER_STATUS.get(status, wire.STATUS_PROTOCOL)
        actual_length = transfer.getActualLength()
        data = bytes(transfer.getBuffer()[:actual_length]) if is_in_request(request) else b""
        self.reply(request, errno, data, actual_length)

    def cancel(self, request_id: RequestId) -> None:
        """依頼済みの転送を取り消す。既に終わっていれば何もしない。"""
        transfer = self.pending.get(request_id)
        if transfer is not None and transfer.isSubmitted():
            try:
                transfer.cancel()
            except usb1.USBError as error:
                LOGGER.info("転送の取り消しに失敗しました: %s", error)

    def set_interface(self, interface: int, alt_setting: int) -> None:
        """代替設定を切り替え、含まれるアイソクロナス IN の読み取りを開始・停止する。"""
        self.stop_streams(interface)
        self.handle.setInterfaceAltSetting(interface, alt_setting)
        self.current_alt[interface] = alt_setting
        for endpoint in self.endpoints.get((interface, alt_setting), ()):
            is_iso_in = (
                endpoint.transfer_type == usb1.TRANSFER_TYPE_ISOCHRONOUS
                and endpoint.address & usb1.ENDPOINT_IN
            )
            if not is_iso_in:
                continue
            stream = IsoStream(self.device_id, self.handle, endpoint, self.send)
            stream.start()
            self.streams.setdefault(interface, []).append(stream)
            LOGGER.info(
                "読み取り開始: インタフェース %d 代替設定 %d EP 0x%02x",
                interface,
                alt_setting,
                endpoint.address,
            )

    def stop_streams(self, interface: int) -> None:
        """インタフェースのアイソクロナス読み取りを止め、転送が戻るまで待つ。"""
        streams = self.streams.pop(interface, [])
        for stream in streams:
            stream.cancel()
        self.drain(lambda: all(stream.is_drained() for stream in streams))

    def drain(self, is_done: Callable[[], bool]) -> None:
        """条件が満たされるまで libusb のイベントを処理する。待ちすぎない。"""
        deadline_s = time.monotonic() + DRAIN_TIMEOUT_S
        while not is_done() and time.monotonic() < deadline_s:
            self.context.handleEventsTimeout(EVENT_TIMEOUT_S)

    def close(self) -> None:
        """全転送を止め、代替設定を戻してインタフェースを解放する。外れた機器でも例外を出さない。"""
        for interface in list(self.streams):
            self.stop_streams(interface)
        for request_id in list(self.pending):
            self.cancel(request_id)
        self.drain(lambda: not self.pending)
        for interface in self.interfaces:
            try:
                if self.current_alt[interface] != 0:
                    self.handle.setInterfaceAltSetting(interface, 0)
                self.handle.releaseInterface(interface)
            except usb1.USBError as error:
                LOGGER.info(
                    "インタフェース %d の解放に失敗しました（機器が外れた可能性）: %s", interface, error
                )
        self.handle.close()
