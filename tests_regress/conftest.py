"""Regression tests for round-3 review findings. Independent of tests/ (locked)."""

import os
import socket
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))

import wn_helpers as h


@pytest.fixture(autouse=True)
def _offline_and_fast(monkeypatch):
    """No real sockets and no real sleeping (pacing)."""

    def _blocked(self, *args, **kwargs):
        raise OSError("network access is blocked in tests")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", lambda self, *a, **k: 111)
    monkeypatch.setattr(time, "sleep", lambda s: None)


@pytest.fixture
def make_settings(tmp_path, monkeypatch):
    """Return a factory: make_settings(**env) -> Settings loaded from a clean env."""
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("WN_"):
            monkeypatch.delenv(key)

    def factory(**env):
        env.setdefault("WN_CACHE_DIR", str(tmp_path / "cache"))
        for k, v in env.items():
            monkeypatch.setenv(k, str(v))
        return h.load_settings()

    return factory
