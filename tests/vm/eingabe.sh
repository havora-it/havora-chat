#!/bin/sh
# Eingabe für tests/vm/run-e2e.sh zusammenstellen (lokal, mit podman):
# Pakete aus den Repos bauen (debian:trixie), Testdateien dazulegen.
#
# Aufruf: eingabe.sh <arbeitsbereich> <ziel>
#   <arbeitsbereich>: Verzeichnis mit freehold-core, freehold-firewall,
#     freehold-crowdsec, freehold-proxy, freehold-identity,
#     freehold-antivirus, freehold-db, freehold-valkey, freehold-schema,
#     havora-archive-keyring, freehold-vm (Git-Repos); gebaut wird je
#     REF_<REPO> (Standard origin/main), dieses Repo im aktuellen Stand.
#     valkey (havora-db, havora-identity), schema und archive-keyring
#     (havora-host) sind Abhängigkeiten der Pakete. havora-standard (aus
#     freehold-core) kommt nicht in die Eingabe: Es zöge alle Standardmodule
#   REF_CORE, REF_FIREWALL, REF_CROWDSEC, REF_PROXY, REF_IDENTITY,
#     REF_ANTIVIRUS, REF_DB, REF_VALKEY, REF_SCHEMA, REF_KEYRING, REF_VM:
#     andere Stände
set -eu
ws=$(cd "$1" && pwd)
mkdir -p "$2"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
image=localhost/havora-debbuild:trixie

if ! podman image exists "$image"; then
	printf 'FROM docker.io/library/debian:trixie\nRUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends build-essential debhelper fakeroot dh-python python3 >/dev/null\n' |
		podman build -q -t "$image" -f - "$work" >/dev/null
fi

build() {
	mkdir -p "$work/deb-$1"
	podman run --rm -v "$2:/src:ro,Z" -v "$work/deb-$1:/out:Z" "$image" sh -c '
		set -e
		cp -a /src /b && cd /b
		# Build-Abhängigkeiten aus debian/control (nicht alle Repos kommen
		# mit dem Grundimage aus)
		apt-get update -qq >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get build-dep -qq -y ./ >/dev/null
		DEB_BUILD_OPTIONS=nocheck dpkg-buildpackage -us -uc -b >/tmp/bau.log 2>&1 || { tail -20 /tmp/bau.log; exit 1; }
		cp ../*.deb /out/'
	cp "$work/deb-$1"/*.deb "$out/"
}

export_ref() {
	d="$work/src-$1"
	mkdir -p "$d"
	git -C "$ws/$1" archive "$2" | tar -x -C "$d"
	echo "$d"
}

rm -f "$out"/*.deb
: >"$out/staende.txt"
for r in core firewall crowdsec proxy identity antivirus db valkey schema keyring vm; do
	case $r in
	core) ref=${REF_CORE:-origin/main} ;;
	firewall) ref=${REF_FIREWALL:-origin/main} ;;
	crowdsec) ref=${REF_CROWDSEC:-origin/main} ;;
	proxy) ref=${REF_PROXY:-origin/main} ;;
	identity) ref=${REF_IDENTITY:-origin/main} ;;
	antivirus) ref=${REF_ANTIVIRUS:-origin/main} ;;
	db) ref=${REF_DB:-origin/main} ;;
	valkey) ref=${REF_VALKEY:-origin/main} ;;
	schema) ref=${REF_SCHEMA:-origin/main} ;;
	keyring) ref=${REF_KEYRING:-origin/main} ;;
	vm) ref=${REF_VM:-origin/main} ;;
	esac
	name=freehold-$r
	[ "$r" = keyring ] && name=havora-archive-keyring
	src=$(export_ref "$name" "$ref")
	echo "$name $ref $(git -C "$ws/$name" rev-parse --short "$ref")" >>"$out/staende.txt"
	case $r in
	vm) cp "$src/proxmox/sut-prepare.sh" "$src/proxmox/bashclub-os-sut.sh" "$out/" ;;
	*) build "$r" "$src" ;;
	esac
	case $r in
	crowdsec)
		cp "$src/upstream/apt-source.sh" "$out/crowdsec-apt-source.sh"
		cp "$src/share/keyrings/havora-thirdparty.asc" "$out/"
		;;
	proxy) cp "$src/tests/vm/checks.sh" "$src/tests/vm/backend.py" "$out/" ;;
	identity) cp "$src/tests/vm/identity-e2e.py" "$src/tests/vm/smtp-sink.py" "$out/" ;;
	esac
done
build chat "$repo"
rm -f "$out"/havora-standard_*.deb
echo "freehold-chat Arbeitsstand $(git -C "$repo" rev-parse --short HEAD)" >>"$out/staende.txt"
cp "$here/havora.yaml" "$here/chat-e2e.py" "$here/chat-checks.sh" "$out/"
mkdir -p "$out/vectortest" && cp "$here/vectortest/module.yaml" "$out/vectortest/"
mkdir -p "$out/bottest" && cp "$here/bottest/module.yaml" "$out/bottest/"
ls "$out"
cat "$out/staende.txt"
