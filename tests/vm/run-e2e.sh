#!/bin/sh
# Befehle für die Gegenseite werden bewusst lokal zusammengesetzt
# shellcheck disable=SC2029,SC2086,SC1111
# E2E havora-chat auf dem Proxmox der Sandbox (als root dort): frische VM
# mit bashclub OS aus der ISO (16 GB RAM), Minimalausstattung (core, host,
# firewall, crowdsec, identity, proxy, antivirus) plus havora-db und
# havora-chat aus <eingabe>, havora apply, Container healthy, Anmeldung per
# SSO mit TOTP wie Element Web (MAS → Authelia), zwei AD-Nutzer chatten,
# Föderation aus, Element Call (LiveKit-JWT, LiveKit erreichbar),
# Speicherverbrauch, nmap von außen, Neustart mit Tang. Danach VM löschen
# (--keep: behalten).
#
# Aufruf: run-e2e.sh <eingabe> [--keep]
# <eingabe>: aus tests/vm/eingabe.sh
# VMID, IP, MAC, PORT: Test-VM und Port des Antwortdatei-Servers
# SKIP_SETUP=1: VM aus einem früheren Lauf (--keep) weiterverwenden, nur
#   die Pakete aus <eingabe> neu installieren (Fehlersuche)
set -u
input=$(cd "$1" && pwd)
keep=${2:-}
vmid=${VMID:-9291}
ip=${IP:-10.91.0.191}
mac=${MAC:-52:54:00:91:01:91}
infra=10.91.0.20
domain=e2e.example.org
failed=0
out=/tmp/e2e-chat-$vmid
: >"$out-messung.txt"
ssh_opts="-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5"
sut() { timeout 900 ssh $ssh_opts "root@$ip" "cd /; $*"; }
infra() { timeout 300 ssh $ssh_opts "debian@$infra" "$@"; }
check() {
	name=$1
	shift
	if "$@" >"$out-check.txt" 2>&1; then
		echo "OK     $name"
		grep '^OK ' "$out-check.txt" | sed 's/^OK /       /'
	else
		echo "FEHLER $name"
		sed 's/^/       /' "$out-check.txt" | tail -15
		failed=$((failed + 1))
	fi
	grep '^MESSUNG ' "$out-check.txt" | sed 's/^MESSUNG //' >>"$out-messung.txt"
}
wait_sut() {
	sleep 15
	for _ in $(seq 60); do sut true 2>/dev/null && return 0; sleep 5; done
	return 1
}
pc() { sut "E2E_DOMAIN=$domain bash /root/e2e/checks.sh $*"; }
# Prüfungen auf dem Server (SQL, Abgleich): tests/vm/chat-checks.sh
cc() { sut "bash /root/e2e/chat-checks.sh $*"; }
ext() { sut "ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py $*"; }
loc() { sut "CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py $*"; }
id_e2e() { sut "python3 /root/identity-e2e.py $*"; }
healthy() {
	sut "havora status --json" | python3 -c '
import json, sys
for c in json.load(sys.stdin)["containers"]:
    if c["service"] == sys.argv[1] and not c["oneshot"]:
        print(c["component"], c["active_state"], c["health"], c["image"])' "$1" >"$out-containers.txt" || return 1
	cat "$out-containers.txt"
	for c in $2; do
		grep -q "^$c active healthy registry.havora-it.de/havora-$1/" "$out-containers.txt" || return 1
	done
	[ "$(wc -l <"$out-containers.txt")" -eq "$(echo $2 | wc -w)" ]
}
status_green() { sut "! /usr/lib/check_mk_agent/local/havora | grep -v 'Havora Backup' | grep -E '^[123] ' | grep -v '$recovery'"; }
# Ausdruck des Wiederherstellungsschlüssels (havora-core >= 0.12.0) macht
# der Test nicht: Diese WARN zählt hier nicht
recovery='"Havora Wiederherstellung"'
memory() {
	sut "for u in synapse mas element-web livekit lk-jwt; do echo MESSUNG Speicher \$u: \$((\$(systemctl --user -M hv-chat@ show -P MemoryCurrent havora-chat-\$u.service 2>/dev/null || echo 0) / 1048576)) MiB; done
		echo MESSUNG Speicher postgres: \$((\$(systemctl --user -M hv-db@ show -P MemoryCurrent havora-db-postgres.service 2>/dev/null || echo 0) / 1048576)) MiB
		echo MESSUNG Speicher $1 gesamt: \$(LC_ALL=C free -m | awk '/^Mem:/ {print \$3 \" MiB belegt, \" \$7 \" MiB verfügbar von \" \$2}')
		echo MESSUNG ARC $1: \$((\$(awk '/^size/ {print \$3}' /proc/spl/kstat/zfs/arcstats) / 1048576)) MiB
		echo MESSUNG Container $1: \$(havora status --json | python3 -c 'import json,sys; print(len(json.load(sys.stdin)[\"containers\"]))')"
}
nmap_extern() {
	sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y nmap >/dev/null
		ip netns exec extern nmap -n -Pn -sS -p- --min-rate 5000 -oG - -S 192.0.2.7 192.0.2.1 >/tmp/nmap4.txt 2>&1
		ip netns exec extern nmap -n -Pn -6 -sS -p- --min-rate 5000 -oG - 2001:db8:e2e::1 >/tmp/nmap6.txt 2>&1
		ip netns exec extern nmap -n -Pn -sU -p 7882,5432,8008,8085,3478,5349 -oG - 192.0.2.1 >/tmp/nmapu.txt 2>&1
		rc=0
		for f in 4 6; do
			open=\$(grep -o '[0-9]*/open/tcp' /tmp/nmap\$f.txt | cut -d/ -f1 | sort -n | xargs)
			echo \"MESSUNG nmap IPv\$f TCP offen: \$open\"
			# Port 80 zu ab havora-proxy 0.24.0 (ADR 0042), 7881 mit chat.clients public
			[ \"\$open\" = '443 7881' ] || rc=1
		done
		udp=\$(grep -o '[0-9]*/open[|a-z]*/udp' /tmp/nmapu.txt | xargs)
		echo \"MESSUNG nmap IPv4 UDP (Auswahl) offen bzw. ohne Antwort: \$udp\"
		# Nur 7882 ohne Ablehnung (ICMP unreachable), alle anderen geschlossen bzw. gefiltert
		echo \"\$udp\" | grep -q '7882/open' || rc=1
		exit \$rc"
}

if [ "${SKIP_SETUP:-}" = 1 ]; then
	echo "== VM $vmid ($ip) aus einem früheren Lauf"
	scp $ssh_opts -q -r "$input"/* "root@$ip:/root/e2e/"
	sut "cp /root/e2e/chat-e2e.py /root/"
	check "Pakete installieren" sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y --reinstall /root/e2e/*.deb"
else
	echo "== VM $vmid ($ip) mit bashclub OS aus der ISO"
	PORT=${PORT:-8191} sh "$input/bashclub-os-sut.sh" "$vmid" "$ip" "$mac" || { echo "Installation gescheitert"; exit 1; }
	# Referenz-Hardware: 16 GB RAM (bashclub-os-sut.sh legt 6 GB an)
	qm stop "$vmid" >/dev/null 2>&1
	qm set "$vmid" --memory 16384 --cores 4 >/dev/null
	qm start "$vmid"
	wait_sut || { echo "Testserver nicht erreichbar"; exit 1; }

	thp=$(infra "sudo tang-show-keys" | head -1)
	disk=$(sut "ls /dev/disk/by-id/ | grep -m1 'drive-scsi1$'")
	sut "mkdir -p /root/e2e"
	scp $ssh_opts -q -r "$input"/* "root@$ip:/root/e2e/"
	sut "cp /root/e2e/crowdsec-apt-source.sh /root/e2e/havora-thirdparty.asc /root/e2e/identity-e2e.py /root/e2e/smtp-sink.py /root/e2e/chat-e2e.py /root/"
	sut "cat /root/e2e/staende.txt" | sed 's/^/       Stand: /'
	check "Installer-Ersatz (rpool/hv, Tang, Test-Registry)" sut "sh /root/e2e/sut-prepare.sh /dev/disk/by-id/$disk http://$infra $thp $infra"
	check "Testnetz: Pebble, Knot, Namespace extern" pc testnetz
	sut "systemctl stop e2e-backend.service"
	sut "printf 'smtp_password: e2e-platzhalter-smtp\n' >>/root/secrets.yaml && sed 's/__TANG_THP__/$thp/' /root/e2e/havora.yaml >/root/havora.yaml"
	check "Antwortdatei mit Wurzel der ACME-CA" pc antwortdatei
	check "Pakete installieren" sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y /root/e2e/*.deb"
	check "Test-Modul vectortest (Datenbank mit pgvector)" sut "install -D -m 0644 /root/e2e/vectortest/module.yaml /usr/share/havora/modules/vectortest/module.yaml"
	check "Test-Modul bottest (Chat-Bot)" sut "install -D -m 0644 /root/e2e/bottest/module.yaml /usr/share/havora/modules/bottest/module.yaml"
fi
[ "$failed" -eq 0 ] || { echo "== Abbruch: Aufbau gescheitert ($failed Fehler)"; exit 1; }

echo "== Einrichtung"
check "havora validate (keine WARNUNG zu chat und db)" sh -c "ssh $ssh_opts root@$ip 'havora validate' 2>&1 | tee /dev/stderr | grep -q '^OK' && ! ssh $ssh_opts root@$ip 'havora validate' 2>&1 | grep -Eq 'WARNUNG (chat|db)'"
check "havora apply -n: Datenbanken, Quadlets, Routen" sut "havora apply -n >/tmp/plan.txt; grep -q 'db_synapse' /tmp/plan.txt && grep -q 'havora-chat-synapse.container' /tmp/plan.txt && grep -q 'havora-db-postgres.container' /tmp/plan.txt && grep -q 'proxy.d/apex/chat.caddy' /tmp/plan.txt && grep -q '50-chat.nft' /tmp/plan.txt"
sut "cat /tmp/plan.txt" >"$out-plan.txt" 2>&1
check "havora apply" sut "havora apply"
# Erster Lauf: Synapse und MAS starten evtl. vor den Datenbanken neu
check "Chat-Container nach dem ersten apply aktiv" sut "timeout 600 sh -c 'until systemctl --user -M hv-chat@ is-active -q havora-chat-synapse.service && systemctl --user -M hv-chat@ is-active -q havora-chat-mas.service; do sleep 5; done'"
check "Idempotenz: apply -n leer" sut "havora apply -n | grep -qx 'Keine Änderungen.'"
check "Datenbanken synapse und mas angelegt (Abgleich beim Start von PostgreSQL)" sut "journalctl -q _SYSTEMD_USER_UNIT=havora-db-postgres.service | grep -q 'Datenbank synapse: bereit' && journalctl -q _SYSTEMD_USER_UNIT=havora-db-postgres.service | grep -q 'Datenbank mas: bereit'"
check "PostgreSQL healthy (havora status --json)" healthy db "postgres"
check "Synapse, MAS, Element Web, LiveKit, lk-jwt healthy" healthy chat "synapse mas element-web livekit lk-jwt"
check "Samba, Authelia, SAMADCON healthy" healthy identity "samba authelia samadcon"
check "Caddy healthy" healthy proxy caddy
check "Zertifikat *.$domain von der ACME-CA" pc zertifikat
# Nur Test: Wurzel der Test-CA in den Zertifikatsspeicher des Hosts (wie
# eine eigene CA beim Selfhosting); MAS (Authelia) und lk-jwt-service
# (Synapse über die Hauptdomain) lesen sie beim Start
check "Wurzel der Test-CA im Host, MAS und lk-jwt neu gestartet" sut "cp /root/e2e-acme-root.pem /usr/local/share/ca-certificates/e2e-acme.crt && update-ca-certificates >/dev/null && systemctl --user -M hv-chat@ restart havora-chat-mas.service havora-chat-lk-jwt.service"
check "Datasets chat/media (1M), db/data (16K), Rechte" sut "zfs get -H -o value recordsize rpool/hv/chat/media | grep -qx 1M && zfs get -H -o value recordsize rpool/hv/db/data | grep -qx 16K && test \$(stat -c %U /srv/hv/chat/data) = hv-chat && test -s /srv/hv/chat/data/signing.key && test \$(stat -c %a /srv/hv/db/data) = 751"
check "Ports 5432, 8008, 8085, 8088, 8070, 7880 nur auf 127.0.0.1; 7881/7882 offen" sut "ss -Htln | awk '{print \$4}' | grep -E ':(5432|8008|8085|8088|8070|7880)\$' | sort -u | tr '\\n' ' ' | grep -qx '127.0.0.1:5432 127.0.0.1:7880 127.0.0.1:8008 127.0.0.1:8070 127.0.0.1:8085 127.0.0.1:8088 ' && ss -Htln | grep -q ':7881 ' && ss -Huln | grep -q ':7882 ' && nft list set inet host public_udp | grep -q 7882 && nft list set inet host public_tcp | grep -q 7881"
check "Container: read-only, keine Capabilities, Speichergrenzen" sut "export XDG_RUNTIME_DIR=/run/user/\$(id -u hv-chat); runuser -u hv-chat -- env XDG_RUNTIME_DIR=\$XDG_RUNTIME_DIR podman inspect -f '{{.Name}} {{.HostConfig.ReadonlyRootfs}} {{.EffectiveCaps}}' havora-chat-synapse havora-chat-mas havora-chat-element-web havora-chat-livekit havora-chat-lk-jwt | tee /dev/stderr | grep -vc 'true \\[\\]' | grep -qx 0 && test \$(systemctl --user -M hv-chat@ show -P MemoryMax havora-chat-synapse.service) = 1073741824"
# podman als Dienstnutzer über dessen Dienste-Manager (runuser hat keine
# cgroup und scheitert bei podman exec)
check "Datenbanken: Rolle synapse kommt in synapse, nicht in mas" sut "pw=\$(cat /var/lib/havora/secrets/db_synapse); systemd-run --quiet --machine=hv-db@ --user --pipe --wait podman exec -e PGPASSWORD=\$pw havora-db-postgres psql -h 127.0.0.1 -U synapse -d synapse -Atc 'select 1' | grep -qx 1 && systemd-run --quiet --machine=hv-db@ --user --pipe --wait podman exec -e PGPASSWORD=\$pw havora-db-postgres psql -h 127.0.0.1 -U synapse -d mas -c 'select 1' 2>&1 | tee /dev/stderr | grep -q 'permission denied for database'"
sut "systemd-run --unit=e2e-smtp-sink python3 /root/smtp-sink.py 10.77.0.1 1025 /root/smtp-sink" >/dev/null 2>&1
check "Status ohne WARN/CRIT (Chat, Anrufe, Datenbank)" sh -c "for i in \$(seq 12); do ssh $ssh_opts root@$ip \"! /usr/lib/check_mk_agent/local/havora | grep -v 'Havora Backup' | grep -E '^[123] ' | grep -v '$recovery'\" && exit 0; sleep 10; done; ssh $ssh_opts root@$ip /usr/lib/check_mk_agent/local/havora | grep -v 'Havora Backup' | grep -E '^[123] '; exit 1"
sut "havora status" >"$out-status.txt" 2>&1
sed 's/^/       /' "$out-status.txt"
check "Speicher nach dem Start" memory "nach Start"

echo "== AD-Nutzer und 2FA (Authelia)"
check "AD-Nutzer e2e-anna (Domain Admins), e2e-bert" id_e2e users
check "TOTP für e2e-anna (Code per Mail)" id_e2e totp
check "TOTP für e2e-bert (Code per Mail)" id_e2e totp-bert

echo "== Zugang nur über AD-Gruppen"
# Timer anhalten: Die ersten Anmeldungen sollen das Konto über die Vorlage
# von MAS anlegen, nicht der Abgleich vorab
sut "systemctl stop havora-chat-sync.timer"
check "havora-identity legt havora-chat-users (OU=Groups,OU=Havora) und havora-chat-bots (System) an" sut "samba-tool group show havora-chat-users | grep -q '^dn: CN=havora-chat-users,OU=Groups,OU=Havora,' && samba-tool group show havora-chat-bots | grep -q '^dn: CN=havora-chat-bots,OU=Groups,OU=System,OU=Havora,'"
check "Nicht-Mitglied e2e-nora (AD-Konto mit TOTP)" loc aduser e2e-nora
check "e2e-nora: Authelia verweigert den Chat (access_denied)" ext denied e2e-nora
check "e2e-bert vor der Aufnahme in die Gruppe: verweigert" ext denied e2e-bert
check "e2e-anna direkt, e2e-bert über e2e-team verschachtelt in havora-chat-users" sut "samba-tool group addmembers havora-chat-users e2e-anna && samba-tool group add e2e-team >/dev/null && samba-tool group addmembers e2e-team e2e-bert && samba-tool group addmembers havora-chat-users e2e-team"
check "Keine Matrix-Konten für Nicht-Mitglieder (MAS leer)" cc mas-users 0

echo "== Chat"
check "Element Web, .well-known, keine Passwort-Anmeldung (extern)" ext element
check "e2e-anna: SSO wie Element Web mit TOTP (extern, Konto über die Vorlage von MAS)" ext login e2e-anna
check "e2e-bert: SSO (Mitglied verschachtelt über e2e-team)" ext login e2e-bert
check "Anzeigename aus dem AD" ext profile e2e-anna
check "Zwei AD-Nutzer chatten in einem Raum (Nachricht kommt an)" ext chat
check "Konten in MAS nur aus dem AD: 2 Nutzer, 2 Verknüpfungen mit Authelia, 0 Passwörter" cc mas-accounts "'2 2 0'"
check "Verknüpfung an das AD-Konto gebunden: Subject Name:whenCreated" cc subjects
check "Abgleich: nichts zu tun" cc sync "'neu 0, gesperrt 0, entsperrt 0, Konflikte 0'"

echo "== Anzeigename und Mail aus dem AD"
check "AD: e2e-anna heißt jetzt „Anna Schmidt“, neue Mail" sut "samba-tool user rename e2e-anna --display-name='Anna Schmidt' --mail-address=anna.schmidt@$domain"
check "Abgleich zieht Anzeigename und Mail nach" cc sync "'@e2e-anna: Anzeigename'"
check "Synapse-Profil, Mail in MAS und Threepid in Synapse wie im AD" cc profile e2e-anna "'Anna Schmidt'" anna.schmidt@$domain
check "Matrix zeigt den neuen Namen (Client-API, extern, frisch angemeldet)" sh -c "ssh $ssh_opts root@$ip \"cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py login e2e-anna && ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py profile e2e-anna 'Anna Schmidt'\""
check "Nächster Abgleich ändert nichts" cc sync-not "'@e2e-anna: '"

echo "== Konten vorab, Räume aus AD-Gruppen"
check "e2e-carl in havora-chat-users, noch nie angemeldet" loc aduser e2e-carl havora-chat-users
check "Abgleich legt @e2e-carl vorab an" cc sync "'Konto @e2e-carl für AD-Konto e2e-carl vorab angelegt'"
check "e2e-carl: SSO landet im vorab angelegten Konto" ext login e2e-carl
check "Kein zweites Konto für e2e-carl (3 Nutzer: anna, bert, carl)" cc mas-users 3
check "Raum-Gruppe room-projekt (Projekt Alpha) mit e2e-anna und e2e-carl" sut "samba-tool group add room-projekt --description='Projekt Alpha' >/dev/null && samba-tool group addmembers room-projekt e2e-anna,e2e-carl"
check "Abgleich legt den Raum an und fügt hinzu" cc sync "'Raum „Projekt Alpha“ für die AD-Gruppe room-projekt angelegt'"
check "e2e-anna im Raum Projekt Alpha (verschlüsselt, nur das Systemkonto lädt ein)" ext rooms e2e-anna "'Projekt Alpha'" yes
check "e2e-carl Mitglied in Synapse" cc member e2e-carl join
check "e2e-anna aus der Gruppe: Abgleich entfernt sie" sh -c "ssh $ssh_opts root@$ip 'samba-tool group removemembers room-projekt e2e-anna' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync '@e2e-anna:$domain entfernt'\""
check "e2e-anna nicht mehr im Raum Projekt Alpha" ext rooms e2e-anna "'Projekt Alpha'" no
check "e2e-anna wieder in der Gruppe: wieder im Raum" sh -c "ssh $ssh_opts root@$ip 'samba-tool group addmembers room-projekt e2e-anna && havora-chat sync >/dev/null' && ssh $ssh_opts root@$ip \"cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py rooms e2e-anna 'Projekt Alpha' yes\""
# Bestand bis havora-chat 0.4.0: Gruppe mit altem Präfix havora-room- bleibt ein Raum (mit Warnung)
check "Alte Raum-Gruppe havora-room-alt (Altbestand) mit e2e-carl" sut "samba-tool group add havora-room-alt --description='Altbestand' >/dev/null && samba-tool group addmembers havora-room-alt e2e-carl"
check "Abgleich gleicht havora-room-alt ab und warnt (umbenennen)" cc sync "'AD-Gruppe havora-room-alt: altes Präfix havora-room-'"
check "e2e-carl im Raum Altbestand" ext rooms e2e-carl "'Altbestand'" yes
check "Umbenannt in room-alt: Abgleich ohne Warnung" sh -c "ssh $ssh_opts root@$ip 'samba-tool group rename havora-room-alt --samaccountname=room-alt --force-new-cn=room-alt >/dev/null && havora-chat sync 2>&1' | grep -c 'altes Präfix' | grep -qx 0"
check "e2e-carl weiter im selben Raum Altbestand (objectGUID)" ext rooms e2e-carl "'Altbestand'" yes

echo "== Firmenraum „Alle“ und Firmen-Space (ab 0.13.0)"
check "e2e-anna im Firmenraum Alle (verschlüsselt, nur das Systemkonto lädt ein)" ext rooms e2e-anna Alle yes
check "e2e-carl im Firmenraum Alle" ext rooms e2e-carl Alle yes
check "Space „E2E Chat“ (customer.name) mit Alle und Projekt Alpha" ext space e2e-anna "'E2E Chat'" "'Alle,Projekt Alpha'"
check "Space enthält auch Altbestand (Sicht e2e-carl)" ext space e2e-carl "'E2E Chat'" "'Alle,Altbestand'"
# Erster Lauf legt das Konto an; Synapse kennt es erst, wenn MAS es übertragen hat (ggf. nächster Lauf)
check "e2e-dora (ohne Anmeldung) bekommt Chat-Zugang: Abgleich legt das Konto an" sh -c "ssh $ssh_opts root@$ip 'samba-tool user add e2e-dora --random-password >/dev/null && samba-tool group addmembers havora-chat-users e2e-dora' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'Konto @e2e-dora für AD-Konto e2e-dora vorab angelegt'\""
check "Nächster Abgleich ohne Fehler (Synapse kennt @e2e-dora)" sut "havora-chat sync >/dev/null"
check "@e2e-dora in Synapse im Raum Alle" cc member e2e-dora join Alle
check "e2e-dora verliert den Chat-Zugang: aus Alle entfernt" sh -c "ssh $ssh_opts root@$ip 'samba-tool group removemembers havora-chat-users e2e-dora' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync '@e2e-dora:$domain entfernt (kein Chat-Zugang mehr)'\""
check "@e2e-dora in Synapse nicht mehr im Raum Alle" cc member e2e-dora leave Alle
check "Gruppe room-projekt gelöscht: Raum aus dem Space gelöst, Raum bleibt" sh -c "ssh $ssh_opts root@$ip 'samba-tool group delete room-projekt >/dev/null' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'gelöst (nicht mehr verwaltet)'\""
check "Space ohne Projekt Alpha, e2e-anna weiter im Raum" sh -c "ssh $ssh_opts root@$ip \"cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py space e2e-anna 'E2E Chat' Alle 'Projekt Alpha' && ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py rooms e2e-anna 'Projekt Alpha' yes\""

echo "== Bots"
check "Bot-Konto e2e-bot in havora-chat-bots (ohne TOTP)" sut "samba-tool user add e2e-bot --random-password >/dev/null && samba-tool group addmembers havora-chat-bots e2e-bot"
check "havora-chat bot token e2e-bot" sut "havora-chat bot token e2e-bot --label E2E >/tmp/bot.txt; rc=\$?; grep -v '^Token:' /tmp/bot.txt; sed -n 's/^Token: *//p' /tmp/bot.txt >/root/bot-token; chmod 600 /root/bot-token; test \$rc = 0 && test -s /root/bot-token && grep -q '@e2e-bot:$domain' /tmp/bot.txt"
check "Bot meldet sich mit dem Token an, legt Raum an, sendet (extern)" ext bot /root/bot-token
check "havora-chat bot list: 1 Token" sut "havora-chat bot list e2e-bot | tee /dev/stderr | grep -q '1 aktive'"
check "Kein Bot-Token für Nutzer (e2e-anna)" sut "! havora-chat bot token e2e-anna 2>&1 | tee /dev/stderr | grep -q '^Token:'"
check "Hand-Token: Standard 365 Tage" sut "havora-chat bot list e2e-bot | tee /dev/stderr | grep -q \"gültig bis \$(date -u -d '+365 days' +%Y-%m-%d)\""
check "Hand-Token --days 0: unbegrenzt" sut "havora-chat bot token e2e-bot --days 0 --label Dauer | grep -q '^Gültig bis:   unbegrenzt' && havora-chat bot list e2e-bot | grep -q 'gültig bis unbegrenzt'"
check "Hand-Token --days 20: Status WARN Chat-Bot-Tokens" sut "havora-chat bot token e2e-bot --days 20 --label Kurz >/dev/null && havora-chat sync >/dev/null && /usr/lib/check_mk_agent/local/havora | grep 'Chat-Bot-Tokens' | tee /dev/stderr | grep -Eq '^1 .*e2e-bot \(Bot e2e-bot: Kurz\) in (19|20) Tagen'"
check "Tokens widerrufen, neues Standard-Token: Status OK" sut "havora-chat bot revoke e2e-bot >/dev/null && havora-chat bot token e2e-bot --label E2E >/tmp/bot.txt && sed -n 's/^Token: *//p' /tmp/bot.txt >/root/bot-token && havora-chat sync >/dev/null && /usr/lib/check_mk_agent/local/havora | grep 'Chat-Bot-Tokens' | tee /dev/stderr | grep -q '^0 '"

echo "== Bots der Module (bottest: chat_bot in module.yaml)"
check "Token beim Dienstnutzer: Datei 0600, Verzeichnis 0700, hv-bottest" sut "test -f /srv/hv/bottest/chat-bot/token.json || havora-chat sync >/dev/null; stat -c '%U %a' /srv/hv/bottest/chat-bot/token.json | grep -qx 'hv-bottest 600' && stat -c '%U %a' /srv/hv/bottest/chat-bot | grep -qx 'hv-bottest 700' && python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d[\"user_id\"] == \"@havora-bot-bottest:$domain\", d' /srv/hv/bottest/chat-bot/token.json && cp /srv/hv/bottest/chat-bot/token.json /root/modbot-1.json"
check "Modul-Bot meldet sich mit dem Token an und sendet (extern)" ext bot /root/modbot-1.json
check "Anzeigename des Modul-Bots, kein AD-Konto" sh -c "ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh profile havora-bot-bottest 'E2E Benachrichtigung'\" && ssh $ssh_opts root@$ip '! samba-tool user show havora-bot-bottest >/dev/null 2>&1'"
check "Abgleich: Token jung, keine Erneuerung" cc sync-not "'neues Token'"
check "Erneuerung nach 61 Tagen (simulierte Zeit): neue Datei" sut "HAVORA_CHAT_SYNC_NOW=\$(date -u -d '+61 days' +%Y-%m-%dT%H:%M:%S+00:00) /usr/share/havora/modules/chat/bin/ad-sync sync >/tmp/renew.log 2>&1; cat /tmp/renew.log; grep -q 'Bot des Moduls bottest: neues Token (Token älter als 60 Tage)' /tmp/renew.log && ! cmp -s /srv/hv/bottest/chat-bot/token.json /root/modbot-1.json && cp /srv/hv/bottest/chat-bot/token.json /root/modbot-2.json && stat -c '%U %a' /root/modbot-2.json"
check "Neues Token gilt, das vorige bis zu seinem Ablauf auch (extern)" sh -c "ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py bot /root/modbot-2.json && ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py bot /root/modbot-1.json'"
check "Status Chat-Bot-Tokens OK" sut "/usr/lib/check_mk_agent/local/havora | grep 'Chat-Bot-Tokens' | tee /dev/stderr | grep -q '^0 '"

echo "== Lebenszyklus: deaktivieren, aktivieren, Gruppe verlassen"
check "e2e-bert: frisch angemeldet, Token gültig" sh -c "ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py login e2e-bert && ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py whoami e2e-bert ok'"
check "AD-Konto e2e-bert deaktiviert: Abgleich sperrt, beendet Sitzungen" sh -c "ssh $ssh_opts root@$ip 'samba-tool user disable e2e-bert' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'gesperrt @e2e-bert: AD-Konto deaktiviert'\" && ssh $ssh_opts root@$ip 'grep Sitzung /tmp/sync.log'"
check "@e2e-bert in MAS gesperrt (lock, nicht deaktiviert)" cc locked e2e-bert t
check "e2e-bert: Token ungültig" ext whoami e2e-bert invalid
check "AD-Konto e2e-bert aktiviert: Abgleich entsperrt" sh -c "ssh $ssh_opts root@$ip 'samba-tool user enable e2e-bert' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'entsperrt @e2e-bert'\""
check "@e2e-bert entsperrt" cc locked e2e-bert f
check "e2e-bert: wieder SSO, Token gültig" sh -c "ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py login e2e-bert && ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py whoami e2e-bert ok'"
check "e2e-team aus havora-chat-users: e2e-bert gesperrt" sh -c "ssh $ssh_opts root@$ip 'samba-tool group removemembers havora-chat-users e2e-team' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'gesperrt @e2e-bert: nicht mehr in'\""
check "e2e-bert: Token ungültig, SSO verweigert" sh -c "ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py whoami e2e-bert invalid && ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py denied e2e-bert'"
check "e2e-team wieder in havora-chat-users: entsperrt, SSO" sh -c "ssh $ssh_opts root@$ip 'samba-tool group addmembers havora-chat-users e2e-team' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'entsperrt @e2e-bert'\" && ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py login e2e-bert'"
check "Bot-Konto deaktiviert: Bot-Token ungültig" sh -c "ssh $ssh_opts root@$ip 'samba-tool user disable e2e-bot && havora-chat sync >/dev/null; cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py bot-invalid /root/bot-token'"

echo "== Nie Übernahme durch Namensgleichheit"
check "AD-Konto e2e-bert gelöscht: Abgleich sperrt" sh -c "ssh $ssh_opts root@$ip 'samba-tool user delete e2e-bert' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'gesperrt @e2e-bert: AD-Konto gelöscht'\""
check "Neues AD-Konto e2e-bert (gleicher Name, neues Passwort) in e2e-team" loc aduser e2e-bert e2e-team
check "havora-identity: zweiter Faktor des alten e2e-bert zurückgesetzt (mfa-guard)" sut "systemctl start havora-identity-mfa-guard.service && journalctl -q -u havora-identity-mfa-guard.service | tee /dev/stderr | grep -Eq 'e2e-bert: AD-Konto (neu angelegt|gelöscht)'"
check "Altes TOTP-Gerät gilt für das neue e2e-bert nicht" loc mfa-reset e2e-bert
check "Neues e2e-bert richtet eigenes TOTP ein" loc aduser e2e-bert
check "Abgleich: Name belegt, kein neues Konto" cc sync "'gehört einem anderen (älteren) Konto'"
check "Altes @e2e-bert bleibt gesperrt, nur die alte Verknüpfung" cc conflict e2e-bert
check "Status: WARN Chat-Abgleich nennt @e2e-bert" sut "/usr/lib/check_mk_agent/local/havora | grep 'Chat-Abgleich' | tee /dev/stderr | grep -q '^1 .*@e2e-bert'"
check "Neues e2e-bert: Anmeldung scheitert an MAS, sieht die alten Räume nie" ext login-conflict e2e-bert
check "Neues AD-Konto wieder gelöscht: kein Konflikt mehr" sh -c "ssh $ssh_opts root@$ip 'samba-tool user delete e2e-bert' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'Konflikte 0'\""

echo "== Nutzer aus der Antwortdatei (users: admin.test)"
# Startmitglieder setzt havora-identity (directory, ADR 0052), nicht der Abgleich
check "AD-Konto admin.test vorhanden (havora-identity, users)" sut "samba-tool user show admin.test >/dev/null 2>&1 || samba-tool user add admin.test --random-password --given-name=Admin --surname=Test >/dev/null"
check "havora-identity nimmt admin.test in havora-chat-users auf" sut "systemctl start havora-identity-directory.service && samba-tool group listmembers havora-chat-users | grep -qx admin.test"
check "Abgleich legt @admin.test vorab an" cc sync "'Konto @admin.test für AD-Konto admin.test vorab angelegt'"
check "Admin nimmt admin.test heraus: Abgleich sperrt" sh -c "ssh $ssh_opts root@$ip 'samba-tool group removemembers havora-chat-users admin.test' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'gesperrt @admin.test: nicht mehr in'\""
check "admin.test bleibt draußen (nicht wieder aufgenommen)" sut "systemctl start havora-identity-directory.service && ! samba-tool group listmembers havora-chat-users | grep -qx admin.test"

echo "== pgvector"
check "Datenbank vectortest mit vector, Rolle ohne Superuser nutzt sie" cc vector
sut "systemctl start havora-chat-sync.timer"
check "Mail-Benachrichtigung über SMTP eingerichtet (Synapse)" sut "grep -q 'smtp_host: \"10.77.0.1\"' /srv/hv/chat/synapse.yaml"

echo "== Föderation (havora-chat federation)"
# Tokens von MAS gelten 5 min: frisch anmelden
check "e2e-anna neu angemeldet, Raum mit e2e-carl" sh -c "ssh $ssh_opts root@$ip 'cd /; ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py login e2e-anna && ip netns exec extern env CHAT_ADDR=192.0.2.1 python3 /root/chat-e2e.py chat e2e-carl'"
check "Föderation off (Standard): Server-zu-Server-API von außen zu" ext federation off
check "havora-chat federation status: off, von außen zu" sut "havora-chat federation status >/tmp/fed.txt; cat /tmp/fed.txt; grep -q '^Föderation: off' /tmp/fed.txt && grep -q '^Von außen: .* zu (HTTP 403)' /tmp/fed.txt"
check "havora-chat federation open --yes" sut "havora-chat federation open --yes >/tmp/fed.log 2>&1 || { tail -20 /tmp/fed.log; exit 1; }; grep -q 'mode: open' /var/lib/havora/havora.yaml"
check "Föderation open: von außen erreichbar" ext federation open
check "havora-chat federation status: open, erreichbar" sut "havora-chat federation status >/tmp/fed.txt; cat /tmp/fed.txt; grep -q '^Föderation: open' /tmp/fed.txt && grep -q '^Von außen: .* erreichbar (HTTP 200)' /tmp/fed.txt"
check "havora-chat federation allowlist partner.example --yes" sut "havora-chat federation allowlist partner.example --yes >/tmp/fed.log 2>&1 || { tail -20 /tmp/fed.log; exit 1; }"
check "Föderation allowlist: partner.example ja, fremd.example nein" ext federation allowlist partner.example fremd.example
check "allow und deny: zweiter Server in die Allowlist und wieder heraus" sut "havora-chat federation allow zweit.example --no-apply >/dev/null && grep -q zweit.example /var/lib/havora/havora.yaml && havora-chat federation deny zweit.example --yes >/tmp/fed.log 2>&1 && ! grep -q zweit.example /var/lib/havora/havora.yaml && ! grep -q zweit.example /srv/hv/chat/synapse.yaml && grep -q partner.example /srv/hv/chat/synapse.yaml"
check "Ungültiger Servername abgewiesen, Antwortdatei unverändert" sut "cp /var/lib/havora/havora.yaml /tmp/vorher.yaml; ! havora-chat federation allow 'kein server' --yes 2>/tmp/fed.err; grep -q 'kein gültiger Matrix-Servername' /tmp/fed.err && cmp -s /tmp/vorher.yaml /var/lib/havora/havora.yaml"
check "havora-chat federation off --yes" sut "havora-chat federation off --yes >/tmp/fed.log 2>&1 || { tail -20 /tmp/fed.log; exit 1; }"
check "Föderation wieder off: von außen zu" ext federation off
check "Idempotenz nach dem Umschalten" sut "havora apply -n | grep -qx 'Keine Änderungen.'"

echo "== Element Call"
check "LiveKit-JWT über lk-jwt-service, LiveKit validiert (extern)" ext call
check "LiveKit TCP 7881 von außen erreichbar" ext tcp 7881

echo "== Firewall und CrowdSec"
check "nmap von außen: TCP nur 80/443/7881, UDP 7882 offen" nmap_extern
check "Keine Sperre für den normalen Nutzer (192.0.2.7) nach dem Chat" sut "! cscli decisions list -o raw | grep -q '192.0.2.7'"
check "Speicher nach Anmeldung und Chat" memory "nach Chat"
check "Idempotenz nach den Prüfungen" sut "havora apply -n | grep -qx 'Keine Änderungen.'"

echo "== Neustart"
sut "systemctl reboot" 2>/dev/null
check "Testserver wieder erreichbar" wait_sut
check "rpool/hv entsperrt (Tang)" sut "timeout 120 sh -c 'until test \$(zfs get -H -o value keystatus rpool/hv) = available; do sleep 3; done'"
check "PostgreSQL und Chat nach Neustart aktiv" sut "timeout 600 sh -c 'until systemctl --user -M hv-db@ is-active -q havora-db-postgres.service && for u in synapse mas element-web livekit lk-jwt; do systemctl --user -M hv-chat@ is-active -q havora-chat-\$u.service || exit 1; done; do sleep 5; done'"
check "Authelia und Caddy nach Neustart aktiv" sut "timeout 420 sh -c 'until systemctl --user -M hv-identity@ is-active -q havora-identity-authelia.service && systemctl --user -M hv-proxy@ is-active -q havora-proxy-caddy.service; do sleep 5; done'"
check "Chat-Container healthy nach Neustart" healthy chat "synapse mas element-web livekit lk-jwt"
check "Status nach Neustart ohne WARN/CRIT" sh -c "for i in \$(seq 18); do ssh $ssh_opts root@$ip \"! /usr/lib/check_mk_agent/local/havora | grep -v 'Havora Backup' | grep -E '^[123] ' | grep -v '$recovery'\" && exit 0; sleep 10; done; ssh $ssh_opts root@$ip /usr/lib/check_mk_agent/local/havora | grep -v 'Havora Backup' | grep -E '^[123] '; exit 1"
check "apply -n nach Neustart leer" sut "havora apply -n | grep -qx 'Keine Änderungen.'"
check "Föderation nach Neustart weiter off und zu (havora-chat federation status)" sut "havora-chat federation status >/tmp/fed.txt; cat /tmp/fed.txt; grep -q '^Föderation: off' /tmp/fed.txt && grep -q '^Von außen: .* zu (HTTP 403)' /tmp/fed.txt"
# Namespace extern ist nach dem Neustart weg: vom Server selbst
check "Anmeldung, Chat und Anruf-Token nach Neustart" sh -c "ssh $ssh_opts root@$ip 'cd /; rm -f /root/chat-e2e.json; CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py login e2e-anna && CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py login e2e-carl && CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py chat e2e-carl && CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py call'"
check "Abgleich nach Neustart: Timer aktiv, Lauf ohne Fehler, e2e-anna weiter im Raum" sh -c "ssh $ssh_opts root@$ip 'systemctl is-active -q havora-chat-sync.timer' && ssh $ssh_opts root@$ip \"bash /root/e2e/chat-checks.sh sync 'Konflikte 0'\" && ssh $ssh_opts root@$ip \"cd /; CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py rooms e2e-anna 'Projekt Alpha' yes\""
check "Modul-Bot-Token nach Neustart gültig" sut "CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py bot /srv/hv/bottest/chat-bot/token.json"
check "Anzeigename aus dem AD nach Neustart" cc profile e2e-anna "'Anna Schmidt'" anna.schmidt@$domain
check "Speicher nach Neustart" memory "nach Neustart"

if [ "$keep" != --keep ]; then
	qm stop "$vmid" >/dev/null 2>&1
	qm destroy "$vmid" --purge >/dev/null
	echo "== VM $vmid gelöscht"
fi
echo "== Messwerte"
sed 's/^/       /' "$out-messung.txt"
echo "== Ergebnis: $failed Fehler"
[ "$failed" -eq 0 ]
