#!/bin/sh
# Lint, Tests, Paketbau und Installationstest in Debian (als root, verändert
# das System: nur in einem Wegwerf-Container). Aufruf aus
# tests/run-in-container.sh (podman) oder direkt im CI-Container.
# $1: Quellverzeichnis (Standard: dieses Repo)
set -eu
src=$(cd "${1:-$(dirname "$0")/..}" && pwd)
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends \
	build-essential shellcheck pyflakes3 gitleaks python3-pytest python3-jinja2 python3-jsonschema \
	python3-yaml debhelper devscripts lintian fakeroot >/dev/null
cp -a "$src" /build && cd /build
sh tests/lint.sh
python3 -m pytest -q -p no:cacheprovider tests
dpkg-buildpackage -us -uc -b >/dev/null
lintian --fail-on error,warning ../havora-chat_*.deb
# Platzhalter für havora-core, havora-host, havora-db, havora-identity,
# havora-proxy (eigene Repos) und podman
# (der Installationstest startet keinen Container). Version ist die
# Mindestversion aus debian/control
for p in havora-core havora-host havora-db havora-identity havora-proxy podman; do
	v=$(sed -n "s/.*$p (>= \([^)]*\)).*/\1/p" debian/control | head -n1)
	mkdir -p /tmp/$p/DEBIAN
	printf "Package: %s\nVersion: %s\nArchitecture: all\nMaintainer: Test <test@example.org>\nDescription: Platzhalter\n" $p "${v:-0.0.0}" > /tmp/$p/DEBIAN/control
	dpkg-deb -b /tmp/$p /tmp/$p.deb >/dev/null
done
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y /tmp/havora-core.deb /tmp/havora-host.deb /tmp/havora-db.deb /tmp/havora-identity.deb /tmp/havora-proxy.deb /tmp/podman.deb >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y ../havora-chat_*.deb >/dev/null
for f in module.yaml schema.json bin/status quadlet/havora-chat-synapse.container quadlet/havora-chat-mas.container quadlet/havora-chat-element-web.container \
	quadlet/havora-chat-livekit.container quadlet/havora-chat-lk-jwt.container templates/synapse.yaml.j2 \
	templates/mas.yaml.j2 templates/element.json.j2 templates/livekit.yaml.j2 templates/lk-jwt.env.j2 templates/lk-jwt-registration.yaml.j2 \
	templates/proxy.caddy.j2 templates/proxy-apex.caddy.j2 templates/chat.nft.j2 \
	templates/element-branding.json.j2 templates/branding/synapse-logo.html.j2 \
	bin/synapse-templates vorlagen/synapse/_base.html vorlagen/synapse/de/notif_mail.html; do
	test -f "/usr/share/havora/modules/chat/$f"
done
test -x /usr/share/havora/modules/chat/bin/status
test -x /usr/share/havora/modules/chat/bin/busy-rooms
test -x /usr/share/havora/modules/chat/bin/who-rooms
test -x /usr/share/havora/modules/chat/bin/ad-sync
test -x /usr/share/havora/modules/chat/bin/synapse-templates
test -f /usr/share/havora/modules/chat/templates/ad-sync.json.j2
test -f /usr/lib/systemd/system/havora-chat-sync.timer && test -f /usr/lib/systemd/system/havora-chat-sync.service
# Units aktiviert havora apply, nicht das Paket
test ! -e /etc/systemd/system/timers.target.wants/havora-chat-sync.timer
test -x /usr/sbin/havora-chat
test -f /usr/share/man/man8/havora-chat.8.gz
havora-chat --help >/dev/null
echo "Installationstest OK"
