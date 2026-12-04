#!/usr/bin/python3
"""E2E-Prüfungen für havora-chat auf dem Testserver (als root).

Spricht Authelia, MAS, Synapse, Element Web und lk-jwt-service über
havora-proxy (HTTPS) an wie ein Browser bzw. eine Matrix-App: CHAT_ADDR ist
die Adresse, mit der verbunden wird (192.0.2.1 aus dem Namespace "extern",
127.0.0.1 vom Server selbst), Name und SNI bleiben <name>.<domain>.
TOTP-Secrets und AD-Passwörter liegen in /root/identity-e2e.json
(identity-e2e.py aus freehold-identity), Matrix-Tokens in
/root/chat-e2e.json (0600).

Aufruf: chat-e2e.py <schritt> [optionen], Schritte siehe main().
Ausgaben ohne Passwörter und Tokens.
"""
import base64
import hashlib
import html
import http.client
import importlib.util
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ROOT_PEM = "/root/e2e-acme-root.pem"
ADDR = os.environ.get("CHAT_ADDR", "192.0.2.1")
STATE = Path("/root/chat-e2e.json")
ULID = "01K8HAVRA0CHAT0AVTHEN00000"

spec = importlib.util.spec_from_file_location("identity_e2e", "/root/identity-e2e.py")
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)


def host(name):
    return f"{name}.{identity.domain()}"


def fail(text):
    print(f"FEHLER {text}")
    sys.exit(1)


def state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(**values):
    data = state()
    data.update(values)
    STATE.write_text(json.dumps(data))
    STATE.chmod(0o600)


class Connection(http.client.HTTPSConnection):
    def connect(self):
        sock = socket.create_connection((ADDR, 443), timeout=self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Browser:
    """Cookies je Rechnername, optional Bearer-Token."""

    def __init__(self, token=None):
        self.cookies = {}
        self.token = token

    def request(self, method, url, body=None, headers=None):
        u = urllib.parse.urlsplit(url)
        conn = Connection(u.hostname, 443, timeout=120, context=ssl.create_default_context(cafile=ROOT_PEM))
        h = {"Accept": "application/json, text/html", "User-Agent": "havora-e2e"}
        jar = self.cookies.setdefault(u.hostname, {})
        if jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn.request(method, u.path + (("?" + u.query) if u.query else ""), body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        for name, value in r.getheaders():
            if name.lower() == "set-cookie":
                key, _, rest = value.partition("=")
                jar[key] = rest.split(";", 1)[0]
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data

    def json(self, method, url, body=None, expect=200, headers=None):
        status, _, data = self.request(method, url, body, headers)
        if status != expect:
            fail(f"{method} {url.split('?')[0]}: HTTP {status} {data[:300]!r}")
        return json.loads(data or b"{}")


def absolute(base, location):
    return urllib.parse.urljoin(base, location)


def forms(page):
    """(action, method, felder) aller Formulare einer HTML-Seite."""
    result = []
    for m in re.finditer(r"<form\b([^>]*)>(.*?)</form>", page, re.S | re.I):
        attrs, inner = m.group(1), m.group(2)
        action = re.search(r'action="([^"]*)"', attrs)
        method = re.search(r'method="([^"]*)"', attrs, re.I)
        fields = {}
        for inp in re.finditer(r"<(?:input|button)\b([^>]*)>", inner, re.I):
            a = inp.group(1)
            name = re.search(r'name="([^"]*)"', a)
            if not name:
                continue
            value = re.search(r'value="([^"]*)"', a)
            fields[html.unescape(name.group(1))] = html.unescape(value.group(1)) if value else ""
        result.append((html.unescape(action.group(1)) if action else "", (method.group(1) if method else "GET").upper(),
                       fields))
    return result


# --- Anmeldung wie Element Web: MAS (OIDC, dynamischer Client) → Authelia --

def register_client(b):
    """Element Web registriert sich bei MAS selbst (RFC 7591), öffentlich mit PKCE."""
    chat = f"https://{host('chat')}/"
    meta = b.json("GET", f"https://{host('matrix')}/_matrix/client/v1/auth_metadata")
    if meta.get("issuer") != f"https://{host('account')}/":
        fail(f"auth_metadata nennt issuer {meta.get('issuer')}")
    client = b.json("POST", meta["registration_endpoint"], {
        "client_name": "Element (E2E)", "client_uri": chat, "redirect_uris": [chat],
        "application_type": "web", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}, expect=201)
    return meta, client["client_id"], chat


class LoginStopped(Exception):
    """Anmeldung endete wie erwartet vorzeitig (expect: denied bzw. error)."""


def login(user, expect=None):
    """Authelia (Passwort + TOTP), dann Code-Flow bei MAS wie Element Web. Gibt (Token, Notizen) zurück.

    expect="denied": Authelia muss den Client verweigern (access_denied zurück an MAS);
    expect="error": MAS muss mit einer Fehlerseite enden. Beides wirft LoginStopped mit dem Grund.
    """
    sso = f"https://{host('sso')}"
    b = Browser()
    notes = []
    a = b.json("POST", f"{sso}/api/firstfactor", {"username": user, "password": identity.state()["users"][user],
                                                   "keepMeLoggedIn": False})
    if a.get("status") != "OK":
        fail(f"Authelia, erster Faktor: {a}")
    a = b.json("POST", f"{sso}/api/secondfactor/totp",
               {"token": identity.fresh_totp(identity.state()[f"totp_{user}"])})
    if a.get("status") != "OK":
        fail(f"Authelia, TOTP: {a}")
    meta, client_id, redirect = register_client(b)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    device = "E2E" + secrets.token_hex(4).upper()
    st = secrets.token_urlsafe(12)
    scope = f"openid urn:matrix:org.matrix.msc2967.client:api:* urn:matrix:org.matrix.msc2967.client:device:{device}"
    q = urllib.parse.urlencode({"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
                                "response_mode": "query", "scope": scope, "state": st,
                                "nonce": secrets.token_urlsafe(12), "code_challenge": challenge,
                                "code_challenge_method": "S256"})
    url, method, body = f"{meta['authorization_endpoint']}?{q}", "GET", None
    for _ in range(25):
        if url.startswith(redirect) and "code=" in url:
            break
        u = urllib.parse.urlsplit(url)
        if u.hostname == host("account") and "/upstream/callback/" in u.path and "error=" in u.query:
            error = urllib.parse.parse_qs(u.query).get("error", [""])[0]
            if expect == "denied" and error == "access_denied":
                raise LoginStopped(f"Authelia verweigert ({error}), {', '.join(notes) or 'ohne Formular'}")
            fail(f"Authelia antwortet MAS mit error={error}")
        if u.hostname == host("sso") and "/consent" in u.path:
            flow = urllib.parse.parse_qs(u.query)["flow_id"][0]
            b.json("GET", f"{sso}/api/oidc/consent?flow_id={flow}")
            url = b.json("POST", f"{sso}/api/oidc/consent",
                         {"flow_id": flow, "client_id": "matrix", "consent": True,
                          "pre_configure": True})["data"]["redirect_uri"]
            notes.append("Zustimmung bei Authelia")
            method, body = "GET", None
            continue
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if body is not None else None
        status, h, data = b.request(method, url, body, headers)
        if status in (301, 302, 303, 307):
            url, method, body = absolute(url, h["location"]), "GET", None
            continue
        page = data.decode(errors="replace")
        if status != 200:
            if expect == "error" and u.hostname == host("account"):
                raise LoginStopped(f"MAS {u.path.split('/')[1]}: HTTP {status} " + re.sub(r"\s+", " ", html.unescape(
                    re.sub(r"<[^>]+>", " ", page)))[:400])
            fail(f"{u.hostname}{u.path}: HTTP {status} {page[:300]!r}")
        if re.search(r'type="password"', page):
            fail(f"{u.hostname}{u.path}: Passwortfeld angeboten")
        # MAS: Formular abschicken (Weiter zum Anbieter, Konto, Zustimmung
        # für Element); bei mehreren das erste mit POST
        candidates = [f for f in forms(page) if f[1] == "POST"]
        links = re.findall(r'href="([^"]*/upstream/authorize/[^"]*)"', page)
        if candidates:
            action, _, fields = candidates[0]
            notes.append(f"Formular {u.path}")
            url, method = absolute(url, action or u.path + ("?" + u.query if u.query else "")), "POST"
            body = urllib.parse.urlencode(fields)
        elif links:
            notes.append(f"Anbieter-Link {u.path}")
            url, method, body = absolute(url, html.unescape(links[0])), "GET", None
        elif expect == "error" and u.hostname == host("account"):
            raise LoginStopped(f"MAS {u.path}: " + re.sub(r"\s+", " ", html.unescape(
                re.sub(r"<[^>]+>", " ", page)))[:400])
        else:
            fail(f"{u.hostname}{u.path}: weder Weiterleitung noch Formular: {page[:400]!r}")
    else:
        fail("zu viele Schritte bei der Anmeldung")
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    if params.get("state") != [st] or "code" not in params:
        fail(f"keine Rückleitung mit code an Element: {url[:200]}")
    form = urllib.parse.urlencode({"grant_type": "authorization_code", "code": params["code"][0],
                                   "redirect_uri": redirect, "client_id": client_id, "code_verifier": verifier})
    tokens = b.json("POST", meta["token_endpoint"], form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    if "access_token" not in tokens:
        fail(f"Token-Antwort: {sorted(tokens)}")
    return tokens["access_token"], device, notes


def matrix(token):
    return Browser(token)


def mxid(user):
    return f"@{user}:{identity.domain()}"


def step_element():
    """Element Web, config.json, .well-known und MAS ohne Passwort-Anmeldung."""
    b = Browser()
    status, _, data = b.request("GET", f"https://{host('chat')}/")
    if status != 200 or b"<html" not in data.lower():
        fail(f"Element Web: HTTP {status}")
    cfg = b.json("GET", f"https://{host('chat')}/config.json")
    hs = cfg["default_server_config"]["m.homeserver"]
    if hs["base_url"] != f"https://{host('matrix')}" or hs["server_name"] != identity.domain():
        fail(f"config.json: {hs}")
    for base in (f"https://{identity.domain()}", f"https://{host('matrix')}"):
        client = b.json("GET", f"{base}/.well-known/matrix/client")
        if client["m.homeserver"]["base_url"] != f"https://{host('matrix')}":
            fail(f".well-known/matrix/client unter {base}: {client}")
    meta = b.json("GET", f"https://{host('matrix')}/_matrix/client/v1/auth_metadata")
    flows = b.json("GET", f"https://{host('matrix')}/_matrix/client/v3/login")
    types = sorted(f["type"] for f in flows.get("flows", []))
    if "m.login.password" in types:
        fail(f"Synapse bzw. MAS bietet Passwort-Anmeldung an: {types}")
    status, h, data = b.request("GET", f"https://{host('account')}/login")
    page = data.decode(errors="replace")
    if 'type="password"' in page:
        fail("MAS-Anmeldeseite mit Passwortfeld")
    print(f"OK Element Web und config.json (matrix.{identity.domain()}), .well-known unter Hauptdomain und matrix, "
          f"Anmeldung über {meta['issuer']}, Login-Typen {types}, MAS-Anmeldung ohne Passwort (HTTP {status})")


def step_login(user):
    """SSO wie Element Web (MAS → Authelia mit TOTP), Konto aus dem AD."""
    token, device, notes = login(user)
    who = matrix(token).json("GET", f"https://{host('matrix')}/_matrix/client/v3/account/whoami")
    if who.get("user_id") != mxid(user):
        fail(f"whoami: {who}")
    tokens = state().get("tokens", {})
    tokens[user] = token
    save(tokens=tokens)
    print(f"OK {user}: SSO über MAS und Authelia (Passwort + TOTP, PKCE, dynamischer Client wie Element Web), "
          f"{who['user_id']} Gerät {who.get('device_id')}; Schritte: {', '.join(notes) or 'nur Weiterleitungen'}")


def token(user):
    t = state().get("tokens", {}).get(user)
    # Tokens von MAS gelten 5 min: abgelaufen bzw. ungültig neu anmelden
    if t and matrix(t).request("GET", f"https://{host('matrix')}/_matrix/client/v3/account/whoami")[0] != 200:
        t = None
    if not t:
        t, _, _ = login(user)
        tokens = state().get("tokens", {})
        tokens[user] = t
        save(tokens=tokens)
    return t


def step_profile(user, expected=None):
    """Anzeigename aus dem AD (MAS übernimmt name, der Abgleich zieht Änderungen nach)."""
    p = matrix(token(user)).json("GET", f"https://{host('matrix')}/_matrix/client/v3/profile/"
                                 f"{urllib.parse.quote(mxid(user))}")
    if not p.get("displayname") or (expected and p["displayname"] != expected):
        fail(f"Anzeigename {p.get('displayname')!r}, erwartet {expected or 'einer'}: {p}")
    print(f"OK {user}: Anzeigename {p['displayname']!r}")


def step_chat(partner="e2e-bert"):
    """e2e-anna legt einen Raum an und lädt partner ein; die Nachricht kommt an."""
    mx = f"https://{host('matrix')}/_matrix/client/v3"
    anna, bert = matrix(token("e2e-anna")), matrix(token(partner))
    room = anna.json("POST", f"{mx}/createRoom", {"name": "E2E " + secrets.token_hex(3), "preset": "private_chat",
                                                   "invite": [mxid(partner)]})["room_id"]
    # Ab Raumversion 12 ohne Servernamen (!<hash>), davor !<id>:<server>
    if not room.startswith("!"):
        fail(f"Raum {room}")
    bert.json("POST", f"{mx}/join/{urllib.parse.quote(room)}", {})
    text = "Hallo von Havora " + secrets.token_hex(4)
    txn = secrets.token_hex(8)
    anna.json("PUT", f"{mx}/rooms/{urllib.parse.quote(room)}/send/m.room.message/{txn}",
              {"msgtype": "m.text", "body": text})
    deadline = time.time() + 30
    since = None
    while time.time() < deadline:
        q = "?timeout=5000" + (f"&since={since}" if since else "")
        sync = bert.json("GET", f"{mx}/sync{q}")
        since = sync.get("next_batch")
        events = sync.get("rooms", {}).get("join", {}).get(room, {}).get("timeline", {}).get("events", [])
        if any(e.get("content", {}).get("body") == text and e.get("sender") == mxid("e2e-anna") for e in events):
            break
    else:
        fail(f"Nachricht kam bei {partner} nicht an")
    save(room=room)
    print(f"OK Raum {room}: {partner} eingeladen und beigetreten, Nachricht von e2e-anna bei {partner} angekommen")


def federation_denied(server):
    """Fragt Synapse nach einem Profil auf server: True, wenn Synapse die Föderation dorthin verweigert."""
    status, _, data = matrix(token("e2e-anna")).request(
        "GET", f"https://{host('matrix')}/_matrix/client/v3/profile/" + urllib.parse.quote(f"@x:{server}"))
    return status == 403 and b"M_FORBIDDEN" in data, status


def well_known_server():
    out = []
    for base in (f"https://{identity.domain()}", f"https://{host('matrix')}"):
        status, _, data = Browser().request("GET", f"{base}/.well-known/matrix/server")
        out.append((status, data))
    return out


def step_federation(mode, allowed=None, denied=None):
    """Föderation nach Modus: von außen erreichbar (open, allowlist) bzw. zu (off); Synapse
    verweigert Server außerhalb der Allowlist (ohne zweiten Server: Profilabfrage über die Client-API)."""
    if mode == "off":
        step_federation_off()
        ok, status = federation_denied("partner.example")
        if not ok:
            fail(f"Föderation off, Synapse fragt trotzdem partner.example an (HTTP {status})")
        print("OK Föderation off: Synapse verweigert auch ausgehend (partner.example 403 M_FORBIDDEN)")
        return
    b = Browser()
    keys = b.json("GET", f"https://{host('matrix')}/_matrix/key/v2/server")
    version = b.json("GET", f"https://{host('matrix')}/_matrix/federation/v1/version")
    if keys.get("server_name") != identity.domain() or "server" not in version:
        fail(f"Server-zu-Server-API: {keys.get('server_name')} {version}")
    for status, data in well_known_server():
        if status != 200 or json.loads(data) != {"m.server": f"{host('matrix')}:443"}:
            fail(f".well-known/matrix/server: HTTP {status} {data[:100]!r}")
    if mode == "allowlist":
        ok, status = federation_denied(denied)
        if not ok:
            fail(f"allowlist: {denied} nicht verweigert (HTTP {status})")
        ok, status = federation_denied(allowed)
        if ok:
            fail(f"allowlist: {allowed} verweigert, steht aber in der Allowlist")
        extra = f"; {denied} verweigert (403), {allowed} versucht (HTTP {status}, Server gibt es nicht)"
    else:
        ok, status = federation_denied("partner.example")
        if ok:
            fail("open: Synapse verweigert partner.example")
        extra = f"; partner.example versucht (HTTP {status}, Server gibt es nicht)"
    print(f"OK Föderation {mode}: /_matrix/key/v2/server und federation/v1/version von außen erreichbar "
          f"({keys['server_name']}, {version['server'].get('name')} {version['server'].get('version')}), "
          f".well-known/matrix/server unter Hauptdomain und matrix{extra}")


def step_federation_off():
    """Server-zu-Server-API von außen zu, openid/userinfo erreichbar (Synapse antwortet selbst)."""
    b = Browser()
    # ab havora-chat 0.8.0 havora-only-internal (403), vorher 404
    for status, data in well_known_server():
        if status != 403:
            fail(f".well-known/matrix/server bei Föderation off von außen: HTTP {status}, erwartet 403")
    for path in ("/_matrix/federation/v1/version", "/_matrix/key/v2/server",
                 "/_matrix/federation/v1/query/profile?user_id=%40e2e-anna%3A" + identity.domain()):
        status, _, data = b.request("GET", f"https://{host('matrix')}{path}")
        if status != 403:
            fail(f"{path}: HTTP {status}, erwartet 403")
    status, _, data = b.request("GET", f"https://{host('matrix')}/_matrix/federation/v1/openid/userinfo"
                                       "?access_token=falsch")
    if status != 401 or b"M_UNKNOWN_TOKEN" not in data:
        fail(f"openid/userinfo: HTTP {status} {data[:200]!r}")
    for path in ("/_synapse/admin/v1/server_version", "/_synapse/mas/is_localpart_available"):
        status, _, _ = b.request("GET", f"https://{host('matrix')}{path}")
        if status != 403:
            fail(f"{path} von außen: HTTP {status}, erwartet 403")
    print("OK Föderation aus: /_matrix/federation/*, /_matrix/key/* 403, .well-known/matrix/server 403; "
          "openid/userinfo erreicht Synapse (401 ohne gültiges Token); /_synapse/admin und /_synapse/mas von außen 403")


def jwt_claims(jwt):
    payload = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def step_call():
    """Element Call: OpenID-Token von Synapse, LiveKit-JWT von lk-jwt-service, LiveKit nimmt es an."""
    room = state().get("room") or fail("erst Schritt chat")
    user = mxid("e2e-anna")
    anna = matrix(token("e2e-anna"))
    transports = anna.json("GET", f"https://{host('matrix')}/_matrix/client/unstable/org.matrix.msc4143/rtc/transports")
    urls = [t.get("livekit_service_url") for t in transports.get("rtc_transports", transports.get("transports", []))]
    if f"https://{host('call')}/livekit/jwt" not in urls:
        fail(f"rtc/transports: {transports}")
    openid = anna.json("POST", f"https://{host('matrix')}/_matrix/client/v3/user/{urllib.parse.quote(user)}"
                       "/openid/request_token", {})
    b = Browser()
    answer = b.json("POST", f"https://{host('call')}/livekit/jwt/sfu/get",
                    {"room": room, "openid_token": openid, "device_id": "E2ECALL"})
    if answer.get("url") != f"wss://{host('call')}/livekit/sfu":
        fail(f"sfu/get url: {answer.get('url')}")
    claims = jwt_claims(answer["jwt"])
    grant = claims.get("video", {})
    if not grant.get("roomJoin") or not grant.get("room"):
        fail(f"JWT ohne roomJoin/room: {sorted(claims)} {grant}")
    # Gegenprobe: falsches OpenID-Token
    status, _, _ = b.request("POST", f"https://{host('call')}/livekit/jwt/sfu/get",
                             {"room": room, "openid_token": dict(openid, access_token="falsch"),
                              "device_id": "E2ECALL"})
    if status < 400:
        fail(f"sfu/get mit falschem Token: HTTP {status}")
    status, _, data = b.request("GET", f"https://{host('call')}/livekit/sfu/rtc/validate?access_token="
                                       + urllib.parse.quote(answer["jwt"]))
    if status != 200:
        fail(f"LiveKit rtc/validate: HTTP {status} {data[:200]!r}")
    status, _, _ = b.request("GET", f"https://{host('call')}/livekit/sfu/rtc/validate?access_token=falsch")
    if status == 200:
        fail("LiveKit nimmt ein falsches Token an")
    print(f"OK rtc/transports nennt call.{identity.domain()}; LiveKit-JWT für {claims.get('sub')} (Raum "
          f"{grant['room'][:24]}…), falsches OpenID-Token abgewiesen (HTTP {status}); LiveKit validiert das JWT")
    print(f"MESSUNG LiveKit-JWT gültig bis {time.strftime('%H:%M:%S', time.localtime(claims.get('exp', 0)))}")


def step_tcp(port):
    """TCP-Port von außen offen (LiveKit ICE über TCP)."""
    with socket.create_connection((ADDR, int(port)), timeout=5):
        pass
    print(f"OK TCP {port} auf {ADDR} erreichbar")


# --- Zugang über AD-Gruppen, Lebenszyklus, Räume, Bots (havora-chat >= 0.2.0) --

def samba(*args, check=True, stdin=None):
    r = subprocess.run(["samba-tool", *args], input=stdin, capture_output=True, text=True)
    if check and r.returncode != 0:
        fail(f"samba-tool {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()[:200]}")
    return r.stdout


def step_aduser(user, *groups):
    """AD-Nutzer mit Mail (neu, falls es ihn nicht gibt), Passwort, TOTP; Mitglied in groups."""
    d = identity.domain()
    users = identity.state().get("users") or {}
    new = user not in samba("user", "list").split()
    password = "Hv-" + secrets.token_urlsafe(12) + "9a" if new or user not in users else users[user]
    if new:
        samba("user", "add", user, "--random-password", f"--mail-address={user}@{d}", f"--given-name={user}")
    samba("user", "setpassword", user, stdin=f"{password}\n{password}\n")
    users[user] = password
    identity.save(users=users)
    for group in groups:
        samba("group", "addmembers", group, user)
    created = samba("user", "show", user, "--attributes=whenCreated").split("whenCreated:")[-1].strip()
    if f"totp_{user}" not in identity.state():
        # Authelia begrenzt die Bestätigung per Mail (429): bis zu dreimal warten
        for attempt in range(6):
            try:
                identity.step_totp(user)
                break
            except SystemExit:
                if attempt == 5:
                    raise
                time.sleep(90)
    print(f"OK AD-Konto {user} {'angelegt' if new else 'vorhanden'} (whenCreated {created}), TOTP"
          + (", Gruppen " + ", ".join(groups) if groups else ""))


def step_mfa_reset(user):
    """Gleichnamig neu angelegtes Konto: das alte TOTP gilt nicht mehr (havora-identity mfa-guard)."""
    st = identity.state()
    old = st.get(f"totp_{user}") or fail(f"kein altes TOTP für {user}")
    s = identity.login(user)   # Passwort des neuen Kontos muss gehen
    try:
        s.api("POST", "/api/secondfactor/totp", {"token": identity.fresh_totp(old)})
    except SystemExit:
        st = identity.state()
        st.pop(f"totp_{user}", None)
        identity.STATE.write_text(json.dumps(st))
        print(f"OK {user}: altes TOTP-Gerät abgewiesen (vom Vorgänger gleichen Namens)")
        return
    fail(f"{user}: neues AD-Konto meldet sich mit dem TOTP des alten an")


def step_denied(user):
    """Nicht in chat.access.user_groups: Authelia verweigert den Client, MAS legt kein Konto an."""
    try:
        login(user, expect="denied")
    except LoginStopped as e:
        print(f"OK {user}: {e}")
        return
    fail(f"{user}: Anmeldung am Chat gelungen, obwohl nicht in havora-chat-users")


def step_login_conflict(user):
    """Neues AD-Konto mit dem Namen eines alten: Authelia lässt durch, MAS verweigert (Name belegt)."""
    try:
        login(user, expect="error")
    except LoginStopped as e:
        text = str(e)
        if "User exists" not in text and "not linked" not in text:
            fail(f"{user}: unerwarteter Fehler bei MAS: {text}")
        print(f"OK {user}: kein Zugriff auf das alte Matrix-Konto ({text[:160]})")
        return
    fail(f"{user}: neues AD-Konto bekam das alte Matrix-Konto")


def step_whoami(user, expect):
    """Gespeichertes Token von user: gültig (ok) bzw. ungültig (invalid)."""
    t = state().get("tokens", {}).get(user) or fail(f"kein Token für {user}")
    status, _, data = matrix(t).request("GET", f"https://{host('matrix')}/_matrix/client/v3/account/whoami")
    if expect == "ok" and status != 200:
        fail(f"{user}: Token ungültig (HTTP {status} {data[:120]!r})")
    if expect == "invalid" and status == 200:
        fail(f"{user}: Token gilt noch")
    print(f"OK {user}: Token {'gültig' if status == 200 else 'ungültig'} (HTTP {status}"
          + (f", {json.loads(data).get('errcode')}" if status != 200 else "") + ")")


def step_rooms(user, name, expect):
    """Raum mit Namen name unter den Räumen von user (yes) bzw. nicht (no)."""
    mx = f"https://{host('matrix')}/_matrix/client/v3"
    b = matrix(token(user))
    names = {}
    for room in b.json("GET", f"{mx}/joined_rooms")["joined_rooms"]:
        status, _, data = b.request("GET", f"{mx}/rooms/{urllib.parse.quote(room)}/state/m.room.name/")
        names[room] = json.loads(data).get("name") if status == 200 else None
    found = [r for r, n in names.items() if n == name]
    if (expect == "yes") != bool(found):
        fail(f"{user}: Raum „{name}“ {'fehlt' if expect == 'yes' else 'noch da'}; Räume: {sorted(names.values(), key=str)}")
    if found:
        room = found[0]
        power = b.json("GET", f"{mx}/rooms/{urllib.parse.quote(room)}/state/m.room.power_levels/")
        enc = b.request("GET", f"{mx}/rooms/{urllib.parse.quote(room)}/state/m.room.encryption/")[0]
        if power.get("invite") != 100 or power.get("users_default") != 0:
            fail(f"Raum {room}: Stufen {power}")
        print(f"OK {user}: im Raum „{name}“ ({room}), verschlüsselt: {'ja' if enc == 200 else 'nein'}, "
              f"Einladen nur Stufe 100 (Systemkonto)")
    else:
        print(f"OK {user}: nicht (mehr) im Raum „{name}“")


def step_space(user, name, present, absent=""):
    """Space name (m.space, nicht verschlüsselt) unter den Räumen von user; Räume present (Komma-Liste) hängen
    darin, absent nicht. Namen der Kinder nur aus Räumen, in denen user Mitglied ist."""
    mx = f"https://{host('matrix')}/_matrix/client/v3"
    b = matrix(token(user))
    names, spaces = {}, []
    for room in b.json("GET", f"{mx}/joined_rooms")["joined_rooms"]:
        r = urllib.parse.quote(room)
        status, _, data = b.request("GET", f"{mx}/rooms/{r}/state/m.room.name/")
        names[room] = json.loads(data).get("name") if status == 200 else None
        if b.json("GET", f"{mx}/rooms/{r}/state/m.room.create/").get("type") == "m.space":
            spaces.append(room)
    found = [s for s in spaces if names[s] == name]
    if not found:
        fail(f"{user}: Space „{name}“ fehlt; Spaces: {[names[s] for s in spaces]}")
    space = found[0]
    q = urllib.parse.quote(space)
    if b.request("GET", f"{mx}/rooms/{q}/state/m.room.encryption/")[0] == 200:
        fail(f"Space {space} ist verschlüsselt")
    state = b.json("GET", f"{mx}/rooms/{q}/state")
    children = {names.get(e["state_key"]) for e in state
                if e.get("type") == "m.space.child" and e.get("content", {}).get("via")}
    want = {n for n in present.split(",") if n}
    gone = {n for n in absent.split(",") if n}
    if not want <= children or gone & children:
        fail(f"Space „{name}“: Kinder {sorted(children, key=str)}, erwartet {sorted(want)}, nicht {sorted(gone)}")
    print(f"OK {user}: Space „{name}“ ({space}), nicht verschlüsselt, Räume {sorted(want)}"
          + (f", ohne {sorted(gone)}" if gone else ""))


def step_bot(token_file):
    """Token aus havora-chat bot token bzw. token.json eines Modul-Bots: whoami, Raum anlegen, Nachricht senden."""
    t = Path(token_file).read_text().strip()
    if t.startswith("{"):
        t = json.loads(t)["access_token"]
    mx = f"https://{host('matrix')}/_matrix/client/v3"
    b = matrix(t)
    who = b.json("GET", f"{mx}/account/whoami")
    room = b.json("POST", f"{mx}/createRoom", {"name": "Bot E2E", "preset": "private_chat"})["room_id"]
    b.json("PUT", f"{mx}/rooms/{urllib.parse.quote(room)}/send/m.room.message/{secrets.token_hex(6)}",
           {"msgtype": "m.notice", "body": "Benachrichtigung aus dem E2E"})
    print(f"OK Bot-Token: {who['user_id']} Gerät {who.get('device_id')}, Raum angelegt, Nachricht gesendet")


def step_bot_invalid(token_file):
    t = Path(token_file).read_text().strip()
    status, _, data = matrix(t).request("GET", f"https://{host('matrix')}/_matrix/client/v3/account/whoami")
    if status == 200:
        fail("Bot-Token gilt noch")
    print(f"OK Bot-Token ungültig (HTTP {status} {json.loads(data).get('errcode')})")


def main():
    if len(sys.argv) < 2:
        fail("Schritt fehlt")
    step, args = sys.argv[1], sys.argv[2:]
    steps = {"element": step_element, "login": step_login, "profile": step_profile, "chat": step_chat,
             "federation-off": step_federation_off, "federation": step_federation, "call": step_call,
             "tcp": step_tcp, "aduser": step_aduser, "denied": step_denied, "login-conflict": step_login_conflict, "mfa-reset": step_mfa_reset,
             "whoami": step_whoami, "rooms": step_rooms, "space": step_space, "bot": step_bot, "bot-invalid": step_bot_invalid}
    if step not in steps:
        fail(f"unbekannter Schritt {step}")
    steps[step](*args)


if __name__ == "__main__":
    main()
