"""Modul chat: Vertrag, Schema, Templates, Quadlets, Routen.

Rendert wie havora-core (Jinja2, StrictUndefined, gleiche Globals und
Filter), aber ohne dessen Paket: Die CI darf das private freehold-core nicht
lesen. Gegen das echte havora-core rendert tests/render.py (lokal).
"""
import configparser
import copy
import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path

import jinja2
import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
META = yaml.safe_load((MODULE / "module.yaml").read_text())
SCHEMA = json.loads((MODULE / "schema.json").read_text())
ULID = "01K8HAVRA0CHAT0AVTHEN00000"
CONFIG = {
    "customer": {"id": "muster", "name": "Muster & Söhne", "timezone": "Europe/Berlin"},
    "domain": {"primary": "muster.de", "hostnames": {}},
    "access": {"wireguard": {"address": "10.77.0.1/24"}, "internal_networks": ["192.168.10.0/24"]},
    "identity": {"realm": "ad.muster.de", "authelia": {}},
    "proxy": {},
    "users": [{"username": "anna.muster", "admin": True}, {"username": "ben.beispiel"}],
    "smtp": {"host": "smtp.example.net", "encryption": "starttls", "username": "u", "password": "secret:smtp_password",
             "sender": "Havora <noreply@muster.de>"},
    "chat": {"federation": {"mode": "off", "allowlist": [], "limit_remote_rooms": 1.0},
             "call": {"udp_port": 7882, "tcp_port": 7881}, "max_upload_size": "100M",
             "remote_media_lifetime": "90d", "brand": "Chat", "language": "de", "log_level": "warning",
             "access": {"user_groups": ["havora-chat-users", "Geschäftsführung"], "bot_groups": ["havora-chat-bots"]},
             "rooms": {"enabled": True, "group_prefix": "room-", "encrypted": True}},
}
RULES = ("Notify=healthy", "HealthOnFailure=kill", "Restart=on-failure", "RestartSec=10s", "MemoryHigh=",
         "MemoryMax=", "HealthCmd=")
# Secrets mit der Form von havora-core (password: 32 Zeichen, rsa: PEM)
FAKE = {"mas_rsa": "PEM-PLATZHALTER\nZEILE 2\n",
        "mas_encryption": "geheim-mas-encryption-32-zeichen"}
CONTAINERS = ["havora-chat-synapse", "havora-chat-mas", "havora-chat-element-web", "havora-chat-livekit",
              "havora-chat-lk-jwt"]


def split_sender(text):
    """Wie havora.render.split_sender."""
    match = re.fullmatch(r'\s*"?(.*?)"?\s*<([^<>]+)>\s*', text)
    return (match.group(1).strip(), match.group(2).strip()) if match else ("", text.strip())


def smtp_helper(config, module):
    """Nachbau von smtp() aus havora-core 0.13.2 (Renderer._smtp). havora-mail
    gilt als aktiv, wenn config den Abschnitt mail hat: Dann sendet das Modul
    über Stalwart (Konto havora-smtp-<modul>), sonst direkt über smtp."""
    def smtp(name=None):
        primary = config["domain"]["primary"]
        name = name or (META.get("smtp") or {}).get("name")
        shared = config.get("smtp") or {}
        local = "mail" in config and module != "mail"
        if not shared and not local:
            return None
        if module in shared.get("senders", {}):
            sender_name, address = split_sender(shared["senders"][module])
        else:
            sender_name, address = split_sender(shared.get("sender") or f"noreply@{primary}")
            sender_name = name or sender_name
        common = {"sender": f"{sender_name} <{address}>" if sender_name else address,
                  "sender_name": sender_name, "sender_address": address}
        if local:
            return {"source": "mail", "local": True, "host": f"mail.{primary}", "port": 4587,
                    "encryption": "starttls", "username": f"havora-smtp-{module}@{primary}",
                    "password": f"geheim-smtp_{module}", **common}
        encryption = shared.get("encryption", "starttls")
        password = shared.get("password")
        return {"source": "smtp", "local": False, "host": shared["host"],
                "port": shared.get("port") or {"starttls": 587, "tls": 465, "none": 25}[encryption],
                "encryption": encryption, "username": shared.get("username"),
                "password": f"geheim-{password[7:]}" if password else None, **common}
    return smtp


# Wie chat_bots von havora-core 0.14.0 (module.yaml: chat_bot)
CHAT_BOTS = [{"module": "cloud", "localpart": "havora-bot-cloud", "user_id": "@havora-bot-cloud:muster.de",
              "display_name": "Dateiablage", "owner": "hv-cloud", "directory": "/srv/hv/cloud/chat-bot",
              "file": "/srv/hv/cloud/chat-bot/token.json", "restart": [], "homeserver": "https://matrix.muster.de"}]


def env(directory, config):
    def hostname(name):
        return f"{config['domain']['hostnames'].get(name, name)}.{config['domain']['primary']}"

    def database(name=None):
        assert name in [d if isinstance(d, str) else d["name"] for d in META["databases"]]
        return {"name": name, "user": name, "secret": f"db_{name}", "host": "127.0.0.1", "port": 5432,
                "password": f"geheim-db_{name}"}

    clients = [{"id": c["id"], "module": "chat", "secret": "oidc_" + c["id"], "scopes": c["scopes"],
                "token_endpoint_auth_method": c.get("token_endpoint_auth_method", "client_secret_basic")}
               for c in META["oidc_clients"]]
    e = jinja2.Environment(loader=jinja2.FileSystemLoader(str(directory)), undefined=jinja2.StrictUndefined,
                           keep_trailing_newline=True, autoescape=False)
    e.filters["network"] = lambda v: str(ipaddress.ip_interface(v).network)
    e.globals.update(config=config, facts={}, module=META, home="/srv/hv/chat", hostname=hostname,
                     secret=lambda n: FAKE.get(n, f"geheim-{n}"),
                     oidc_clients=clients, ldap_accounts=[], databases=[], chat_bots=CHAT_BOTS, smtp=smtp_helper(config, "chat"), smtp_local=lambda: "mail" in config,
                     database=database, visibility=fake_visibility(config))
    return e


def fake_visibility(config):
    """Nachbau von visibility() (havora-core >= 0.109.0): chat, account, call folgen chat.clients
    (Standard intern); matrix ist zusätzlich öffentlich, solange die Föderation an ist."""
    def visibility(label):
        assert label in ("matrix", "chat", "account", "call"), label
        clients = ((config.get("access") or {}).get("exposure") or {}).get("chat.clients", "internal")
        if label == "matrix" and config["chat"]["federation"]["mode"] != "off":
            return "public"
        return clients
    return visibility


def render(name, config=None, quadlet=False):
    return env(MODULE / ("quadlet" if quadlet else "templates"), config or CONFIG).get_template(name).render()


def condition(text, config):
    return bool(env(MODULE, config).compile_expression(text)())


def configured(**chat):
    config = copy.deepcopy(CONFIG)
    for key, value in chat.items():
        if isinstance(value, dict):
            config["chat"][key].update(value)
        else:
            config["chat"][key] = value
    return config


def parse(text):
    p = configparser.ConfigParser(strict=False, interpolation=None)
    p.optionxform = str
    p.read_string(text)
    return p


def test_module_contract():
    assert META["name"] == "chat" and META["package"] == "havora-chat" and META["tier"] == "standard"
    assert META["user"] == "hv-chat" and META["requires"] == ["host", "identity", "proxy", "db"]
    # Namen nur unter exposure (ADR 0042)
    assert "hostnames" not in META and "internal_hostnames" not in META
    assert [(e["id"], e["class"], e["hostnames"]) for e in META["exposure"]] == [
        ("clients", "optional", ["matrix", "chat", "account", "call"]), ("federation", "required", ["matrix"])]
    assert META["databases"] == ["synapse", "mas"]
    datasets = {d["name"]: d.get("properties", {}) for d in META["datasets"]}
    assert datasets == {"chat": {}, "chat/data": {}, "chat/media": {"recordsize": "1M"}}
    assert META["healthchecks"] == CONTAINERS
    templates = MODULE / "templates"
    assert {e["template"] for e in META["files"]} == {str(p.relative_to(templates))
                                                      for p in templates.rglob("*") if p.is_file()}
    assert {q["file"] for q in META["quadlets"]} == {p.name for p in (MODULE / "quadlet").iterdir()}
    for entry in META["files"]:
        if "secret(" in (MODULE / "templates" / entry["template"]).read_text() or \
                "database(" in (MODULE / "templates" / entry["template"]).read_text():
            # Abgleich mit dem AD läuft als root: seine Datei gehört root
            owner = "root" if entry["template"] == "ad-sync.json.j2" else "hv-chat"
            assert entry["mode"] == "0600" and entry.get("owner", "root") == owner, entry["template"]
    assert os.access(MODULE / "bin/status", os.X_OK) and os.access(MODULE / "bin/ad-sync", os.X_OK)
    assert META["enable"] == ["havora-chat-sync.timer"]
    assert {"name": "mas_admin_client", "type": "token", "rotate": "restart"} in META["secrets"]


def test_oidc_client_matches_mas_provider():
    (client,) = META["oidc_clients"]
    assert client["id"] == "matrix" and "public" not in client
    uri = env(MODULE, CONFIG).from_string(client["redirect_uris"][0]).render()
    assert uri == f"https://account.muster.de/upstream/callback/{ULID}"
    mas = yaml.safe_load(render("mas.yaml.j2"))
    (provider,) = mas["upstream_oauth2"]["providers"]
    assert provider["id"] == ULID and provider["client_id"] == "matrix"
    assert provider["issuer"] == "https://sso.muster.de" and provider["pkce_method"] == "always"
    assert provider["client_secret"] == "geheim-oidc_matrix" and provider["fetch_userinfo"] is True
    claims = provider["claims_imports"]
    assert claims["skip_confirmation"] is True and claims["localpart"]["action"] == "require"
    assert claims["localpart"]["on_conflict"] == "fail"
    # Zugang nur für chat.access.user_groups (Authelia), Erstellzeit des AD-Kontos
    assert client["allowed_groups"] == "config.chat.access.user_groups"
    assert client["scopes"] == ["openid", "profile", "email", "groups", "havora_ad"]
    assert provider["scope"] == "openid profile email groups havora_ad"


def mas_template(text, **user):
    """Vorlage von MAS mit Jinja2 statt minijinja (gleiche Syntax für if, in, map, lower)."""
    return jinja2.Environment().from_string(text).render(user=user)


def test_mas_subject_bound_to_ad_account():
    claims = yaml.safe_load(render("mas.yaml.j2"))["upstream_oauth2"]["providers"][0]["claims_imports"]
    subject = claims["subject"]["template"]
    assert mas_template(subject, preferred_username="Anna.Muster", havora_ad_created="20261031120000.0Z") == \
        "anna.muster:20261031120000.0Z"
    # Ohne Claim (havora-identity zu alt) leer: MAS weist die Anmeldung ab
    assert mas_template(subject, preferred_username="anna") == ""


def test_mas_localpart_only_for_chat_users():
    claims = yaml.safe_load(render("mas.yaml.j2"))["upstream_oauth2"]["providers"][0]["claims_imports"]
    tpl = claims["localpart"]["template"]
    assert "{{" not in tpl.split("%}")[0], "Gruppen stehen als Literale in der Vorlage"
    assert mas_template(tpl, preferred_username="Anna", groups=["Domain Users", "havora-chat-users"]) == "anna"
    # Groß- und Kleinschreibung wie im AD egal, auch Umlaute
    assert mas_template(tpl, preferred_username="Chef", groups=["GESCHÄFTSFÜHRUNG"]) == "chef"
    assert mas_template(tpl, preferred_username="bert", groups=["Domain Users", "havora-chat-bots"]) == ""
    assert mas_template(tpl, preferred_username="bert", groups=[]) == ""


def test_mas_admin_api_and_client():
    mas = yaml.safe_load(render("mas.yaml.j2"))
    admin = next(listener for listener in mas["http"]["listeners"] if listener["name"] == "admin")
    assert admin["resources"] == [{"name": "adminapi"}] and admin["binds"] == [{"address": "0.0.0.0:8087"}]
    web = next(listener for listener in mas["http"]["listeners"] if listener["name"] == "web")
    assert "adminapi" not in [r["name"] for r in web["resources"]]
    (client,) = mas["clients"]
    assert client["client_id"] == "01K8HAVRA0CHAT0SYNC0000000" and client["client_auth_method"] == "client_secret_basic"
    assert client["client_secret"] == "geheim-mas_admin_client"
    assert mas["policy"]["data"]["admin_clients"] == ["01K8HAVRA0CHAT0SYNC0000000"]
    banned = mas["policy"]["data"]["registration"]["banned_usernames"]
    assert banned == {"literals": ["havora-system"], "prefixes": ["havora-bot-"]}
    sync = json.loads(render("ad-sync.json.j2"))
    assert sync["client_id"] == client["client_id"] and sync["client_secret"] == "geheim-mas_admin_client"
    assert sync["provider_id"] == ULID and sync["base_dn"] == "DC=ad,DC=muster,DC=de"
    assert sync["user_groups"] == ["havora-chat-users", "Geschäftsführung"]
    assert sync["mas_admin"] == "http://127.0.0.1:8087" and sync["matrix_url"] == "https://matrix.muster.de"
    assert sync["rooms"]["group_prefix"] == "room-"
    assert "answer_users" not in sync
    assert sync["module_bots"] == CHAT_BOTS


def test_mas_no_passwords_db_and_secrets():
    mas = yaml.safe_load(render("mas.yaml.j2"))
    assert mas["passwords"]["enabled"] is False
    assert mas["account"]["password_registration_enabled"] is False
    assert mas["database"] == {"host": "169.254.1.3", "port": 5432, "username": "mas", "password": "geheim-db_mas",
                               "database": "mas", "ssl_mode": "disable", "max_connections": 10}
    assert mas["matrix"] == {"kind": "synapse", "homeserver": "muster.de", "endpoint": "http://169.254.1.3:8008/",
                             "secret": "geheim-mas_matrix"}
    assert re.fullmatch(r"[0-9a-f]{64}", mas["secrets"]["encryption"])
    assert mas["secrets"]["keys"][0]["key"] == "PEM-PLATZHALTER\nZEILE 2\n"
    assert mas["http"]["public_base"] == "https://account.muster.de/"
    assert mas["email"]["transport"] == "smtp" and mas["email"]["mode"] == "starttls"
    no_relay = copy.deepcopy(CONFIG)
    del no_relay["smtp"]
    assert yaml.safe_load(render("mas.yaml.j2", no_relay))["email"]["transport"] == "blackhole"


def test_mas_inactive_session_expiration():
    # MAS 1.28: experimental.inactive_session_expiration, ttl in Sekunden
    # (höchstens 7776000 = 90 Tage), je Sitzungsart abschaltbar
    exp = yaml.safe_load(render("mas.yaml.j2"))["experimental"]["inactive_session_expiration"]
    assert exp == {"ttl": 90 * 24 * 3600, "expire_user_sessions": True,
                   "expire_oauth_sessions": True, "expire_compat_sessions": True}
    assert 600 <= exp["ttl"] <= 7_776_000


def test_mail_via_stalwart():
    """Mit havora-mail: Synapse und MAS über Stalwart (Konto havora-smtp-chat, 127.0.0.1)."""
    config = dict(CONFIG, mail={})
    mas = yaml.safe_load(render("mas.yaml.j2", config))["email"]
    assert mas["hostname"] == "mail.muster.de" and mas["port"] == 4587 and mas["mode"] == "starttls"
    assert mas["username"] == "havora-smtp-chat@muster.de" and mas["password"] == "geheim-smtp_chat"
    syn = yaml.safe_load(render("synapse.yaml.j2", config))["email"]
    assert syn["smtp_host"] == "mail.muster.de" and syn["smtp_user"] == "havora-smtp-chat@muster.de"
    assert syn["notif_from"] == '"Chat" <noreply@muster.de>'
    for name in ("havora-chat-synapse.container", "havora-chat-mas.container"):
        assert "AddHost=mail.muster.de:169.254.1.3" in render(name, config, quadlet=True)
        assert "AddHost=mail." not in render(name, quadlet=True)


@pytest.mark.parametrize("mode", ["off", "allowlist", "open"])
def test_synapse_federation(mode):
    config = configured(federation={"mode": mode, "allowlist": ["partner.de"] if mode == "allowlist" else []})
    syn = yaml.safe_load(render("synapse.yaml.j2", config))
    names = syn["listeners"][0]["resources"][0]["names"]
    if mode == "off":
        assert names == ["client", "openid"] and syn["federation_domain_whitelist"] == []
    elif mode == "allowlist":
        assert names == ["client", "federation"] and syn["federation_domain_whitelist"] == ["partner.de"]
    else:
        assert names == ["client", "federation"] and "federation_domain_whitelist" not in syn
    assert syn["trusted_key_servers"] == []
    assert syn["limit_remote_rooms"] == {"enabled": True, "complexity": 1.0}


def test_synapse_basics():
    syn = yaml.safe_load(render("synapse.yaml.j2"))
    assert syn["server_name"] == "muster.de" and syn["public_baseurl"] == "https://matrix.muster.de/"
    assert syn["database"]["args"]["host"] == "169.254.1.3" and syn["database"]["args"]["user"] == "synapse"
    assert syn["matrix_authentication_service"] == {"enabled": True, "endpoint": "http://169.254.1.3:8085/",
                                                   "secret": "geheim-mas_matrix"}
    assert syn["enable_registration"] is False and syn["url_preview_enabled"] is False
    # Synapse >= 1.167 mit lk-jwt-service >= 0.11 als Application Service:
    # stabiler Transport m.livekit (MSC4195) und für ältere Clients livekit
    transport = {"url": "wss://call.muster.de/livekit/sfu",
                 "livekit_service_url": "https://call.muster.de/livekit/jwt"}
    assert syn["matrix_rtc"] == {"transports": [{"type": "m.livekit", **transport}, {"type": "livekit", **transport}],
                                 "advertise_msc4195_stable": True}
    assert syn["experimental_features"] == {"msc3266_enabled": True, "msc4143_enabled": True,
                                            "msc4222_enabled": True, "msc4502_enabled": True,
                                            "msc4512_enabled": True}
    assert syn["app_service_config_files"] == ["/config/lk-jwt-registration.yaml"]
    assert syn["email"]["require_transport_security"] is True and syn["email"]["notif_from"] == "\"Chat\" <noreply@muster.de>"
    no_limit = yaml.safe_load(render("synapse.yaml.j2", configured(federation={"limit_remote_rooms": 0})))
    assert "limit_remote_rooms" not in no_limit
    log = yaml.safe_load(render("synapse-log.yaml.j2"))
    assert log["root"]["level"] == "WARNING"


def test_element_config():
    el = json.loads(render("element.json.j2"))
    assert el["default_server_config"]["m.homeserver"] == {"base_url": "https://matrix.muster.de",
                                                         "server_name": "muster.de"}
    assert el["disable_custom_urls"] is True and el["disable_guests"] is True
    # Keine Dienste Dritter: Integrationen, Fehlerberichte, Karten
    assert el["integrations_ui_url"] == "" and el["bug_report_endpoint_url"] == "" and el["map_style_url"] == ""
    assert el["setting_defaults"]["UIFeature.registration"] is False


def test_element_branding():
    """element-branding.json: dieselbe Konfiguration plus Logo, Hintergrund und zwei Themes über havora-proxy."""
    plain = json.loads(render("element.json.j2"))
    branded = json.loads(render("element-branding.json.j2"))
    assert "branding" not in plain and "custom_themes" not in plain["setting_defaults"]
    assets = "https://chat.muster.de/_havora/branding/"
    assert branded["branding"] == {
        "auth_header_logo_url": assets + "logo-hell.svg",
        "welcome_background_url": assets + "hintergrund-nacht.jpg",
        "logo_link_url": "https://chat.muster.de",
        "auth_footer_links": [{"text": "Basiert auf Element", "url": "https://github.com/element-hq/element-web"}]}
    light, dark = branded["setting_defaults"]["custom_themes"]
    assert (light["name"], light["is_dark"], dark["name"], dark["is_dark"]) == ("Havora hell", False, "Havora dunkel", True)
    assert light["colors"]["accent-color"] == "#1E3A5F" and dark["colors"]["accent-color"] == "#F6C177"
    # Vorgabe bleibt die Systemeinstellung; sie wählt die Havora-Themes
    # (Patch im Image havora-chat/element-web)
    assert "default_theme" not in branded and "use_system_theme" not in branded["setting_defaults"]
    assert branded["havora_system_themes"] == {"light": "custom-Havora hell", "dark": "custom-Havora dunkel"}
    assert {"custom-" + t["name"] for t in (light, dark)} == set(branded["havora_system_themes"].values())
    branded.pop("branding")
    branded.pop("havora_system_themes")
    branded["setting_defaults"].pop("custom_themes")
    assert branded == plain
    q = render("havora-chat-element-web.container", quadlet=True)
    assert "Volume=%h/element-aktiv.json:/app/config.json:ro" in q
    assert "cp %h/element-branding.json %h/element-aktiv.json; else cp %h/element.json %h/element-aktiv.json" in q
    assert "[ -r /usr/share/havora/branding/web/logo-hell.svg ]" in q


VORLAGEN = MODULE / "vorlagen" / "synapse"


def test_synapse_mails_language_and_logo():
    """Synapse: deutsche Mails und Logo-Platz; Matrix-Logo von matrix.org nur noch in den Vorgaben von Synapse."""
    syn = yaml.safe_load(render("synapse.yaml.j2"))
    assert syn["templates"] == {"custom_template_directory": "/templates"}
    subjects = syn["email"]["subjects"]
    assert subjects["message_from_person_in_room"] == "[%(app)s] Neue Nachricht von %(person)s im Raum %(room)s"
    assert all("%(app)s" in v or "%(server_name)s" in v for v in subjects.values()) and len(subjects) == 12
    english = configured()
    english["customer"] = {**english["customer"], "locale": "en_US"}
    assert "subjects" not in yaml.safe_load(render("synapse.yaml.j2", english))["email"]
    env = jinja2.Environment(loader=jinja2.FileSystemLoader([str(VORLAGEN / "de"), str(VORLAGEN)]))
    for path in sorted(VORLAGEN.rglob("*")):
        if path.is_file():
            env.parse(path.read_text())  # Jinja von Synapse gültig
            text = path.read_text()
            assert "matrix.org/img" not in text and 'app_name == "Riot"' not in text, path
            assert not re.search(r'src="https?://', text), path  # keine Bilder von Dritten (lintian privacy-breach)
    assert '{%- include "havora-logo-kopf.html" ignore missing %}' in (VORLAGEN / "_base.html").read_text()
    for lang in ("de", "en"):
        assert '{%- include "havora-logo.html" ignore missing %}' in (VORLAGEN / lang / "notif_mail.html").read_text()
    de = (VORLAGEN / "de" / "notif_mail.html").read_text()
    assert "Hallo {{ user_display_name }}" in de and "betrieben mit Matrix" in de and "Unsubscribe" not in de
    assert "powered by Matrix" in (VORLAGEN / "en" / "notif_mail.html").read_text()
    for name in ("notif.html", "room.html", "notif.txt", "room.txt", "notif_mail.txt"):
        text = (VORLAGEN / "de" / name).read_text()
        for word in ("View ", "Hi ", "encrypted message", "Join the", "invited", "disable these"):
            assert word not in text, (name, word)
    logos = {e["template"]: e["dest"] for e in META["files"] if "synapse-logo" in e["template"]}
    assert logos == {"branding/synapse-logo-kopf.html.j2": "{{ home }}/branding/synapse/havora-logo-kopf.html",
                     "branding/synapse-logo.html.j2": "{{ home }}/branding/synapse/havora-logo.html"}
    assert 'src="https://chat.muster.de/_havora/branding/logo-hell.png"' in render("branding/synapse-logo-kopf.html.j2")
    q = render("havora-chat-synapse.container", quadlet=True)
    assert "Volume=%h/templates:/templates:ro" in q
    assert "ExecStartPre=/usr/share/havora/modules/chat/bin/synapse-templates %h de" in q
    assert "synapse-templates %h en" in render("havora-chat-synapse.container", english, quadlet=True)


@pytest.mark.parametrize("lang,branding,expected", [
    ("de", True, {"_base.html", "notif_mail.html", "notif.html", "room.html", "notif_mail.txt", "notif.txt",
                  "room.txt", "havora-logo.html", "havora-logo-kopf.html"}),
    ("de", False, {"_base.html", "notif_mail.html", "notif.html", "room.html", "notif_mail.txt", "notif.txt",
                   "room.txt"}),
    ("en", True, {"_base.html", "notif_mail.html", "havora-logo.html", "havora-logo-kopf.html"}),
    ("en", False, set()),
])
def test_synapse_templates_script(tmp_path, lang, branding, expected):
    import subprocess
    home = tmp_path / "home"
    (home / "branding" / "synapse").mkdir(parents=True)
    (home / "branding" / "synapse" / "havora-logo.html").write_text("<img>")
    (home / "branding" / "synapse" / "havora-logo-kopf.html").write_text("<img>")
    (home / "templates").mkdir()
    (home / "templates" / "alt.html").write_text("weg")
    web = tmp_path / "web"
    web.mkdir()
    if branding:
        (web / "logo-hell.png").write_bytes(b"png")
    env = {"HAVORA_CHAT_SHARE": str(MODULE), "HAVORA_BRANDING_WEB": str(web), "PATH": "/usr/bin:/bin"}
    subprocess.run([str(MODULE / "bin" / "synapse-templates"), str(home), lang], check=True, env=env)
    assert {p.name for p in (home / "templates").iterdir()} == expected
    if lang == "de":
        assert "Hallo" in (home / "templates" / "notif_mail.html").read_text()


def test_livekit_and_jwt():
    lk = yaml.safe_load(render("livekit.yaml.j2"))
    assert lk["bind_addresses"] == ["127.0.0.1"] and lk["port"] == 7880
    assert lk["rtc"] == {"tcp_port": 7881, "udp_port": 7882, "use_external_ip": False}
    assert lk["keys"] == {"havora": "geheim-livekit_secret"} and lk["room"]["auto_create"] is False
    assert lk["webhook"]["urls"] == ["http://127.0.0.1:8070/sfu_webhook"] and lk["turn"]["enabled"] is False
    nat = yaml.safe_load(render("livekit.yaml.j2", configured(call={"node_ip": "203.0.113.5"})))
    assert nat["rtc"]["node_ip"] == "203.0.113.5"
    jwt = dict(line.split("=", 1) for line in render("lk-jwt.env.j2").splitlines() if line and line[0] != "#")
    assert jwt["LIVEKIT_URL"] == "wss://call.muster.de/livekit/sfu" and jwt["LIVEKIT_KEY"] == "havora"
    assert jwt["LIVEKIT_JWT_BIND"] == ":8070" and "LIVEKIT_FULL_ACCESS_HOMESERVERS" not in jwt
    # lk-jwt-service >= 0.11 nur als Application Service bei Synapse
    assert jwt["LIVEKIT_HS_SERVER_NAME"] == "muster.de"
    assert jwt["LIVEKIT_AS_TOKEN"] == "geheim-lk_jwt_as_token" and jwt["LIVEKIT_HS_TOKEN"] == "geheim-lk_jwt_hs_token"
    assert jwt["LIVEKIT_CS_API_URL_OVERRIDES"] == "muster.de=http://169.254.1.3:8008"
    reg = yaml.safe_load(render("lk-jwt-registration.yaml.j2"))
    assert reg["as_token"] == "geheim-lk_jwt_as_token" and reg["hs_token"] == "geheim-lk_jwt_hs_token"
    assert reg["url"] is None and reg["sender_localpart"] == "_lk_jwt_service"
    assert reg["namespaces"] == {"users": [{"exclusive": False, "regex": "@.*:muster\\.de"}]}
    assert reg["io.element.msc4512.proxy_prefix"] == "rtc/livekit"
    assert reg["io.element.msc4512.proxy_url"] == "http://169.254.1.3:8070"
    assert reg["io.element.msc4502.scopes"] == ["urn:matrix:client:io.element.msc4502:rooms:is_joined"]
    assert "Volume=%h/lk-jwt-registration.yaml:/config/lk-jwt-registration.yaml:ro" in \
        render("havora-chat-synapse.container", quadlet=True)
    assert {"name": "lk_jwt_as_token", "type": "token", "rotate": "restart"} in META["secrets"]
    assert {"name": "lk_jwt_hs_token", "type": "token", "rotate": "restart"} in META["secrets"]


def with_turn(**turn):
    config = copy.deepcopy(CONFIG)
    config["turn"] = {"credential_lifetime": "24h", "tls_443": True, **turn}
    return config


def test_turn():
    """havora-turn installiert: Synapse und LiveKit nutzen coturn mit zeitlich begrenzten Zugangsdaten."""
    syn = yaml.safe_load(render("synapse.yaml.j2", with_turn()))
    assert syn["turn_uris"] == ["turn:turn.muster.de:3478?transport=udp", "turn:turn.muster.de:3478?transport=tcp",
                                "turns:turn.muster.de:443?transport=tcp"]
    assert syn["turn_shared_secret"] == "geheim-turn_secret" and syn["turn_user_lifetime"] == "24h"
    assert syn["turn_allow_guests"] is False
    lk = yaml.safe_load(render("livekit.yaml.j2", with_turn()))
    assert lk["turn"]["enabled"] is False
    assert [(t["protocol"], t["port"]) for t in lk["rtc"]["turn_servers"]] == [("udp", 3478), ("tcp", 3478),
                                                                              ("tls", 443)]
    assert all(t["host"] == "turn.muster.de" and t["secret"] == "geheim-turn_secret" and t["ttl"] == 86400
               for t in lk["rtc"]["turn_servers"])
    # Ohne 443: TLS auf 5349; LiveKit höchstens 24h
    syn = yaml.safe_load(render("synapse.yaml.j2", with_turn(tls_443=False, credential_lifetime="2d")))
    assert syn["turn_uris"][-1] == "turns:turn.muster.de:5349?transport=tcp" and syn["turn_user_lifetime"] == "2d"
    lk = yaml.safe_load(render("livekit.yaml.j2", with_turn(tls_443=False, credential_lifetime="2d")))
    assert lk["rtc"]["turn_servers"][-1]["port"] == 5349 and lk["rtc"]["turn_servers"][0]["ttl"] == 86400
    lk = yaml.safe_load(render("livekit.yaml.j2", with_turn(credential_lifetime="90m")))
    assert lk["rtc"]["turn_servers"][0]["ttl"] == 5400
    # Ohne havora-turn: nichts davon
    assert "turn_uris" not in yaml.safe_load(render("synapse.yaml.j2"))
    assert "turn_servers" not in yaml.safe_load(render("livekit.yaml.j2"))["rtc"]


def test_firewall_snippet():
    """Ports kommen ab 0.8.0 aus exposure chat.clients (30-exposure.nft); das Snippet bleibt leer."""
    text = render("chat.nft.j2")
    assert "add " not in text and all(line.startswith("#") for line in text.splitlines() if line.strip())


def public(config=None, **exposure):
    config = copy.deepcopy(config or CONFIG)
    config["access"]["exposure"] = exposure or {"chat.clients": "public"}
    return config


def site(text, host):
    """Block einer Site (bis zur schließenden Klammer am Zeilenanfang)."""
    start = text.index(f"{host} {{")
    return text[start:text.index("\n}", start) + 2]


def test_proxy_routes():
    text = render("proxy.caddy.j2")
    for host in ("matrix.muster.de {", "chat.muster.de {", "account.muster.de {", "call.muster.de {"):
        assert host in text
    # Standard: Clients intern, Föderation aus (CONFIG) → alles intern
    assert text.count("import havora-internal\n") == 4 and "havora-public" not in text
    assert "reverse_proxy 127.0.0.1:8008" in text and "reverse_proxy 127.0.0.1:8085" in text
    assert "handle_path /livekit/jwt/*" in text and "handle_path /livekit/sfu/*" in text
    assert "not path /_matrix/federation/v1/openid/userinfo" in text
    assert "remote_ip" not in text
    apex = render("proxy-apex.caddy.j2")
    server = re.search(r"respond `(.*?)` 200", apex).group(1)
    assert json.loads(server) == {"m.server": "matrix.muster.de:443"}
    client = json.loads(re.findall(r"respond `(.*?)` 200", apex)[1])
    assert client["m.homeserver"]["base_url"] == "https://matrix.muster.de"
    assert client["org.matrix.msc4143.rtc_foci"][0]["livekit_service_url"] == "https://call.muster.de/livekit/jwt"


def handle(block, matcher):
    start = block.index(f"handle {matcher} {{")
    return block[start:block.index("\n\t}", start) + 3]


@pytest.mark.parametrize("config", ["default", "clients", "federation"])
def test_proxy_admin_always_internal(config):
    """/_synapse/admin und /_synapse/mas immer intern und nur für die Verwaltung (ADR 0056), auch wenn
    matrix öffentlich ist."""
    cfg = {"default": CONFIG, "clients": public(), "federation": configured(federation={"mode": "open"})}[config]
    matrix = site(render("proxy.caddy.j2", cfg), "matrix.muster.de")
    admin = handle(matrix, "@chat_admin")
    assert "@chat_admin path /_synapse/admin/* /_synapse/mas/*" in matrix
    assert admin.index("import havora-only-admin") < admin.index("reverse_proxy 127.0.0.1:8008")
    assert "havora-only-internal" not in admin


def test_proxy_visibility():
    # Clients öffentlich: alle vier Sites öffentlich
    text = render("proxy.caddy.j2", public())
    assert text.count("import havora-public\n") == 4
    # Nur Föderation: matrix öffentlich, chat/account/call intern
    text = render("proxy.caddy.j2", configured(federation={"mode": "allowlist"}))
    assert "matrix.muster.de {\n\timport havora-public\n" in text
    for host in ("chat", "account", "call"):
        assert f"{host}.muster.de {{\n\timport havora-internal\n" in text


def test_federation_off_and_on():
    off = render("proxy.caddy.j2")
    matrix = site(off, "matrix.muster.de")
    assert 'error @chat_federation "Föderation ist aus" 403' in matrix
    assert "import havora-only-internal" in handle(matrix, "@chat_wk_server")
    assert "import havora-only-internal" in render("proxy-apex.caddy.j2")
    for mode in ("open", "allowlist"):
        cfg = configured(federation={"mode": mode})
        on = render("proxy.caddy.j2", cfg)
        assert "@chat_federation" not in on
        assert "import havora-only-internal" not in handle(site(on, "matrix.muster.de"), "@chat_wk_server")
        assert "havora-only-internal" not in render("proxy-apex.caddy.j2", cfg)


def test_exposure_declaration():
    clients, federation = META["exposure"]
    assert clients.get("default", "internal") == "internal"
    assert clients["needs"] == ["identity.sso", "turn.turn"]
    for entry in META["exposure"]:
        for key in ("label", "reason") + (("if_internal",) if entry["class"] == "optional" else ()):
            assert entry[key]["de"] and entry[key]["en"], (entry["id"], key)
    assert [p["path"] for p in clients["paths"]] == ["/_synapse/admin", "/_synapse/mas"]
    assert not condition(federation["when"], CONFIG)
    assert condition(federation["when"], configured(federation={"mode": "open"}))
    assert condition(federation["when"], configured(federation={"mode": "allowlist"}))
    ports = [(p["proto"], env(MODULE, CONFIG).from_string(p["port"]).render()) for p in clients["ports"]]
    assert ports == [("tcp", "7881"), ("udp", "7882")]


def core_state(config):
    """Wirksamer Stand mit dem echten havora-core (HAVORA_CORE_SRC, >= 0.109.0)."""
    import shutil
    import tempfile
    exposure = pytest.importorskip("havora.exposure")
    from havora.modules import load_modules
    work = Path(tempfile.mkdtemp())
    try:
        shutil.copytree(MODULE, work / "chat")
        state = exposure.compute(copy.deepcopy(config), load_modules(work))
    finally:
        shutil.rmtree(work)
    return ({k: v["visibility"] for k, v in state["services"].items()},
            {k: v["visibility"] for k, v in state["labels"].items()},
            {(p["proto"], p["port"]): p["visibility"] for p in state["ports"]})


def test_exposure_with_core():
    services, labels, ports = core_state(CONFIG)
    assert services == {"chat.clients": "internal"}
    assert set(labels.values()) == {"internal"} and set(ports.values()) == {"internal"}
    assert ports == {("tcp", "7881"): "internal", ("udp", "7882"): "internal"}
    # Föderation an: nur matrix öffentlich
    services, labels, ports = core_state(configured(federation={"mode": "open"}))
    assert services == {"chat.clients": "internal", "chat.federation": "public"}
    assert labels == {"matrix": "public", "chat": "internal", "account": "internal", "call": "internal"}
    assert set(ports.values()) == {"internal"}
    # Clients öffentlich: alles öffentlich samt LiveKit-Ports
    services, labels, ports = core_state(public())
    assert set(labels.values()) == {"public"} and set(ports.values()) == {"public"}


def test_module_lint_with_core():
    modules = pytest.importorskip("havora.modules")
    assert modules.lint_module(MODULE) == []


def test_hostnames_override():
    config = copy.deepcopy(CONFIG)
    config["domain"]["hostnames"] = {"matrix": "m", "chat": "talk", "account": "konto", "call": "rtc"}
    assert "talk.muster.de {" in render("proxy.caddy.j2", config)
    assert yaml.safe_load(render("synapse.yaml.j2", config))["public_baseurl"] == "https://m.muster.de/"
    assert "https://konto.muster.de/upstream/callback/" in env(MODULE, config).from_string(
        META["oidc_clients"][0]["redirect_uris"][0]).render()


@pytest.mark.parametrize("name", CONTAINERS)
def test_quadlet_rules(name):
    text = render(f"{name}.container", quadlet=True)
    q = parse(text)
    c = q["Container"]
    for rule in RULES:
        assert rule in text, f"{name}: {rule} fehlt"
    assert c["ContainerName"] == name
    assert re.fullmatch(r"registry\.havora-it\.de/havora-chat/[a-z-]+:\d+\.\d+", c["Image"])
    assert c["ReadOnly"] == "true" and c["DropCapability"] == "all" and c["NoNewPrivileges"] == "true"
    assert c["AutoUpdate"] == "registry" and c["LogDriver"] == "journald"
    assert "UserNS" not in c, "keep-id kopiert große Images beim ersten Start"
    assert "geheim-" not in text
    ports = re.findall(r"^PublishPort=(.*)$", text, re.MULTILINE)
    assert all(p.startswith("127.0.0.1:") for p in ports)
    if name == "havora-chat-livekit":
        assert c["Network"] == "host" and not ports
    elif name == "havora-chat-mas":
        # 8087: Admin-API nur für havora-chat-sync
        assert ports == ["127.0.0.1:8085:8085/tcp", "127.0.0.1:8087:8087/tcp"]
    else:
        assert len(ports) == 1


def test_quadlet_lk_jwt_reaches_proxy():
    text = render("havora-chat-lk-jwt.container", quadlet=True)
    for name in ("muster.de", "matrix.muster.de", "call.muster.de"):
        assert f"AddHost={name}:169.254.1.3" in text


def test_quadlet_synapse_trusts_host_certificates():
    # Mail über Stalwart mit STARTTLS: Synapse prüft das Zertifikat gegen die
    # Zertifikate des Hosts (auch eine eigene CA)
    text = render("havora-chat-synapse.container", quadlet=True)
    assert "Volume=/etc/ssl/certs/ca-certificates.crt:/etc/ssl/certs/ca-certificates.crt:ro" in text
    assert "Environment=SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt" in text


def test_quadlet_mas_reads_config():
    # mas.yaml ist 0600 hv-chat: lesbar nur für root im Container
    assert parse(render("havora-chat-mas.container", quadlet=True))["Container"]["User"] == "0:0"


def test_quadlet_healthcheck_tools():
    image = "registry.havora-it.de/havora-chat/busybox:1.38"
    for name in ("havora-chat-mas", "havora-chat-lk-jwt"):
        q = parse(render(f"{name}.container", quadlet=True))
        c = q["Container"]
        assert c["Mount"] == f"type=image,source={image},destination=/opt/havora-health,rw=false"
        assert c["HealthCmd"].startswith('["/opt/havora-health/bin/wget", '), "Exec-Form: keine Shell im Image"
        assert q["Service"]["ExecStartPre"] == f"/bin/sh -c 'podman image exists {image} || podman pull -q {image} >/dev/null'"


def test_quadlet_memory_open_federation():
    q = parse(render("havora-chat-synapse.container", configured(federation={"mode": "open"}), quadlet=True))
    assert q["Service"]["MemoryMax"] == "2G"


def test_schema():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    chat = copy.deepcopy(SCHEMA["properties"]["chat"])
    defs = {"fqdn": {"type": "string", "pattern": r"^[a-z0-9.-]+\.[a-z]{2,}$"}}
    v = jsonschema.Draft202012Validator({**chat, "$defs": defs})
    assert not list(v.iter_errors({}))
    assert not list(v.iter_errors({"federation": {"mode": "allowlist", "allowlist": ["partner.de"]}}))
    assert list(v.iter_errors({"federation": {"mode": "allowlist"}}))
    assert list(v.iter_errors({"federation": {"mode": "maybe"}}))
    assert list(v.iter_errors({"call": {"udp_port": 80}}))
    assert chat["properties"]["federation"]["properties"]["mode"]["default"] == "off"
    v = jsonschema.Draft202012Validator({**chat, "$defs": {**defs, **SCHEMA["$defs"]}})
    assert chat["properties"]["access"]["properties"]["user_groups"]["default"] == ["havora-chat-users"]
    assert chat["properties"]["access"]["properties"]["bot_groups"]["default"] == ["havora-chat-bots"]
    # Raumgruppen ab 0.5.0: room- statt havora-room- (havora- ist reserviert)
    assert chat["properties"]["rooms"]["properties"]["group_prefix"]["default"] == "room-"
    assert not list(v.iter_errors({"access": {"user_groups": ["Mitarbeiter", "Chef & Co"], "bot_groups": []}}))
    assert list(v.iter_errors({"access": {"user_groups": []}}))
    assert list(v.iter_errors({"access": {"user_groups": ["a,b"]}}))
    assert not list(v.iter_errors({"rooms": {"group_prefix": "chat-", "enabled": False}}))
    assert list(v.iter_errors({"rooms": {"group_prefix": "chat raum"}}))


def test_notices():
    texts = {n["path"]: n for n in META["notices"]}
    assert texts["smtp"]["level"] == "info" and texts["website/mode"]["level"] == "warning"


def test_status_without_settings(tmp_path):
    out = subprocess.run([str(MODULE / "bin/status")], capture_output=True, text=True,
                         env=dict(os.environ, HAVORA_HOME=str(tmp_path))).stdout
    assert out.startswith('3 "Chat" - status.env nicht lesbar')


def test_status_services_down(tmp_path):
    (tmp_path / "status.env").write_text(render("status.env.j2"))
    out = subprocess.run([str(MODULE / "bin/status")], capture_output=True, text=True,
                         env=dict(os.environ, HAVORA_HOME=str(tmp_path), HAVORA_CHAT_PROXY_PORT="1",
                                  HAVORA_CHAT_PROXY_TLS="0")).stdout
    names = re.findall(r'^\d "([^"]+)"', out, re.MULTILINE)
    assert names == ["Chat", "Chat-Anmeldung", "Chat im Browser", "Anrufe", "Chat-Föderation", "Chat-Abgleich",
                     "Chat-Bot-Tokens"]


def test_sync_unit_retries_with_backoff_without_start_limit():
    """Abgleich (Timer): Wiederholung mit wachsendem Abstand, ohne Startlimit (freehold-chat#32).

    Bei der Ersteinrichtung startet der Timer den Abgleich, bevor Samba und
    die Anwendung bereit sind; mit Startlimit stand die Unit danach auf
    failed (start-limit-hit), ohne Restart bis zum nächsten Timer-Lauf."""
    lines = [line.strip() for line in (ROOT / "debian" / "havora-chat.havora-chat-sync.service").read_text().splitlines()
             if line.strip() and not line.startswith("#")]
    assert "StartLimitIntervalSec=0" in lines
    assert not [line for line in lines if line.startswith("StartLimitBurst=")]
    for wanted in ("Type=oneshot", "Restart=on-failure", "RestartSec=30s", "RestartSteps=6",
                   "RestartMaxDelaySec=15min"):
        assert wanted in lines, wanted
    timer = (ROOT / "debian" / "havora-chat.havora-chat-sync.timer").read_text()
    assert "OnUnitActiveSec=15min" in timer and "WantedBy=timers.target" in timer
