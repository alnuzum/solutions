# 2026-12-15 · Tails of the move to the AlNuzum server: stage report

On 12.12.2026 production, the stand and the test Odoo moved to the AlNuzum server `85.209.51.46` (hostname
`alnuzum`, netcup, Germany), shared with other services; the DigitalOcean droplet `134.122.56.212` and the
shared server `202.61.244.166` are off for good. This stage brings CI and the repository in line with it.

## Design (written before the code)

- **Server ↔ repository.** Before: `diff` of every file `bootstrap.sh` installs against the live server (read
  only). Differences: `apps-deploy` (one line: `-f /srv/apps/compose.host-$ENV_NAME.yml` in `COMPOSE`),
  `apps-watchdog` (Caddy on the host writes `apps-<site>.log`), `apps-backup` and its unit (dumps stay in
  `/var/backups/alnuzum-apps`, the last 14; the backup host is gone), the server-wide hardening
  (`daemon.json`, sshd, fail2ban, unattended upgrades: the server owner's files, not ours), Caddy (system
  service, `/etc/caddy/sites.d/alnuzum-apps.caddy`, no edge Caddy in Docker), `compose.host-{prod,stand,odoo}.yml`
  (absent from the repository). `/srv/apps/compose.app.yml` on the server is *older* than the repository
  (no explicit `BITRIX24_CLIENT_*`, `ANTHROPIC_OAUTH_TOKEN`), harmless: the container gets the whole `.env`
  through `env_file` (`test_the_container_gets_the_whole_env_file`).
- **How the files get there.** Only `bootstrap.sh`, by root; a deploy changes the image and `.env`, never these
  files. The old `bootstrap.sh` run on this server would have overwritten the owner's hardening, tried to start an
  edge Caddy on 80/443 (held by the host's Caddy: abort under `set -e`), and **deleted the server's user `deploy`
  (uid 1000, a running service)**: a left-over line from the droplet.
- **Change.** `apps-deploy` exactly as on the server; `compose.host-*.yml` and `alnuzum-apps.caddy` from the
  server (comments without the old addresses); `bootstrap.sh` installs only what is the platform's (deploy users,
  compose files, the Caddy site validated before `systemctl reload caddy`, watchdog, dump), checks that Docker and
  a Caddy importing `sites.d/*.caddy` are there, never touches `deploy`. The edge files, the hardening files and
  `deploy/backup-host` leave the repository (git history keeps them). The egress networks `edge-<env>` stay:
  `internal` has no way out, the CRMs and the model are reached through them.
- **CI.** `DEPLOY_KNOWN_HOSTS` (repository variable) ← `ssh-keyscan`, three key types for
  `apps.alnuzum.com,85.209.51.46`. `DEPLOY_HOST` (`apps.alnuzum.com`) and `DEPLOY_SSH_KEY` unchanged.
- **Live E2E.** Find the body of the 400 (the code logs status and class only, on purpose) by a probe of both
  channels from the platform's own container.

## Results by task

**a) `DEPLOY_KNOWN_HOSTS`.** `ssh-keyscan 85.209.51.46` and `ssh-keyscan apps.alnuzum.com` give the same three
keys, the same as `known_hosts.ci` of the move (`cmp` empty); ed25519 `SHA256:T/83GUnlHe/bUwGIhc78Whj1tJd1SlpTbM2dPS/hkCA`,
ecdsa `SHA256:VbwPKcBuCzIEYDchtS+PzOKfqHumxNDl4p1tJ4xa+jc`, rsa `SHA256:FJpp/NaprsToyOmVeB8/e2at5tBB5UpGeDAEYCFtRTs`. The
repository variable now holds three lines `apps.alnuzum.com,85.209.51.46 <type> <key>` (the old one named the droplet's
`134.122.56.212` and its IPv6; the name has no AAAA now). Probe: `ssh -o UserKnownHostsFile=<the value>
-o StrictHostKeyChecking=yes -o PubkeyAuthentication=no deploy-stand@apps.alnuzum.com` → `Permission denied
(publickey)` (the key check passed); the same with a file of keys without host names → `Host key verification failed`.
The stand deploy of this pull request is the check from CI (below).

**b) `apps-deploy`.** `diff` of the server's `/usr/local/bin/apps-deploy` with the repository: before, one line
(`COMPOSE` without `-f "/srv/apps/compose.host-$ENV_NAME.yml"`, plus its comment); after, empty (`sha256`
`276bd513…` both). The script reaches the server only through `bootstrap.sh` (`install -m 0755 "$HERE/apps-deploy"`);
a deploy never writes it, so nothing overwrites it. `compose.host-{prod,stand,odoo}.yml` and `alnuzum-apps.caddy`
come in (without them the repository does not say where Caddy finds the platform); they differ from the server only in
the header comments (the old addresses left out). No secrets in the Caddy site: hosts, limits, log filters.
New test `test_every_deploy_keeps_the_loopback_port_the_host_caddy_proxies_to` ties the three ports
(18110/18111/18112) to the `COMPOSE` line and to the site. Who deploys what is unchanged (the same users, keys and
forced command).

**c) Documents and configs.** `grep -rnI -E "134\.122\.56\.212|202\.61\.244\.166|droplet|DigitalOcean|edge-v6|compose\.edge|/srv/apps/edge|edge Caddy|edge network|\bedge\b"`
outside `docs/packets/`, CSS colour names left out: before 27 lines in 9 files (the edge Caddy in `bootstrap.sh`,
`compose.edge.yml`, `deploy/README.md`, `test_deploy.py`, the privacy policy's «DigitalOcean in the Netherlands»);
after 11, all of them the egress networks `edge-prod/stand/odoo` (kept, see Design) or comments saying Caddy is
*not* in them. Old IP addresses and DigitalOcean: 0. Also changed: `apps-watchdog` (`apps-<site>.log`),
`apps-backup` and its unit (local dumps), `compose.app.yml` (comments), `cli.py` (the comment on X-Forwarded-For),
`deploy/README.md` (layout, known hosts, backups), the privacy policy (netcup, Germany; the 14-day copy on the same
server). Removed: `Caddyfile`, `compose.edge.yml`, `daemon.json`, `sshd-alnuzum.conf`, `jail-sshd.local`,
`20auto-upgrades`, `52alnuzum-unattended`, `deploy/backup-host/`.

**f) Live E2E (14.12, run 49346392425).** The body of the 400, asked from the platform's own containers on prod and on
the stand (`max_tokens` 5, model `claude-opus-5-5`, both channels as `model.py` builds them): the subscription token
answers `OK`; the key answers `400 invalid_request_error: Your credit balance is too low to access the Anthropic API`.
The order-to-deal client goes by the token first and by the key when the token is refused (401/403/429/529 or «out of
usage»), so on 14.12 at 17:20 the token was refused (the plan's limit at that hour) and the key, out of credit, gave
the 400 → `e_model_busy`. On 13.12 the token answered and the run was green. Not the repository: the key's balance.
Production is touched the same way: while the token answers, the demo works; when the plan's limit is reached, every
model call of the platform (orders, voice, contracts, mail) fails until the balance is topped up.

**Uptime.** The scheduled `uptime.yml` is green after the move (13.12 00:13, 13.12 13:29, 14.12 04:31, 14.12 21:28).

## Gate (local, as `ci.yml` runs it)

```
ruff check .                     All checks passed!
ruff format --check .            192 files already formatted
mypy (the ci.yml list)           Success: no issues found in 150 source files
bandit -c pyproject.toml …       0 issues (rc 0)
pip-audit --strict               No known vulnerabilities found   (after filelock 4.2.9 → 4.6.1; before: CVE-2026-144381, CVE-2026-144388)
pytest --cov (Postgres 16)       1019 passed, 1 skipped, 25 deselected in 470.89s; coverage 90.85 % (gate 90 %)
shellcheck -S warning            bootstrap.sh apps-deploy apps-watchdog apps-backup: 0 findings
                                 (info only: SC2012 in apps-deploy:73 and apps-backup:22, as on the server; SC1091 in apps-watchdog:13, as before)
docker compose config            compose.app.yml + compose.host-prod.yml → 127.0.0.1:18110→8000, networks edge, internal
                                 compose.app.yml + compose.host-stand.yml → 127.0.0.1:18111→8000
                                 compose.odoo.yml + compose.host-odoo.yml → 127.0.0.1:18112→8069
```

## Rulings

- Ruling: `bootstrap.sh` keeps only the platform's part and the hardening files leave — the server is shared, its
  owner keeps ssh, ufw (with the rules for uid 2601), fail2ban, updates, `daemon.json` and Caddy, and the old script
  would overwrite them, fail on 80/443 and delete the owner's user `deploy` (uid 1000) — cost: a fresh dedicated
  server would need its hardening from elsewhere (git history holds the old files).
- Ruling: `deploy/backup-host` leaves the repository — the backup host is gone and `apps-backup` on the server keeps the
  dumps locally — cost: an off-server copy depends on the administrator's own job (`do-backup alnuzum-apps`, 30 days).
- Ruling: the header comments of `compose.host-prod/stand.yml`, `apps-watchdog`, `apps-backup` and `alnuzum-apps.caddy`
  in the repository leave out the old addresses, so they differ from the server in comments only — the next
  `bootstrap.sh` run brings them over — cost: `diff` against the server is not empty for these four (comments only).
- Ruling: the server's `/srv/apps/compose.app.yml`, older than the repository, is left as it is — the container gets
  the whole `.env` through `env_file`, the difference is three explicit names and comments — cost: none until the next
  `bootstrap.sh` run.
- Ruling: no iptables owner-match rule «only caddy and root to 127.0.0.1:1811x» — the users that reach the loopback
  port (deploy 1000, deploy-prod, deploy-stand) are in the docker group, root's equal anyway, uid 2601 is cut off by
  ufw (the move's probe: 000), and Caddy never takes X-Forwarded-For from the client, so a forged client address is not
  reachable — cost: a future user on the host outside the docker group would need that rule.
- Ruling: the refusal of the model is still logged by status and class only — Anthropic's message may quote the request
  (an order's text); the cause was found by a probe instead — cost: the next such cause needs a probe again.
- Ruling: the privacy policy now says what is verified (netcup, Germany, a 14-day copy on the same server without the
  keys) — the administrator's off-server copy (`do-backup alnuzum-apps`, 30 days) also takes `/srv/apps` with the
  `.env` files, i.e. `SECRET_KEYS` next to a dump, which contradicts «ключей шифрования нет … в её резервных копиях»
  of the section «Защита» — the owner decides: keep the `.env` files out of that copy, or change the policy.

## For the owner

- Top up the API key's balance (or replace the key) in GitHub (`ANTHROPIC_API_KEY`, repository and both environments)
  and on the server: without it every model call fails whenever the subscription token is refused.
- The off-server copy keeps `SECRET_KEYS` next to the database (see the last Ruling).
