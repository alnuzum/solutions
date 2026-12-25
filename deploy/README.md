# Deploy and operations

Production (`apps.alnuzum.com`), the stand (`apps-stand.alnuzum.com`) and a test Odoo Community
(`odoo-e2e.alnuzum.com`) run on the AlNuzum server (Ubuntu 24.04, `85.209.51.46`), which other services
share. All three names are A records pointing at it; Caddy on the host gets their certificates itself.

| what | where |
|---|---|
| ssh, firewall, fail2ban, security updates, Docker, Caddy itself | the server's owner, not this repository |
| deploy users, compose files, the Caddy site, timers | `server/bootstrap.sh`, run by root; deploys never change these files |
| an environment | compose project `apps-<env>` from `/srv/apps/compose.app.yml` and `/srv/apps/compose.host-<env>.yml`, its own Postgres; the platform is published on the loopback only: `127.0.0.1:18110` (prod), `127.0.0.1:18111` (stand) |
| secrets of an environment | GitHub environments `stand` and `production`; on the server `/srv/apps/<env>/.env` (0600, owner `deploy-<env>`) |
| test Odoo | compose project `odoo-e2e` from `/srv/apps/compose.odoo.yml` and `compose.host-odoo.yml` (`127.0.0.1:18112`); `/srv/apps/odoo/.env` (0600) for its Postgres, `/srv/apps/odoo/odoo.conf` (0600, owner uid 100 of the image, directory 0700 root) for Odoo, so the password is not a command-line argument |
| Caddy | the system Caddy of the host; our site is `/etc/caddy/sites.d/alnuzum-apps.caddy` (`server/alnuzum-apps.caddy`), imported next to the server's other sites. Hooks take at most 64 KB, an order, a voice note or a contract with its file 9 MB, other requests 1 MB; `/connections` (admin API) and the Odoo database manager (`/web/database/*`) answer 404 from outside. Access logs: `/var/log/caddy/apps-{prod,stand,odoo}.log` |
| the way out | the networks `edge-prod`, `edge-stand`, `edge-odoo` (the compose network `internal` has none) |

## Deploy

CI deploys after the gate (lint, tests, compose, gitleaks): a pull request from this repository goes to
the stand, a push to `main` to production. `ci-deploy.sh` builds the image and talks to the server as
`deploy-<env>`, whose key can only run `apps-deploy <env>`: `env <sha>` (the secrets as text),
`image <sha>` (a `docker save` archive, read by skopeo into `alnuzum/platform-<env>:<sha>` only),
`deploy <sha>` (migrations in a separate container, `up --wait`, `/health` through Caddy with this
version, otherwise back to the previous one), `status`.

The repository variables `DEPLOY_HOST` (`apps.alnuzum.com`) and `DEPLOY_KNOWN_HOSTS` serve both
environments; `DEPLOY_SSH_KEY` is a secret of each. `DEPLOY_KNOWN_HOSTS` holds one line per host key type
for the name and the address: `apps.alnuzum.com,85.209.51.46 <type> <key>`. Build it with `ssh-keyscan` and
compare fingerprints with a login you already trust (ed25519 `SHA256:T/83GUnlHe/bUwGIhc78Whj1tJd1SlpTbM2dPS/hkCA`).

## Watching

- From outside: `.github/workflows/uptime.yml`, `/health` of both environments; Telegram hears when one does not
  answer and once when both answer again. A coarse net: GitHub starts it about once in seven hours (up to 26),
  whatever the schedule asks for.
- On the server: `apps-watchdog.timer` every minute. It restarts unhealthy containers and messages
  Telegram when the set of problems changes: a container died or is not running, a site does not answer
  through its public address, five 5xx within five minutes, the disk at 85 %, no good dump for 26 hours.
  An environment that was never deployed is not watched. To stop a container on purpose, stop the
  timer first. State: `/var/lib/alnuzum/watchdog.state`; log: `journalctl -u apps-watchdog`.
- Telegram: the bot token and chat are the `TELEGRAM_ALERT_TOKEN` and `TELEGRAM_ALERT_CHAT` secrets of
  the repository and `/etc/alnuzum/alerts.env` (0600) on the server.

## Backups

`apps-backup.timer` at 22:30 UTC: `pg_dump -Fc` of production into `/var/backups/alnuzum-apps` on the server
(0700), the last 14 kept; a dump that does not start with `PGDMP` or holds less than 1 KB is a failure. The
database keeps serving during the dump. Copies off the server are the administrator's own job
(`do-backup alnuzum-apps`).

Restore into a fresh Postgres and compare row counts before trusting a dump:

```bash
docker run -d --name restore -e POSTGRES_USER=alnuzum -e POSTGRES_PASSWORD=x -e POSTGRES_DB=alnuzum \
  -v "$PWD:/dump:ro" postgres:16-alpine
docker exec restore pg_restore -U alnuzum -d alnuzum --no-owner /dump/prod-<time>.dump
docker exec restore psql -U alnuzum -d alnuzum -c 'select count(*) from crm_connections'
```

The encrypted CRM secrets in a dump need the `SECRET_KEYS` of that environment, which are not in it.

## The Bitrix24 application

The secrets `BITRIX24_CLIENT_ID` and `BITRIX24_CLIENT_SECRET` of an environment turn the application on (unset:
`/b24/app` answers 503 and installations are ignored). Production takes the keys of the Market application
from the vendor cabinet; the stand takes the keys of a local application on the test portal, whose addresses
point at the stand. In both the application's addresses are:

| Field of the version | Address |
|---|---|
| handler (the application's page) | `https://<host>/b24/app` |
| handler of the installation event | `https://<host>/hooks/bitrix24/events` |
| rights | `crm`, `catalog`, `user_brief` |

The Market opens the installation address in the portal's frame first: that step subscribes the address to
`ONAPPINSTALL` and finishes the installation. On `ONAPPINSTALL` the platform keeps a hash of the portal's application
token and subscribes to `ONAPPUNINSTALL` and `ONAPPUPDATE` at the same address. Removing the application deletes the
portal's connections and all the solutions kept for them.

An update of the application is the same installation over the existing one, with a **new application token**: the
hash is replaced and nothing is deleted. An installation after a removal we never heard of is told from an update by
the portal's subscriptions (`event.get`): only a removal drops them. Then what is older than the installation goes.

What the log says about a removal, `bitrix24 event ONAPPUNINSTALL: …`:

| Log | What happened |
|---|---|
| `uninstalled, N connection(s) erased` | the portal confirmed it, all is erased |
| `… no key to ask the portal with: the installation waits` | no connection holds a key (all disconnected or expired): what they left is erased, the installation goes 7 days later if nobody opens the application |
| `refused` | the application token is not the portal's, or the application is not installed there |
| `refused: the portal has the application` | the token is right, but the portal still has the application: any employee can learn the token and post the event |
| `not confirmed by the portal, left to the sweep` | the portal or the token server did not answer clearly, nothing is erased yet |
| `a late removal, installation kept` | sent (`ts`) before the installation that stands now: Bitrix24 delivers the event minutes after the removal (4 to 16 measured) |

Bitrix24 sends an event once and never repeats it. A removal that was lost (we were down, the address was over its limit)
or not confirmed is found by the sweep, every `SWEEP_MINUTES` (30): a portal whose keys stopped working is asked whether
the application is there, and only its own "not found" erases it, with the line `bitrix24 sweep: the application is gone
from a portal, N connection(s) erased`. A failure of the network or of a server never erases anything. A portal without a
single key, even a dead one, cannot be asked (nobody opened the application, or did not for 30 days): if its event is
lost too, the record of the installation stays.

The Market asks for the log of requests to a portal's REST and its answers for at least 3 days. It is the table
`bitrix24_requests` (a container's log goes with a deploy): a row for every request, repeated ones too, with the time,
the portal, the method (`nested`: the methods of a `batch`), the HTTP status (none: no answer came), the error code and
the milliseconds; never a token, a parameter or a value. No page shows it. The sweep erases rows older than 7 days, and a
removal of the application leaves them. To look at a portal:

```bash
docker exec apps-prod-db-1 psql -U alnuzum -d alnuzum -c "SELECT at, method, status, error, ms, nested
  FROM bitrix24_requests WHERE portal = '<portal>' ORDER BY at DESC LIMIT 100"
```

Events have a limit of their own, `RATE_EVENTS_PER_MINUTE` (120) for an address, because the cloud sends those of all
portals from the same addresses; events we do not use and malformed ones are dropped before the count and the database.
