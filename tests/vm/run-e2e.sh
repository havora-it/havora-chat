#!/bin/sh
# Befehle für die Gegenseite werden bewusst lokal zusammengesetzt
# shellcheck disable=SC2029,SC2086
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
status_green() { sut "! /usr/lib/check_mk_agent/local/havora | grep -E '^[123] ' | grep -v '$recovery'"; }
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
			[ \"\$open\" = '80 443 7881' ] || rc=1
		done
		udp=\$(grep -o '[0-9]*/open[|a-z]*/udp' /tmp/nmapu.txt | xargs)
		echo \"MESSUNG nmap IPv4 UDP (Auswahl) offen bzw. ohne Antwort: \$udp\"
		# Nur 7882 ohne Ablehnung (ICMP unreachable), alle anderen geschlossen bzw. gefiltert
		echo \"\$udp\" | grep -q '7882/open' || rc=1
		exit \$rc"
}

if [ "${SKIP_SETUP:-}" = 1 ]; then
	echo "== VM $vmid ($ip) aus einem früheren Lauf"
	scp $ssh_opts -q "$input"/* "root@$ip:/root/e2e/"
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
	scp $ssh_opts -q "$input"/* "root@$ip:/root/e2e/"
	sut "cp /root/e2e/crowdsec-apt-source.sh /root/e2e/havora-thirdparty.asc /root/e2e/identity-e2e.py /root/e2e/smtp-sink.py /root/e2e/chat-e2e.py /root/"
	sut "cat /root/e2e/staende.txt" | sed 's/^/       Stand: /'
	check "Installer-Ersatz (rpool/hv, Tang, Test-Registry)" sut "sh /root/e2e/sut-prepare.sh /dev/disk/by-id/$disk http://$infra $thp $infra"
	check "Testnetz: Pebble, Knot, Namespace extern" pc testnetz
	sut "systemctl stop e2e-backend.service"
	sut "printf 'smtp_password: e2e-platzhalter-smtp\n' >>/root/secrets.yaml && sed 's/__TANG_THP__/$thp/' /root/e2e/havora.yaml >/root/havora.yaml"
	check "Antwortdatei mit Wurzel der ACME-CA" pc antwortdatei
	check "Pakete installieren" sut "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y /root/e2e/*.deb"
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
check "Status ohne WARN/CRIT (Chat, Anrufe, Datenbank)" sh -c "for i in \$(seq 12); do ssh $ssh_opts root@$ip \"! /usr/lib/check_mk_agent/local/havora | grep -E '^[123] ' | grep -v '$recovery'\" && exit 0; sleep 10; done; ssh $ssh_opts root@$ip /usr/lib/check_mk_agent/local/havora | grep -E '^[123] '; exit 1"
sut "havora status" >"$out-status.txt" 2>&1
sed 's/^/       /' "$out-status.txt"
check "Speicher nach dem Start" memory "nach Start"

echo "== AD-Nutzer und 2FA (Authelia)"
check "AD-Nutzer e2e-anna (Domain Admins), e2e-bert" id_e2e users
check "TOTP für e2e-anna (Code per Mail)" id_e2e totp
check "TOTP für e2e-bert (Code per Mail)" id_e2e totp-bert

echo "== Chat"
check "Element Web, .well-known, keine Passwort-Anmeldung (extern)" ext element
check "e2e-anna: SSO wie Element Web mit TOTP (extern)" ext login e2e-anna
check "e2e-bert: SSO wie Element Web mit TOTP (extern)" ext login e2e-bert
check "Anzeigename aus dem AD" ext profile e2e-anna
check "Zwei AD-Nutzer chatten in einem Raum (Nachricht kommt an)" ext chat
check "Konten in MAS nur aus dem AD: 2 Nutzer, 2 Verknüpfungen mit Authelia, 0 Passwörter" sut "systemd-run --quiet --machine=hv-db@ --user --pipe --wait podman exec havora-db-postgres psql -U postgres -d mas -Atc 'select count(*) from users; select count(*) from upstream_oauth_links; select count(*) from user_passwords' | tr '\\n' ' ' | tee /dev/stderr | grep -qx '2 2 0 '"
check "Mail-Benachrichtigung über SMTP eingerichtet (Synapse)" sut "grep -q 'smtp_host: \"10.77.0.1\"' /srv/hv/chat/synapse.yaml"

echo "== Föderation (havora-chat federation)"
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
check "Status nach Neustart ohne WARN/CRIT" sh -c "for i in \$(seq 18); do ssh $ssh_opts root@$ip \"! /usr/lib/check_mk_agent/local/havora | grep -E '^[123] ' | grep -v '$recovery'\" && exit 0; sleep 10; done; ssh $ssh_opts root@$ip /usr/lib/check_mk_agent/local/havora | grep -E '^[123] '; exit 1"
check "apply -n nach Neustart leer" sut "havora apply -n | grep -qx 'Keine Änderungen.'"
check "Föderation nach Neustart weiter off und zu (havora-chat federation status)" sut "havora-chat federation status >/tmp/fed.txt; cat /tmp/fed.txt; grep -q '^Föderation: off' /tmp/fed.txt && grep -q '^Von außen: .* zu (HTTP 403)' /tmp/fed.txt"
# Namespace extern ist nach dem Neustart weg: vom Server selbst
check "Anmeldung, Chat und Anruf-Token nach Neustart" sh -c "ssh $ssh_opts root@$ip 'cd /; rm -f /root/chat-e2e.json; CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py login e2e-anna && CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py login e2e-bert && CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py chat && CHAT_ADDR=127.0.0.1 python3 /root/chat-e2e.py call'"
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
