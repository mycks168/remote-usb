"""stream_import の試験。公開側は試験側が演じ、vhci の sysfs は一時ディレクトリで代用する。"""

from __future__ import annotations

import signal
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FrameType

import pytest
from usbip_helpers import GET_DESCRIPTOR, cmd_submit, read_reply

import stream_import
import usbip_wire as wire
from settings import ImportSettings, Source
from stream_import import Session, SourceWorker, check_hello, keep_alive, main, serve
from stream_protocol import (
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
    encode,
)
from vhci import VhciController

VHCI_STATUS = "hub port sta spd dev sockfd local_busid\nhs 0000 004 000 0 0 0-0\nhs 0001 004 000 0 0 0-0\n"
MICROPHONE = DeviceAdded(DeviceId(1), 2, False, 9, 0x03F0, 0x0FBF)
PTT = DeviceAdded(DeviceId(2), 3, True, 3, 0x1209, 0x0001)


class FakeVhci(VhciController):
    """sysfs に書く代わりに、つないだソケットを覚えておく vhci。"""

    def __init__(self, path: Path) -> None:
        """一時ディレクトリに status を用意する。"""
        (path / "status").write_text(VHCI_STATUS)
        super().__init__(path)
        self.kernel_sides: dict[int, socket.socket] = {}
        self.attached: list[tuple[int, int]] = []
        self.detached: list[int] = []
        self.next_port = 0

    def attach(self, kernel_side: socket.socket, devid: int, speed: int) -> int:
        """ポートを払い出し、カーネル側のソケットを複製して覚える。"""
        port = self.next_port
        self.next_port += 1
        self.attached.append((devid, speed))
        self.kernel_sides[port] = kernel_side.dup()
        return port

    def detach(self, port: int) -> None:
        """切り離したポートを記録する。"""
        self.detached.append(port)
        self.kernel_sides.pop(port).close()


@pytest.fixture
def peer() -> Iterator[tuple[socket.socket, socket.socket]]:
    """公開側と接続側のソケットの組。"""
    server_side, client_side = socket.socketpair()
    server_side.settimeout(2)
    client_side.settimeout(2)
    yield server_side, client_side
    server_side.close()
    client_side.close()


def receive_messages(sock: socket.socket, reader: FrameReader) -> list[Message]:
    """届いたメッセージを読む。"""
    return reader.feed(sock.recv(65536))


def test_session_routes_messages(tmp_path: Path, peer: tuple[socket.socket, socket.socket]) -> None:
    """機器の追加・依頼・結果・取り外しを、ポートと中継役に振り分ける。"""
    server_side, client_side = peer
    vhci = FakeVhci(tmp_path)
    session = Session(Source("usb-server.example", 3250), client_side, vhci)
    session.dispatch(MICROPHONE)
    session.dispatch(PTT)
    microphone = vhci.kernel_sides[0]
    microphone.sendall(cmd_submit(5, 0x80, 18, GET_DESCRIPTOR))
    stream_import.check_vhci(session, [session.devices[DeviceId(1)].bridge.vhci])
    reader = FrameReader()
    assert receive_messages(server_side, reader) == [
        TransferRequest(DeviceId(1), RequestId(5), 0x80, GET_DESCRIPTOR, 18, b"")
    ]
    session.dispatch(TransferResult(DeviceId(1), RequestId(5), 0, 2, b"ok"))
    assert read_reply(microphone)[:2] == (wire.RET_SUBMIT, 5)
    session.dispatch(IsoPackets(DeviceId(1), 0x81, (b"a",)))
    session.dispatch(Tunnel(DeviceId(2), b"usbip"))
    assert vhci.kernel_sides[1].recv(5) == b"usbip"
    session.dispatch(Tunnel(DeviceId(1), b"ignored"))
    session.dispatch(TransferResult(DeviceId(9), RequestId(1), 0, 0, b""))
    session.log_stats()
    session.dispatch(DeviceRemoved(DeviceId(1)))
    session.dispatch(DeviceRemoved(DeviceId(1)))
    session.dispatch(Heartbeat())
    assert vhci.detached == [0]
    assert vhci.attached == [(9, 2), (3, 3)]
    session.remove_all()
    assert vhci.detached == [0, 1]


def test_attach_failure_closes_sockets(tmp_path: Path, peer: tuple[socket.socket, socket.socket]) -> None:
    """vhci につなげなければ、作ったソケットを閉じて例外を伝える。"""
    _server_side, client_side = peer
    (tmp_path / "status").write_text("hub port sta\n")
    session = Session(Source("usb-server.example", 3250), client_side, VhciController(tmp_path))
    with pytest.raises(RuntimeError, match="空きポート"):
        session.dispatch(MICROPHONE)
    assert session.devices == {}


def test_hello_is_checked() -> None:
    """最初のメッセージが対応する版の Hello でなければ拒否する。"""
    source = Source("usb-server.example", 3250)
    check_hello(Hello(1), source)
    for message in (Hello(2), Heartbeat()):
        with pytest.raises(ProtocolError):
            check_hello(message, source)


def test_keep_alive(tmp_path: Path, peer: tuple[socket.socket, socket.socket]) -> None:
    """一定時間ごとに生存通知を送り、相手が黙り続けたら通信断とする。"""
    server_side, client_side = peer
    session = Session(Source("usb-server.example", 3250), client_side, FakeVhci(tmp_path))
    session.last_sent_s -= stream_import.HEARTBEAT_INTERVAL_S
    keep_alive(session)
    assert receive_messages(server_side, FrameReader()) == [Heartbeat()]
    session.last_received_s -= stream_import.PEER_TIMEOUT_S + 1
    with pytest.raises(ConnectionError, match="応答がありません"):
        keep_alive(session)


def serve_once(server: socket.socket, messages: list[Message]) -> threading.Thread:
    """1回だけ接続を受け、メッセージを送ってから閉じる公開側を動かす。"""

    def answer() -> None:
        """接続を受けて送り、相手の送信を少し待ってから閉じる。"""
        sock, _address = server.accept()
        sock.sendall(b"".join(encode(message) for message in messages))
        time.sleep(0.2)
        sock.close()

    thread = threading.Thread(target=answer)
    thread.start()
    return thread


def test_worker_connects_and_cleans_up(tmp_path: Path) -> None:
    """接続して機器をつなぎ、切断されたら切り離して失敗を一度だけ記録する。"""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    thread = serve_once(server, [Hello(1), MICROPHONE])
    vhci = FakeVhci(tmp_path)
    worker = SourceWorker(Source("127.0.0.1", port), vhci, 0.01)
    with pytest.raises(ConnectionError, match="接続を閉じました"):
        worker.run_once(threading.Event())
    thread.join()
    assert vhci.detached == [0]
    worker.report_failure(ConnectionError("x"))
    worker.report_failure(ConnectionError("x"))
    assert worker.last_error.endswith("x")
    server.close()


def test_worker_stops_on_request(tmp_path: Path) -> None:
    """停止を指示されたら、接続できない相手への再試行もやめる。"""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.close()
    stop = threading.Event()
    worker = SourceWorker(Source("127.0.0.1", port), FakeVhci(tmp_path), 0.01)
    thread = threading.Thread(target=worker.run, args=(stop,))
    thread.start()
    time.sleep(0.1)
    stop.set()
    thread.join(2)
    assert not thread.is_alive()
    assert "127.0.0.1" in worker.last_error


def test_serve_runs_one_worker_per_source(tmp_path: Path) -> None:
    """公開側ごとにスレッドを立て、停止の指示で全部終わる。"""
    stop = threading.Event()
    stop.set()
    settings = ImportSettings((Source("127.0.0.1", 1), Source("127.0.0.1", 2)), 0.01)
    serve(settings, FakeVhci(tmp_path), stop)


def test_main_rejects_bad_config(tmp_path: Path) -> None:
    """設定が不正か接続先が無ければ終了する。"""
    with pytest.raises(SystemExit, match="config.toml"):
        main(["--config", str(tmp_path / "config.toml")])
    empty = tmp_path / "empty.toml"
    empty.write_text("interval = 3\n")
    with pytest.raises(SystemExit, match="source"):
        main(["--config", str(empty)])


def test_main_starts_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """設定を読んでシグナルを登録し、接続の維持を始める。"""
    config = tmp_path / "config.toml"
    config.write_text('[[source]]\nhost = "usb-server.example"\n')
    started: list[ImportSettings] = []
    handlers: list[Callable[[int, FrameType | None], None]] = []

    def fake_serve(settings: ImportSettings, _vhci: VhciController, stop: threading.Event) -> None:
        """SIGTERM の処理を呼んで停止が伝わることを確かめる。"""
        started.append(settings)
        handlers[0](signal.SIGTERM, None)
        assert stop.is_set()

    monkeypatch.setattr(stream_import, "serve", fake_serve)
    monkeypatch.setattr(signal, "signal", lambda _signum, handler: handlers.append(handler))
    main(["--config", str(config)])
    assert started[0].sources == (Source("usb-server.example", 3250),)


def test_run_session_until_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hello と機器を受け取り、定期的に集計を記録し、停止の指示で終わる。"""
    monkeypatch.setattr(stream_import, "SELECT_TIMEOUT_S", 0.01)
    monkeypatch.setattr(stream_import, "STATS_INTERVAL_S", 0.0)
    server_side, client_side = socket.socketpair()
    vhci = FakeVhci(tmp_path)
    session = Session(Source("usb-server.example", 3250), client_side, vhci)
    server_side.sendall(encode(Hello(1)) + encode(PTT))
    stop = threading.Event()
    thread = threading.Thread(target=stream_import.run_session, args=(session, stop))
    thread.start()
    time.sleep(0.2)
    stop.set()
    thread.join(2)
    assert list(session.devices) == [PTT.device_id]
    session.dispatch(TransferResult(PTT.device_id, RequestId(1), 0, 0, b""))
    session.remove_all()
    server_side.close()
    client_side.close()
