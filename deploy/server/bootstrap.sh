#!/usr/bin/env bash
# What the platform installs on the AlNuzum server (85.209.51.46, Ubuntu 24.04). Idempotent; run as root:
#   bootstrap.sh "<public key that deploys stand>" "<public key that deploys prod>"
# The server is shared with other services: its owner keeps ssh, the firewall, fail2ban, security updates,
# Docker and Caddy on the host, and this script touches none of them. It needs Docker with the compose plugin
# and Caddy as a system service whose /etc/caddy/Caddyfile imports /etc/caddy/sites.d/*.caddy.
# Afterwards: one deploy user per environment that can do nothing but run apps-deploy, the compose files of
# both environments and of the test Odoo, the Caddy site, a watchdog every minute and a nightly dump of production.
set -euo pipefail
STAND_KEY="${1:?public key of the stand deploy}"
PROD_KEY="${2:?public key of the prod deploy}"
HERE="$(cd "$(dirname "$0")" && pwd)"
export DEBIAN_FRONTEND=noninteractive

docker compose version >/dev/null || { echo "needs Docker with the compose plugin (the server's owner)" >&2; exit 1; }
grep -qx 'import /etc/caddy/sites.d/\*\.caddy' /etc/caddy/Caddyfile ||
  { echo "needs Caddy on the host importing /etc/caddy/sites.d/*.caddy (the server's owner)" >&2; exit 1; }
# the server's own unattended upgrades may hold the lock for a while
apt-get -o DPkg::Lock::Timeout=180 update -q
apt-get -o DPkg::Lock::Timeout=180 install -yq curl jq skopeo

# the way out of the platform and of the test Odoo (to the CRMs and the model): their own networks are internal
for n in edge-prod edge-stand edge-odoo; do docker network inspect "$n" >/dev/null 2>&1 || docker network create "$n"; done

install -d -m 0755 -o root -g root /srv/apps

# --- deploy users: one per environment, no password, one key each, forced into apps-deploy ---
if id deploy >/dev/null 2>&1; then pkill -u deploy || true; userdel -f -r deploy; fi
for env in stand prod; do
  user="deploy-$env"
  key="$STAND_KEY"; [ "$env" = prod ] && key="$PROD_KEY"
  id "$user" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$user"
  usermod -aG docker "$user"
  passwd -l "$user" >/dev/null
  install -d -m 0700 -o "$user" -g "$user" "/home/$user/.ssh"
  echo "restrict,command=\"/usr/local/bin/apps-deploy $env\" $key" > "/home/$user/.ssh/authorized_keys"
  chown "$user:$user" "/home/$user/.ssh/authorized_keys"
  chmod 0600 "/home/$user/.ssh/authorized_keys"
  # the other environment's user cannot read this one's secrets
  install -d -m 0700 -o "$user" -g "$user" "/srv/apps/$env"
done

# --- layout: compose.host-<env>.yml publish on the loopback only (18110 prod, 18111 stand, 18112 Odoo) ---
install -d -m 0750 /etc/alnuzum /var/lib/alnuzum
install -m 0755 "$HERE/apps-deploy" /usr/local/bin/apps-deploy
for f in compose.app.yml compose.odoo.yml compose.host-prod.yml compose.host-stand.yml compose.host-odoo.yml; do
  install -m 0644 "$HERE/$f" "/srv/apps/$f"
done

# --- Caddy on the host serves the server's other sites too: a site that does not validate never reaches a reload ---
install -d -m 0755 /var/log/caddy /etc/caddy/sites.d
for site in prod stand odoo; do
  [ -f "/var/log/caddy/apps-$site.log" ] || install -o caddy -g caddy -m 0640 /dev/null "/var/log/caddy/apps-$site.log"
done
site=/etc/caddy/sites.d/alnuzum-apps.caddy
[ -f "$site" ] && cp -p "$site" "$site.prev"   # not *.caddy: Caddy does not import it
install -m 0644 "$HERE/alnuzum-apps.caddy" /etc/caddy/sites.d/alnuzum-apps.caddy
if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null; then
  if [ -f "$site.prev" ]; then mv "$site.prev" "$site"; else rm -f "$site"; fi
  echo "alnuzum-apps.caddy does not validate: the previous site is back, Caddy not reloaded" >&2
  exit 1
fi
systemctl reload caddy

# --- watchdog every minute, nightly dump of production into /var/backups/alnuzum-apps ---
# The administrator writes /etc/alnuzum/alerts.env (0600): TELEGRAM_ALERT_TOKEN, TELEGRAM_ALERT_CHAT.
install -m 0755 "$HERE/apps-watchdog" /usr/local/bin/apps-watchdog
install -m 0755 "$HERE/apps-backup" /usr/local/bin/apps-backup
for unit in apps-watchdog.service apps-watchdog.timer apps-backup.service apps-backup.timer; do
  install -m 0644 "$HERE/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
[ -f /etc/alnuzum/alerts.env ] && systemctl enable --now apps-watchdog.timer
systemctl enable --now apps-backup.timer
echo "bootstrap done"
