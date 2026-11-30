"""各スクリプトを直接実行したときの入口の試験。"""

from __future__ import annotations

import runpy
import sys

import pytest


@pytest.mark.parametrize("script", ["install.py", "stream_export.py", "stream_import.py"])
def test_script_shows_help(
    script: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--help で使い方を表示して終わる。"""
    monkeypatch.setattr(sys, "argv", [script, "--help"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(script, run_name="__main__")
    assert exit_info.value.code == 0
    assert "usage" in capsys.readouterr().out
