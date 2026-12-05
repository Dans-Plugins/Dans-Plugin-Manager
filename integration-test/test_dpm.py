#!/usr/bin/env python3
"""Integration test harness for Dans Plugin Manager.

Deploys the DPM JAR to a live OMCSI Spigot server via REST API and
asserts that key commands produce the expected console output.

Required environment variables:
  OMCSI_DEPLOY_TOKEN    Bearer token accepted by the OMCSI REST API
  DPM_JAR_PATH          Path to the built DansPluginManager-*.jar

Optional:
  DPM_GITHUB_TOKEN      GitHub token seeded as DPM's githubToken (the workflow passes GITHUB_TOKEN).
                        Without it DPM shares the runner IP's 60-requests-per-hour anonymous budget,
                        and 5 of 14 scheduled runs (2026-11-20..12-05) failed on "could not reach GitHub".
  OMCSI_API_BASE        Base URL of the OMCSI REST API (default: http://localhost:8092)
  OMCSI_CONTAINER_NAME  Docker container name for log reading (default: open-mc-server)
"""

import datetime
import os
import subprocess
import sys
import time

import requests

API_BASE = os.getenv("OMCSI_API_BASE", "http://localhost:8092")
TOKEN = os.environ["OMCSI_DEPLOY_TOKEN"]
JAR_PATH = os.environ["DPM_JAR_PATH"]
CONTAINER = os.getenv("OMCSI_CONTAINER_NAME", "open-mc-server")
GITHUB_TOKEN = os.getenv("DPM_GITHUB_TOKEN", "").strip()
# Lines DPM logs when a GitHub lookup failed for a reason outside the plugin (rate limit, network).
GITHUB_TRANSIENT = ("could not reach GitHub", "GitHub rate limit reached")

_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _api(method, path, **kwargs):
    resp = requests.request(
        method, f"{API_BASE}{path}", headers=_HEADERS, timeout=30, **kwargs
    )
    resp.raise_for_status()
    return resp


def wait_until_running(timeout=300, poll_interval=10, label="server"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if _api("GET", "/api/server/status").json().get("running"):
                print(f"  {label} ready.")
                return
        except Exception as exc:
            print(f"  status check error: {exc}")
        remaining = int(deadline - time.time())
        print(f"  waiting for {label} ({remaining}s remaining)...")
        time.sleep(poll_interval)
    sys.exit(f"Timed out waiting for {label}")


def send_command(cmd):
    """Send a console command and return a timestamp cursor for scoped log assertions."""
    # Subtract 1 s so logs emitted in the same second as the command are included.
    cursor = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
    requests.post(
        f"{API_BASE}/api/server/command",
        headers={**_HEADERS, "Content-Type": "text/plain; charset=utf-8"},
        data=cmd.encode("utf-8"),
        timeout=30,
    ).raise_for_status()
    print(f"  > {cmd}")
    return cursor


def _docker_logs(cursor=None, tail=500):
    """Return container log output, scoped to lines after *cursor* when provided."""
    cmd = ["docker", "logs"]
    if cursor is not None:
        cmd += ["--since", cursor.isoformat()]
    else:
        cmd += ["--tail", str(tail)]
    cmd.append(CONTAINER)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    # Minecraft server output may appear on either stream depending on the wrapper
    return result.stdout + result.stderr


def assert_log_contains(expected, cursor=None, tail=500, retries=6, delay=5):
    for attempt in range(1, retries + 1):
        if expected in _docker_logs(cursor=cursor, tail=tail):
            print(f"  PASS: found {expected!r}")
            return
        if attempt < retries:
            print(f"  attempt {attempt}: {expected!r} not in logs yet, retrying in {delay}s...")
            time.sleep(delay)
    print("--- last container logs ---")
    print(_docker_logs(cursor=cursor, tail=tail))
    sys.exit(f"FAIL: {expected!r} not found after {retries} attempts")


def _find_any(candidates, cursor=None, tail=500, retries=6, delay=5):
    """The first candidate found in the logs within the retries, or None."""
    for attempt in range(1, retries + 1):
        log = _docker_logs(cursor=cursor, tail=tail)
        for expected in candidates:
            if expected in log:
                print(f"  PASS: found {expected!r}")
                return expected
        if attempt < retries:
            print(f"  attempt {attempt}: none of {candidates!r} in logs yet, retrying in {delay}s...")
            time.sleep(delay)
    return None


def assert_log_contains_any(candidates, cursor=None, tail=500, retries=6, delay=5):
    if _find_any(candidates, cursor=cursor, tail=tail, retries=retries, delay=delay) is None:
        print("--- last container logs ---")
        print(_docker_logs(cursor=cursor, tail=tail))
        sys.exit(f"FAIL: none of {candidates!r} found after {retries} attempts")


def command_expecting_github(cmd, candidates, retries=8, delay=5, wait_before_retry=60):
    """Send a command that talks to GitHub and wait for one of `candidates`. When DPM logged a
    transient GitHub failure instead (rate limit, network), send it once more after a pause:
    the scheduled run tests DPM, not GitHub's availability. Returns the cursor of the attempt
    that passed."""
    cursor = send_command(cmd)
    if _find_any(candidates, cursor=cursor, retries=retries, delay=delay) is not None:
        return cursor
    log = _docker_logs(cursor=cursor)
    if not any(t in log for t in GITHUB_TRANSIENT):
        print("--- last container logs ---")
        print(log)
        sys.exit(f"FAIL: none of {candidates!r} found after {retries} attempts")
    print(f"  GitHub was unreachable or rate limited; retrying {cmd!r} once in {wait_before_retry}s...")
    time.sleep(wait_before_retry)
    cursor = send_command(cmd)
    assert_log_contains_any(candidates, cursor=cursor, retries=retries, delay=delay)
    return cursor


def seed_usage_reporting_tags():
    """Mark this server's usage reports as CI before the plugin first starts.

    DPM reports usage events to the author's trace service, and without this
    every CI run would be indistinguishable from a real installation. The
    plugin reads an optional usage-reporting.tags map from its config.yml and
    attaches it to every event; seeding {ci: "true"} here, after the server
    has finished its own setup (it wipes /mcserver only while empty, so this
    must not run before wait_until_running) and before the jar is deployed,
    means the very first startup event already carries the tag. DPM's config
    initialisation keeps unknown keys when it fills in its defaults.
    """
    write_config(GITHUB_TOKEN)
    print("  usage-reporting.tags.ci seeded" + (" with a githubToken." if GITHUB_TOKEN else " (no githubToken)."))


def write_config(token):
    """DPM's config.yml: the CI usage tag, plus `githubToken` when one is given. Written through
    stdin, so the token never appears in a process list or the log."""
    config = "usage-reporting:\n  tags:\n    ci: \"true\"\n"
    if token:
        config += f"githubToken: \"{token}\"\n"
    subprocess.run(
        [
            "docker", "exec", "-i", CONTAINER, "sh", "-c",
            "mkdir -p /mcserver/plugins/DansPluginManager"
            " && cat > /mcserver/plugins/DansPluginManager/config.yml",
        ],
        input=config,
        text=True,
        check=True,
    )


def deploy_jar(path):
    with open(path, "rb") as jar:
        _api(
            "POST",
            "/api/plugins/deploy",
            data={"pluginName": "DansPluginManager.jar"},
            files={"file": ("DansPluginManager.jar", jar, "application/java-archive")},
        )
    print(f"  deployed {path}")


def main():
    print("=== DPM Integration Tests ===\n")

    print("[1] Waiting for Spigot server to start...")
    wait_until_running(timeout=300)

    print("\n[2] Seeding config so usage reports from this run are tagged ci=true...")
    seed_usage_reporting_tags()

    print("\n[2b] Deploying DPM JAR...")
    deploy_jar(JAR_PATH)

    print("\n[3] Reloading server to activate plugin...")
    send_command("reload confirm")
    time.sleep(15)
    wait_until_running(timeout=120, label="server after reload")

    print("\n[4] /dpm list — confirm plugin loaded and command routes correctly...")
    cursor = send_command("dpm list")
    assert_log_contains("=== Plugins", cursor=cursor)

    # Test dependency auto-install: currencies hard-depends on medievalfactions, which is
    # not yet installed. DPM should detect this and download medievalfactions automatically.
    print("\n[5] /dpm get currencies — confirm hard-dependency auto-install...")
    cursor = command_expecting_github(
        "dpm get currencies",
        ["Downloaded medievalfactions", "medievalfactions already up to date", "medievalfactions v"],
    )
    assert_log_contains("Also downloading required dependency", cursor=cursor, retries=3, delay=3)
    assert_log_contains("Done:", cursor=cursor, retries=8, delay=5)

    print("\n[6] /dpm remove medievalfactions --confirm — confirm file deletion...")
    cursor = send_command("dpm remove medievalfactions --confirm")
    assert_log_contains("Removed medievalfactions", cursor=cursor)

    print("\n[7] /dpm list installed — confirm filter shows only installed plugins...")
    cursor = send_command("dpm list installed")
    assert_log_contains("=== Installed Plugins", cursor=cursor)

    print("\n[8] /dpm list available — confirm filter shows only uninstalled plugins...")
    cursor = send_command("dpm list available")
    assert_log_contains("=== Available Plugins", cursor=cursor)

    print("\n[9] /dpm get medievalfactions — confirm standard download...")
    command_expecting_github("dpm get medievalfactions", ["Downloaded", "already up to date"])

    print("\n[10] /dpm search faction — confirm registry search...")
    cursor = send_command("dpm search faction")
    assert_log_contains("=== Search Results", cursor=cursor)

    print("\n[11] /dpm get nonexistentplugin — confirm error path...")
    cursor = send_command("dpm get nonexistentplugin")
    assert_log_contains("Plugin not found: nonexistentplugin", cursor=cursor)

    print("\n[12] /dpm stats — confirm stats output includes available plugin count...")
    cursor = send_command("dpm stats")
    assert_log_contains("Available plugins:", cursor=cursor)

    print("\n[13] /dpm get medievalfactions --experimental — confirm the experimental channel path...")
    # Until every plugin repository publishes a rolling main-branch prerelease, the only outcome
    # this can rely on is the "nothing published" path. Once a repo is publishing, "Downloaded"
    # becomes reachable here too — both are accepted so this step does not break on the rollout.
    command_expecting_github(
        "dpm get medievalfactions --experimental",
        [
            "has no experimental build published yet",
            "Downloaded",
            "already up to date",
        ],
    )

    print("\n[14] /dpm get medievalfactions --bogus — confirm unknown options are rejected...")
    cursor = send_command("dpm get medievalfactions --bogus")
    assert_log_contains("Unknown option: --bogus", cursor=cursor)

    print("\n[15] /dpm get medievalfactions --experimental --stable — confirm conflicting flags are rejected...")
    cursor = send_command("dpm get medievalfactions --experimental --stable")
    assert_log_contains("--experimental and --stable cannot be used together", cursor=cursor)

    # medievalfactions and currencies are installed by this point, so the check makes real
    # GitHub lookups. The header is printed whatever each plugin's status turns out to be.
    # It runs before [17], which takes the token away.
    print("\n[16] /dpm list outdated — confirm the read-only staleness check routes and completes...")
    cursor = send_command("dpm list outdated")
    assert_log_contains("=== Outdated Plugins", cursor=cursor, retries=8, delay=5)

    # With the token cleared, a reload must re-apply the settings and repeat the empty-token
    # warning that startup logs — the one place an operator hears about the 60-requests-per-hour
    # ceiling before an update run hits it. Last, so no GitHub lookup runs without the token.
    print("\n[17] /dpm reload without a githubToken — confirm the config reloads and the empty-token warning is logged...")
    write_config("")
    cursor = send_command("dpm reload")
    assert_log_contains("DPM config reloaded", cursor=cursor)
    assert_log_contains("githubToken is not set", cursor=cursor)

    print("\n=== All integration tests passed ===")


if __name__ == "__main__":
    main()
