"""havora-chat federation: Änderung von chat.federation (reine Logik, ohne havora-core)."""
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("havora_chat", str(ROOT / "sbin" / "havora-chat"))
spec = importlib.util.spec_from_loader("havora_chat", loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)


def test_modes():
    chat = {"brand": "Talk"}
    assert cli.change(chat, "open") == {"brand": "Talk", "federation": {"mode": "open"}}
    assert chat == {"brand": "Talk"}, "Eingabe bleibt unverändert"
    assert cli.change({"federation": {"mode": "open", "limit_remote_rooms": 0}}, "off") == \
        {"federation": {"mode": "off", "limit_remote_rooms": 0}}
    assert cli.change(None, "allowlist", ["partner.de"]) == \
        {"federation": {"mode": "allowlist", "allowlist": ["partner.de"]}}


def test_allow_deny():
    chat = cli.change({}, "allow", ["a.de", "b.de", "a.de"])
    assert chat == {"federation": {"allowlist": ["a.de", "b.de"]}}
    assert cli.change(chat, "deny", ["a.de"]) == {"federation": {"allowlist": ["b.de"]}}
    assert cli.change(chat, "deny", ["a.de", "b.de"]) == {"federation": {}}
    with pytest.raises(cli.Error, match="nicht in der Allowlist"):
        cli.change(chat, "deny", ["c.de"])
    strict = cli.change(chat, "allowlist")
    assert strict["federation"]["mode"] == "allowlist"
    with pytest.raises(cli.Error, match="wäre leer"):
        cli.change(strict, "deny", ["a.de", "b.de"])


@pytest.mark.parametrize("bad", ["kein server", "Partner.DE", "partner", "-x.de", "a" * 64 + ".de"])
def test_invalid_names(bad):
    with pytest.raises(cli.Error, match="kein gültiger"):
        cli.change({}, "allow", [bad])


def test_errors():
    with pytest.raises(cli.Error, match="leer"):
        cli.change({}, "allowlist")
    with pytest.raises(cli.Error, match="keine Server"):
        cli.change({}, "off", ["a.de"])
    with pytest.raises(cli.Error, match="mindestens einen"):
        cli.change({}, "allow")


def test_describe():
    assert cli.describe({})[0] == "off"
    mode, lines = cli.describe({"federation": {"mode": "open", "allowlist": ["a.de"]}})
    assert mode == "open" and lines[1] == "Allowlist: a.de (gilt erst mit Modus allowlist)"
    assert cli.describe({"federation": {"mode": "allowlist", "allowlist": ["a.de"]}})[1][1] == "Allowlist: a.de"


def test_requires_root(monkeypatch, capsys):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["federation", "status"]) == 1
    assert "braucht root" in capsys.readouterr().err
