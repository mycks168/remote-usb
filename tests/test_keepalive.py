"""実 TCP 接続で公開サーバー用ライブラリと無応答時の解放を検証する。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import install


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """試験用 CPU 向けに実ライブラリを構築する。"""
    root = tmp_path_factory.mktemp("keepalive")
    install.build_keepalive(root)
    return root / "opt/remote-usb/usbip_keepalive.so"


def run_preloaded(library: Path, script: str, timeout: int = 10) -> None:
    """本番と同じ LD_PRELOAD で独立プロセスのソケットを検証する。"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "LD_PRELOAD": str(library)},
        text=True, capture_output=True, timeout=timeout, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("family", ["AF_INET", "AF_INET6"])
@pytest.mark.parametrize("method", ["accept", "accept4"])
def test_real_socket_options(library: Path, family: str, method: str) -> None:
    """IPv4/IPv6 と両 accept API で設定値・データ通信・失敗を確認する。"""
    run_preloaded(library, f'''
import ctypes
import errno
import socket

libc = ctypes.CDLL(None, use_errno=True)
accept = libc.{method}
extra = [socket.SOCK_CLOEXEC] if "{method}" == "accept4" else []
assert accept(-1, None, None, *extra) == -1
assert ctypes.get_errno() == errno.EBADF
with socket.socket(socket.{family}) as listener:
    listener.bind(("::1" if "{family}" == "AF_INET6" else "127.0.0.1", 0))
    listener.listen()
    assert listener.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 0
    with socket.socket(socket.{family}) as client:
        client.connect(listener.getsockname())
        fd = accept(listener.fileno(), None, None, *extra)
        assert fd >= 0
        with socket.socket(fileno=fd) as connection:
            assert connection.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
            for option, expected in [(socket.TCP_KEEPIDLE, 15), (socket.TCP_KEEPINTVL, 5),
                                     (socket.TCP_KEEPCNT, 3), (socket.TCP_USER_TIMEOUT, 30000)]:
                assert connection.getsockopt(socket.IPPROTO_TCP, option) == expected
            client.sendall(b"usbip")
            assert connection.recv(5) == b"usbip"
''')


def test_reject_unconfigurable_socket(library: Path, tmp_path: Path) -> None:
    """TCP の設定ができない接続は閉じてエラーにする。"""
    run_preloaded(library, f'''
import ctypes
import socket
libc = ctypes.CDLL(None, use_errno=True)
with socket.socket(socket.AF_UNIX) as listener:
    listener.bind({str(tmp_path / "socket")!r})
    listener.listen()
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(listener.getsockname())
        assert libc.accept(listener.fileno(), None, None) == -1
        client.settimeout(1)
        assert client.recv(1) == b""
''')


@pytest.mark.skipif(os.geteuid() != 0, reason="パケット破棄試験は管理者権限で別途実行する")
def test_silent_peer_timeout_and_healthy_idle(library: Path) -> None:
    """無応答の接続だけを実時間で解放し、正常なアイドル接続を維持する。"""
    run_preloaded(library, '''
import ctypes
import socket
import time

class Filter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
                ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]

class Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("filters", ctypes.POINTER(Filter))]

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    with socket.create_connection(listener.getsockname()) as dead_client:
        dead, _ = listener.accept()
        with dead, socket.create_connection(listener.getsockname()) as healthy_client:
            healthy, _ = listener.accept()
            with healthy:
                # 応答パケットだけを捨て、端末が無言で消失した状態を再現する。
                filters = (Filter * 1)(Filter(6, 0, 0, 0))
                program = Program(1, filters)
                dead.setsockopt(socket.SOL_SOCKET, 26, bytes(program))
                dead.settimeout(50)
                start = time.monotonic()
                try:
                    dead.recv(1)
                    raise AssertionError("無応答の接続がエラーにならない")
                except TimeoutError as error:
                    assert error.errno == 110, repr(error)
                assert 25 < time.monotonic() - start < 50
                healthy_client.sendall(b"still alive")
                healthy.settimeout(2)
                assert healthy.recv(11) == b"still alive"
''', timeout=55)
