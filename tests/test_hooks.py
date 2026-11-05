"""module/bin/hooks: release (module purge) deaktiviert den Bot, MAS ersetzt."""
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load():
    loader = importlib.machinery.SourceFileLoader("chat_hooks", str(ROOT / "module/bin/hooks"))
    spec = importlib.util.spec_from_loader("chat_hooks", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeSync:
    class SyncError(Exception):
        def __init__(self, text, transient=False):
            super().__init__(text)
            self.transient = transient

    CONF = "conf"

    def __init__(self, user=None, fail=None):
        self.user, self.fail, self.calls = user, fail, []

    def load_conf(self, path):
        return {}

    @staticmethod
    def q(value):
        return value

    def Mas(self, conf):
        sync = self

        class Mas:
            def call(self, method, path, expect=(200,)):
                sync.calls.append((method, path))
                if sync.fail:
                    raise sync.fail
                if method == "GET":
                    return {"data": sync.user} if sync.user else {"errors": []}
                return {}
        return Mas()


def test_deactivates_bot(capsys):
    sync = FakeSync({"id": "01X", "attributes": {"deactivated_at": None}})
    load().release({"module": "dms", "chat_bot": "havora-bot-dms"}, sync)
    assert sync.calls == [("GET", "/users/by-username/havora-bot-dms"), ("POST", "/users/01X/deactivate")]
    assert "@havora-bot-dms deaktiviert (Modul dms)" in capsys.readouterr().out


def test_no_bot_or_missing_account():
    sync = FakeSync(None)
    hooks = load()
    hooks.release({"module": "dms", "chat_bot": None}, sync)
    assert sync.calls == []
    hooks.release({"module": "dms", "chat_bot": "havora-bot-dms"}, sync)
    assert sync.calls == [("GET", "/users/by-username/havora-bot-dms")]


def test_refuses_other_names():
    with pytest.raises(SystemExit, match="kein Bot-Name"):
        load().release({"module": "x", "chat_bot": "anna"}, FakeSync())


def test_later_when_mas_down():
    sync = FakeSync(fail=OSError("verweigert"))
    with pytest.raises(SystemExit) as e:
        load().release({"module": "dms", "chat_bot": "havora-bot-dms"}, sync)
    assert e.value.code == 75
