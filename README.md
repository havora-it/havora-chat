# havora-chat

Repo `freehold-chat` (interner Codename, siehe `freehold-docs/architektur/repos.md`).

Chat und Anrufe von Havora Workspace, Basismodul `chat` für `havora` (ADR 0008). Grundlage sind Matrix Synapse mit dem Matrix Authentication Service (MAS), Element Web und Element Call über LiveKit mit lk-jwt-service, alle unverändert aus `freehold-images` (`havora-chat/synapse`, `mas`, `element-web`, `livekit`, `lk-jwt`, dazu `busybox` nur für Healthchecks). „Matrix“, „Element“ und „LiveKit“ sind Marken ihrer Inhaber; havora-chat ist von keinem davon.

Stand 0.3.1:
- Synapse, MAS, Element Web und lk-jwt-service laufen rootless beim Dienstnutzer `hv-chat`, nur auf `127.0.0.1` hinter havora-proxy. LiveKit ist Edge-Dienst mit `Network=host`; nach außen höchstens UDP 7882 und TCP 7881 (mit `chat.clients` öffentlich).
- **Erreichbarkeit (ADR 0042, ab 0.8.0):** `exposure` statt `hostnames`. `chat.clients` (`matrix`, `chat`, `account`, `call`, LiveKit 7881/tcp und 7882/udp; `needs` `identity.sso`, `turn.turn`) ist `optional`, Standard **intern**: Chat und Anrufe nur im Büro bzw. über VPN, keine Push-Benachrichtigung von außen. Öffentlich mit `havora exposure set chat.clients public`. `chat.federation` (`matrix`) ist `required`, solange `chat.federation.mode` nicht `off` ist: Dann ist `matrix` öffentlich, `chat`, `account` und `call` folgen weiter `chat.clients`. Die Ports trägt havora-core in `30-exposure.nft` ein; `50-chat.nft` bleibt leer. `/_synapse/admin` und `/_synapse/mas` sind immer intern (`import havora-only-internal`, havora-proxy ≥ 0.24.0).
- Matrix-Adressen `@name:<domain>`; Adressen `matrix.<domain>` (Synapse), `chat.<domain>` (Element Web), `account.<domain>` (MAS: Anmeldung, Konto, Geräte), `call.<domain>` (Anrufe), alle mit `domain.hostnames` übersteuerbar. `.well-known/matrix/*` unter der Hauptdomain (havora-proxy ≥ 0.5.0).
- Anmeldung nur per SSO: Element → MAS → Authelia (havora-identity, 2FA Pflicht). Matrix kennt keine Passwörter; Konten entstehen aus dem AD (Nutzername, Anzeigename, Mail), ohne Rückfrage.
- **Zugang nur über AD-Gruppen** (ab 0.2.0): Chatten darf nur, wer in `chat.access.user_groups` ist (Standard `havora-chat-users`, auch verschachtelt); Bots bzw. Dienstkonten in `chat.access.bot_groups` (Standard `havora-chat-bots`) nur per Token. Jedes Matrix-Konto hängt an genau einem AD-Konto; ein neues Konto mit altem Namen bekommt nie die alten Chats. Ein Abgleich alle 15 min sperrt und entsperrt Konten nach dem AD, legt sie vorab an, macht AD-Gruppen `room-*` zu Räumen und pflegt den Firmenraum „Alle“ und den Space der Firma (Abschnitt „Zugang, Lebenszyklus, Räume, Bots“).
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
| OIDC-Client `matrix` bei Authelia (vertraulich, PKCE, 2FA, nur `chat.access.user_groups`, Scope `havora_ad`) | Konfiguration von havora-identity |
| Abgleich mit dem AD: Einstellungen und Secret des Admin-Clients bei MAS (0600 root) | `/etc/havora/chat-sync.json` |
| Timer des Abgleichs (alle 15 min, erster Lauf 2 min nach `apply`), Ergebnis | `havora-chat-sync.timer`, `/var/lib/havora-chat/sync.json` |
| AD-Gruppen `havora-chat-users`, `havora-chat-bots` (ab 0.11.0 angelegt von havora-identity, `directory` in `module.yaml`, ADR 0052) | Samba AD: `OU=Groups,OU=Havora` bzw. Bots in `OU=Groups,OU=System,OU=Havora`; bestehende Gruppen bleiben, wo sie sind |
| Routen bei havora-proxy | `/etc/havora/proxy.d/chat.caddy`, `/etc/havora/proxy.d/apex/chat.caddy` |
| Firewall: UDP 7882, TCP 7881 über exposure (`30-exposure.nft` von havora-core); das alte Snippet bleibt leer | `/etc/havora/firewall.d/50-chat.nft` |
| Quadlets | `/etc/containers/systemd/users/<UID>/havora-chat-{synapse,mas,element-web,livekit,lk-jwt}.container` |
| Dienste in `havora status`: „Chat“, „Chat-Anmeldung“, „Chat im Browser“, „Anrufe“, „Chat-Föderation“, „Chat-Abgleich“ | `module/bin/status` |
| Befehl `havora-chat` (Föderation schalten, Abgleich, Bot-Tokens) | `/usr/sbin/havora-chat`, man `havora-chat(8)` |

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
- **Sitzungsdauer:** Aktive Sitzungen laufen ohne Höchstdauer. Nach 90 Tagen ohne Aktivität beendet MAS Browser-Sitzungen, Sitzungen von Element und Apps sowie alte `/login`-Sitzungen (`experimental.inactive_session_expiration`, Prüfung alle 15 min; `betrieb/sitzungsdauer.md` in freehold-docs). Danach ist eine neue Anmeldung über Authelia nötig; auf Geräten ohne gesicherte Schlüssel sind ältere verschlüsselte Nachrichten dann nur mit der Schlüsselsicherung lesbar. Abmelden bei Authelia beendet keine Matrix-Sitzung.
- **Element Web:** Homeserver fest (`disable_custom_urls`), keine Gäste, keine Dienste Dritter (Integrationen, Fehlerberichte, Karten, Jitsi leer), Sprache `chat.language`.
- **Element Call:** Synapse nennt LiveKit über den Transports-Endpunkt (MSC4143/MSC4519, `matrix_rtc.transports`), `.well-known/matrix/client` zusätzlich über `org.matrix.msc4143.rtc_foci` für ältere Apps. Dazu Raumübersicht (MSC3266), `state_after` (MSC4222), verzögerte Ereignisse (MSC4140, `max_event_delay_duration: 24h`) und die Raten aus der Anleitung von Element Call. lk-jwt-service prüft das OpenID-Token des Nutzers über die Server-Erkennung der Hauptdomain (`/_matrix/federation/v1/openid/userinfo`, auch ohne Föderation offen) und stellt das LiveKit-Token aus; Räume legt nur er für Nutzer dieses Servers an (`room.auto_create: false` in LiveKit). Die Webhooks von LiveKit gehen an `127.0.0.1:8070/sfu_webhook`.
- **LiveKit:** Signalisierung nur auf `127.0.0.1:7880`, Medien über einen UDP-Port (7882, alle Teilnehmer) und TCP 7881. Keine STUN-Abfrage bei Dritten (`use_external_ip: false`): LiveKit nennt die Adressen seiner Schnittstellen, auf einem VPS die öffentliche. Hinter NAT (Selfhosting mit Portweiterleitung) die öffentliche Adresse in `chat.call.node_ip`. Kein eingebauter TURN-Server (siehe TURN).
- **TURN (ab 0.3.0, mit havora-turn):** Ist havora-turn installiert (Grundausstattung, `Recommends`), bekommen Synapse und LiveKit coturn unter `turn.<domain>` mit zeitlich begrenzten Zugangsdaten aus dem gemeinsamen Secret `turn_secret`: Synapse `turn_uris` (UDP und TCP 3478, TLS über 443 bzw. 5349 bei `turn.tls_443: false`), `turn_shared_secret`, `turn_user_lifetime` aus `turn.credential_lifetime` (Standard 24h), keine Gäste; LiveKit `rtc.turn_servers` mit `secret` und `ttl` (LiveKit ≥ 1.9 erzeugt daraus je Teilnehmer `<Ablauf>:<Teilnehmer>` mit HMAC-SHA1, höchstens 24h). Damit erreicht Element Call auch Teilnehmer, bei denen nur 443 offen ist.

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
  access:
    user_groups: [havora-chat-users]   # wer chatten darf (AD-Gruppen, auch verschachtelt)
    bot_groups: [havora-chat-bots]     # Bots und Dienstkonten, nur per Token
  rooms:
    enabled: true
    group_prefix: room-          # AD-Gruppen mit diesem Präfix werden Räume (bis 0.4.0: havora-room-)
    encrypted: true              # neue Räume Ende-zu-Ende-verschlüsselt (auch „Alle“)
    everyone: {enabled: true, name: Alle}   # Firmenraum für alle mit Chat-Zugang (ab 0.13.0)
    space: {enabled: true}       # Space der Firma, Name customer.name bzw. space.name (ab 0.13.0)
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

- **Föderation `off`:** Synapse bietet die Server-zu-Server-API nicht an (nur `openid`), `federation_domain_whitelist: []`, und havora-proxy weist `/_matrix/federation/*` und `/_matrix/key/*` mit 403 ab (außer `openid/userinfo`). **`allowlist`:** nur mit den genannten Servern. **`open`:** offen, mit `limit_remote_rooms`; mehr Speicher (Grenzen steigen) und Platz, Inhalte fremder Server landen auf dem Server (Hinweis in validate; ab 0.10.0 außerdem öffnender Schalter `opening_switches`: WARN in der Prüfung Schutzfunktionen von `havora status` und dauerhafter Hinweis in Status und Anmeldemeldung, havora-core ≥ 0.145.0). Schlüssel fremder Server holt Synapse immer direkt (`trusted_key_servers: []`, nicht matrix.org).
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

## Zugang, Lebenszyklus, Räume, Bots

Entscheidungen Thorsten 2026-10-31. Das AD ist die einzige Quelle; nicht jedes AD-Konto ist ein echter Mitarbeiter.

**Zugang in zwei Stufen:**
1. **Authelia** (havora-identity ≥ 0.9.0, `allowed_groups` im Modulvertrag, havora-core ≥ 0.13.0): Der Client `matrix` hat eine eigene Policy mit `deny` als Standard und 2FA nur für Mitglieder von `chat.access.user_groups`. Gruppen werden verschachtelt aufgelöst (LDAP_MATCHING_RULE_IN_CHAIN). Andere bekommen `access_denied`, MAS sieht sie nie.
2. **MAS**: Die Vorlage des Localparts liefert nur für Mitglieder dieser Gruppen (Claim `groups`) einen Namen, sonst legt MAS kein Konto an.

**Bindung an genau ein AD-Konto:** Authelias `sub` hängt am Nutzernamen; ein gelöschtes und gleichnamig neu angelegtes AD-Konto bekäme dasselbe `sub` und damit die alten Chats. Das Subject der Verknüpfung in MAS ist deshalb `<nutzername>:<whenCreated>` (`claims_imports.subject`, Claim `havora_ad_created` aus dem Scope `havora_ad` von havora-identity). `whenCreated` ist systemOnly und bleibt bei einer Umbenennung gleich. `objectGUID` wäre die erste Wahl, Authelia 4.39 liefert ihn aber nicht brauchbar (binär; zusätzliche LDAP-Attribute kennen nur Text, Zahl, Wahrheitswert). Fehlt der Claim, ist das Subject leer und die Anmeldung scheitert (nie Rückfall auf den Namen allein). Verknüpfungen aus 0.1.0 (Subject = `sub` von Authelia) stellt der Abgleich um.

**Gleichnamige Konten:** Wird ein AD-Konto gelöscht, sperrt der Abgleich das Matrix-Konto. Ein neues AD-Konto mit dem alten Namen bekommt ein anderes Subject; `@name` ist aber belegt. Die Anmeldung endet bei MAS mit „User exists“ (`on_conflict: fail`), der Abgleich legt kein Konto an, und `havora status` warnt („Chat-Abgleich“, Name belegt). Der Admin entscheidet (offen, siehe unten): anderer AD-Name oder Lösung für das alte Konto.

**Abgleich** (`module/bin/ad-sync`, `havora-chat-sync.timer` alle 15 min, sofort mit `havora-chat sync`, Probelauf `--dry-run`; als root): liest das AD über `havora-samba-exec` (ldbsearch, `memberOf` verschachtelt), MAS über seine Admin-API (eigener Listener `127.0.0.1:8087`, Client `01K8HAVRA0CHAT0SYNC0000000` mit `client_credentials`, `policy.data.admin_clients`), Synapse über `127.0.0.1:8008`. Protokoll im Journal (`journalctl -u havora-chat-sync`), Ergebnis in `/var/lib/havora-chat/sync.json`. Ein gescheiterter Lauf (z. B. MAS startet gerade neu) wiederholt sich nach einer Minute (höchstens 10-mal je Stunde).
- **Sperren:** AD-Konto deaktiviert, abgelaufen, gelöscht bzw. neu angelegt, oder nicht mehr in den Gruppen: MAS `lock` (umkehrbar, Räume und Verlauf bleiben; `deactivate` ließe den Nutzer alle Räume verlassen und ist nur über `reactivate` zurückzuholen) und alle Sitzungen beenden (Apps, Element, Anmeldung bei MAS, Tokens). Ein `lock` allein ließe die Sitzungen nach dem Entsperren wieder gelten.
- **Entsperren:** wieder aktiv bzw. wieder in der Gruppe; nur Konten, die der Abgleich selbst gesperrt hat (eine Sperre durch den Admin in MAS bleibt). Danach meldet sich der Nutzer neu an.
- **Vorab anlegen:** Mitglieder ohne Matrix-Konto bekommen es sofort (Name, Anzeigename, Mail aus dem AD, Verknüpfung mit dem Subject). Kollegen finden sie, Räume aus AD-Gruppen nehmen sie auf, und die erste Anmeldung landet im selben Konto.
- **Anzeigename und Mail** (ab 0.3.1): MAS übernimmt sie nur beim Anlegen. Der Abgleich zieht Änderungen im AD nach (`displayName`, sonst der Nutzername; `mail`): den Anzeigenamen im Profil von Synapse (Client-API mit dem Systemkonto als Admin, auch in den Räumen), die Mail in MAS (Admin-API, MAS gibt sie an Synapse weiter). Nur wenn sie abweichen, mit Eintrag im Journal; fehlt `mail` im AD, wird die Adresse in Matrix entfernt. Gesperrte Konten bleiben, wie sie sind.
- **Nutzer aus der Antwortdatei** (ab 0.3.1, seit 0.11.0 über havora-identity): Wer unter `users` steht, kommt einmalig in die erste Gruppe aus `chat.access.user_groups` (Standard `havora-chat-users`), sobald es sein AD-Konto gibt (`initial_members: all_users` in `module.yaml`, ADR 0052). Nur hinzufügen, nie entfernen: havora-identity merkt sich je Gruppe und AD-Konto (Name und `whenCreated`), dass es aufgenommen wurde. Nimmt ein Admin den Nutzer im AD heraus, bleibt er draußen; ein gelöschtes und gleichnamig neu angelegtes Konto gilt als neu. Bestehende Gruppen (vor 0.11.0 vom Abgleich angelegt) übernimmt havora-identity mit ihrem Stand, ohne jemanden aufzunehmen.
- **Schutz:** Liefert das AD keine Konten oder fehlt eine Gruppe aus `chat.access`, sperrt der Abgleich niemanden. Fehlende Gruppen legt er seit 0.11.0 nicht mehr selbst an, sondern havora-identity (Warnung im Protokoll, `havora status`: Verzeichnis). Ungültige Matrix-Namen (Umlaute, nur Ziffern) überspringt er mit Warnung.

**Systemkonto** `@havora-system`: in MAS für SSO-Namen gesperrt, Admin für die Admin-API von Synapse; der Abgleich holt sich je Lauf ein Token (30 min) für Räume und Anzeigenamen und widerruft es am Ende.

**Räume aus AD-Gruppen** (`chat.rooms`): Jede Gruppe `room-…` wird ein Raum des Systemkontos. Name aus der Beschreibung der Gruppe (sonst der Name ohne Präfix), Kennzeichen `org.havora.ad_group` mit der objectGUID der Gruppe (Umbenennen der Gruppe behält den Raum). Privat, nur auf Einladung, verschlüsselt (`chat.rooms.encrypted`), Verlauf für Mitglieder; Einladen, Entfernen und Raumeinstellungen nur mit Stufe 100 (Systemkonto), Anrufe für alle. Mitglieder der Gruppe (auch verschachtelt) mit Matrix-Konto kommen direkt hinein (Admin-API `join`, keine Einladung); wer die Gruppe verlässt, wird entfernt. Wer selbst geht, wird nicht wieder hineingezogen. Gesperrte Konten bleiben Mitglied. Eine gelöschte Gruppe lässt den Raum unverändert (Warnung im Protokoll).

**Firmenraum „Alle“** (`chat.rooms.everyone`, ab 0.13.0, standardmäßig an): ein Raum wie die aus AD-Gruppen (privat, verschlüsselt nach `chat.rooms.encrypted`, Einstellungen nur Systemkonto, Anrufe für alle), Kennzeichen `org.havora.ad_group` mit `guid: havora:everyone`. Mitglieder sind alle Mitglieder von `chat.access.user_groups` (auch verschachtelt) mit Matrix-Konto, Bots nicht. Wer neu Chat-Zugang bekommt, kommt beim nächsten Abgleich hinein; wer aus den Gruppen fällt, wird entfernt (deaktivierte Konten bleiben wie in anderen Räumen Mitglied, sind aber gesperrt). Wer selbst geht, bleibt draußen. Fehlt eine Gruppe aus `chat.access.user_groups`, wird der Raum in diesem Lauf nicht abgeglichen (Warnung), damit niemand hinausfliegt. Der Name kommt aus `chat.rooms.everyone.name` (Vorgabe „Alle“) und wird beim Ändern nachgezogen.

*Entscheidung:* direkt im Abgleich über die Mitglieder von `chat.access.user_groups`, keine automatisch angelegte AD-Gruppe `room-alle`. Eine solche Gruppe bräuchte neue Mechanik in havora-identity (Gruppe als Mitglied einer Gruppe, `directory` kennt nur Startmitglieder `all_users`/`none`), könnte im AD auseinanderlaufen (jemand nimmt `havora-chat-users` heraus, und „Alle“ ist nicht mehr alle) und wäre eine zweite Quelle für dieselbe Aussage. So bleibt `chat.access.user_groups` die einzige Quelle; der Raum ist nur eine weitere Gruppe im vorhandenen Abgleich.

**Abschalten** (`chat.rooms.everyone.enabled: false`): Der Raum wird nicht gelöscht. Er bleibt mit Verlauf und Mitgliedern, wird aber nicht mehr abgeglichen (niemand kommt dazu, niemand wird entfernt) und aus dem Space gelöst. Wieder einschalten nimmt denselben Raum. `chat.rooms.enabled: false` schaltet alle verwalteten Räume ab (AD-Gruppen, „Alle“, Space), ebenfalls ohne zu löschen.

**Space der Firma** (`chat.rooms.space`, ab 0.13.0, standardmäßig an): ein Matrix-Space (`m.space`) des Systemkontos, nicht verschlüsselt (enthält keine Nachrichten), Name aus `chat.rooms.space.name`, sonst `customer.name` (wie MAS und Authelia). Alle verwalteten Räume (Firmenraum und Räume aus AD-Gruppen) hängen als `m.space.child` mit `via: [<domain.primary>]` und `suggested: true` darin, „Alle“ zuerst (`order: "0"`). Mitglieder wie „Alle“: alle mit Chat-Zugang. Räume, die nicht mehr verwaltet werden (AD-Gruppe gelöscht, „Alle“ abgeschaltet), löst der Abgleich aus dem Space; die Räume selbst bleiben. Nachrichten, Kinder und Einstellungen nur Stufe 100 (Systemkonto). Abschalten (`chat.rooms.space.enabled: false`) lässt den Space stehen, wie er ist. In Element erscheint er links in der Leiste; neue Nutzer sehen so sofort alle Räume der Firma.

**Bestand:** Bestehende Server bekommen „Alle“ und den Space mit dem Update automatisch (Vorgabe im Modul), beim ersten Abgleich nach `havora apply`.

**Präfix `room-` statt `havora-room-`** (ab 0.5.0, Entscheidung Thorsten 2026-11-02): `havora-` ist für Havoras technische Namen reserviert, SAMADCON legt solche Gruppen nicht mehr an. Bestehende Gruppen `havora-room-…` bleiben Räume: Der Abgleich liest das alte Präfix zusätzlich zum eingestellten und warnt je Gruppe im Journal (`WARNUNG AD-Gruppe havora-room-x: altes Präfix …`). Umbenennen (`samba-tool group rename havora-room-x --samaccountname=room-x --force-new-cn=room-x` bzw. RSAT) behält den Raum samt Verlauf, denn er hängt an der objectGUID der Gruppe. Bewusst keine automatische Umbenennung: Die Gruppen gehören dem Kunden (Skripte, Dokumentation, Rechte können den Namen nennen), und Lesen ist gefahrlos und jederzeit umkehrbar. Wer `group_prefix: havora-room-` in der Antwortdatei setzt, bekommt nur dieses Präfix, ohne Warnung.

**Bots und Dienstkonten** (`chat.access.bot_groups`): AD-Konto in `havora-chat-bots`, Matrix-Konto legt der Abgleich an. Anmeldung nie per SSO (Authelia lässt sie nicht zum Client), sondern mit einem Token: `havora-chat bot token <name> [--days N] [--label TEXT]` legt eine persönliche Sitzung in MAS an (Scope Client-API und eigenes Gerät, Admin-API von MAS, kein interaktiver Schritt) und zeigt das Token einmal an; `bot list`, `bot revoke`. Laufzeit ab 0.3.1 standardmäßig 365 Tage, `--days 0` unbegrenzt. Sperrt der Abgleich den Bot, verfallen seine Tokens.

**Bots der Module** (ab 0.3.1, `chat_bot` in module.yaml, havora-core ≥ 0.14.0): Braucht ein Havora-Modul selbst ein Chat-Konto (z. B. Benachrichtigungen), trägt es `chat_bot: {display_name: …, restart: [...]}` in seine `module.yaml` ein; kein Handgriff nötig. Der Abgleich
- legt `@havora-bot-<modul>` an (nur in MAS, kein AD-Konto, kein Admin; Präfix `havora-bot-` in MAS für SSO gesperrt, AD-Konten mit diesem Präfix bekommen kein Chat-Konto) und hält den Anzeigenamen aktuell;
- legt ein Token mit 90 Tagen Laufzeit und eigenem Gerät an und schreibt es als JSON (`user_id`, `device_id`, `access_token`, `homeserver`, `expires_at`, `created_at`) nach `/srv/hv/<modul>/chat-bot/token.json` (Verzeichnis 0700, Datei 0600, Dienstnutzer des Moduls; atomar ersetzt, Symlinks werden nicht verfolgt);
- erneuert es nach 60 Tagen (neues Gerät), startet die Units aus `restart` beim Dienstnutzer neu (`systemctl --user try-restart`) und lässt das vorige Token bis zu seinem Ablauf gelten; ältere widerruft er. Fehlt die Datei oder passt sie nicht mehr, gibt es sofort ein neues Token, das alte wird widerrufen;
- sperrt das Konto und widerruft die Tokens, wenn kein aktives Modul den Bot mehr anfordert; wieder an: entsperrt, neues Token.

Das Modul liest das Token zur Laufzeit (Verzeichnis einbinden, nicht die Datei; README von havora-core, „Chat-Bots der Module“). Fehler (z. B. Home des Moduls fehlt) halten den übrigen Abgleich nicht auf und erscheinen in `havora status`.

**Ablauf der Tokens:** Der Abgleich führt alle aktiven Tokens der Bots aus `chat.access.bot_groups` und das aktuelle Token jedes Modul-Bots mit Ablaufdatum in `/var/lib/havora-chat/sync.json`. Dienst „Chat-Bot-Tokens“ in `havora status`: WARN 30 Tage vor dem Ablauf eines Tokens (bei Modul-Bots heißt das: Erneuerung gescheitert) und bei Fehlern mit Bots der Module. Geprüft und verworfen: Kompatibilitäts-Token per `mas-cli manage issue-compatibility-token` (braucht `podman exec` in den Container, kein Ablauf, keine Bezeichnung) und Passwort-Anmeldung (Matrix ohne Passwörter).

## Branding und Sprache der Mails

Übersicht und Rechtslage: `architektur/branding.md` in freehold-docs. Name in Element Web (`chat.brand`, Vorgabe „Chat“), Name in MAS (`branding.service_name` = `customer.name`) und `app_name` der Mails von Synapse gelten immer.

- **Element Web** (mit `havora-branding`): Logo auf der Anmeldeseite, Hintergrund Nacht, Link des Logos auf `chat.<domain>` statt element.io, unter der Anmeldung „Basiert auf Element“ (Link zum Quellcode) und „Betrieben mit Matrix“ statt der Links von Element (Blog, Mastodon, GitHub). Zwei Themes „Havora hell“ und „Havora dunkel“; die Systemeinstellung des Geräts (Vorgabe) wählt sie über `havora_system_themes`, umschaltbar unter Einstellungen › Erscheinungsbild. Das kann nur das eigene Image `havora-chat/element-web` (freehold-images, Patch `0001-system-theme-mapping`); mit dem Upstream-Image nimmt die Systemeinstellung die eingebauten Themes Hell und Dunkel. `havora apply` rendert `element.json` und `element-branding.json`; die Quadlet-Unit nimmt beim Start die zweite, wenn `/usr/share/havora/branding/web/` vorhanden ist.
- **Mails von Synapse:** `bin/synapse-templates` (ExecStartPre) stellt `templates.custom_template_directory` zusammen. Sprache aus `customer.locale` (wie Authelia): `de_*` deutsche Vorlagen (`module/vorlagen/synapse/de`, aus Synapse 1.164) und deutsche Betreffzeilen (`email.subjects`), sonst englisch. Mit havora-branding Havora-Logo statt des Matrix-Logos, das Synapse sonst von matrix.org nachlädt; ohne havora-branding bei Deutsch kein Logo. Im Fuß „Chat – betrieben mit Matrix“. Nach einem Minor-Update von Synapse prüfen, ob sich die Originale geändert haben.
- Bilder kommen über havora-proxy (`https://chat.<domain>/_havora/branding/`, ab havora-proxy 0.7.0). Wird havora-branding später installiert, wirkt es nach dem nächsten Neustart der Container.
- Nicht geändert: Favicon und Seitentitel-Symbol von Element Web (nur über Dateien im Image), Anmeldeseiten von MAS (nur über eigene Templates), Element Call. Desktop- und Mobil-Apps bleiben unverändert.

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
- Föderation `off`: `/_matrix/federation/*`, `/_matrix/key/*` 403, `.well-known/matrix/server` von außen 403, `openid/userinfo` erreichbar, `/_synapse/admin` und `/_synapse/mas` 403; Synapse verweigert auch ausgehend. `havora-chat federation open`: von außen erreichbar; `allowlist partner.example`: partner.example versucht, fremd.example verweigert; `allow`/`deny`, ungültiger Name abgewiesen (Antwortdatei unverändert); zurück auf `off`: wieder zu; nach dem Neustart weiter `off`.
- Element Call: `rtc/transports` nennt `call.<domain>`, lk-jwt-service stellt das LiveKit-Token aus (falsches OpenID-Token 401), LiveKit nimmt es an (`rtc/validate`); TCP 7881 von außen offen.
- nmap von außen (IPv4 und IPv6, alle TCP-Ports): offen nur 443 und 7881 (die Antwortdatei des E2E setzt `chat.clients: public`; Port 80 ist ab havora-proxy 0.24.0 zu). Keine CrowdSec-Sperre für den Nutzer.
- Neustart: Entsperren über Tang, alle Container healthy, Status grün, `apply -n` leer, Anmeldung, Chat und Anruf-Token wieder.

**VM-Test 0.2.0** (VM 9291, 2026-10-31, Lauf 4) ✅ 108 Prüfungen, 1 Fehler im Testablauf (Token von e2e-bert vor der Vorprüfung abgelaufen, MAS-Tokens gelten 5 min; danach korrigiert, in Lauf 3 bestanden). Geprüft:
- Nicht-Mitglied abgewiesen (access_denied), auch e2e-bert vor der Aufnahme; MAS leer.
- Mitglied direkt bzw. verschachtelt über e2e-team: Konto über die Vorlage von MAS, Subject `name:whenCreated`.
- Konto vorab angelegt, SSO landet darin.
- Raum aus `room-projekt`: anlegen, hinzufügen, entfernen, wieder hinzufügen.
- Altbestand `havora-room-alt`: weiter abgeglichen mit Warnung; nach dem Umbenennen in `room-alt` derselbe Raum ohne Warnung.
- Ab 0.13.0 (`run-e2e.sh`, Abschnitt „Firmenraum „Alle“ und Firmen-Space“): e2e-anna und e2e-carl in „Alle“ (verschlüsselt), Space „E2E Chat“ mit „Alle“, „Projekt Alpha“ und „Altbestand“; e2e-dora bekommt Chat-Zugang (in „Alle“) und verliert ihn (entfernt); `room-projekt` gelöscht: aus dem Space gelöst, Raum bleibt.
- Bot-Token: Anmeldung, Nachricht; deaktiviert, dann ungültig.
- Deaktivieren bzw. Gruppe verlassen: gesperrt, Sitzungen weg, Token ungültig. Aktivieren: entsperrt, SSO.
- Löschen und gleichnamig neu anlegen:
  - altes Konto bleibt gesperrt, kein neues Konto;
  - WARN in `havora status`;
  - Anmeldung scheitert an MAS;
  - der zweite Faktor des alten Kontos ist zurückgesetzt (havora-identity mfa-guard).
- pgvector (Test-Modul vectortest).
- Föderation, Element Call, nmap, Neustart: Status grün, Abgleich und Raum weiter vorhanden.

**VM-Test 0.3.1** (VM 9291, 2026-10-31, Lauf 3) ✅ 133 Prüfungen, 0 Fehler (havora-core 0.14.0 aus dem Branch). Neu geprüft:
- Anzeigename und Mail im AD geändert (`samba-tool user rename`): Synapse-Profil, Mail in MAS und Threepid in Synapse nachgezogen, nächster Abgleich ändert nichts, nach dem Neustart unverändert.
- Hand-Tokens: Standard 365 Tage, `--days 0` unbegrenzt, `--days 20` → WARN „Chat-Bot-Tokens“, nach `revoke` wieder OK.
- Modul-Bot (Test-Modul `bottest`): Konto ohne AD, `token.json` 0600/0700 bei `hv-bottest`, Anmeldung und Nachricht; Erneuerung mit simulierter Zeit (+61 Tage, `HAVORA_CHAT_SYNC_NOW`): neue Datei, neues und voriges Token gültig; nach dem Neustart gültig.
- Nutzer aus der Antwortdatei (`admin.test`): aufgenommen, vorab angelegt; vom Admin herausgenommen → gesperrt und nicht wieder aufgenommen.
- Lauf 1 und 2 fanden je einen Wettlauf beim ersten Abgleich nach `apply` (MAS bzw. Synapse starteten gerade neu): behoben mit Wiederholung nach einer Minute (Dienst) bzw. bis zu drei Versuchen für Modul-Bots.

**Speicher** (MemoryCurrent der Units; Server gesamt inkl. ARC):

| Zeitpunkt | Synapse | MAS | Element Web | LiveKit | lk-jwt | PostgreSQL | Server belegt | ARC |
|---|---|---|---|---|---|---|---|---|
| nach dem Start | 160 MiB | 53 MiB | 10 MiB | 35 MiB | 29 MiB | 135 MiB | 5394 MiB | 2887 MiB |
| nach Anmeldung und Chat | 135 MiB | 61 MiB | 10 MiB | 60 MiB | 32 MiB | 135 MiB | 5670 MiB | 2958 MiB |
| nach Neustart, Anmeldung, Chat | 170 MiB | 92 MiB | 10 MiB | 61 MiB | 36 MiB | 134 MiB | 3317 MiB | 702 MiB |

Chat und Datenbank zusammen etwa 0,4–0,5 GB bei zwei Nutzern; mit Föderation `open` und großen Räumen deutlich mehr (Messung offen, ADR 0008).

## Offen

- **lk-jwt-service als Application Service** (MSC4195/MSC4502/MSC4512): prüft die Raummitgliedschaft und übernimmt verzögerte Abmeldungen; braucht experimentelle Schalter in Synapse. Bis dahin der eigenständige Modus: Jeder Nutzer dieses Servers bekommt ein Token für einen beliebigen Raumnamen.
- **Gleichnamige Konten:** Der Name bleibt beim alten Konto, die Anmeldung des neuen scheitert mit Hinweis in `havora status`. Lösung offen: Localpart mit Zusatz (z. B. `@name-2`), Namen nach Löschen des alten Kontos freigeben (Matrix gibt Namen nie frei) oder Hinweis lassen.
- Bots der Module: Noch kein Modul fordert einen an; erster Nutzer offen (z. B. Benachrichtigungen von havora-cloud oder havora-antivirus).
- **2FA bei Authelia** hängt am Nutzernamen; havora-identity ≥ 0.9.0 setzt TOTP und WebAuthn eines gelöschten bzw. gleichnamig neu angelegten Kontos zurück (`mfa-guard`, alle 5 min; im E2E geprüft).
- `synapse_auto_compressor` als Timer und Aufräumen alter Medien (ADR 0008), Messung mit `mode: open` (M4).
- Element X und Element Call mit echtem Anruf zwischen zwei Geräten nicht geprüft (im E2E nur Token und Erreichbarkeit).
- **LiveKit nach Neustart einmal hängen geblieben** (E2E-Lauf 6 von 7): Unit `activating`, Container aber `healthy` (Benachrichtigung von `Notify=healthy` offenbar verloren); in vier weiteren Neustarts nicht wieder aufgetreten. Beobachten; ggf. Fehlerbericht an Podman (5.4).

Lizenz: AGPL-3.0-or-later.

## Dashboard

Ab 0.7.0 meldet das Modul Kacheln für das Dashboard unter `start.<domain>/portal/` an (`portal` in `module.yaml`, Modulvertrag aus havora-core 0.67.0, Darstellung havora-proxy 0.17.0): Chat (Dienste), Chat-Konto (Mein Konto, account.<domain>), Element (Apps). Gäste sehen keine Kacheln.

## Zielgruppe und bestimmungsgemäße Verwendung

Havora Workspace ist eine Software für Unternehmen, Selbstständige und Organisationen (Unternehmer im Sinne von § 14 BGB). Sie ist dafür bestimmt, von fachkundigem Personal oder einem IT-Dienstleister auf einem eigenen Server installiert und betrieben zu werden, und ausschließlich für berufliche Zwecke gedacht. Ein Angebot an Verbraucher besteht nicht.

Der Quellcode in diesem Repository wird unentgeltlich unter der AGPL-3.0-or-later veröffentlicht, ohne Gewährleistung im Rahmen dieser Lizenz. Wer die Software aus diesem Repository selbst installiert und betreibt, tut das in eigener Verantwortung; Support, Updates und Betrieb sind nur Gegenstand eines gesonderten Vertrags mit Spille IT Solutions oder einem anderen Dienstleister.

Eine Haftung ist ausgeschlossen, soweit dies gesetzlich zulässig ist; die zwingende gesetzliche Haftung, insbesondere nach dem Produkthaftungsgesetz, bleibt unberührt.

### Sicherheitsregeln

Der Betrieb setzt voraus, dass der Betreiber diese Regeln einhält:

- Betrieb nur mit eingerichteter und regelmäßig geprüfter Datensicherung.
- Automatische Updates und Snapshots nicht abschalten.
- Dienste nur bewusst nach außen freigeben.

Einzelheiten stehen im Handbuch für Administratoren unter „Sicherheitskonzept“ (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

### Sicherheitslücken melden

Vermutete Sicherheitslücken bitte vertraulich an security@havora-it.de melden, nicht als öffentliches Ticket. Ablauf und unterstützte Versionen stehen in [SECURITY.md](SECURITY.md).

### Intended use

Havora Workspace is intended for businesses, self-employed professionals and organisations, for professional use only, installed and operated by qualified staff or an IT service provider. It is not offered to consumers. The source code is published free of charge under AGPL-3.0-or-later without warranty as set out in that licence; self-installation from this repository is at your own responsibility. Liability is excluded to the extent permitted by law; mandatory statutory liability, in particular under product liability law, remains unaffected.

Security rules for operators: run the server only with a configured and regularly tested backup; do not disable automatic updates and snapshots; expose services to the internet only deliberately. Details: administrator handbook, “Security concept” (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

Please report suspected vulnerabilities privately to security@havora-it.de, not as a public issue; see [SECURITY.md](SECURITY.md).
