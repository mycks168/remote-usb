"""接続側: 公開側に接続し、届いた機器を vhci_hcd の仮想ポートに見せる。

公開側ごとにスレッドを1本使う。通信が途切れたら全機器を切り離し、間隔をおいて再接続する。
"""

from __future__ import annotations

import argparse
import logging
import select
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

from host_bridge import Bridge, PhysicalBridge, VirtualBridge
from settings import (
    DEFAULT_CONFIG_PATH,
    ImportSettings,
    SettingsError,
    Source,
    import_settings,
    load_document,
)
from stream_protocol import (
    PROTOCOL_VERSION,
    DeviceAdded,
    DeviceId,
    DeviceRemoved,
    FrameReader,
    Heartbeat,
    Hello,
    IsoPackets,
    Message,
    ProtocolError,
    TransferResult,
    Tunnel,
    encode,
)
from vhci import VhciController

CONNECT_TIMEOUT_S = 5.0
# 公開側は1秒ごとに生存通知を送る。これだけ何も届かなければ通信断とみなす
PEER_TIMEOUT_S = 5.0
HEARTBEAT_INTERVAL_S = 1.0
SELECT_TIMEOUT_S = 0.5
STATS_INTERVAL_S = 60.0
RECEIVE_SIZE_BYTES = 65536

LOGGER = logging.getLogger("remote-usb-import")


@dataclass
class AttachedDevice:
    """vhci のポートにつないだ機器1台。"""

    port: int
    kernel_side: socket.socket
    bridge: Bridge


@dataclass
class Session:
    """公開側1台との接続1回分の状態。"""

    source: Source
    sock: socket.socket
    vhci: VhciController
    devices: dict[DeviceId, AttachedDevice] = field(default_factory=dict)
    last_received_s: float = field(default_factory=time.monotonic)
    last_sent_s: float = field(default_factory=time.monotonic)

    def send(self, message: Message) -> None:
        """公開側へ1フレーム送る。"""
        self.sock.sendall(encode(message))
        self.last_sent_s = time.monotonic()

    def add_device(self, message: DeviceAdded) -> None:
        """機器を vhci の空きポートにつなぐ。"""
        kernel_side, agent_side = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        bridge: Bridge
        if message.is_virtual:
            bridge = VirtualBridge(message.device_id, agent_side, self.send)
        else:
            bridge = PhysicalBridge(message.device_id, agent_side, self.send)
        try:
            port = self.vhci.attach(kernel_side, message.devid, message.speed)
        except (RuntimeError, OSError):
            kernel_side.close()
            agent_side.close()
            raise
        self.devices[message.device_id] = AttachedDevice(port, kernel_side, bridge)
        LOGGER.info(
            "%s: %04x:%04x を vhci ポート %d につなぎました",
            self.source.host,
            message.vendor_id,
            message.product_id,
            port,
        )

    def remove_device(self, device_id: DeviceId) -> None:
        """機器を vhci から切り離す。"""
        device = self.devices.pop(device_id, None)
        if device is None:
            return
        self.vhci.detach(device.port)
        LOGGER.info(
            "%s: vhci ポート %d を切り離しました（%s）",
            self.source.host,
            device.port,
            device.bridge.describe(),
        )
        device.kernel_side.close()
        device.bridge.vhci.close()

    def remove_all(self) -> None:
        """全機器を切り離す。"""
        for device_id in list(self.devices):
            self.remove_device(device_id)

    def dispatch(self, message: Message) -> None:
        """公開側からのメッセージを該当する機器へ渡す。"""
        if isinstance(message, DeviceAdded):
            self.add_device(message)
        elif isinstance(message, DeviceRemoved):
            self.remove_device(message.device_id)
        elif isinstance(message, TransferResult | IsoPackets | Tunnel):
            self.dispatch_to_bridge(message)

    def dispatch_to_bridge(self, message: TransferResult | IsoPackets | Tunnel) -> None:
        """機器宛てのメッセージを中継役に渡す。外した直後の機器宛ては捨てる。"""
        device = self.devices.get(message.device_id)
        if device is None:
            return
        bridge = device.bridge
        if isinstance(bridge, VirtualBridge):
            if isinstance(message, Tunnel):
                bridge.on_tunnel(message)
        elif isinstance(message, TransferResult):
            bridge.on_result(message)
        elif isinstance(message, IsoPackets):
            bridge.on_iso_packets(message)

    def log_stats(self) -> None:
        """機器ごとの集計値を記録する。"""
        for device in self.devices.values():
            LOGGER.info("%s: ポート %d %s", self.source.host, device.port, device.bridge.describe())


def connect(source: Source) -> socket.socket:
    """公開側に接続し、最初の Hello で版を確かめる。"""
    sock = socket.create_connection((source.host, source.port), timeout=CONNECT_TIMEOUT_S)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(PEER_TIMEOUT_S)
    return sock


def check_hello(message: Message, source: Source) -> None:
    """最初のメッセージが対応する版の Hello であることを確かめる。"""
    if not isinstance(message, Hello) or message.version != PROTOCOL_VERSION:
        raise ProtocolError(f"{source.host}:{source.port} のプロトコルに対応していません: {message}")


def receive_from_peer(session: Session, reader: FrameReader, is_greeted: bool) -> bool:
    """公開側からのデータを読んで処理する。Hello を受け取り済みかどうかを返す。"""
    data = session.sock.recv(RECEIVE_SIZE_BYTES)
    if not data:
        raise ConnectionError(f"{session.source.host} が接続を閉じました")
    session.last_received_s = time.monotonic()
    for message in reader.feed(data):
        if not is_greeted:
            check_hello(message, session.source)
            is_greeted = True
            LOGGER.info("%s:%d に接続しました", session.source.host, session.source.port)
        else:
            session.dispatch(message)
    return is_greeted


def check_vhci(session: Session, readable: list[socket.socket]) -> None:
    """読めるようになった vhci 側のソケットを、それぞれの中継役に処理させる。"""
    for device in list(session.devices.values()):
        if device.bridge.vhci in readable:
            device.bridge.on_vhci_readable()


def keep_alive(session: Session) -> None:
    """生存通知を送り、相手からの無通信が長ければ通信断とする。"""
    now = time.monotonic()
    if now - session.last_received_s > PEER_TIMEOUT_S:
        raise ConnectionError(f"{session.source.host} から {PEER_TIMEOUT_S:.0f} 秒以上応答がありません")
    if now - session.last_sent_s >= HEARTBEAT_INTERVAL_S:
        session.send(Heartbeat())


def run_session(session: Session, stop: threading.Event) -> None:
    """接続が切れるか停止を指示されるまで中継する。"""
    reader = FrameReader()
    is_greeted = False
    next_stats_s = time.monotonic() + STATS_INTERVAL_S
    while not stop.is_set():
        watched = [session.sock, *(device.bridge.vhci for device in session.devices.values())]
        readable, _, _ = select.select(watched, [], [], SELECT_TIMEOUT_S)
        if session.sock in readable:
            is_greeted = receive_from_peer(session, reader, is_greeted)
        check_vhci(session, readable)
        keep_alive(session)
        if time.monotonic() >= next_stats_s:
            session.log_stats()
            next_stats_s += STATS_INTERVAL_S


class SourceWorker:
    """公開側1台への接続を維持する。"""

    def __init__(self, source: Source, vhci: VhciController, interval_s: float) -> None:
        """接続先と再接続の間隔を受け取る。"""
        self.source = source
        self.vhci = vhci
        self.interval_s = interval_s
        self.last_error = ""

    def report_failure(self, error: Exception) -> None:
        """失敗を記録する。同じ失敗が続く間は繰り返さない。"""
        text = f"{self.source.host}:{self.source.port}: {error}"
        if text != self.last_error:
            LOGGER.warning("%s（%.0f 秒ごとに再試行します）", text, self.interval_s)
        self.last_error = text

    def run_once(self, stop: threading.Event) -> None:
        """1回接続し、切れるまで中継する。終了時は必ず全機器を切り離す。"""
        sock = connect(self.source)
        session = Session(self.source, sock, self.vhci)
        try:
            self.last_error = ""
            run_session(session, stop)
        finally:
            session.remove_all()
            sock.close()

    def run(self, stop: threading.Event) -> None:
        """停止を指示されるまで、接続と再接続を繰り返す。"""
        while not stop.is_set():
            try:
                self.run_once(stop)
            except (OSError, ConnectionError, ProtocolError, RuntimeError) as error:
                self.report_failure(error)
            stop.wait(self.interval_s)


def serve(settings: ImportSettings, vhci: VhciController, stop: threading.Event) -> None:
    """公開側ごとにスレッドを立て、停止の指示を待つ。"""
    threads = [
        threading.Thread(
            target=SourceWorker(source, vhci, settings.interval_s).run,
            args=(stop,),
            name=f"source-{source.host}",
        )
        for source in settings.sources
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def main(argv: list[str] | None = None) -> None:
    """設定を読み、SIGTERM か SIGINT を受けるまで接続を維持する。"""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    try:
        settings = import_settings(load_document(args.config))
    except SettingsError as error:
        sys.exit(str(error))
    if not settings.sources:
        sys.exit(f"{args.config} に [[source]] がありません")
    stop = threading.Event()

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        """全スレッドに停止を伝える。各スレッドが機器を切り離してから終わる。"""
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    serve(settings, VhciController(), stop)


if __name__ == "__main__":
    main()
