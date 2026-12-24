"""module/bin/busy-rooms und who-rooms: Belegt-Prüfung rooms (ADR 0058, kind call)."""
import base64
import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SECRET = "test-geheimnis-livekit"


def load(name="busy-rooms"):
    loader = importlib.machinery.SourceFileLoader("chat_" + name.replace("-", "_"), str(ROOT / "module/bin" / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


busy = load()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@pytest.fixture
def home(tmp_path):
    (tmp_path / "livekit.yaml").write_text(f'port: 7880\nkeys:\n  havora: "{SECRET}"\n')
    return tmp_path


class FakeApi:
    def __init__(self, rooms=(), participants=None, error=None):
        self._rooms, self._participants, self.error = list(rooms), participants or {}, error

    def __call__(self, port, secret):
        assert (port, secret) == (7880, SECRET)
        return self

    def rooms(self):
        if self.error:
            raise self.error
        return self._rooms

    def participants(self, room):
        return self._participants.get(room, [])


def run(capsys, home, api, argv=()):
    code = busy.main(list(argv), {"HAVORA_HOME": str(home)}, api)
    out = capsys.readouterr()
    return code, out


def test_token_is_valid_hs256():
    tok = busy.token(SECRET, {"roomList": True}, now=1000)
    head, body, sig = tok.split(".")
    assert json.loads(unb64(head)) == {"alg": "HS256", "typ": "JWT"}
    claims = json.loads(unb64(body))
    assert claims["iss"] == "havora" and claims["video"] == {"roomList": True}
    assert claims["nbf"] < 1000 < claims["exp"] <= 1060
    expected = hmac.new(SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert unb64(sig) == expected


def test_free_without_participants(capsys, home):
    code, out = run(capsys, home, FakeApi([{"name": "leer", "num_participants": 0}, {"name": "x"}]))
    assert code == 0
    assert json.loads(out.out) == {"busy": False, "reason": "kein laufender Anruf", "count": 0}


def test_busy_counts_rooms_and_people(capsys, home):
    rooms = [{"name": "a", "num_participants": 3}, {"name": "b", "numParticipants": 2}, {"name": "c"}]
    code, out = run(capsys, home, FakeApi(rooms))
    assert code == 1
    assert json.loads(out.out) == {"busy": True, "reason": "2 Räume mit 5 Teilnehmern", "count": 2}
    assert out.out.count("\n") == 1


def test_busy_singular(capsys, home):
    code, out = run(capsys, home, FakeApi([{"name": "a", "num_participants": 1}]))
    assert code == 1 and json.loads(out.out)["reason"] == "1 Raum mit 1 Teilnehmer"


def test_no_names_in_busy_output(capsys, home):
    api = FakeApi([{"name": "!raum:muster.de", "num_participants": 1}],
                  {"!raum:muster.de": [{"identity": "@anna:muster.de:DEV", "name": "Anna Muster"}]})
    code, out = run(capsys, home, api)
    assert code == 1 and "Anna" not in out.out and "anna" not in out.out


def test_not_running_is_free(capsys, home):
    code, out = run(capsys, home, FakeApi(error=busy.NotRunning("Verbindung abgewiesen")))
    assert code == 0
    assert json.loads(out.out) == {"busy": False, "reason": "läuft nicht", "count": 0}


def test_missing_config_is_free(capsys, tmp_path):
    code, out = run(capsys, tmp_path, FakeApi())
    assert code == 0 and json.loads(out.out)["reason"] == "läuft nicht"


def test_error_is_unknown(capsys, home):
    code, out = run(capsys, home, FakeApi(error=busy.CheckError("LiveKit ListRooms: HTTP 401")))
    assert code == 2
    data = json.loads(out.out)
    assert data["busy"] is True and "HTTP 401" in data["reason"]
    assert SECRET not in out.out + out.err


def test_missing_key_is_unknown(capsys, tmp_path):
    (tmp_path / "livekit.yaml").write_text("port: 7880\nkeys: {}\n")
    code, out = run(capsys, tmp_path, FakeApi())
    assert code == 2


def test_who_lists_people(capsys, home):
    api = FakeApi([{"name": "r1", "num_participants": 2}, {"name": "leer", "num_participants": 0}],
                  {"r1": [{"identity": "@anna:muster.de:DEVICE1", "name": "Anna Muster"},
                          {"identity": "@ben:muster.de:DEV2", "name": ""},
                          {"identity": "egress", "name": "Aufnahme", "permission": {"hidden": True}},
                          {"identity": "abc123"}],
                   "leer": [{"identity": "@x:muster.de"}]})
    code, out = run(capsys, home, api, ["--who"])
    assert code == 0
    assert json.loads(out.out) == {"rooms": [{"room": "r1", "participants": [
        {"name": "Anna Muster", "account": "@anna:muster.de"},
        {"name": "@ben:muster.de", "account": "@ben:muster.de"},
        {"name": "ohne Namen"}]}]}


def test_who_not_running(capsys, home):
    code, out = run(capsys, home, FakeApi(error=busy.NotRunning("x")), ["--who"])
    assert code == 0 and json.loads(out.out) == {"rooms": []}


def test_who_error(capsys, home):
    code, out = run(capsys, home, FakeApi(error=busy.CheckError("kaputt")), ["--who"])
    assert code == 2 and out.out == "" and "kaputt" in out.err


class Response:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_livekit_requests():
    seen = []

    def opener(req, timeout):
        seen.append(req)
        if req.full_url.endswith("ListRooms"):
            return Response(b'{"rooms": [{"name": "r", "num_participants": 1}]}')
        return Response(b'{"participants": [{"identity": "@a:b"}]}')

    api = busy.LiveKit(7880, SECRET, opener)
    assert api.rooms() == [{"name": "r", "num_participants": 1}]
    assert api.participants("r") == [{"identity": "@a:b"}]
    assert seen[0].full_url == "http://127.0.0.1:7880/twirp/livekit.RoomService/ListRooms"
    claims = json.loads(unb64(seen[1].headers["Authorization"].split()[1].split(".")[1]))
    assert claims["video"] == {"roomAdmin": True, "room": "r"}
    assert json.loads(seen[1].data) == {"room": "r"}


def test_livekit_refused_is_not_running():
    def opener(req, timeout):
        raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))

    with pytest.raises(busy.NotRunning):
        busy.LiveKit(7880, SECRET, opener).rooms()


def test_livekit_timeout_is_error():
    def opener(req, timeout):
        raise urllib.error.URLError(TimeoutError("timed out"))

    with pytest.raises(busy.CheckError):
        busy.LiveKit(7880, SECRET, opener).rooms()


def test_who_wrapper_loads_busy():
    assert hasattr(load("who-rooms").load(), "who")


def test_contract():
    import yaml
    meta = yaml.safe_load((ROOT / "module/module.yaml").read_text())
    assert meta["busy"] == [{"id": "rooms", "kind": "call", "command": ["bin/busy-rooms"], "timeout": "10s",
                             "who": ["bin/who-rooms"]}]
    units = meta["restart"]["units"]
    for unit in ("havora-chat-livekit", "havora-chat-lk-jwt"):
        assert units[unit] == {"class": "window", "busy": ["rooms"]}
    for path in ("bin/busy-rooms", "bin/who-rooms"):
        assert (ROOT / "module" / path).stat().st_mode & 0o111
