import os
import socket
import time

import pytest
import wn_helpers as h


@pytest.fixture(autouse=True)
def _offline_and_fast(request, monkeypatch):
    """No real sockets (except the live test) and no real sleeping (pacing)."""
    if request.node.get_closest_marker("live"):
        return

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
