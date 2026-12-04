"""Abgleich mit dem AD (module/bin/ad-sync): Zugang, Sperren, Bindung an genau
ein AD-Konto, Konten vorab, Räume aus AD-Gruppen, Bots, Statusprüfung.

AD, MAS und Synapse sind Attrappen mit dem Verhalten, das der Abgleich
braucht (Admin-API von MAS 1.28, Client- und Admin-API von Synapse)."""
import datetime
import importlib.machinery
import importlib.util
import json
import os
import pwd
import subprocess
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("ad_sync", str(ROOT / "module" / "bin" / "ad-sync"))
spec = importlib.util.spec_from_loader("ad_sync", loader)
ad = importlib.util.module_from_spec(spec)
loader.exec_module(ad)

PROVIDER = "01K8HAVRA0CHAT0AVTHEN00000"
CONF = {"server_name": "muster.de", "matrix_url": "https://matrix.muster.de", "base_dn": "DC=ad,DC=muster,DC=de",
        "user_groups": ["havora-chat-users"], "bot_groups": ["havora-chat-bots"],
        "rooms": {"enabled": True, "group_prefix": "room-", "encrypted": True,
                  "everyone": {"enabled": True, "name": "Alle"}, "space": {"enabled": True}},
        "space_name": "Muster GmbH", "system_user": "havora-system", "provider_id": PROVIDER, "client_id": "01K8HAVRA0CHAT0SYNC0000000",
        "client_secret": "geheim", "mas": "http://mas", "mas_admin": "http://mas-admin", "synapse": "http://synapse"}


@pytest.fixture(autouse=True)
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "STATE", tmp_path / "sync.json")
    monkeypatch.setenv("HAVORA_CHAT_SYNC_LOCK", str(tmp_path / "lock"))


# --- Attrappen -------------------------------------------------------------------

class FakeAD:
    def __init__(self):
        self.accounts_ = {}
        self.groups = {}     # Name → {"members": set(Namen), "description", "guid"}
        self.counter = 0

    def add(self, name, created=None, disabled=False, groups=(), mail=None):
        self.counter += 1
        self.accounts_[name.lower()] = {
            "name": name, "created": created or f"2026103112{self.counter:04d}.0Z", "guid": f"guid-{name}-{self.counter}",
            "disabled": disabled, "expired": False, "display": name.title(), "mail": mail or ""}
        for g in groups:
            self.groups.setdefault(g, {"members": set(), "description": "", "guid": f"g-{g}"})["members"].add(name.lower())

    def delete(self, name):
        del self.accounts_[name.lower()]
        for g in self.groups.values():
            g["members"].discard(name.lower())

    # Schnittstelle von ad.Directory
    def accounts(self):
        return {k: dict(v) for k, v in self.accounts_.items()}

    def group(self, name):
        return {"dn": [f"CN={name},CN=Users,DC=ad"]} if name in self.groups else None

    def members(self, dn):
        name = dn.split(",")[0][3:]
        return {m for m in self.groups[name]["members"] if m in self.accounts_}

    def room_groups(self, prefix):
        return [{"dn": f"CN={n},CN=Users,DC=ad", "name": n, "guid": g["guid"], "description": g["description"]}
                for n, g in self.groups.items() if n.startswith(prefix)]


class FakeServer:
    """MAS (Admin-API) und Synapse in einem; zählt Aufrufe."""

    def __init__(self):
        self.users, self.links, self.sessions, self.emails = {}, {}, {}, []
        self.profiles = {}   # mxid → Anzeigename in Synapse
        self.rooms = {}   # room_id → {"state": {(type, key): content}, "members": {mxid: (membership, sender)}}
        self.tokens = {}  # Token → user_id (persönliche Sitzungen)
        self.n = 0
        self.calls = []

    def nid(self, prefix="01X"):
        self.n += 1
        return f"{prefix}{self.n:023d}"

    def add_user(self, username, locked=False):
        uid = self.nid()
        self.users[uid] = {"username": username, "locked_at": "2026-10-31T10:00:00Z" if locked else None,
                           "deactivated_at": None, "admin": False}
        return uid

    def add_link(self, uid, subject):
        lid = self.nid("01L")
        self.links[lid] = {"subject": subject, "user_id": uid, "provider_id": PROVIDER}
        return lid

    def add_session(self, uid, kind="oauth2-sessions"):
        sid = self.nid("01S")
        self.sessions[sid] = {"kind": kind, "user_id": uid, "active": True}
        return sid

    def active_sessions(self, uid):
        return [s for s in self.sessions.values() if s["user_id"] == uid and s["active"]]

    def uid(self, username):
        return next(i for i, u in self.users.items() if u["username"] == username)

    @staticmethod
    def listing(items):
        return 200, {"data": [{"type": "x", "id": i, "attributes": a} for i, a in items], "links": {}}

    def __call__(self, method, url, headers=None, body=None, timeout=60):
        u = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(u.query))
        path = u.path
        if isinstance(body, (bytes, str)) and u.netloc != "mas":
            body = json.loads(body)
        self.calls.append((method, path))
        if u.netloc == "mas" and path == "/oauth2/token":
            return 200, {"access_token": "admin-token"}
        if u.netloc == "mas-admin":
            assert headers["Authorization"] == "Bearer admin-token"
            return self.mas(method, path.removeprefix("/api/admin/v1"), query, body)
        if u.netloc == "synapse":
            return self.synapse(method, urllib.parse.unquote(path), body, headers["Authorization"][7:])
        raise AssertionError(url)

    def mas(self, method, path, query, body):
        parts = path.strip("/").split("/")
        if path == "/users" and method == "GET":
            return self.listing(self.users.items())
        if path == "/users" and method == "POST":
            if any(u["username"] == body["username"] for u in self.users.values()):
                return 409, {"errors": [{"title": "exists"}]}
            uid = self.add_user(body["username"])
            self.users[uid]["displayname"] = body.get("displayname")
            self.profiles[f"@{body['username']}:muster.de"] = body.get("displayname")
            return 201, {"data": {"id": uid, "attributes": self.users[uid]}}
        if parts[0] == "users" and len(parts) == 3:
            uid, action = parts[1], parts[2]
            user = self.users[uid]
            if action == "lock":
                user["locked_at"] = "2026-10-31T12:00:00Z"
            elif action == "unlock":
                user["locked_at"] = None
            elif action == "set-admin":
                user["admin"] = body["admin"]
            return 200, {"data": {"id": uid, "attributes": user}}
        if parts[0] == "users" and len(parts) == 2:
            return 200, {"data": {"id": parts[1], "attributes": self.users[parts[1]]}}
        if path == "/upstream-oauth-links" and method == "GET":
            items = [(i, link) for i, link in self.links.items()
                     if link["provider_id"] == query.get("filter[provider]", link["provider_id"])
                     and link["subject"] == query.get("filter[subject]", link["subject"])]
            return self.listing(items)
        if path == "/upstream-oauth-links" and method == "POST":
            if any(link["subject"] == body["subject"] for link in self.links.values()):
                return 409, {}
            lid = self.add_link(body["user_id"], body["subject"])
            return 201, {"data": {"id": lid, "attributes": self.links[lid]}}
        if parts[0] == "upstream-oauth-links" and method == "DELETE":
            del self.links[parts[1]]
            return 204, None
        if path == "/user-emails" and method == "POST":
            self.emails.append((body["user_id"], body["email"]))
            return 201, {"data": {"id": "e", "attributes": body}}
        if path == "/user-emails" and method == "GET":
            return self.listing([(f"e{i}", {"user_id": u, "email": e}) for i, (u, e) in enumerate(self.emails)
                                 if u == query["filter[user]"]])
        if parts[0] == "user-emails" and method == "DELETE":
            del self.emails[int(parts[1][1:])]
            return 204, None
        if path == "/personal-sessions" and method == "POST":
            sid = self.add_session(body["actor_user_id"], "personal-sessions")
            token = f"mat_{sid}"
            self.tokens[token] = body["actor_user_id"]
            expires = None
            if body.get("expires_in"):
                expires = (datetime.datetime(2026, 11, 1, tzinfo=datetime.timezone.utc)
                           + datetime.timedelta(seconds=body["expires_in"])).isoformat()
            self.sessions[sid].update(scope=body["scope"], human_name=body["human_name"],
                                      expires_in=body.get("expires_in"), token=token, expires_at=expires)
            return 201, {"data": {"id": sid, "attributes": {"access_token": token, "expires_at": expires}}}
        if parts[0] in ("compat-sessions", "oauth2-sessions", "user-sessions", "personal-sessions"):
            if method == "GET":
                key = "filter[actor_user]" if parts[0] == "personal-sessions" else "filter[user]"
                items = [(i, s) for i, s in self.sessions.items() if s["kind"] == parts[0]
                         and s["user_id"] == query[key] and s["active"]]
                return self.listing(items)
            assert parts[2] in ("finish", "revoke")
            self.sessions[parts[1]]["active"] = False
            self.tokens = {t: u for t, u in self.tokens.items() if t != self.sessions[parts[1]].get("token")}
            return 200, {"data": {}}
        raise AssertionError(f"MAS {method} {path}")

    def mxid_of(self, token):
        return f"@{self.users[self.tokens[token]]['username']}:muster.de"

    def synapse(self, method, path, body, token):
        me = self.mxid_of(token)
        if path == "/_matrix/client/v3/joined_rooms":
            return 200, {"joined_rooms": [r for r, d in self.rooms.items() if d["members"].get(me, ("",))[0] == "join"]}
        if path == "/_matrix/client/v3/createRoom":
            rid = f"!{self.nid('r')}"
            state = {(e["type"], e["state_key"]): e["content"] for e in body["initial_state"]}
            state[("m.room.name", "")] = {"name": body["name"]}
            state[("m.room.power_levels", "")] = body["power_level_content_override"]
            state[("m.room.create", "")] = dict(body.get("creation_content", {}), creator=me)
            self.rooms[rid] = {"state": state, "members": {me: ("join", me)}}
            return 200, {"room_id": rid}
        parts = path.split("/")
        if path.endswith("/override_ratelimit"):
            return 200, {}
        if path.startswith("/_matrix/client/v3/profile/"):
            mxid = parts[5]
            if method == "PUT":
                assert self.users[self.tokens[token]]["admin"], "nur das Systemkonto (Admin)"
                self.profiles[mxid] = body["displayname"]
                return 200, {}
            if mxid not in self.profiles:
                return 404, {"errcode": "M_NOT_FOUND"}
            return 200, {"displayname": self.profiles[mxid]}
        if path.startswith("/_synapse/admin/v2/users/"):
            return (200, {}) if parts[-1] in self.profiles else (404, {"errcode": "M_NOT_FOUND"})
        if path.startswith("/_synapse/admin/v1/join/"):
            room = self.rooms[parts[-1]]
            room["members"][body["user_id"]] = ("join", body["user_id"])
            return 200, {"room_id": parts[-1]}
        rid = parts[5]
        room = self.rooms[rid]
        if parts[6] == "state" and len(parts) == 7:
            return 200, [{"type": t, "state_key": k, "content": c} for (t, k), c in room["state"].items()]
        if parts[6] == "state":
            key = (parts[7], parts[8] if len(parts) > 8 else "")
            if method == "PUT":
                room["state"][key] = body
                return 200, {"event_id": "$e"}
            return (200, room["state"][key]) if key in room["state"] else (404, {"errcode": "M_NOT_FOUND"})
        if parts[6] == "members":
            return 200, {"chunk": [{"state_key": m, "sender": s, "content": {"membership": ms}}
                                   for m, (ms, s) in room["members"].items()]}
        if parts[6] == "kick":
            room["members"][body["user_id"]] = ("leave", me)
            return 200, {}
        raise AssertionError(f"Synapse {method} {path}")


@pytest.fixture
def world():
    directory, server = FakeAD(), FakeServer()
    # Wie im echten AD: es gibt immer Konten (Administrator, Dienstkonten)
    directory.add("Administrator")
    # Die Gruppen aus chat.access legt havora-identity an (module.yaml: directory)
    for name in ("havora-chat-users", "havora-chat-bots"):
        directory.groups[name] = {"members": set(), "description": "", "guid": f"g-{name}"}

    def run(**kw):
        mas = ad.Mas(CONF, transport=server)
        return ad.sync(CONF, directory, mas, lambda token: ad.Synapse(CONF, token, transport=server), **kw)
    return directory, server, run


def subject_of(directory, name):
    return ad.subject(directory.accounts()[name.lower()])


# --- Zugang und Konten ---------------------------------------------------------------

def test_creates_accounts_only_for_members(world):
    directory, server, run = world
    directory.add("Anna", groups=["havora-chat-users"], mail="anna@muster.de")
    directory.add("praktikant")
    directory.add("notify", groups=["havora-chat-bots"])
    result = run()
    assert result["ok"]
    # havora-system: Systemkonto (Profile, Räume), kein AD-Konto
    names = sorted(u["username"] for u in server.users.values())
    assert names == ["anna", "havora-system", "notify"], "kein Konto für Nicht-Mitglieder"
    # Bindung an das AD-Konto: Nutzername klein und whenCreated
    subjects = {server.users[link["user_id"]]["username"]: link["subject"] for link in server.links.values()}
    assert subjects["anna"] == f"anna:{directory.accounts()['anna']['created']}"
    assert (server.uid("anna"), "anna@muster.de") in server.emails
    assert result["users"] == 1 and result["bots"] == 1 and sorted(result["created"]) == ["anna", "notify"]
    # Zweiter Lauf: nichts mehr zu tun
    again = run()
    assert again["created"] == [] and again["locked"] == [] and len(server.users) == 3
    assert again["profiles"] == [] and server.tokens == {}, "nichts geändert, Token des Systemkontos widerrufen"


def test_disabled_account_locked_sessions_ended_then_unlocked(world):
    directory, server, run = world
    directory.add("bert", groups=["havora-chat-users"])
    run()
    uid = server.uid("bert")
    for kind in ("oauth2-sessions", "compat-sessions", "user-sessions", "personal-sessions"):
        server.add_session(uid, kind)
    directory.accounts_["bert"]["disabled"] = True
    result = run()
    assert result["locked"] == ["bert"] and server.users[uid]["locked_at"]
    assert server.active_sessions(uid) == [] and result["ended_sessions"] == 4
    assert json.loads(ad.STATE.read_text())["locked_by_sync"] == [uid]
    # Lock, nicht deactivate: umkehrbar
    assert ("POST", f"/api/admin/v1/users/{uid}/deactivate") not in server.calls
    directory.accounts_["bert"]["disabled"] = False
    result = run()
    assert result["unlocked"] == ["bert"] and server.users[uid]["locked_at"] is None
    assert json.loads(ad.STATE.read_text())["locked_by_sync"] == []


def test_removed_from_group_locked_and_readded_unlocked(world):
    directory, server, run = world
    directory.add("carl", groups=["havora-chat-users"])
    run()
    directory.groups["havora-chat-users"]["members"].discard("carl")
    assert run()["locked"] == ["carl"]
    directory.groups["havora-chat-users"]["members"].add("carl")
    assert run()["unlocked"] == ["carl"]


def test_admin_lock_is_not_lifted(world):
    """Nur selbst gesperrte Konten entsperrt der Abgleich."""
    directory, server, run = world
    directory.add("dora", groups=["havora-chat-users"])
    uid = server.add_user("dora", locked=True)
    server.add_link(uid, subject_of(directory, "dora"))
    result = run()
    assert result["unlocked"] == [] and server.users[uid]["locked_at"]


def test_recreated_account_never_gets_old_matrix_account(world):
    directory, server, run = world
    directory.add("emil", groups=["havora-chat-users"])
    run()
    old = server.uid("emil")
    directory.delete("emil")
    result = run()
    assert result["locked"] == ["emil"]
    # Neues Konto, gleicher Name, anderes whenCreated
    directory.add("emil", groups=["havora-chat-users"])
    result = run()
    assert result["conflicts"] == ["emil"] and result["unlocked"] == []
    assert server.users[old]["locked_at"], "altes Konto bleibt gesperrt"
    assert [link["user_id"] for link in server.links.values()] == [old], "keine Verknüpfung für das neue Konto"
    assert any("gehört einem anderen (älteren) Konto" in w for w in result["warnings"])


def test_missing_group_prevents_locks(world):
    directory, server, run = world
    directory.add("fritz", groups=["havora-chat-users"])
    run()
    original = directory.group
    directory.group = lambda name: None if name == "havora-chat-users" else original(name)
    result = run()
    assert result["locked"] == [] and any("AD-Gruppen fehlen" in w for w in result["warnings"])


def test_empty_directory_aborts(world):
    directory, server, run = world
    directory.delete("Administrator")
    result = run()
    assert result["ok"] is False and "keine Nutzerkonten" in result["error"]
    assert json.loads(ad.STATE.read_text())["last"]["ok"] is False


def test_invalid_localpart_skipped(world):
    directory, server, run = world
    directory.add("Jürgen", groups=["havora-chat-users"])
    directory.add("12345", groups=["havora-chat-users"])
    result = run()
    assert sorted(result["skipped"]) == ["12345", "Jürgen"]
    # nur das Systemkonto (Firmenraum und Space, ab 0.13.0)
    assert [u["username"] for u in server.users.values()] == ["havora-system"]


def test_migrates_links_of_version_010(world):
    """havora-chat 0.1.0: Subject = sub von Authelia (UUID); wird auf Name:whenCreated umgestellt."""
    directory, server, run = world
    directory.add("gerd", groups=["havora-chat-users"])
    uid = server.add_user("gerd")
    server.add_link(uid, "8f6e3b1c-0f1e-4c55-9d6e-1c2b3a4d5e6f")
    result = run()
    assert result["migrated"] == ["gerd"] and result["created"] == []
    assert [link["subject"] for link in server.links.values()] == [subject_of(directory, "gerd")]
    assert server.users[uid]["locked_at"] is None


def test_dry_run_changes_nothing(world):
    directory, server, run = world
    directory.add("hans", groups=["havora-chat-users"])
    result = run(dry_run=True)
    assert result["created"] == ["hans"] and server.users == {} and not ad.STATE.exists()


# --- Räume aus AD-Gruppen ---------------------------------------------------------------

def room_of(server, guid):
    return next(r for r, d in server.rooms.items() if d["state"].get((ad.ROOM_STATE, ""), {}).get("guid") == guid)


def group_rooms(server):
    """Räume aus AD-Gruppen (ohne Firmenraum und Space)."""
    return [r for r, d in server.rooms.items()
            if d["state"].get((ad.ROOM_STATE, ""), {}).get("guid") not in (ad.EVERYONE_KEY, ad.SPACE_KEY)]


def group_results(result):
    """Ergebnis der Räume aus AD-Gruppen (ohne Firmenraum)."""
    return {k: v for k, v in result["rooms"].items() if k != ad.EVERYONE_RESULT}


def children(server, space):
    return {k: c for (t, k), c in server.rooms[space]["state"].items() if t == "m.space.child" and c}


def joined(server, room):
    return {m for m, (ms, _) in server.rooms[room]["members"].items() if ms == "join"}


def test_room_from_group_join_and_kick(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users", "room-projekt"])
    directory.add("bert", groups=["havora-chat-users"])
    directory.add("gast", groups=["room-projekt"])   # ohne Chat-Zugang
    directory.groups["room-projekt"]["description"] = "Projekt Alpha"
    result = run()
    room = room_of(server, "g-room-projekt")
    data = server.rooms[room]
    assert data["state"][("m.room.name", "")] == {"name": "Projekt Alpha"}
    assert data["state"][("m.room.encryption", "")]["algorithm"] == "m.megolm.v1.aes-sha2"
    power = data["state"][("m.room.power_levels", "")]
    assert "users" not in power and power["invite"] == 100
    assert power["events"]["org.matrix.msc3401.call.member"] == 0, "Anrufe im Raum"
    assert set(data["members"]) == {"@havora-system:muster.de", "@anna:muster.de"}
    assert result["rooms"]["room-projekt"]["joined"] == ["@anna:muster.de"]
    # Systemkonto: Admin, Token nach dem Lauf widerrufen
    system = server.uid("havora-system")
    assert server.users[system]["admin"] is True and server.tokens == {}
    # bert kommt dazu, anna geht
    directory.groups["room-projekt"]["members"] = {"bert"}
    directory.groups["room-projekt"]["description"] = "Projekt Beta"
    result = run()
    assert server.rooms[room]["members"]["@anna:muster.de"] == ("leave", "@havora-system:muster.de")
    assert server.rooms[room]["members"]["@bert:muster.de"][0] == "join"
    assert server.rooms[room]["state"][("m.room.name", "")] == {"name": "Projekt Beta"}
    assert len(group_rooms(server)) == 1, "kein zweiter Raum"
    # anna wieder in der Gruppe: wieder hinein (vom Abgleich entfernt, nicht selbst gegangen)
    directory.groups["room-projekt"]["members"] = {"anna", "bert"}
    run()
    assert server.rooms[room]["members"]["@anna:muster.de"][0] == "join"


def test_room_self_left_not_pulled_back_and_locked_kept(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users", "room-team"])
    directory.add("bert", groups=["havora-chat-users", "room-team"])
    run()
    room = room_of(server, "g-room-team")
    server.rooms[room]["members"]["@anna:muster.de"] = ("leave", "@anna:muster.de")
    directory.accounts_["bert"]["disabled"] = True
    result = run()
    assert server.rooms[room]["members"]["@anna:muster.de"] == ("leave", "@anna:muster.de")
    assert result["rooms"]["room-team"]["left_self"] == ["@anna:muster.de"]
    # Gesperrt bleibt Mitglied (Rückkehr), wird nicht entfernt
    assert server.rooms[room]["members"]["@bert:muster.de"][0] == "join"
    assert result["rooms"]["room-team"]["removed"] == []


def test_legacy_room_prefix_still_works_and_warns(world):
    """Bestand bis havora-chat 0.4.0: Gruppen havora-room-* bleiben Räume, mit Warnung."""
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users", "havora-room-alt", "room-neu"])
    result = run()
    old = room_of(server, "g-havora-room-alt")
    assert server.rooms[old]["state"][("m.room.name", "")] == {"name": "alt"}
    assert server.rooms[old]["members"]["@anna:muster.de"][0] == "join"
    assert server.rooms[room_of(server, "g-room-neu")]["state"][("m.room.name", "")] == {"name": "neu"}
    assert sorted(group_results(result)) == ["havora-room-alt", "room-neu"]
    warnings = [w for w in result["warnings"] if "havora-room-alt" in w]
    assert len(warnings) == 1 and "room-alt" in warnings[0] and "umbenennen" in warnings[0]
    assert not [w for w in result["warnings"] if "room-neu" in w]


def test_legacy_room_renamed_keeps_room(world):
    """Umbenennen havora-room-x → room-x: gleiche objectGUID, also derselbe Raum, keine Warnung mehr."""
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users", "havora-room-team"])
    run()
    room = room_of(server, "g-havora-room-team")
    directory.groups["room-team"] = directory.groups.pop("havora-room-team")
    result = run()
    assert len(group_rooms(server)) == 1 and room_of(server, "g-havora-room-team") == room
    assert server.rooms[room]["members"]["@anna:muster.de"][0] == "join"
    assert server.rooms[room]["state"][("m.room.name", "")] == {"name": "team"}
    assert list(group_results(result)) == ["room-team"]
    assert not [w for w in result["warnings"] if "room" in w]


def test_legacy_prefix_configured_explicitly(world):
    """Wer group_prefix: havora-room- in der Antwortdatei behält, bekommt keine doppelte Suche."""
    directory, server, _ = world
    directory.add("anna", groups=["havora-chat-users", "havora-room-x"])
    conf = dict(CONF, rooms={"enabled": True, "group_prefix": "havora-room-", "encrypted": True})
    mas = ad.Mas(conf, transport=server)
    result = ad.sync(conf, directory, mas, lambda t: ad.Synapse(conf, t, transport=server))
    assert list(group_results(result)) == ["havora-room-x"]
    assert server.rooms[room_of(server, "g-havora-room-x")]["state"][("m.room.name", "")] == {"name": "x"}
    assert not [w for w in result["warnings"] if "Präfix" in w]


def test_rooms_disabled(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users", "room-x"])
    conf = dict(CONF, rooms={"enabled": False})
    mas = ad.Mas(conf, transport=server)
    ad.sync(conf, directory, mas, lambda t: ad.Synapse(conf, t, transport=server))
    assert server.rooms == {}


# --- Firmenraum „Alle“ und Firmen-Space -----------------------------------------------

def run_with(directory, server, **rooms):
    conf = dict(CONF, rooms=dict(CONF["rooms"], **rooms))
    mas = ad.Mas(conf, transport=server)
    return ad.sync(conf, directory, mas, lambda t: ad.Synapse(conf, t, transport=server))


def test_everyone_room_and_space(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users", "room-projekt"])
    directory.add("bert", groups=["havora-chat-users"])
    directory.add("notify", groups=["havora-chat-bots"])
    directory.add("gast")
    # deaktiviert: kein Matrix-Konto, also auch nicht im Raum
    directory.add("carla", groups=["havora-chat-users"], disabled=True)
    result = run()
    alle, space = room_of(server, ad.EVERYONE_KEY), room_of(server, ad.SPACE_KEY)
    projekt = room_of(server, "g-room-projekt")
    data = server.rooms[alle]
    assert data["state"][("m.room.name", "")] == {"name": "Alle"}
    assert data["state"][("m.room.encryption", "")]["algorithm"] == "m.megolm.v1.aes-sha2"
    assert data["state"][("m.room.power_levels", "")]["invite"] == 100
    # Bots und Konten ohne Chat-Zugang nicht
    assert joined(server, alle) == {"@havora-system:muster.de", "@anna:muster.de", "@bert:muster.de"}
    assert sorted(result["rooms"]["chat.rooms.everyone"]["joined"]) == ["@anna:muster.de", "@bert:muster.de"]
    # Space: Typ m.space, nicht verschlüsselt, Firmenname, alle Chat-Nutzer, Räume als Kinder
    sp = server.rooms[space]["state"]
    assert sp[("m.room.create", "")]["type"] == "m.space" and ("m.room.encryption", "") not in sp
    assert sp[("m.room.name", "")] == {"name": "Muster GmbH"}
    assert sp[("m.room.power_levels", "")]["events_default"] == 100
    assert joined(server, space) == {"@havora-system:muster.de", "@anna:muster.de", "@bert:muster.de"}
    assert children(server, space) == {
        alle: {"via": ["muster.de"], "suggested": True, "order": "0"},
        projekt: {"via": ["muster.de"], "suggested": True}}
    assert len(server.rooms) == 3
    # Zweiter Lauf: nichts zu tun
    again = run()
    assert again["space"]["added"] == [] and again["space"]["joined"] == [] and len(server.rooms) == 3
    assert again["rooms"]["chat.rooms.everyone"]["joined"] == []
    # bert verliert den Chat-Zugang, dora kommt dazu, room-projekt wird gelöscht
    directory.groups["havora-chat-users"]["members"].discard("bert")
    directory.add("dora", groups=["havora-chat-users"])
    del directory.groups["room-projekt"]
    result = run()
    assert server.rooms[alle]["members"]["@bert:muster.de"] == ("leave", "@havora-system:muster.de")
    assert server.rooms[space]["members"]["@bert:muster.de"] == ("leave", "@havora-system:muster.de")
    assert "@dora:muster.de" in joined(server, alle) and "@dora:muster.de" in joined(server, space)
    assert list(children(server, space)) == [alle] and result["space"]["unlinked"] == [projekt]
    # Raum der gelöschten Gruppe bleibt (Warnung), nur aus dem Space gelöst
    assert joined(server, projekt) == {"@havora-system:muster.de", "@anna:muster.de"}
    assert any("gelöst" in w and projekt in w for w in result["warnings"])
    # Selbst gegangen: nicht wieder hineingezogen
    server.rooms[alle]["members"]["@anna:muster.de"] = ("leave", "@anna:muster.de")
    result = run()
    assert result["rooms"]["chat.rooms.everyone"]["left_self"] == ["@anna:muster.de"]
    assert server.rooms[alle]["members"]["@anna:muster.de"] == ("leave", "@anna:muster.de")


def test_everyone_and_space_names_follow_config(world):
    directory, server, _ = world
    directory.add("anna", groups=["havora-chat-users"])
    run_with(directory, server, everyone={"enabled": True, "name": "Team"})
    alle, space = room_of(server, ad.EVERYONE_KEY), room_of(server, ad.SPACE_KEY)
    assert server.rooms[alle]["state"][("m.room.name", "")] == {"name": "Team"}
    run_with(directory, server, everyone={"enabled": True, "name": "Alle Mitarbeiter"})
    assert server.rooms[alle]["state"][("m.room.name", "")] == {"name": "Alle Mitarbeiter"}
    conf = dict(CONF, space_name="Muster AG")
    ad.sync(conf, directory, ad.Mas(conf, transport=server), lambda t: ad.Synapse(conf, t, transport=server))
    assert server.rooms[space]["state"][("m.room.name", "")] == {"name": "Muster AG"}
    assert len(server.rooms) == 2


def test_everyone_disabled_keeps_room_unlinks_from_space(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users"])
    run()
    alle, space = room_of(server, ad.EVERYONE_KEY), room_of(server, ad.SPACE_KEY)
    directory.add("bert", groups=["havora-chat-users"])
    directory.groups["havora-chat-users"]["members"].discard("anna")
    result = run_with(directory, server, everyone={"enabled": False, "name": "Alle"})
    # Raum bleibt mit seinen Mitgliedern, wird aber nicht mehr abgeglichen
    assert alle in server.rooms and "@anna:muster.de" in joined(server, alle)
    assert "@bert:muster.de" not in joined(server, alle)
    assert "chat.rooms.everyone" not in result["rooms"]
    assert children(server, space) == {} and result["space"]["unlinked"] == [alle]
    assert not [w for w in result["warnings"] if alle in w], "kein Warnhinweis, Abschalten ist gewollt"
    # Wieder an: derselbe Raum, wieder im Space
    run()
    assert room_of(server, ad.EVERYONE_KEY) == alle and list(children(server, space)) == [alle]
    assert "@bert:muster.de" in joined(server, alle) and len(server.rooms) == 2


def test_space_disabled(world):
    directory, server, _ = world
    directory.add("anna", groups=["havora-chat-users", "room-x"])
    result = run_with(directory, server, space={"enabled": False})
    assert "space" not in result and len(server.rooms) == 2
    assert all(d["state"][(ad.ROOM_STATE, "")]["guid"] != ad.SPACE_KEY for d in server.rooms.values())


def test_space_disabled_later_left_alone(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users"])
    run()
    space = room_of(server, ad.SPACE_KEY)
    directory.groups["havora-chat-users"]["members"].discard("anna")
    run_with(directory, server, space={"enabled": False})
    assert "@anna:muster.de" in joined(server, space) and len(children(server, space)) == 1


def test_everyone_only_with_rooms_enabled(world):
    directory, server, _ = world
    directory.add("anna", groups=["havora-chat-users"])
    run_with(directory, server, enabled=False)
    assert server.rooms == {}


def test_everyone_skipped_when_user_group_missing(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users"])
    run()
    alle = room_of(server, ad.EVERYONE_KEY)
    original = directory.group
    directory.group = lambda name: None if name == "havora-chat-users" else original(name)
    result = run()
    assert "@anna:muster.de" in joined(server, alle), "fehlende Gruppe wirft niemanden hinaus"
    assert any("Firmenraum und Space nicht abgeglichen" in w for w in result["warnings"])


# --- Bots ----------------------------------------------------------------------------

def test_bot_token_list_revoke(world):
    directory, server, run = world
    directory.add("notify", groups=["havora-chat-bots"])
    directory.add("anna", groups=["havora-chat-users"])
    mas = ad.Mas(CONF, transport=server)
    mxid, device, token, _ = ad.bot_token(CONF, "Notify", days=30, label="Dateiablage", directory=directory, mas=mas)
    assert mxid == "@notify:muster.de" and device.startswith("HAVORABOT") and token.startswith("mat_")
    session = next(s for s in server.sessions.values() if s.get("token") == token)
    assert session["scope"] == f"urn:matrix:client:api:* urn:matrix:client:device:{device}"
    assert session["expires_in"] == 30 * 86400 and session["human_name"] == "Bot notify: Dateiablage"
    _, sessions = ad.bot_sessions(CONF, "notify", directory=directory, mas=mas)
    assert len(sessions) == 1
    assert ad.bot_revoke(CONF, "notify", directory=directory, mas=mas) == ("@notify:muster.de", 1)
    # Nur Bots: Nutzer und Unbekannte abgewiesen
    with pytest.raises(ad.SyncError, match="nicht in havora-chat-bots"):
        ad.bot_token(CONF, "anna", directory=directory, mas=mas)
    with pytest.raises(ad.SyncError, match="kein AD-Konto"):
        ad.bot_token(CONF, "niemand", directory=directory, mas=mas)
    # Gesperrter Bot: kein Token, bestehende werden beim Abgleich widerrufen
    token2 = ad.bot_token(CONF, "notify", directory=directory, mas=mas)[2]
    directory.accounts_["notify"]["disabled"] = True
    with pytest.raises(ad.SyncError, match="deaktiviert"):
        ad.bot_token(CONF, "notify", directory=directory, mas=mas)
    run()
    assert token2 not in server.tokens


def test_bot_token_default_365_days_and_unlimited(world):
    directory, server, run = world
    directory.add("notify", groups=["havora-chat-bots"])
    mas = ad.Mas(CONF, transport=server)
    token = ad.bot_token(CONF, "notify", directory=directory, mas=mas)[2]
    assert next(s for s in server.sessions.values() if s.get("token") == token)["expires_in"] == 365 * 86400
    token = ad.bot_token(CONF, "notify", days=0, directory=directory, mas=mas)[2]
    assert next(s for s in server.sessions.values() if s.get("token") == token)["expires_in"] is None


# --- Anzeigename und Mail, Nutzer aus der Antwortdatei ---------------------------------

def test_display_name_and_mail_follow_ad(world):
    directory, server, run = world
    directory.add("anna", groups=["havora-chat-users"], mail="anna@muster.de")
    run()
    uid = server.uid("anna")
    assert server.profiles["@anna:muster.de"] == "Anna"
    puts = [c for c in server.calls if c[0] == "PUT" and "/profile/" in c[1]]
    assert puts == [], "nur ändern, wenn abweichend"
    directory.accounts_["anna"].update(display="Anna Schmidt", mail="anna.schmidt@muster.de")
    result = run()
    assert server.profiles["@anna:muster.de"] == "Anna Schmidt"
    assert server.emails == [(uid, "anna.schmidt@muster.de")]
    assert result["profiles"] == ["anna"]
    assert run()["profiles"] == []
    # Mail im AD entfernt: auch in MAS weg
    directory.accounts_["anna"]["mail"] = ""
    assert run()["profiles"] == ["anna"] and server.emails == []


def test_profile_of_locked_account_untouched(world):
    directory, server, run = world
    directory.add("bert", groups=["havora-chat-users"])
    run()
    directory.accounts_["bert"].update(disabled=True, display="Bert Neu")
    run()
    assert server.profiles["@bert:muster.de"] == "Bert"


def test_creates_no_groups_and_adds_no_members(world):
    """Gruppen und Startmitglieder kommen von havora-identity (ADR 0052), nicht vom Abgleich."""
    directory, server, run = world
    del directory.groups["havora-chat-bots"]
    directory.add("anna.muster")
    calls = []
    directory.run = lambda *args, **kw: calls.append(args)
    result = run()
    assert "havora-chat-bots" not in directory.groups and calls == []
    assert directory.groups["havora-chat-users"]["members"] == set()
    assert "answer_users_added" not in result and result["created"] == []
    assert any("AD-Gruppen fehlen (havora-chat-bots; legt havora-identity an" in w for w in result["warnings"])


def test_bot_prefix_reserved(world):
    directory, server, run = world
    directory.add("havora-bot-cloud", groups=["havora-chat-users"])
    result = run()
    assert "havora-bot-cloud" in result["skipped"]
    assert "havora-bot-cloud" not in [u["username"] for u in server.users.values()]


# --- Bots der Module ------------------------------------------------------------------

def module_bot(tmp_path, module="cloud", restart=()):
    home = tmp_path / "srv" / module
    home.mkdir(parents=True, exist_ok=True)
    return {"module": module, "localpart": f"havora-bot-{module}", "user_id": f"@havora-bot-{module}:muster.de",
            "display_name": "Dateiablage", "owner": pwd.getpwuid(os.getuid()).pw_name,
            "directory": str(home / "chat-bot"), "file": str(home / "chat-bot" / "token.json"),
            "restart": list(restart), "homeserver": "https://matrix.muster.de"}


@pytest.fixture
def bots(world, tmp_path, monkeypatch):
    directory, server, _ = world
    bot = module_bot(tmp_path, restart=["havora-cloud-app.service"])
    conf = dict(CONF, module_bots=[bot])
    restarted = []

    def sync(at="2026-11-01T00:00:00+00:00", c=None):
        monkeypatch.setenv("HAVORA_CHAT_SYNC_NOW", at)
        c = c or conf
        mas = ad.Mas(c, transport=server)
        runner_restart = restarted.append
        original = ad.Sync.__init__

        def init(self, *a, **kw):
            original(self, *a, **kw)
            self.restart = runner_restart
        monkeypatch.setattr(ad.Sync, "__init__", init)
        return ad.sync(c, directory, mas, lambda t: ad.Synapse(c, t, transport=server))
    return server, bot, conf, sync, restarted


def token_file(bot):
    return json.loads(Path(bot["file"]).read_text())


def test_module_bot_account_token_and_renewal(bots):
    server, bot, conf, sync, restarted = bots
    result = sync()
    assert result["ok"] and result["module_bots"]["cloud"]["renewed"]
    uid = server.uid("havora-bot-cloud")
    assert server.users[uid]["admin"] is False and server.profiles["@havora-bot-cloud:muster.de"] == "Dateiablage"
    assert not any(link["user_id"] == uid for link in server.links.values()), "kein AD-Konto, keine Verknüpfung"
    data = token_file(bot)
    assert data["user_id"] == "@havora-bot-cloud:muster.de" and data["homeserver"] == "https://matrix.muster.de"
    assert server.tokens[data["access_token"]] == uid
    session = next(s for s in server.sessions.values() if s.get("token") == data["access_token"])
    assert session["expires_in"] == 90 * 86400 and data["device_id"] in session["scope"]
    assert os.stat(bot["file"]).st_mode & 0o777 == 0o600 and os.stat(bot["directory"]).st_mode & 0o777 == 0o700
    assert restarted == [bot]
    # 59 Tage später: nichts zu tun
    assert not sync("2026-12-30T00:00:00+00:00")["module_bots"]["cloud"]["renewed"]
    assert token_file(bot) == data and len(restarted) == 1
    # 61 Tage: neues Token, Gerät neu, das vorige gilt weiter
    result = sync("2027-01-01T00:00:00+00:00")
    new = token_file(bot)
    assert result["module_bots"]["cloud"]["renewed"] and new["access_token"] != data["access_token"]
    assert new["device_id"] != data["device_id"] and len(restarted) == 2
    assert data["access_token"] in server.tokens, "voriges Token bis zum Ablauf gültig"
    # Nächste Erneuerung: das vorvorige wird widerrufen
    sync("2027-03-05T00:00:00+00:00")
    assert data["access_token"] not in server.tokens and new["access_token"] in server.tokens
    assert len(server.active_sessions(uid)) == 2


def test_module_bot_token_file_lost_and_module_removed(bots):
    server, bot, conf, sync, restarted = bots
    sync()
    old = token_file(bot)
    Path(bot["file"]).unlink()
    sync()
    new = token_file(bot)
    assert old["access_token"] not in server.tokens and new["access_token"] in server.tokens
    # Symlink statt Datei: wird ersetzt, nicht verfolgt
    target = Path(bot["directory"]).parent / "fremd"
    target.write_text("bleibt")
    Path(bot["file"]).unlink()
    Path(bot["file"]).symlink_to(target)
    sync()
    assert target.read_text() == "bleibt" and not Path(bot["file"]).is_symlink()
    # Modul abgeschaltet: Konto gesperrt, Tokens widerrufen
    uid = server.uid("havora-bot-cloud")
    result = sync(c=dict(conf, module_bots=[]))
    assert server.users[uid]["locked_at"] and server.active_sessions(uid) == []
    assert result["module_bots"] == {}
    # wieder an: entsperrt, neues Token
    result = sync()
    assert server.users[uid]["locked_at"] is None and result["module_bots"]["cloud"]["renewed"]
    assert token_file(bot)["access_token"] in server.tokens


def test_module_bot_retries_transient_error(bots, monkeypatch):
    server, bot, conf, sync, restarted = bots
    monkeypatch.setattr(ad, "BOT_RETRY_SECONDS", 0)
    original = server.mas
    failures = []

    def flaky(method, path, query, body):
        if path == "/users" and method == "POST" and body["username"] == "havora-bot-cloud" and not failures:
            failures.append(1)
            return 500, {"errors": [{"title": "Failed to check localpart availability from Synapse"}]}
        return original(method, path, query, body)
    server.mas = flaky
    result = sync()
    assert failures and result["bot_errors"] == [] and result["module_bots"]["cloud"]["renewed"]


def test_module_bot_missing_home_is_error_not_abort(bots, tmp_path):
    server, bot, conf, sync, restarted = bots
    broken = module_bot(tmp_path / "x", module="mail")
    Path(broken["directory"]).parent.rmdir()
    result = sync(c=dict(conf, module_bots=[bot, broken]))
    assert result["ok"] and result["module_bots"]["cloud"]["renewed"]
    assert any(e.startswith("mail:") for e in result["bot_errors"])


def test_token_overview(bots, world):
    server, bot, conf, sync, restarted = bots
    directory = world[0]
    directory.add("notify", groups=["havora-chat-bots"])
    sync()
    mas = ad.Mas(conf, transport=server)
    ad.bot_token(conf, "notify", days=20, label="Kamera", directory=directory, mas=mas)
    result = sync()
    tokens = {t["bot"]: t for t in result["tokens"]}
    assert tokens["notify"]["label"] == "Bot notify: Kamera" and tokens["notify"]["expires_at"]
    assert tokens["havora-bot-cloud"]["module"] == "cloud"


# --- AD-Hilfen und Status ------------------------------------------------------------

def test_parse_ldif_and_escape():
    text = ("# record 1\ndn: CN=Anna,CN=Users,DC=ad\nsAMAccountName: anna\nwhenCreated: 20261031120000.0Z\n"
            "objectGUID: 1a2b-3c\ndescription:: UHJvamVrdCDDhGxwaGE=\n\n# record 2\ndn: CN=B\nsAMAccountName: b\n"
            " ert\n")
    entries = ad.parse_ldif(text)
    assert ad.first(entries[0], "whenCreated") == "20261031120000.0Z"
    assert ad.first(entries[0], "description") == "Projekt Älpha"
    assert ad.first(entries[1], "sAMAccountName") == "bert"
    assert ad.ldap_escape("a*(b)\\") == r"a\2a\28b\29\5c"


def test_directory_uses_in_chain_and_parses_accounts():
    calls = []
    future = ad.filetime_now() + 10**12

    def run(*args, check=True):
        calls.append(args)
        if args[0] == "ldbsearch" and "805306368" in args[3] and "memberOf" not in args[3]:
            return 0, (f"dn: CN=a\nsAMAccountName: Anna\nwhenCreated: 20261031120000.0Z\nuserAccountControl: 512\n"
                       f"accountExpires: 0\n\ndn: CN=b\nsAMAccountName: bert\nwhenCreated: 20261031120001.0Z\n"
                       f"userAccountControl: 514\naccountExpires: {future}\n\ndn: CN=c\nsAMAccountName: carl\n"
                       f"whenCreated: 20261031120002.0Z\nuserAccountControl: 512\naccountExpires: 1000\n")
        return 0, "dn: CN=x\nsAMAccountName: Anna\n"
    d = ad.Directory(run)
    acc = d.accounts()
    assert acc["anna"]["disabled"] is False and acc["anna"]["expired"] is False
    assert acc["bert"]["disabled"] is True and acc["bert"]["expired"] is False
    assert acc["carl"]["expired"] is True
    assert d.members("CN=Gruppe (alt),CN=Users") == {"anna"}
    assert calls[-1][3] == "(&(sAMAccountType=805306368)(memberOf:1.2.840.113556.1.4.1941:=CN=Gruppe \\28alt\\29,CN=Users))"


def status(tmp_path, last=None, conf_age=0, last_ok=None, name="Chat-Abgleich"):
    conf = tmp_path / "chat-sync.json"
    conf.write_text("{}")
    os.utime(conf, (conf.stat().st_mtime - conf_age,) * 2)
    state = tmp_path / "state.json"
    if last is not None:
        state.write_text(json.dumps({"last": last, "last_ok": last_ok}))
    env = dict(os.environ, HAVORA_HOME=str(tmp_path), HAVORA_CHAT_SYNC_STATE=str(state), HAVORA_CHAT_SYNC_CONF=str(conf),
               HAVORA_CHAT_PROXY_PORT="1", HAVORA_CHAT_PROXY_TLS="0")
    (tmp_path / "status.env").write_text("MATRIX_HOST=m\nACCOUNT_HOST=a\nCHAT_HOST=c\nCALL_HOST=k\nSERVER_NAME=s\n")
    out = subprocess.run([str(ROOT / "module/bin/status")], capture_output=True, text=True, env=env).stdout
    return next(line for line in out.splitlines() if f'"{name}"' in line)


def test_status_sync(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)).isoformat(timespec="seconds")
    assert status(tmp_path).startswith("0 ")
    assert status(tmp_path, conf_age=3600).startswith("1 ")
    good = {"ok": True, "time": now, "users": 3, "bots": 1, "rooms": {"r": {}}, "conflicts": []}
    assert status(tmp_path, good).startswith('0 "Chat-Abgleich" - Abgleich mit dem AD')
    assert "3 Nutzer, 1 Bots, 1 verwaltete Räume" in status(tmp_path, good)
    assert "1 verwaltete Räume, Space" in status(tmp_path, dict(good, space={"room": "!s"}))
    assert status(tmp_path, dict(good, conflicts=["emil"])).startswith("1 ")
    assert "@emil" in status(tmp_path, dict(good, conflicts=["emil"]))
    assert status(tmp_path, dict(good, time=old)).startswith("1 ")
    assert status(tmp_path, dict(good, ok=False, error="MAS weg"), conf_age=7200).startswith("2 ")
    # Frisch eingerichtet, erster Lauf gescheitert: WARN
    assert status(tmp_path, dict(good, ok=False, error="MAS weg")).startswith("1 ")
    # Einzelner Fehlschlag nach einem erfolgreichen Lauf: nur WARN
    assert status(tmp_path, dict(good, ok=False, error="MAS weg"), last_ok=now).startswith("1 ")
    assert status(tmp_path, dict(good, ok=False, error="MAS weg"), last_ok=old).startswith("2 ")


def test_status_bot_tokens(tmp_path):
    now = datetime.datetime.now(datetime.timezone.utc)

    def at(days):
        return (now + datetime.timedelta(days=days)).isoformat()
    good = {"ok": True, "time": now.isoformat(timespec="seconds"), "conflicts": []}
    line = status(tmp_path, dict(good), name="Chat-Bot-Tokens")
    assert line.startswith("0 ") and "noch keine Übersicht" in line
    tokens = [{"bot": "notify", "label": "Bot notify: Kamera", "expires_at": at(200)},
              {"bot": "alarm", "label": "x", "expires_at": None},
              {"bot": "havora-bot-cloud", "label": "Modul cloud", "expires_at": at(80), "module": "cloud"}]
    line = status(tmp_path, dict(good, tokens=tokens), name="Chat-Bot-Tokens")
    assert line.startswith("0 ") and "3 Bot-Tokens, davon 1 unbegrenzt" in line
    tokens[0]["expires_at"] = at(20)
    line = status(tmp_path, dict(good, tokens=tokens), name="Chat-Bot-Tokens")
    assert line.startswith("1 ") and ("Kamera) in 19 Tagen" in line or "Kamera) in 20 Tagen" in line)
    line = status(tmp_path, dict(good, tokens=tokens[1:], bot_errors=["mail: /srv/hv/mail fehlt"]),
                  name="Chat-Bot-Tokens")
    assert line.startswith("1 ") and "mail: /srv/hv/mail fehlt" in line
