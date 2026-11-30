"""公開側: 許可した USB 機器を確保し、接続してきた接続側1台に自前プロトコルで提供する。

接続側が接続している間だけ機器を確保する。切断されたら機器を解放してカーネルドライバへ戻す。
新しい接続が来たら古い接続を捨てる（接続側だけが再起動して古い接続が残った場合に備える）。
"""

from __future__ import annotations

import argparse
import logging
import queue
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

import usb1

from device_physical import PhysicalDevice
from device_virtual import VirtualDevice, import_virtual_device, list_virtual_devices
from settings import DEFAULT_CONFIG_PATH, ExportSettings, SettingsError, UsbId, export_settings, load_document
from stream_protocol import (
    PROTOCOL_VERSION,
    CancelRequest,
    DeviceAdded,
    DeviceId,
    DeviceRemoved,
    FrameReader,
    Heartbeat,
    Hello,
    Message,
    ProtocolError,
    TransferRequest,
    Tunnel,
    encode,
)

VIRTUAL_DEVICE_PORT = 3242
# 接続側は1秒ごとに生存通知を送る。これだけ何も届かなければ通信断とみなす
PEER_TIMEOUT_S = 5.0
HEARTBEAT_INTERVAL_S = 1.0
EVENT_TIMEOUT_S = 0.005
IDLE_WAIT_S = 0.5
STATS_INTERVAL_S = 60.0
RECEIVE_SIZE_BYTES = 65536
# 音声だけで毎秒約125フレーム。これだけ溜まったら通信が詰まっているとみなして切断する
MAX_QUEUED_FRAMES = 1000
DEVID_BUS_SHIFT = 16

LOGGER = logging.getLogger("remote-usb-export")


class ClientConnection:
    """接続側1台との接続。送信と受信はそれぞれ専用スレッドで行う。"""

    def __init__(self, sock: socket.socket, events: queue.Queue[Event]) -> None:
        """接続済みのソケットを受け取り、送受信スレッドを始める。"""
        self.sock = sock
        self.events = events
        self.outgoing: queue.Queue[bytes] = queue.Queue(MAX_QUEUED_FRAMES)
        self.is_broken = False
        self.is_closed = False
        self.peer = "{}:{}".format(*sock.getpeername()[:2])
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(PEER_TIMEOUT_S)
        threading.Thread(target=self.send_loop, name="client-send", daemon=True).start()
        threading.Thread(target=self.receive_loop, name="client-receive", daemon=True).start()

    def send(self, message: Message) -> None:
        """送信待ちに積む。どのスレッドから呼んでもよい。溢れたら接続を壊れたものとする。"""
        try:
            self.outgoing.put_nowait(encode(message))
        except queue.Full:
            self.is_broken = True

    def send_loop(self) -> None:
        """（別スレッド）送信待ちを順に送る。何も無ければ生存通知を送る。"""
        try:
            while not self.is_closed:
                try:
                    frame = self.outgoing.get(timeout=HEARTBEAT_INTERVAL_S)
                except queue.Empty:
                    frame = encode(Heartbeat())
                self.sock.sendall(frame)
        except OSError as error:
            self.events.put(Disconnected(self, f"送信できません: {error}"))

    def receive_loop(self) -> None:
        """（別スレッド）受信したメッセージを本体スレッドへ渡す。"""
        reader = FrameReader()
        try:
            while data := self.sock.recv(RECEIVE_SIZE_BYTES):
                for message in reader.feed(data):
                    self.events.put(Received(self, message))
            reason = "接続側が接続を閉じました"
        except TimeoutError:
            reason = f"{PEER_TIMEOUT_S:.0f} 秒以上応答がありません"
        except (OSError, ProtocolError) as error:
            reason = f"受信できません: {error}"
        self.events.put(Disconnected(self, reason))

    def close(self) -> None:
        """ソケットを閉じる。送信スレッドは次の送信か生存通知の時点で止まる。"""
        self.is_closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError as error:
            LOGGER.debug("接続は既に閉じています: %s", error)
        self.sock.close()


@dataclass(frozen=True)
class NewClient:
    """接続側から新しい接続が来た。"""

    sock: socket.socket


@dataclass(frozen=True)
class Received:
    """接続側からメッセージが届いた。"""

    client: ClientConnection
    message: Message


@dataclass(frozen=True)
class Disconnected:
    """接続側との接続が切れた。"""

    client: ClientConnection
    reason: str


@dataclass(frozen=True)
class VirtualClosed:
    """仮想機器と usbipd の接続が切れた。"""

    device_id: DeviceId


Event = NewClient | Received | Disconnected | VirtualClosed


@dataclass
class DeviceTable:
    """提供中の機器と、公開側での識別子の対応。"""

    physical: dict[DeviceId, PhysicalDevice] = field(default_factory=dict)
    physical_keys: dict[tuple[int, int], DeviceId] = field(default_factory=dict)
    virtual: dict[DeviceId, VirtualDevice] = field(default_factory=dict)
    failed: set[str] = field(default_factory=set)
    next_id: int = 1

    def allocate(self) -> DeviceId:
        """接続中に重ならない機器の識別子を払い出す。"""
        device_id = DeviceId(self.next_id)
        self.next_id += 1
        return device_id


class Exporter:
    """機器の確保・解放と、接続側からの依頼の振り分けを本体スレッドで行う。"""

    def __init__(self, settings: ExportSettings, context: usb1.USBContext) -> None:
        """設定と libusb の文脈を受け取る。"""
        self.settings = settings
        self.context = context
        self.events: queue.Queue[Event] = queue.Queue()
        self.client: ClientConnection | None = None
        self.devices = DeviceTable()

    def report_failure_once(self, key: str, text: str) -> None:
        """同じ失敗を繰り返し記録しない。"""
        if key not in self.devices.failed:
            LOGGER.warning("%s", text)
            self.devices.failed.add(key)

    def scan_physical(self, client: ClientConnection) -> None:
        """許可した実機の抜き差しを反映する。"""
        present: set[tuple[int, int]] = set()
        for device in self.context.getDeviceIterator(skip_on_error=True):
            usb_id = UsbId((device.getVendorID(), device.getProductID()))
            if usb_id not in self.settings.usb_ids:
                continue
            key = (device.getBusNumber(), device.getDeviceAddress())
            present.add(key)
            if key not in self.devices.physical_keys:
                self.open_physical(client, device, key)
        for key, device_id in list(self.devices.physical_keys.items()):
            if key not in present:
                self.close_physical(device_id)
                client.send(DeviceRemoved(device_id))

    def open_physical(self, client: ClientConnection, device: usb1.USBDevice, key: tuple[int, int]) -> None:
        """実機を開いて確保し、接続側に知らせる。"""
        label = f"{device.getVendorID():04x}:{device.getProductID():04x}（バス {key[0]} アドレス {key[1]}）"
        device_id = self.devices.allocate()
        try:
            physical = PhysicalDevice(device_id, self.context, device.open(), client.send)
            speed = physical.usbip_speed()
        except (usb1.USBError, RuntimeError) as error:
            self.report_failure_once(label, f"{label} を確保できません: {error}")
            return
        self.devices.physical[device_id] = physical
        self.devices.physical_keys[key] = device_id
        self.devices.failed.discard(label)
        devid = (key[0] << DEVID_BUS_SHIFT) | key[1]
        client.send(DeviceAdded(device_id, speed, False, devid, device.getVendorID(), device.getProductID()))
        LOGGER.info("%s を提供します", label)

    def close_physical(self, device_id: DeviceId) -> None:
        """実機を解放する。"""
        physical = self.devices.physical.pop(device_id)
        self.devices.physical_keys = {
            key: value for key, value in self.devices.physical_keys.items() if value != device_id
        }
        physical.close()
        LOGGER.info("機器 %d を解放しました", device_id)

    def scan_virtual(self, client: ClientConnection) -> None:
        """usbipd が公開している仮想機器を取り込む。取り込み済みの機器は一覧に出てこない。"""
        try:
            exported_devices = list_virtual_devices(VIRTUAL_DEVICE_PORT)
        except (OSError, ConnectionError) as error:
            self.report_failure_once("virtual", f"仮想機器の一覧を取得できません: {error}")
            return
        self.devices.failed.discard("virtual")
        for exported in exported_devices:
            try:
                sock, imported = import_virtual_device(VIRTUAL_DEVICE_PORT, exported.busid)
            except (OSError, ConnectionError) as error:
                self.report_failure_once(
                    exported.busid, f"仮想機器 {exported.busid} を取り込めません: {error}"
                )
                continue
            device_id = self.devices.allocate()
            self.devices.virtual[device_id] = VirtualDevice(
                device_id, sock, imported, client.send, lambda closed: self.events.put(VirtualClosed(closed))
            )
            self.devices.failed.discard(exported.busid)
            client.send(
                DeviceAdded(
                    device_id, imported.speed, True, imported.devid, imported.vendor_id, imported.product_id
                )
            )
            LOGGER.info(
                "仮想機器 %s（%04x:%04x）を提供します",
                imported.busid,
                imported.vendor_id,
                imported.product_id,
            )

    def scan(self, client: ClientConnection) -> None:
        """実機と仮想機器の両方を見直す。"""
        self.scan_physical(client)
        if self.settings.has_virtual_devices:
            self.scan_virtual(client)

    def close_virtual(self, device_id: DeviceId) -> None:
        """仮想機器の取り込みを終える。"""
        virtual = self.devices.virtual.pop(device_id, None)
        if virtual is not None:
            virtual.close()
            LOGGER.info("仮想機器 %s の提供を終えました", virtual.exported.busid)

    def release_all(self) -> None:
        """全機器を解放する。"""
        for device_id in list(self.devices.physical):
            self.close_physical(device_id)
        for device_id in list(self.devices.virtual):
            self.close_virtual(device_id)
        self.devices = DeviceTable()

    def drop_client(self, reason: str) -> None:
        """接続を閉じ、全機器を解放する。"""
        if self.client is None:
            return
        LOGGER.info("%s との接続を終えます: %s", self.client.peer, reason)
        self.client.close()
        self.client = None
        self.release_all()

    def accept_client(self, sock: socket.socket) -> None:
        """新しい接続を受け入れる。古い接続は捨てる。"""
        self.drop_client("新しい接続が来たため")
        try:
            client = ClientConnection(sock, self.events)
        except OSError as error:
            LOGGER.warning("接続を受け入れられません: %s", error)
            sock.close()
            return
        self.client = client
        LOGGER.info("%s から接続されました", client.peer)
        client.send(Hello(PROTOCOL_VERSION))
        self.scan(client)

    def on_message(self, message: Message) -> None:
        """接続側からのメッセージを該当する機器へ渡す。"""
        if isinstance(message, TransferRequest | CancelRequest):
            physical = self.devices.physical.get(message.device_id)
            if physical is None:
                return
            if isinstance(message, TransferRequest):
                physical.on_request(message)
            else:
                physical.cancel(message.request_id)
        elif isinstance(message, Tunnel):
            virtual = self.devices.virtual.get(message.device_id)
            if virtual is not None:
                virtual.on_tunnel(message)

    def on_event(self, event: Event) -> None:
        """スレッドから届いた出来事を処理する。古い接続からの出来事は捨てる。"""
        if isinstance(event, NewClient):
            self.accept_client(event.sock)
        elif isinstance(event, VirtualClosed):
            self.close_virtual(event.device_id)
            if self.client is not None:
                self.client.send(DeviceRemoved(event.device_id))
        elif event.client is not self.client:
            return
        elif isinstance(event, Disconnected):
            self.drop_client(event.reason)
        else:
            self.on_message(event.message)

    def drain_events(self, wait_s: float) -> None:
        """溜まった出来事をすべて処理する。wait_s だけ最初の1件を待つ。"""
        try:
            event = self.events.get(timeout=wait_s) if wait_s > 0 else self.events.get_nowait()
            while True:
                self.on_event(event)
                event = self.events.get_nowait()
        except queue.Empty:
            return

    def run(self, stop: threading.Event) -> None:
        """停止を指示されるまで、libusb のイベントと接続側からの依頼を処理する。"""
        next_scan_s = next_stats_s = time.monotonic()
        while not stop.is_set():
            if self.client is None:
                self.drain_events(IDLE_WAIT_S)
                continue
            try:
                self.context.handleEventsTimeout(EVENT_TIMEOUT_S)
            except usb1.USBErrorInterrupted:
                LOGGER.debug("libusb の待機がシグナルで中断されました")
            self.drain_events(0)
            if self.client is not None and self.client.is_broken:
                self.drop_client("送信が詰まりました")
            now = time.monotonic()
            if self.client is not None and now >= next_scan_s:
                self.scan(self.client)
                next_scan_s = now + self.settings.interval_s
            if now >= next_stats_s:
                self.log_stats()
                next_stats_s = now + STATS_INTERVAL_S
        self.drop_client("停止します")

    def log_stats(self) -> None:
        """提供中の機器を記録する。"""
        if self.client is not None:
            LOGGER.info(
                "%s に提供中: 実機 %d 台、仮想機器 %d 台",
                self.client.peer,
                len(self.devices.physical),
                len(self.devices.virtual),
            )


def accept_loop(server: socket.socket, events: queue.Queue[Event]) -> None:
    """（別スレッド）接続を受け付けて本体スレッドへ渡す。"""
    while True:
        try:
            sock, _address = server.accept()
        except OSError as error:
            LOGGER.info("接続の受け付けを終えます: %s", error)
            return
        events.put(NewClient(sock))


def listen(port: int) -> socket.socket:
    """IPv6 が使えれば IPv4 と両方で、使えなければ IPv4 だけで待ち受ける。"""
    if socket.has_dualstack_ipv6():
        return socket.create_server(("", port), family=socket.AF_INET6, dualstack_ipv6=True)
    return socket.create_server(("", port))


def main(argv: list[str] | None = None) -> None:
    """設定を読み、SIGTERM か SIGINT を受けるまで機器を提供する。"""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    try:
        settings = export_settings(load_document(args.config))
    except SettingsError as error:
        sys.exit(str(error))
    stop = threading.Event()

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        """本体スレッドに停止を伝える。機器を解放してから終わる。"""
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    with usb1.USBContext() as context:
        exporter = Exporter(settings, context)
        server = listen(settings.listen_port)
        threading.Thread(target=accept_loop, args=(server, exporter.events), daemon=True).start()
        LOGGER.info("ポート %d で接続側からの接続を待ちます", settings.listen_port)
        try:
            exporter.run(stop)
        finally:
            server.close()


if __name__ == "__main__":
    main()
