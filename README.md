# havora-chat

Repo `freehold-chat` (interner Codename, siehe `freehold-docs/architektur/repos.md`).

Chat und Anrufe von Havora Workspace, Basismodul `chat` für `havora` (ADR 0008). Grundlage sind Matrix Synapse mit dem Matrix Authentication Service (MAS), Element Web und Element Call über LiveKit mit lk-jwt-service, alle unverändert aus `freehold-images` (`havora-chat/synapse`, `mas`, `element-web`, `livekit`, `lk-jwt`, dazu `busybox` nur für Healthchecks). „Matrix“, „Element“ und „LiveKit“ sind Marken ihrer Inhaber; havora-chat ist von keinem davon.

Stand 0.1.0:
- Synapse, MAS, Element Web und lk-jwt-service laufen rootless beim Dienstnutzer `hv-chat`, nur auf `127.0.0.1` hinter havora-proxy. LiveKit ist Edge-Dienst mit `Network=host`; öffentlich sind nur UDP 7882 und TCP 7881.
- Matrix-Adressen `@name:<domain>`; Adressen `matrix.<domain>` (Synapse), `chat.<domain>` (Element Web), `account.<domain>` (MAS: Anmeldung, Konto, Geräte), `call.<domain>` (Anrufe), alle mit `domain.hostnames` übersteuerbar. `.well-known/matrix/*` unter der Hauptdomain (havora-proxy ≥ 0.5.0).
- Anmeldung nur per SSO: Element → MAS → Authelia (havora-identity, 2FA Pflicht). Matrix kennt keine Passwörter; Konten entstehen bei der ersten Anmeldung aus dem AD (Nutzername, Anzeigename, Mail), ohne Rückfrage.
- Datenbanken `synapse` und `mas` im gemeinsamen PostgreSQL von havora-db (module.yaml `databases`, havora-core ≥ 0.12.1).
- Föderation nach `chat.federation.mode`, Standard `off`.

## Was `havora apply` einrichtet

| Was | Wo |
|---|---|
| Home von `hv-chat`: Konfiguration (Synapse, MAS, Element, LiveKit, lk-jwt), Podman-Speicher | `<pool>/hv/chat` → `/srv/hv/chat` |
| Signaturschlüssel des Servers (Föderationsidentität, beim ersten Start erzeugt) | `<pool>/hv/chat/data` → `/srv/hv/chat/data` |
| Medien (Bilder, Dateien, Sprachnachrichten) | `<pool>/hv/chat/media` (recordsize 1M) |
| Konfiguration mit Secrets (0600 `hv-chat`) | `synapse.yaml`, `mas.yaml`, `livekit.yaml`, `lk-jwt.env` |
| Konfiguration ohne Secrets | `synapse-log.yaml`, `element.json`, `status.env` |
| Datenbanken `synapse`, `mas` mit Rollen und Passwörtern `db_synapse`, `db_mas` | havora-db |
| OIDC-Client `matrix` bei Authelia (vertraulich, PKCE, 2FA) | Konfiguration von havora-identity |
| Routen bei havora-proxy | `/etc/havora/proxy.d/chat.caddy`, `/etc/havora/proxy.d/apex/chat.caddy` |
| Firewall: UDP 7882, TCP 7881 öffentlich | `/etc/havora/firewall.d/50-chat.nft` |
| Quadlets | `/etc/containers/systemd/users/<UID>/havora-chat-{synapse,mas,element-web,livekit,lk-jwt}.container` |
| Dienste in `havora status`: „Chat“, „Chat-Anmeldung“, „Chat im Browser“, „Anrufe“, „Chat-Föderation“ | `module/bin/status` |
| Befehl `havora-chat` (Föderation schalten) | `/usr/sbin/havora-chat`, man `havora-chat(8)` |

## Aufbau

```
Browser/App ──https──> havora-proxy (Caddy)
   matrix.<domain>  ─> Synapse 127.0.0.1:8008   (/_matrix/client/*/login|logout|refresh ─> MAS)
   account.<domain> ─> MAS 127.0.0.1:8085 ──OIDC──> Authelia (sso.<domain>)
   chat.<domain>    ─> Element Web 127.0.0.1:8088
   call.<domain>    ─> /livekit/jwt ─> lk-jwt-service 127.0.0.1:8070
                       /livekit/sfu ─> LiveKit 127.0.0.1:7880 (Signalisierung)
   <domain>         ─> /.well-known/matrix/{client,server}
Medien der Anrufe ──UDP 7882 / TCP 7881──> LiveKit (Network=host)
Synapse, MAS ──169.254.1.3:5432──> PostgreSQL (havora-db)
```

- **Wege zum Host:** Synapse, MAS und lk-jwt-service erreichen 127.0.0.1 des Hosts über `Network=pasta:--map-host-loopback,169.254.1.3` (PostgreSQL, Synapse ↔ MAS, havora-proxy). MAS ruft Authelia unter `sso.<domain>` auf, lk-jwt-service die Hauptdomain und `matrix.<domain>` (`AddHost=…:169.254.1.3`). Zertifikate: `/etc/ssl/certs/ca-certificates.crt` des Hosts; nach einem Wechsel eigener Wurzeln MAS und lk-jwt-service neu starten.
- **Synapse ↔ MAS:** stabile Integration von Synapse (`matrix_authentication_service`, ab 1.136) mit gemeinsamem Secret `mas_matrix`; Synapse prüft Tokens bei MAS, MAS legt Nutzer über die Admin-API von Synapse an. Die Verwaltungs-Schnittstellen (`/_synapse/admin`, `/_synapse/mas`) sind am Proxy nur intern erreichbar.
- **MAS:** ein vorgelagerter Anbieter (Authelia, Client `matrix`, ULID `01K8HAVRA0CHAT0AVTHEN00000` in der Redirect-URI, nie ändern), `fetch_userinfo` (Authelia gibt Name, Mail und Nutzernamen nur dort heraus), `skip_confirmation`, Nutzername = `preferred_username` (sAMAccountName) in Kleinbuchstaben, Anzeigename und Mail bei jeder Anmeldung aus dem AD (nicht änderbar). Passwörter, Registrierung, Kontolöschung durch Nutzer aus. Element Web und Apps melden sich bei MAS selbst als Client an (dynamische Registrierung).
- **Element Web:** Homeserver fest (`disable_custom_urls`), keine Gäste, keine Dienste Dritter (Integrationen, Fehlerberichte, Karten, Jitsi leer), Sprache `chat.language`.
- **Element Call:** Synapse nennt LiveKit über den Transports-Endpunkt (MSC4143/MSC4519, `matrix_rtc.transports`), `.well-known/matrix/client` zusätzlich über `org.matrix.msc4143.rtc_foci` für ältere Apps. Dazu Raumübersicht (MSC3266), `state_after` (MSC4222), verzögerte Ereignisse (MSC4140, `max_event_delay_duration: 24h`) und die Raten aus der Anleitung von Element Call. lk-jwt-service prüft das OpenID-Token des Nutzers über die Server-Erkennung der Hauptdomain (`/_matrix/federation/v1/openid/userinfo`, auch ohne Föderation offen) und stellt das LiveKit-Token aus; Räume legt nur er für Nutzer dieses Servers an (`room.auto_create: false` in LiveKit). Die Webhooks von LiveKit gehen an `127.0.0.1:8070/sfu_webhook`.
- **LiveKit:** Signalisierung nur auf `127.0.0.1:7880`, Medien über einen UDP-Port (7882, alle Teilnehmer) und TCP 7881. Keine STUN-Abfrage bei Dritten (`use_external_ip: false`): LiveKit nennt die Adressen seiner Schnittstellen, auf einem VPS die öffentliche. Hinter NAT (Selfhosting mit Portweiterleitung) die öffentliche Adresse in `chat.call.node_ip`. Kein eingebauter TURN-Server.

**Container:**
- Images mit Linie im Tag (`synapse:1.164`, `mas:1.28`, `element-web:1.12`, `livekit:1.13`, `lk-jwt:0.9`), `AutoUpdate=registry`. Synapse bringt etwa alle zwei Wochen eine neue Minor-Version; jede ist eine neue Linie und damit eine neue Paketversion (bewusste Freigabe).
- Alle `ReadOnly=true`, `NoNewPrivileges`, `DropCapability=all`, kein `UserNS=keep-id` (kopiert große Images beim ersten Start). Synapse läuft als root im Container (= `hv-chat`), damit ihm die Datasets gehören.
- Healthchecks mit `Notify=healthy`, `HealthOnFailure=kill`, `Restart=on-failure`, `RestartSec=10s`. MAS und lk-jwt-service enthalten nur ihr Programm; ihr Healthcheck ruft `wget` aus einem eingebundenen statischen BusyBox-Image auf (`Mount=type=image`, `havora-chat/busybox:1.37`). `ExecStartPre` zieht es nur, wenn es fehlt: Eine `.image`-Unit zöge es bei jedem Start (Podman 5.4 kennt dort weder `Policy=` noch `--policy`), ein Neustart ohne Registry schlüge fehl. `podman auto-update` erfasst es nicht; neue Versionen kommen mit dem Paket.
- Grenzen: Synapse `MemoryHigh=768M`/`MemoryMax=1G` (bei `open` 1536M/2G), MAS 192M/256M, LiveKit 384M/512M, Element Web und lk-jwt je 48M/64M.

## Antwortdatei

```yaml
domain:
  primary: muster-stb.de
  hostnames: {chat: talk}        # optional: matrix, chat, account, call
chat:
  federation:
    mode: off                    # off (Standard) | allowlist | open
    allowlist: [partner.de]      # nur mit allowlist
    limit_remote_rooms: 1.0      # Komplexitätsgrenze für fremde Räume, 0 = keine
  call:
    udp_port: 7882
    tcp_port: 7881
    # node_ip: 203.0.113.5       # nur hinter NAT
  max_upload_size: 100M
  remote_media_lifetime: 90d
  brand: Chat
  language: de                   # de | en
  log_level: warning
smtp: {...}                      # Relay: Benachrichtigungen über ungelesene Nachrichten
```

Mail (Synapse, MAS) über `smtp()` von havora-core (≥ 0.13.2), Absender „Chat <`smtp.sender`>“: Ist havora-mail aktiv, über das lokale Stalwart (Submission `mail.<domain>:4587` über 127.0.0.1, `AddHost` in beiden Containern, Konto `havora-smtp-chat` mit App-Passwort), sonst direkt über den Abschnitt `smtp`.

- **Föderation `off`:** Synapse bietet die Server-zu-Server-API nicht an (nur `openid`), `federation_domain_whitelist: []`, und havora-proxy weist `/_matrix/federation/*` und `/_matrix/key/*` mit 403 ab (außer `openid/userinfo`). **`allowlist`:** nur mit den genannten Servern. **`open`:** offen, mit `limit_remote_rooms`; mehr Speicher (Grenzen steigen) und Platz, Inhalte fremder Server landen auf dem Server (Hinweis in validate). Schlüssel fremder Server holt Synapse immer direkt (`trusted_key_servers: []`, nicht matrix.org).
- **Schalten ohne Handarbeit** (`havora-chat`, man `havora-chat(8)`): ändert `chat.federation` in der Antwortdatei (einzige Quelle, kein Sonderzustand), prüft mit `havora validate` (sonst bleibt die alte Fassung) und wendet mit `havora apply` an (Rückfrage, `--yes`, `--no-apply`). Bei `off` liefert havora-proxy auch `/.well-known/matrix/server` nur an den Server selbst (lk-jwt-service), von außen 404. Die Firewall ändert sich nicht: Die Föderation läuft über 443.

  ```
  havora-chat federation status                       # Modus, Allowlist, von außen erreichbar?
  havora-chat federation off|open [--yes]
  havora-chat federation allowlist partner.de [--yes] # Modus allowlist, Server dazu
  havora-chat federation allow|deny partner.de [--yes]
  ```
- **Website woanders** (`website.mode: external`): Die fremde Website muss unter `https://<domain>/.well-known/matrix/` ausliefern (validate warnt):
  - `server`: `{"m.server": "matrix.<domain>:443"}`
  - `client`: `{"m.homeserver": {"base_url": "https://matrix.<domain>"}, "org.matrix.msc4143.rtc_foci": [{"type": "livekit", "livekit_service_url": "https://call.<domain>/livekit/jwt"}]}`

  Element Web findet den Server trotzdem (fest eingestellt), ebenso Anrufe (lk-jwt-service fragt havora-proxy auf dem Server selbst); nur Apps, die mit `<domain>` statt `matrix.<domain>` starten, und die Föderation brauchen die Dateien.

## CrowdSec

Für Synapse und MAS gibt es keine Collection im Hub (Stand 2026-10-31, gesucht nach synapse, matrix, element, livekit). Angemeldet wird nur bei Authelia (Erkennung in havora-identity), alle Zugriffe laufen über Caddy (`crowdsecurity/caddy` in havora-proxy). Deshalb keine eigene Erfassung des Journals.

## Bauen und testen

```
tests/run-in-container.sh                            # SUITE=trixie (Standard)
python3 tests/render.py <arbeitsbereich> <ausgabe>   # gegen das echte havora-core, identity, proxy, crowdsec, db
python3 ../freehold-ci/lint/quadlet-lint.py --dryrun module/quadlet
```

**`tests/ci.sh`** (auch in der Forgejo-CI): Lint (shellcheck, pyflakes3, gitleaks), pytest (Modulvertrag, OIDC-Client und Anbieter in MAS, Synapse je Föderationsmodus, MAS ohne Passwörter, Element ohne Dienste Dritter, LiveKit, Routen und `.well-known`, Firewall, Quadlet-Regeln, Schema, Statusprüfung), Paketbau, lintian, Installationstest.

### E2E auf der VM

```
tests/vm/eingabe.sh <arbeitsbereich> <eingabe>   # lokal: Pakete bauen (core, firewall, crowdsec, proxy, identity, antivirus, db, chat)
tests/vm/run-e2e.sh <eingabe> [--keep]           # auf dem Proxmox der Sandbox, VM 9291 (10.91.0.191), 16 GB RAM
```

Aufbau wie havora-cloud (Pebble, Knot, Namespace `extern` mit 192.0.2.7 als öffentlicher Client, Test-SMTP, AD-Nutzer mit TOTP). `tests/vm/chat-e2e.py` meldet sich wie Element Web an (dynamischer Client bei MAS, PKCE, Weiterleitung zu Authelia mit Passwort und TOTP, Rückkehr mit Code, Token), lässt zwei AD-Nutzer in einem Raum chatten, prüft die geschlossene Föderation und Element Call (OpenID-Token, LiveKit-JWT von lk-jwt-service, `rtc/validate` bei LiveKit).

**VM-Test** auf dem Proxmox der Sandbox (VM 9291, bashclub OS aus der testing-ISO, 4 vCPU, 16 GB RAM, 2026-10-31) ✅ 60 Prüfungen, 0 Fehler; Minimalausstattung (core 0.12.1, firewall, crowdsec, identity 0.8.0, proxy 0.5.0, antivirus) plus havora-db 0.1.0 und havora-chat:
- `validate` ohne Warnung zu chat und db, `apply`, Idempotenz; alle Container healthy, read-only, ohne Capabilities; Ports nur auf `127.0.0.1` außer LiveKit 7881/tcp und 7882/udp; Datasets mit recordsize; Rolle `synapse` kommt nicht in die Datenbank `mas`.
- Element Web und `config.json`, `.well-known/matrix/client` unter Hauptdomain und `matrix.`; Login-Typen nur `m.login.sso`/`m.login.token`, MAS ohne Passwortfeld.
- Anmeldung wie Element Web aus dem Namespace `extern` (dynamischer Client, PKCE, Authelia mit Passwort und TOTP, Zustimmung, Rückkehr mit Code) für e2e-anna und e2e-bert; in MAS 2 Nutzer, 2 Verknüpfungen mit Authelia, 0 Passwörter.
- e2e-anna legt einen Raum an und lädt e2e-bert ein, er tritt bei, die Nachricht kommt bei ihm an.
- Föderation `off`: `/_matrix/federation/*`, `/_matrix/key/*` 403, `.well-known/matrix/server` von außen 404, `openid/userinfo` erreichbar, `/_synapse/admin` und `/_synapse/mas` 403; Synapse verweigert auch ausgehend. `havora-chat federation open`: von außen erreichbar; `allowlist partner.example`: partner.example versucht, fremd.example verweigert; `allow`/`deny`, ungültiger Name abgewiesen (Antwortdatei unverändert); zurück auf `off`: wieder zu; nach dem Neustart weiter `off`.
- Element Call: `rtc/transports` nennt `call.<domain>`, lk-jwt-service stellt das LiveKit-Token aus (falsches OpenID-Token 401), LiveKit nimmt es an (`rtc/validate`); TCP 7881 von außen offen.
- nmap von außen (IPv4 und IPv6, alle TCP-Ports): offen nur 80, 443, 7881. Keine CrowdSec-Sperre für den Nutzer.
- Neustart: Entsperren über Tang, alle Container healthy, Status grün, `apply -n` leer, Anmeldung, Chat und Anruf-Token wieder.

**Speicher** (MemoryCurrent der Units; Server gesamt inkl. ARC):

| Zeitpunkt | Synapse | MAS | Element Web | LiveKit | lk-jwt | PostgreSQL | Server belegt | ARC |
|---|---|---|---|---|---|---|---|---|
| nach dem Start | 160 MiB | 53 MiB | 10 MiB | 35 MiB | 29 MiB | 135 MiB | 5394 MiB | 2887 MiB |
| nach Anmeldung und Chat | 135 MiB | 61 MiB | 10 MiB | 60 MiB | 32 MiB | 135 MiB | 5670 MiB | 2958 MiB |
| nach Neustart, Anmeldung, Chat | 170 MiB | 92 MiB | 10 MiB | 61 MiB | 36 MiB | 134 MiB | 3317 MiB | 702 MiB |

Chat und Datenbank zusammen etwa 0,4–0,5 GB bei zwei Nutzern; mit Föderation `open` und großen Räumen deutlich mehr (Messung offen, ADR 0008).

## Offen

- **lk-jwt-service als Application Service** (MSC4195/MSC4502/MSC4512): prüft die Raummitgliedschaft und übernimmt verzögerte Abmeldungen; braucht experimentelle Schalter in Synapse. Bis dahin der eigenständige Modus: Jeder Nutzer dieses Servers bekommt ein Token für einen beliebigen Raumnamen.
- **TURN** für Teilnehmer hinter sehr strengen Firewalls (UDP und TCP 7881 gesperrt): eingebauter TURN von LiveKit auf 443 geht nicht neben Caddy.
- **Wer darf chatten:** derzeit jeder AD-Nutzer, der sich bei Authelia anmelden kann; eine Gruppe als Bedingung (wie `cloud.user_groups`) fehlt.
- **Gleichnamige Konten:** Wird ein AD-Konto gelöscht und unter gleichem Namen neu angelegt, scheitert die Anmeldung (`on_conflict: fail`, neue `sub`); Übernahme des alten Matrix-Kontos ist eine Entscheidung.
- `synapse_auto_compressor` als Timer und Aufräumen alter Medien (ADR 0008), Messung mit `mode: open` (M4).
- Element X und Element Call mit echtem Anruf zwischen zwei Geräten nicht geprüft (im E2E nur Token und Erreichbarkeit).
- **LiveKit nach Neustart einmal hängen geblieben** (E2E-Lauf 6 von 7): Unit `activating`, Container aber `healthy` (Benachrichtigung von `Notify=healthy` offenbar verloren); in vier weiteren Neustarts nicht wieder aufgetreten. Beobachten; ggf. Fehlerbericht an Podman (5.4).

Lizenz: AGPL-3.0-or-later.
