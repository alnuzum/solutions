"""A setting added in the repository reaches the container of the next deploy with no step on the server.

The chain: the job's environment (ci.yml) → ``ci-deploy.sh`` (the names it sends) → ``apps-deploy env`` (the
names it accepts, checked with bash itself) → ``.env`` → ``compose.app.yml`` (``env_file``) → the container.
"""

import re
import shutil
import subprocess  # nosec B404: bash with fixed arguments
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"


def _sent_names() -> list[str]:
    script = (DEPLOY / "ci-deploy.sh").read_text()
    block = script[script.index("for key in ") : script.index("; do", script.index("for key in "))]
    return block.removeprefix("for key in ").replace("\\\n", " ").split()


def _accepted(names: list[str]) -> dict[str, bool]:
    """Each name through the very test ``apps-deploy env`` applies to a line (taken from the script)."""
    lines = (DEPLOY / "server" / "apps-deploy").read_text().splitlines()
    rules = "\n".join(line for line in lines if line.startswith(("ALLOWED=", "DENIED=", "SAFE_VALUE=")))
    used = next(line for line in lines if '"$key" =~ $ALLOWED' in line)
    test = re.search(r"\[\[ .*? \]\]", used)
    assert test, used
    check = (
        'for key in "$@"; do line="$key=1"; value=1; '
        f'if {test.group(0)}; then echo "$key 1"; else echo "$key 0"; fi; done'
    )
    bash = shutil.which("bash")
    assert bash
    out = subprocess.run(  # noqa: S603  # nosec B603
        [bash, "-c", f"{rules}\n{check}", "check", *names], capture_output=True, text=True, check=True
    ).stdout
    return {k: v == "1" for k, v in (line.split() for line in out.splitlines())}


def test_every_name_the_deploy_sends_is_accepted_by_the_server() -> None:
    names = _sent_names()
    assert {
        "VOICE_USD_PER_DAY",
        "VOICE_STT_MINUTES_PER_DAY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_OAUTH_TOKEN",
        "ELEVENLABS_API_KEY",
    } <= set(names)
    assert all(_accepted(names).values()), [k for k, ok in _accepted(names).items() if not ok]


def test_a_setting_never_seen_before_needs_no_change_on_the_server() -> None:
    assert _accepted(["SOME_NEW_SETTING_2027"]) == {"SOME_NEW_SETTING_2027": True}


@pytest.mark.parametrize(
    "name",
    [
        "APP_ENV",
        "PUBLIC_URL",
        "IMAGE_TAG",
        "DATABASE_URL",
        "PATH",
        "LD_PRELOAD",
        "PYTHONPATH",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "DOCKER_HOST",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "SSLKEYLOGFILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "OPENSSL_CONF",
        "HOME",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "PYTHONSAFEPATH",
        "LD_LIBRARY_PATH",
        "GCONV_PATH",
        "GLIBC_TUNABLES",
        "MALLOC_ARENA_MAX",
        "UV_INDEX_URL",
        "PIP_INDEX_URL",
        "VIRTUAL_ENV",
        "BASH_ENV",
        "ENV",
        "HOSTALIASES",
        "RES_OPTIONS",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_LOG",
        "ANTHROPIC_CUSTOM_HEADERS",
        "PGSSLMODE",
        "PGSSLROOTCERT",
        "PGPASSFILE",
        "PGHOST",
        "PGOPTIONS",
        "PGSERVICEFILE",
        "WEB_CONCURRENCY",
        "lower",
        "A",
    ],
)
def test_names_that_change_how_things_run_are_refused(name: str) -> None:
    assert _accepted([name]) == {name: False}


def test_the_container_gets_the_whole_env_file() -> None:
    compose = yaml.safe_load((DEPLOY / "server" / "compose.app.yml").read_text())
    assert compose["services"]["platform"]["env_file"] == ["/srv/apps/${APP_ENV:?}/.env"]


def test_every_setting_of_the_deploy_jobs_is_sent() -> None:
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    sent = set(_sent_names())
    for job in ("deploy-stand", "deploy-prod"):
        step = next(s for s in ci["jobs"][job]["steps"] if s.get("name") == "Build, ship, start")
        app = {k for k in step["env"] if not k.startswith("DEPLOY_")}
        assert app <= sent, sorted(app - sent)
        assert re.search(r"ci-deploy\.sh (stand|prod)", step["run"])


def test_every_deploy_keeps_the_loopback_port_the_host_caddy_proxies_to() -> None:
    """Caddy runs on the host: a deploy without compose.host-<env>.yml would start the platform with no port."""
    script = (DEPLOY / "server" / "apps-deploy").read_text()
    compose = next(line for line in script.splitlines() if line.startswith("COMPOSE=("))
    assert '-f "/srv/apps/compose.host-$ENV_NAME.yml"' in compose
    caddy = (DEPLOY / "server" / "alnuzum-apps.caddy").read_text()
    for name, service, port, inner in (("prod", "platform", 18110, 8000), ("stand", "platform", 18111, 8000),
                                       ("odoo", "odoo", 18112, 8069)):  # fmt: skip
        host = yaml.safe_load((DEPLOY / "server" / f"compose.host-{name}.yml").read_text())
        assert host["services"][service]["ports"] == [f"127.0.0.1:{port}:{inner}"], name
        assert f"reverse_proxy 127.0.0.1:{port}\n" in caddy, name


def test_the_access_log_drops_every_header_that_carries_a_secret() -> None:
    caddy = (DEPLOY / "server" / "alnuzum-apps.caddy").read_text()
    for header in ("Referer", "X-Telegram-Bot-Api-Secret-Token"):
        assert f"request>headers>{header} delete" in caddy
    assert 'request>uri regexp "\\?.*$" "?_"' in caddy


def test_the_caddy_site_reaches_a_reload_only_when_it_validates() -> None:
    """Caddy on the host serves the server's other sites too: a broken site file must not stop them."""
    boot = (DEPLOY / "server" / "bootstrap.sh").read_text()
    put = boot.index('install -m 0644 "$HERE/alnuzum-apps.caddy" /etc/caddy/sites.d/alnuzum-apps.caddy')
    check = boot.index("caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile")
    assert put < check < boot.index("systemctl reload caddy")
    for name in ("compose.app.yml", "compose.odoo.yml", "compose.host-prod.yml", "compose.host-stand.yml"):
        assert name in boot


def test_the_paid_voice_job_does_not_run_on_a_push_of_documents() -> None:
    e2e = yaml.safe_load((ROOT / ".github" / "workflows" / "e2e.yml").read_text())
    push = e2e[True]["push"]  # YAML 1.1 reads «on» as true
    assert {"docs/**", "**/*.md"} <= set(push["paths-ignore"])
    assert "push" in e2e["jobs"]["voice-quality"]["if"]  # on a push of code it still runs


def test_the_contract_set_runs_on_a_push_of_code_by_hand_and_not_on_documents() -> None:
    e2e = yaml.safe_load((ROOT / ".github" / "workflows" / "e2e.yml").read_text())
    job = e2e["jobs"]["contracts-quality"]
    assert "push" in job["if"] and "workflow_dispatch" in job["if"] and "schedule" not in job["if"]
    assert {"docs/**", "**/*.md"} <= set(e2e[True]["push"]["paths-ignore"])
    assert "apps/contract-check/tests/test_quality.py" in job["steps"][-1]["run"]


def test_a_contract_and_a_standard_get_the_9_mb_rule_and_the_ceiling_is_sent() -> None:
    """Solution 3 takes drafts up to 8 MB at /{lang}/contracts and standards at /{lang}/contracts/standard/<id>;
    every other POST stays at 1 MB."""
    caddy = (DEPLOY / "server" / "alnuzum-apps.caddy").read_text()
    found = re.findall(r"path_regexp (\S+)", caddy)
    assert len(found) == 2 and found[0] == found[1], found  # @order and the exception in @other
    rule = re.compile(found[0])
    for path in ("/ru/contracts", "/en/contracts", "/ru/contracts/standard/3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e",
                 "/ru/orders", "/en/voice"):  # fmt: skip
        assert rule.match(path), path
    for path in ("/ru/contracts/3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e", "/ru/contracts/standard/x",
                 "/ru/contracts/standard/3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e/x", "/de/contracts"):  # fmt: skip
        assert not rule.match(path), path
    assert "CONTRACTS_USD_PER_DAY" in _sent_names()
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    for job in ("deploy-stand", "deploy-prod"):
        step = next(s for s in ci["jobs"][job]["steps"] if s.get("name") == "Build, ship, start")
        assert step["env"]["CONTRACTS_USD_PER_DAY"] == "${{ vars.CONTRACTS_USD_PER_DAY }}"


def test_a_secret_of_the_live_jobs_reaches_only_the_step_that_needs_it() -> None:
    """A key on the job's level is seen by checkout, setup-uv and every build script ``uv sync`` runs."""
    e2e = yaml.safe_load((ROOT / ".github" / "workflows" / "e2e.yml").read_text())
    for name, job in e2e["jobs"].items():
        assert "secrets." not in str(job.get("env", {})), name
        holders = [s for s in job["steps"] if "secrets." in str(s.get("env", {}))]
        for step in job["steps"]:
            assert "secrets." not in str(step.get("with", {})), name
            if "uses" in step or "pytest" not in str(step.get("run", "")):
                assert step not in holders, (name, step.get("name") or step.get("uses") or step.get("run"))
        if job["steps"][-1].get("env"):
            assert holders == [job["steps"][-1]], name
        for step in holders:  # the environment is built before, with no key in it (narrow check M-7)
            assert step["run"].startswith("uv run --frozen --no-sync "), name
