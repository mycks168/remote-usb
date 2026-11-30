"""設定ファイル（TOML）を型付きの設定に変換する。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import NewType

DEFAULT_CONFIG_PATH = Path("/etc/remote-usb/config.toml")
DEFAULT_STREAM_PORT = 3250
DEFAULT_INTERVAL_S = 3.0
USB_ID_SEPARATOR = ":"
HEXADECIMAL = 16

UsbId = NewType("UsbId", tuple[int, int])
TomlTable = dict[str, object]


class SettingsError(ValueError):
    """設定ファイルの内容が不正。"""


@dataclass(frozen=True)
class ExportSettings:
    """公開側の設定。"""

    usb_ids: frozenset[UsbId]
    listen_port: int
    has_virtual_devices: bool
    interval_s: float


@dataclass(frozen=True)
class Source:
    """接続側から見た公開側1台。"""

    host: str
    port: int


@dataclass(frozen=True)
class ImportSettings:
    """接続側の設定。"""

    sources: tuple[Source, ...]
    interval_s: float


def parse_usb_id(text: str) -> UsbId:
    """'1234:abcd' 形式の VID:PID を数値の組にする。"""
    try:
        vendor, product = text.split(USB_ID_SEPARATOR)
        return UsbId((int(vendor, HEXADECIMAL), int(product, HEXADECIMAL)))
    except ValueError as error:
        raise SettingsError(f"VID:PID の形式が不正です: {text!r}") from error


def table(parent: TomlTable, key: str) -> TomlTable:
    """子のテーブルを取り出す。無ければ空にする。"""
    value = parent.get(key, {})
    if not isinstance(value, dict):
        raise SettingsError(f"[{key}] はテーブルで指定してください")
    return value


def integer(parent: TomlTable, key: str, default: int) -> int:
    """整数の値を取り出す。"""
    value = parent.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise SettingsError(f"{key} は整数で指定してください: {value!r}")
    return value


def interval(document: TomlTable) -> float:
    """監視と再接続の間隔（秒）を取り出す。"""
    value = document.get("interval", DEFAULT_INTERVAL_S)
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        raise SettingsError(f"interval は正の数で指定してください: {value!r}")
    return float(value)


def load_document(path: Path) -> TomlTable:
    """TOML を読み込む。"""
    try:
        return tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise SettingsError(f"設定ファイル {path} を読めません: {error}") from error


def export_settings(document: TomlTable) -> ExportSettings:
    """公開側の設定を取り出す。"""
    export = table(document, "export")
    ids = export.get("ids", [])
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise SettingsError("export.ids は文字列の配列で指定してください")
    return ExportSettings(
        usb_ids=frozenset(parse_usb_id(item) for item in ids),
        listen_port=integer(export, "port", DEFAULT_STREAM_PORT),
        has_virtual_devices=table(document, "server").get("virtual_devices", False) is True,
        interval_s=interval(document),
    )


def import_settings(document: TomlTable) -> ImportSettings:
    """接続側の設定を取り出す。同じ公開側の重複は1つにまとめる。"""
    entries = document.get("source", [])
    if not isinstance(entries, list):
        raise SettingsError("[[source]] は配列のテーブルで指定してください")
    sources: list[Source] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("host"), str):
            raise SettingsError("[[source]] には host を文字列で指定してください")
        source = Source(entry["host"], integer(entry, "port", DEFAULT_STREAM_PORT))
        if source not in sources:
            sources.append(source)
    return ImportSettings(tuple(sources), interval(document))
