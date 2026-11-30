"""settings と vhci の試験。"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from settings import (
    DEFAULT_STREAM_PORT,
    SettingsError,
    Source,
    UsbId,
    export_settings,
    import_settings,
    load_document,
)
from vhci import VhciController

VHCI_STATUS = """hub port sta spd dev      sockfd local_busid
hs  0000 006 002 00050009 000003 5-1
hs  0001 004 000 00000000 000000 0-0
ss  0008 004 000 00000000 000000 0-0
"""


def write_config(tmp_path: Path, text: str) -> Path:
    """設定ファイルを作る。"""
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_export_settings(tmp_path: Path) -> None:
    """公開側の設定を読む。"""
    path = write_config(
        tmp_path,
        'interval = 2\n[server]\nvirtual_devices = true\n[export]\nids = ["03f0:0fbf"]\nport = 4000\n',
    )
    settings = export_settings(load_document(path))
    assert settings.usb_ids == frozenset({UsbId((0x03F0, 0x0FBF))})
    assert (settings.listen_port, settings.has_virtual_devices, settings.interval_s) == (4000, True, 2.0)


def test_export_defaults() -> None:
    """省略した値は既定値にする。"""
    settings = export_settings({})
    assert (settings.usb_ids, settings.listen_port, settings.has_virtual_devices) == (
        frozenset(),
        DEFAULT_STREAM_PORT,
        False,
    )


def test_import_settings_merge_duplicates() -> None:
    """同じ公開側の重複は1つにまとめる。"""
    document: dict[str, object] = {
        "source": [
            {"host": "usb-server.example"},
            {"host": "usb-server.example", "port": 3250},
            {"host": "usb-server-car.example"},
        ]
    }
    settings = import_settings(document)
    assert settings.sources == (Source("usb-server.example", 3250), Source("usb-server-car.example", 3250))


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"export": {"ids": ["zz"]}}, "VID:PID"),
        ({"export": {"ids": "03f0:0fbf"}}, "文字列の配列"),
        ({"export": []}, "テーブル"),
        ({"export": {"port": "x"}}, "整数"),
        ({"export": {"port": True}}, "整数"),
        ({"interval": 0}, "正の数"),
        ({"interval": True}, "正の数"),
    ],
)
def test_invalid_export_settings(document: dict[str, object], message: str) -> None:
    """不正な公開側の設定は、場所の分かるエラーにする。"""
    with pytest.raises(SettingsError, match=message):
        export_settings(document)


@pytest.mark.parametrize(
    "document",
    [{"source": {"host": "x"}}, {"source": [{"port": 1}]}, {"source": ["x"]}],
)
def test_invalid_import_settings(document: dict[str, object]) -> None:
    """不正な接続側の設定はエラーにする。"""
    with pytest.raises(SettingsError, match="source"):
        import_settings(document)


def test_unreadable_config(tmp_path: Path) -> None:
    """読めない設定ファイルはパス付きのエラーにする。"""
    with pytest.raises(SettingsError, match="config.toml"):
        load_document(tmp_path / "config.toml")
    with pytest.raises(SettingsError, match="config.toml"):
        load_document(write_config(tmp_path, "= broken"))


def test_vhci_attach_and_detach(tmp_path: Path) -> None:
    """USB 2.0 側の空きポートにつなぎ、切り離す。"""
    (tmp_path / "status").write_text(VHCI_STATUS)
    kernel_side, agent_side = socket.socketpair()
    controller = VhciController(tmp_path)
    port = controller.attach(kernel_side, 42, 2)
    assert port == 1
    assert (tmp_path / "attach").read_text() == f"1 {kernel_side.fileno()} 42 2"
    controller.detach(port)
    assert (tmp_path / "detach").read_text() == "1"
    kernel_side.close()
    agent_side.close()


def test_vhci_without_free_port(tmp_path: Path) -> None:
    """空きが無ければエラーにする。"""
    (tmp_path / "status").write_text(VHCI_STATUS.replace("hs  0001 004", "hs  0001 006"))
    kernel_side, agent_side = socket.socketpair()
    with pytest.raises(RuntimeError, match="空きポート"):
        VhciController(tmp_path).attach(kernel_side, 42, 2)
    kernel_side.close()
    agent_side.close()


def test_vhci_attach_failure(tmp_path: Path) -> None:
    """接続の書き込みに失敗したら、内容の分かるエラーにする。"""
    (tmp_path / "status").write_text(VHCI_STATUS)
    (tmp_path / "attach").mkdir()
    kernel_side, agent_side = socket.socketpair()
    with pytest.raises(RuntimeError, match="attach への書き込みに失敗"):
        VhciController(tmp_path).attach(kernel_side, 42, 2)
    kernel_side.close()
    agent_side.close()


def test_vhci_detach_already_detached(tmp_path: Path) -> None:
    """既に外れたポートの切り離しは例外にしない。"""
    (tmp_path / "detach").mkdir()
    VhciController(tmp_path).detach(3)
