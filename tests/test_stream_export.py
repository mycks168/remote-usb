"""stream_export の試験。接続側は試験側が演じ、libusb は fakes の部品で代用する。"""

from __future__ import annotations

import queue
import signal
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FrameType

import pytest
import usb1
from fakes import FakeContext, microphone
from usbip_helpers import GET_DESCRIPTOR, FakeUsbipd

import stream_export
from settings import ExportSettings, UsbId
from stream_export import ClientConnection, Disconnected, Event, Exporter, NewClient, Received, VirtualClosed
from stream_protocol import (
    CancelRequest,
    DeviceAdded,
    DeviceId,
    DeviceRemoved,
    FrameReader,
    Heartbeat,
    Hello,
    Message,
    RequestId,
    TransferRequest,
    TransferResult,
    Tunnel,
    encode,
)

MICROPHONE_ID = UsbId((0x03F0, 0x0FBF))


def tcp_pair() -> tuple[socket.socket, socket.socket]:
    """ループバックで接続済みの TCP ソケットの組（公開側, 接続側）を作る。"""
    with socket.create_server(("127.0.0.1", 0)) as server:
        client_side = socket.create_connection(server.getsockname())
        server_side, _address = server.accept()
    client_side.settimeout(2)
    return server_side, client_side


@pytest.fixture
def usbipd(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeUsbipd]:
    """仮想機器を1台公開している usbipd。"""
    fake = FakeUsbipd(["usbip-vudc.0"])
    monkeypatch.setattr(stream_export, "VIRTUAL_DEVICE_PORT", fake.port)
    yield fake
    fake.close()


def read_until(
    sock: socket.socket, reader: FrameReader, is_wanted: Callable[[Message], bool]
) -> list[Message]:
    """条件に合うメッセージが届くまで読み、届いた分を返す。生存通知は除く。"""
    messages: list[Message] = []
    while not any(is_wanted(message) for message in messages):
        messages += [
            message for message in reader.feed(sock.recv(65536)) if not isinstance(message, Heartbeat)
        ]
    return messages


def settings(has_virtual_devices: bool = False) -> ExportSettings:
    """試験用の設定。"""
    return ExportSettings(frozenset({MICROPHONE_ID}), 0, has_virtual_devices, 0.01)


def test_client_connection_sends_and_receives() -> None:
    """送信は専用スレッドで行い、受信は本体スレッドへの出来事にする。"""
    server_side, client_side = tcp_pair()
    events: queue.Queue[Event] = queue.Queue()
    client = ClientConnection(server_side, events)
    client.send(Hello(1))
    assert FrameReader().feed(client_side.recv(65536)) == [Hello(1)]
    client_side.sendall(encode(Heartbeat()))
    event = events.get(timeout=2)
    assert isinstance(event, Received)
    assert event.message == Heartbeat()
    client_side.close()
    assert isinstance(events.get(timeout=2), Disconnected)
    client.close()


def test_client_connection_overflow_marks_broken() -> None:
    """送信待ちが溢れたら壊れた接続とする。"""
    server_side, client_side = tcp_pair()
    client = ClientConnection(server_side, queue.Queue())
    client.outgoing = queue.Queue(1)
    client.outgoing.put(b"x")
    client.send(Hello(1))
    assert client.is_broken
    client.close()
    client.close()
    client_side.close()


def test_exporter_serves_physical_and_virtual_devices(usbipd: FakeUsbipd) -> None:
    """接続されたら Hello と機器の追加を送り、依頼を機器に渡す。切断で全機器を解放する。"""
    device = microphone()
    exporter = Exporter(settings(has_virtual_devices=True), FakeContext([device]))
    server_side, client_side = tcp_pair()
    exporter.on_event(NewClient(server_side))
    reader = FrameReader()
    messages = read_until(
        client_side, reader, lambda message: isinstance(message, DeviceAdded) and message.is_virtual
    )
    assert messages[0] == Hello(1)
    added = [message for message in messages if isinstance(message, DeviceAdded)]
    assert [(message.vendor_id, message.is_virtual) for message in added] == [(0x03F0, False), (0x1209, True)]
    physical_id, virtual_id = added[0].device_id, added[1].device_id
    client = exporter.client
    assert client is not None
    exporter.on_event(
        Received(client, TransferRequest(physical_id, RequestId(5), 0x80, GET_DESCRIPTOR, 18, b""))
    )
    device.handle.transfers[-1].complete(data=b"\x12")
    exporter.on_event(Received(client, CancelRequest(physical_id, RequestId(5))))
    exporter.on_event(
        Received(client, TransferRequest(DeviceId(99), RequestId(1), 0x80, GET_DESCRIPTOR, 1, b""))
    )
    exporter.on_event(Received(client, Tunnel(virtual_id, b"usbip")))
    exporter.on_event(Received(client, Tunnel(DeviceId(98), b"lost")))
    assert usbipd.imported[0].recv(5) == b"usbip"
    assert TransferResult(physical_id, RequestId(5), 0, 1, b"\x12") in read_until(
        client_side, reader, lambda message: isinstance(message, TransferResult)
    )
    exporter.log_stats()
    exporter.on_event(Disconnected(client, "試験"))
    assert exporter.client is None
    assert device.handle.calls[-1] == ("close", ())
    client_side.close()


def test_unplugged_device_is_removed_and_failures_are_reported_once() -> None:
    """抜かれた機器は解放して通知し、開けない機器は一度だけ記録する。"""
    device = microphone()
    context = FakeContext([device])
    exporter = Exporter(settings(), context)
    server_side, client_side = tcp_pair()
    exporter.on_event(NewClient(server_side))
    client = exporter.client
    assert client is not None
    context.devices = []
    exporter.scan(client)
    reader = FrameReader()
    assert any(
        isinstance(message, DeviceRemoved)
        for message in read_until(client_side, reader, lambda message: isinstance(message, DeviceRemoved))
    )
    broken = microphone(location=(1, 10))
    broken.open_error = usb1.USBErrorAccess()
    context.devices = [broken]
    exporter.scan(client)
    exporter.scan(client)
    assert len(exporter.devices.failed) == 1
    exporter.drop_client("試験")
    exporter.drop_client("二度目")
    client_side.close()


def test_virtual_list_failure_and_import_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """usbipd に問い合わせられない・取り込めないときは記録だけして続ける。"""
    usbipd = FakeUsbipd(["usbip-vudc.0"], import_status=1)
    monkeypatch.setattr(stream_export, "VIRTUAL_DEVICE_PORT", usbipd.port)
    exporter = Exporter(settings(has_virtual_devices=True), FakeContext())
    server_side, client_side = tcp_pair()
    exporter.on_event(NewClient(server_side))
    assert "usbip-vudc.0" in exporter.devices.failed
    usbipd.close()
    client = exporter.client
    assert client is not None
    exporter.scan(client)
    assert "virtual" in exporter.devices.failed
    exporter.drop_client("試験")
    client_side.close()


@pytest.mark.usefixtures("usbipd")
def test_virtual_closed_and_stale_events() -> None:
    """仮想機器が閉じたら取り外しを通知する。古い接続からの出来事は捨てる。"""
    exporter = Exporter(settings(has_virtual_devices=True), FakeContext())
    server_side, client_side = tcp_pair()
    exporter.on_event(NewClient(server_side))
    client = exporter.client
    assert client is not None
    virtual_id = next(iter(exporter.devices.virtual))
    exporter.on_event(VirtualClosed(virtual_id))
    exporter.on_event(VirtualClosed(virtual_id))
    old_server_side, old_client_side = tcp_pair()
    stale = ClientConnection(old_server_side, queue.Queue())
    exporter.on_event(Disconnected(stale, "古い接続"))
    assert exporter.client is client
    exporter.drop_client("試験")
    exporter.on_event(VirtualClosed(virtual_id))
    stale.close()
    for sock in (client_side, old_client_side):
        sock.close()


def test_new_client_replaces_old_one() -> None:
    """新しい接続が来たら古い接続を閉じる。受け入れに失敗したら閉じて待ち続ける。"""
    exporter = Exporter(settings(), FakeContext([microphone()]))
    first_server, first_client = tcp_pair()
    exporter.on_event(NewClient(first_server))
    second_server, second_client = tcp_pair()
    exporter.on_event(NewClient(second_server))
    assert exporter.client is not None
    assert exporter.client.sock is second_server
    third_server, third_client = tcp_pair()
    third_client.close()
    third_server.close()
    exporter.on_event(NewClient(third_server))
    assert exporter.client is None
    for sock in (first_client, second_client):
        sock.close()


def test_run_loop_until_stopped() -> None:
    """本体の繰り返しで、出来事・定期的な見直し・詰まりの検出を行い、停止の指示で終わる。"""
    context = FakeContext([microphone()])
    context.is_interrupted = True
    exporter = Exporter(settings(), context)
    stop = threading.Event()
    server_side, client_side = tcp_pair()
    exporter.events.put(NewClient(server_side))

    def stop_later() -> None:
        """接続後に詰まりを起こし、少し後に停止を指示する。"""
        time.sleep(0.1)
        client = exporter.client
        assert client is not None
        client.is_broken = True
        time.sleep(0.1)
        stop.set()

    stopper = threading.Thread(target=stop_later)
    stopper.start()
    exporter.run(stop)
    stopper.join()
    assert exporter.client is None
    assert not context.is_interrupted
    client_side.close()


def test_accept_loop_and_listen() -> None:
    """待ち受けた接続を出来事として渡し、閉じられたら終わる。"""
    server = stream_export.listen(0)
    events: queue.Queue[Event] = queue.Queue()
    thread = threading.Thread(target=stream_export.accept_loop, args=(server, events))
    thread.start()
    sock = socket.create_connection(("127.0.0.1", server.getsockname()[1]))
    event = events.get(timeout=2)
    assert isinstance(event, NewClient)
    event.sock.close()
    sock.close()
    server.shutdown(socket.SHUT_RDWR)
    server.close()
    thread.join(2)


def test_listen_without_dual_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    """IPv6 が使えなければ IPv4 だけで待ち受ける。"""
    monkeypatch.setattr(socket, "has_dualstack_ipv6", lambda: False)
    server = stream_export.listen(0)
    assert server.family == socket.AF_INET
    server.close()


def test_main_rejects_bad_config(tmp_path: Path) -> None:
    """不正な設定では終了する。"""
    with pytest.raises(SystemExit, match="config.toml"):
        stream_export.main(["--config", str(tmp_path / "config.toml")])


def test_main_runs_until_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """設定を読み、シグナルで停止の指示を受けるまで動く。"""
    config = tmp_path / "config.toml"
    config.write_text('[export]\nids = ["03f0:0fbf"]\nport = 0\n')
    handlers: list[Callable[[int, FrameType | None], None]] = []
    monkeypatch.setattr(signal, "signal", lambda _signum, handler: handlers.append(handler))
    monkeypatch.setattr(usb1, "USBContext", lambda: FakeContextManager())

    def fake_run(_exporter: Exporter, stop: threading.Event) -> None:
        """SIGTERM の処理を呼んで停止が伝わることを確かめる。"""
        handlers[0](signal.SIGTERM, None)
        assert stop.is_set()

    monkeypatch.setattr(Exporter, "run", fake_run)
    stream_export.main(["--config", str(config)])


class FakeContextManager(FakeContext):
    """with 文で使える libusb の文脈。"""

    def __enter__(self) -> FakeContextManager:
        """自身を返す。"""
        return self

    def __exit__(self, *_arguments: object) -> None:
        """何もしない。"""


def test_send_failure_and_receive_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """送信に失敗したら切断を知らせる。相手が黙り続けたら受信側が切断を知らせる。"""
    monkeypatch.setattr(stream_export, "PEER_TIMEOUT_S", 0.1)
    server_side, client_side = tcp_pair()
    events: queue.Queue[Event] = queue.Queue()
    client = ClientConnection(server_side, events)
    event = events.get(timeout=2)
    assert isinstance(event, Disconnected)
    assert "応答がありません" in event.reason
    server_side.close()
    client.send(Hello(1))
    assert isinstance(events.get(timeout=3), Disconnected)
    client_side.close()


def test_other_devices_and_messages_are_ignored() -> None:
    """許可していない機器や、機器宛てでないメッセージは無視する。"""
    other = microphone(location=(1, 11))
    other.getVendorID = lambda: 0x1234
    exporter = Exporter(settings(), FakeContext([other]))
    exporter.log_stats()
    server_side, client_side = tcp_pair()
    exporter.on_event(NewClient(server_side))
    client = exporter.client
    assert client is not None
    assert exporter.devices.physical == {}
    exporter.on_event(Received(client, Heartbeat()))
    exporter.drop_client("試験")
    client_side.close()
