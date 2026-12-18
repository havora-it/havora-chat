#!/bin/bash
# Prüfungen für tests/vm/run-e2e.sh auf dem Testserver (als root): SQL in den
# Datenbanken von MAS, Synapse und vectortest, Abgleich mit dem AD.
# Aufruf: chat-checks.sh <prüfung> [argumente]
set -u
domain=$(python3 -c 'import yaml; print(yaml.safe_load(open("/var/lib/havora/havora.yaml"))["domain"]["primary"])')

sql() {
	# sql <datenbank> <abfrage> [extra-env]: als Superuser im Container
	systemd-run --quiet --machine=hv-db@ --user --pipe --wait \
		podman exec havora-db-postgres psql -U postgres -d "$1" -Atc "$2"
}

sync_log() {
	# Abgleich jetzt; Ausgabe für die Prüfung, Rückgabe des Abgleichs
	havora-chat sync >/tmp/sync.log 2>&1
	rc=$?
	cat /tmp/sync.log
	return $rc
}

expect() {
	# expect <erwartet> <ist>
	if [ "$1" = "$2" ]; then
		echo "OK $3: $2"
	else
		echo "erwartet '$1', ist '$2' ($3)"
		return 1
	fi
}

case $1 in
mas-users)
	# ohne Systemkonto und Bots der Module (havora-*)
	expect "$2" "$(sql mas "select count(*) from users where username not like 'havora-%'")" "Nutzer in MAS"
	;;
mas-names)
	# Nutzernamen in MAS (ohne havora-*), sortiert, mit Leerzeichen getrennt
	expect "$2" "$(sql mas "select coalesce(string_agg(username, ' ' order by username), '') from users where username not like 'havora-%'")" "Nutzer in MAS"
	;;
mas-has)
	# mas-has <localpart>: Konto besteht in MAS
	expect 1 "$(sql mas "select count(*) from users where username = '$2'")" "@$2 in MAS"
	;;
mas-accounts)
	# Nutzer (ohne havora-*), Verknüpfungen, Passwörter
	expect "$2" "$(sql mas "select count(*) from users where username not like 'havora-%'; select count(*) from upstream_oauth_links; select count(*) from user_passwords" | xargs)" "Nutzer, Verknüpfungen, Passwörter"
	;;
profile)
	# profile <localpart> <anzeigename> [mail]: Profil in Synapse, Mail in MAS
	# und als Threepid in Synapse (MAS gibt sie weiter, evtl. verzögert)
	for _ in $(seq 20); do
		ist=$(sql synapse "select displayname from profiles where full_user_id = '@$2:$domain'")
		mail=$(sql mas "select string_agg(e.email, ',') from user_emails e join users u on u.user_id = e.user_id where u.username = '$2'")
		tp=$(sql synapse "select string_agg(address, ',') from user_threepids where user_id = '@$2:$domain' and medium = 'email'")
		[ "$ist" = "$3" ] && { [ -z "${4:-}" ] || { [ "$mail" = "$4" ] && [ "$tp" = "$4" ]; }; } && break
		sleep 3
	done
	expect "$3" "$ist" "Anzeigename von @$2 in Synapse" || exit 1
	if [ -n "${4:-}" ]; then
		expect "$4" "$mail" "Mail von @$2 in MAS" && expect "$4" "$tp" "Threepid von @$2 in Synapse"
	fi
	;;
sync-not)
	# sync-not <muster>: Abgleich ohne Fehler, muster nicht im Protokoll
	sync_log || exit 1
	if grep -qF -- "$2" /tmp/sync.log; then echo "unerwartet im Protokoll: $2"; exit 1; fi
	echo "OK Abgleich ohne: $2"
	;;
subjects)
	sql mas 'select subject from upstream_oauth_links order by subject'
	n=$(sql mas 'select subject from upstream_oauth_links' | grep -Ecx 'e2e-(anna|bert):[0-9]{14}\.0Z')
	expect 2 "$n" "Subjects Name:whenCreated"
	;;
locked)
	# locked <nutzer> <t|f>: gesperrt, nie deaktiviert
	expect "$3|t" "$(sql mas "select locked_at is not null, deactivated_at is null from users where username = '$2'")" "@$2 gesperrt|nicht deaktiviert"
	;;
member)
	# member <nutzer> <join|leave>: in Synapse im Raum Projekt Alpha
	expect "$3" "$(sql synapse "select m.membership from local_current_membership m join room_stats_state s on s.room_id = m.room_id where s.name = 'Projekt Alpha' and m.user_id = '@$2:$domain'")" "@$2 im Raum Projekt Alpha"
	;;
conflict)
	# Altes Konto bleibt gesperrt mit einer einzigen Verknüpfung (alt)
	expect "1|t" "$(sql mas "select count(*), bool_and(u.locked_at is not null) from upstream_oauth_links l join users u on u.user_id = l.user_id where u.username = '$2'")" "@$2: eine Verknüpfung, gesperrt"
	;;
sync)
	# sync <muster>: Abgleich ohne Fehler, Ausgabe enthält muster
	sync_log || exit 1
	grep -qF -- "$2" /tmp/sync.log || { echo "nicht im Protokoll: $2"; exit 1; }
	echo "OK Abgleich: $2"
	;;
vector)
	v=$(sql vectortest "select extversion from pg_extension where extname = 'vector'")
	echo "$v" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+' || { echo "vector fehlt: '$v'"; exit 1; }
	journalctl -q _SYSTEMD_USER_UNIT=havora-db-postgres.service | grep -q "Datenbank vectortest: Erweiterung vector" || exit 1
	pw=$(cat /var/lib/havora/secrets/db_vectortest)
	out=$(systemd-run --quiet --machine=hv-db@ --user --pipe --wait podman exec -e PGPASSWORD="$pw" havora-db-postgres \
		psql -q -h 127.0.0.1 -U vectortest -d vectortest -Atc "create table if not exists e2e (v vector(3)); delete from e2e; insert into e2e values ('[1,2,3]'); select v <-> '[1,2,4]' from e2e; select rolsuper from pg_roles where rolname = 'vectortest'" | xargs)
	expect "1 f" "$out" "pgvector $v, Abstand als Rolle vectortest, kein Superuser"
	;;
*)
	echo "unbekannte Prüfung $1"
	exit 1
	;;
esac
