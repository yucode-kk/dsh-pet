"""gateway_link 的 attach 入口：公开 argv 失败时回退到 PATH 上的 hermes。"""

from __future__ import annotations

import json
import sys
import types
from types import SimpleNamespace

import pytest

from hermes.hermes_adapter import gateway_link as gl


class FakeRun:
    """``subprocess.run`` 的替身：按 argv[0] 决定成败，记下每次调用。"""

    def __init__(self, results):
        self.results = results
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        payload = self.results.get(argv[0])
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, tuple):
            code, text = payload
            return SimpleNamespace(returncode=code, stdout=text, stderr=text)
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")


@pytest.fixture
def public_argv(monkeypatch):
    """装一个假的 ``hermes_cli.chat_launch``：公开 argv 固定成可辨认的一串。"""
    fake_cli = types.ModuleType("hermes_cli")
    fake_launch = types.ModuleType("hermes_cli.chat_launch")
    fake_launch.hermes_command = lambda args=(): ["/opt/store/python", *args]
    fake_cli.chat_launch = fake_launch
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.chat_launch", fake_launch)
    return "/opt/store/python"


def test_attach_prefers_the_public_argv(monkeypatch, public_argv):
    runner = FakeRun({public_argv: {"url": "ws://127.0.0.1:1/api/ws", "protocols": ["hermes-gateway-v1"]}})
    monkeypatch.setattr(gl.subprocess, "run", runner)
    monkeypatch.setattr(gl.shutil, "which", lambda name: "/usr/local/bin/hermes")

    payload = gl._attach_payload()

    assert payload["url"] == "ws://127.0.0.1:1/api/ws"
    assert runner.calls == [[public_argv, "gateway", "attach", "--json"]]


def test_attach_falls_back_to_the_path_launcher(monkeypatch, public_argv):
    """PM 的 store 解释器在没 commit 依赖时会直接退出 1：退回 PATH 上的 hermes。"""
    runner = FakeRun({
        public_argv: (1, "hermes: no dependency environment is committed for this install"),
        "/usr/local/bin/hermes": {"url": "ws://127.0.0.1:2/api/ws", "protocols": []},
    })
    monkeypatch.setattr(gl.subprocess, "run", runner)
    monkeypatch.setattr(gl.shutil, "which", lambda name: "/usr/local/bin/hermes")

    payload = gl._attach_payload()

    assert payload["url"] == "ws://127.0.0.1:2/api/ws"
    assert [call[0] for call in runner.calls] == [public_argv, "/usr/local/bin/hermes"]


def test_attach_reports_every_failure(monkeypatch, public_argv):
    runner = FakeRun({public_argv: (1, "boom"), "/usr/local/bin/hermes": (2, "also boom")})
    monkeypatch.setattr(gl.subprocess, "run", runner)
    monkeypatch.setattr(gl.shutil, "which", lambda name: "/usr/local/bin/hermes")

    with pytest.raises(gl.GatewayLinkError) as info:
        gl._attach_payload()
    assert "boom" in str(info.value) and "also boom" in str(info.value)


def test_attach_without_any_launcher(monkeypatch):
    """既没有公开入口也没有 PATH 上的 hermes：干净地报错，不猜路径。"""
    monkeypatch.setitem(sys.modules, "hermes_cli", None)
    monkeypatch.setitem(sys.modules, "hermes_cli.chat_launch", None)
    monkeypatch.setattr(gl.shutil, "which", lambda name: None)

    with pytest.raises(gl.GatewayLinkError):
        gl._attach_payload()


def test_attach_rejects_output_without_a_url(monkeypatch, public_argv):
    runner = FakeRun({public_argv: {"protocols": ["hermes-gateway-v1"]}})
    monkeypatch.setattr(gl.subprocess, "run", runner)
    monkeypatch.setattr(gl.shutil, "which", lambda name: None)

    with pytest.raises(gl.GatewayLinkError) as info:
        gl._attach_payload()
    assert "url" in str(info.value)
