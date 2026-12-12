"""Independent monitoring contracts; no real GitHub, public site or mail provider."""

from __future__ import annotations

import importlib.util
import json
import re
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
NOW = 1792324800


@pytest.fixture
def module():
    # Host scripts are siblings, not an installed application package.
    sys.path.insert(0, str(ROOT / "deployment"))
    try:
        spec = importlib.util.spec_from_file_location(
            "external_monitor_test", ROOT / "deployment/external_monitor.py"
        )
        assert spec is not None and spec.loader is not None
        result = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(result)
        yield result
    finally:
        sys.path.remove(str(ROOT / "deployment"))


class API:
    repository = "example/project"

    def __init__(self, module):
        self.module = module
        self.calls: list = []
        self.deployment = {
            "id": 10,
            "environment": module.ENVIRONMENT,
            "task": "monitor",
            "sha": "a" * 40,
            "ref": "main",
            "production_environment": False,
            "creator": {"id": 20},
        }
        self.deployments = {10: self.deployment}
        self.status_lists: dict[int, list] = {10: []}
        self.next_id = 100
        self.issue = {
            "number": 30,
            "title": module.TITLE,
            "body": module.MARKER
            + json.dumps({"v": 1, "active": [], "notified": False, "pending": False, "sent_at": 0}),
        }

    def get(self, path):
        status = re.search(r"/deployments/(\d+)/statuses\?per_page=(1|100)$", path)
        if status:
            return self.status_lists[int(status[1])][: int(status[2])]
        if path.endswith("/deployments?environment=gh-random-monitoring&task=monitor&per_page=1"):
            return [next(reversed(self.deployments.values()))]
        deployment = re.search(r"/deployments/(\d+)$", path)
        if deployment:
            return self.deployments[int(deployment[1])]
        if path.endswith("/issues/30"):
            return self.issue
        raise AssertionError(path)

    def post(self, path, body):
        self.calls.append((path, body))
        self.next_id += 1
        if path.endswith("/deployments"):
            value = {"id": self.next_id, "creator": {"id": 20}, "sha": body["ref"], **body}
            self.deployments[value["id"]] = value
            self.status_lists[value["id"]] = []
            return value
        status = re.search(r"/deployments/(\d+)/statuses$", path)
        if status:
            statuses = self.status_lists[int(status[1])]
            if len(statuses) >= 100:
                raise RuntimeError("DeploymentStatus maximum number of statuses")
            value = {
                "id": self.next_id,
                "creator": {"id": 20},
                "created_at": datetime.fromtimestamp(NOW, timezone.utc).isoformat(),
                **body,
            }
            statuses.insert(0, value)
            return value
        return {"id": self.next_id}

    @property
    def statuses(self):
        return self.status_lists[10]

    @statuses.setter
    def statuses(self, value):
        self.status_lists[10] = value

    def patch(self, path, body):
        assert path.endswith("/issues/30")
        self.issue.update(body)
        return self.issue

    def heartbeat(self, **overrides):
        value = {"v": 1, "h": NOW, "c": NOW, "b": NOW, **overrides}
        self.statuses = [
            {
                "state": "success",
                "environment": self.module.ENVIRONMENT,
                "description": json.dumps(value),
                "creator": {"id": 20},
                "created_at": datetime.fromtimestamp(NOW, timezone.utc).isoformat(),
            }
        ]


@pytest.fixture
def api(module):
    return API(module)


@pytest.fixture
def config():
    return {
        "deployment_id": 10,
        "telemetry_creator_id": 20,
        "issue_number": 30,
        "origin": "https://example.com",
        "smtp": {},
    }


def private_json(path: Path, value: Any):
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)


def test_publish_preserves_watermarks_after_failure_and_local_loss(module, api, config, tmp_path):
    state, alerts = tmp_path / "deployments", tmp_path / "alerts"
    state.mkdir(mode=0o700)
    alerts.mkdir(mode=0o700)
    config.update(deployment_state_dir=str(state), alerts_state_dir=str(alerts))
    private_json(
        alerts / "monitor.json",
        {"last_completed_at": datetime.fromtimestamp(NOW, timezone.utc).isoformat()},
    )
    private_json(state / "crawler.json", {"status": "failed", "raw_secret": "never published"})
    api.heartbeat(c=NOW - 1, b=NOW - 2, h=NOW - 3)
    result = module.publish(api, config, NOW)
    assert result == {"v": 1, "h": NOW, "c": NOW - 1, "b": NOW - 2}
    assert len(api.calls[-1][1]["description"]) <= 140
    assert "never" not in str(api.calls)
    assert api.calls[-1][1]["auto_inactive"] is False


def test_unproven_or_future_local_success_refused(module, api, config, tmp_path):
    state, alerts = tmp_path / "deployments", tmp_path / "alerts"
    state.mkdir(mode=0o700)
    alerts.mkdir(mode=0o700)
    config.update(deployment_state_dir=str(state), alerts_state_dir=str(alerts))
    private_json(
        alerts / "monitor.json",
        {"last_completed_at": datetime.fromtimestamp(NOW, timezone.utc).isoformat()},
    )
    for value in (
        {"status": "failed", "cleanup_complete": True},
        {
            "status": "succeeded",
            "cleanup_complete": True,
            "finished_at": datetime.fromtimestamp(NOW + 301, timezone.utc).isoformat(),
        },
    ):
        private_json(state / "backup-success.json", value)
        with pytest.raises(ValueError):
            module.publish(api, config, NOW)
    assert not api.calls


def publish_state(config, tmp_path, instant=NOW):
    state, alerts = tmp_path / "deployments", tmp_path / "alerts"
    state.mkdir(mode=0o700)
    alerts.mkdir(mode=0o700)
    config.update(deployment_state_dir=str(state), alerts_state_dir=str(alerts))
    private_json(
        alerts / "monitor.json",
        {"last_completed_at": datetime.fromtimestamp(instant, timezone.utc).isoformat()},
    )
    return state, alerts


def test_full_legacy_anchor_rotates_without_touching_its_hundred_statuses(
    module, api, config, tmp_path, monkeypatch
):
    publish_state(config, tmp_path)
    api.heartbeat(c=NOW - 100, b=NOW - 200)
    api.statuses = api.statuses * 100
    result = module.publish(api, config, NOW)
    assert result == {"v": 1, "h": NOW, "c": NOW - 100, "b": NOW - 200}
    assert len(api.statuses) == 100
    successor = next(reversed(api.deployments.values()))
    assert successor["payload"] == {
        "format": module.TELEMETRY_FORMAT,
        "root_deployment_id": 10,
        "previous_deployment_id": 10,
        "watermarks": result,
    }
    assert successor["ref"] == api.deployment["sha"]
    assert successor["auto_merge"] is False and successor["required_contexts"] == []
    assert successor["production_environment"] is False
    assert len(api.status_lists[successor["id"]]) == 1
    assert config["deployment_id"] == 10
    monkeypatch.setattr(module, "probe_site_bounded", lambda origin: None)
    assert module.checks(api, config, NOW) == []


def test_repeated_rotation_stays_below_limit_and_preserves_monotonic_watermarks(
    module, api, config, tmp_path
):
    state, alerts = publish_state(config, tmp_path)
    api.heartbeat(h=NOW - 1, c=NOW - 2, b=NOW - 3)
    previous = {"v": 1, "h": NOW - 1, "c": NOW - 2, "b": NOW - 3}
    for offset in range(3 * module.ROTATE_STATUSES + 5):
        private_json(
            alerts / "monitor.json",
            {"last_completed_at": datetime.fromtimestamp(NOW + offset, timezone.utc).isoformat()},
        )
        # Recovered/local-loss state must not erase any previously proven success.
        for name, divisor in (("crawler-success.json", 2), ("backup-success.json", 3)):
            path = state / name
            if offset % 4:
                private_json(
                    path,
                    {
                        "status": "succeeded",
                        "cleanup_complete": True,
                        "finished_at": datetime.fromtimestamp(
                            NOW + offset // divisor, timezone.utc
                        ).isoformat(),
                    },
                )
            elif path.exists():
                path.unlink()
        current = module.publish(api, config, NOW + offset)
        assert all(current[key] >= previous[key] for key in ("h", "c", "b"))
        previous = current
    assert len(api.deployments) == 4
    assert max(map(len, api.status_lists.values())) == module.ROTATE_STATUSES
    assert all(d["payload"]["root_deployment_id"] == 10 for d in list(api.deployments.values())[1:])


def empty_successor(module, api, config, tmp_path):
    publish_state(config, tmp_path)
    api.heartbeat(h=NOW - 1, c=NOW - 2, b=NOW - 3)
    seed = {"v": 1, "h": NOW - 1, "c": NOW - 2, "b": NOW - 3}
    return module.rotate_deployment(api, api.deployment, api.deployment, 20, seed, NOW)


def test_crash_between_rotation_and_first_status_is_recoverable_but_never_healthy(
    module, api, config, tmp_path, monkeypatch
):
    successor = empty_successor(module, api, config, tmp_path)
    monkeypatch.setattr(module, "probe_site_bounded", lambda origin: None)
    assert module.checks(api, config, NOW) == ["telemetry"]
    result = module.publish(api, config, NOW)
    assert result == {"v": 1, "h": NOW, "c": NOW - 2, "b": NOW - 3}
    assert len(api.deployments) == 2
    assert len(api.status_lists[successor["id"]]) == 1
    assert module.checks(api, config, NOW) == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("creator", {"id": 99}),
        ("environment", "production"),
        ("task", "deploy"),
        ("production_environment", True),
        ("ref", "main"),
        ("sha", "b" * 40),
        ("payload", {}),
        ("payload.root_deployment_id", 99),
        ("payload.previous_deployment_id", False),
        ("payload.watermarks", {"v": 1, "h": NOW + 301, "c": NOW, "b": NOW}),
    ],
)
def test_untrusted_newest_deployment_never_falls_back_to_healthy_root(
    module, api, config, tmp_path, monkeypatch, field, value
):
    successor = empty_successor(module, api, config, tmp_path)
    target = successor
    keys = field.split(".")
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value
    api.calls.clear()
    monkeypatch.setattr(module, "probe_site_bounded", lambda origin: None)
    assert module.checks(api, config, NOW) == ["telemetry"]
    with pytest.raises(ValueError):
        module.publish(api, config, NOW)
    assert not api.calls


def test_newest_bad_rotated_status_never_uses_seed_or_healthy_root(
    module, api, config, tmp_path, monkeypatch
):
    successor = empty_successor(module, api, config, tmp_path)
    api.status_lists[successor["id"]] = [{**api.statuses[0], "state": "failure"}]
    api.calls.clear()
    monkeypatch.setattr(module, "probe_site_bounded", lambda origin: None)
    assert module.checks(api, config, NOW) == ["telemetry"]
    with pytest.raises(ValueError):
        module.publish(api, config, NOW)
    assert not api.calls


def test_rotation_cannot_replace_validation_of_the_pinned_root(
    module, api, config, tmp_path, monkeypatch
):
    empty_successor(module, api, config, tmp_path)
    api.deployment["creator"] = {"id": 99}
    monkeypatch.setattr(module, "probe_site_bounded", lambda origin: None)
    assert module.checks(api, config, NOW) == ["telemetry"]
    with pytest.raises(ValueError):
        module.publish(api, config, NOW)


@pytest.mark.parametrize(
    "field,value",
    [
        ("state", "failure"),
        ("creator", {"id": 99}),
        ("environment", "production"),
        ("description", '{"v":1}'),
    ],
)
def test_untrusted_latest_status_never_falls_back(module, api, field, value):
    api.heartbeat()
    api.statuses[0][field] = value
    with pytest.raises(ValueError):
        module.latest(api, 10, 20, NOW)


@pytest.mark.parametrize("bad", [True, -1, 1.1, "123", NOW + 301])
def test_bad_epoch(module, bad):
    with pytest.raises(ValueError):
        module.telemetry({"v": 1, "h": bad, "c": NOW, "b": NOW}, NOW)


def test_external_checks_site_and_each_success_independently(module, api, config, monkeypatch):
    monkeypatch.setattr(module, "probe_site_bounded", lambda origin: None)
    api.heartbeat()
    assert module.checks(api, config, NOW) == []
    api.heartbeat(h=NOW - 10801, c=NOW - 43201, b=NOW - 129601)
    assert module.checks(api, config, NOW) == ["backup", "crawl", "host"]
    monkeypatch.setattr(
        module,
        "probe_site_bounded",
        lambda origin: (_ for _ in ()).throw(OSError("private DNS info")),
    )
    api.statuses = []
    assert module.checks(api, config, NOW) == ["site", "telemetry"]


def test_incident_delivery_retry_cooldown_reminder_and_recovery(module, api, config):
    sent = []

    def sender(*args):
        sent.append(args)

    assert not module.report(api, config, [], NOW, sender)
    assert module.report(api, config, ["site"], NOW, sender)
    assert not module.report(api, config, ["site"], NOW + 10, sender)
    assert module.report(api, config, ["site"], NOW + 21600, sender)
    assert module.report(api, config, [], NOW + 21601, sender)
    assert not module.report(api, config, [], NOW + 21602, sender)
    assert [args[2] for args in sent] == ["failure", "failure", "recovered"]


def test_changed_failure_email_is_retried_even_during_cooldown(module, api, config):
    module.report(api, config, ["site"], NOW, lambda *args: None)

    def broken(*args):
        raise OSError("private mailer output")

    with pytest.raises(OSError):
        module.report(api, config, ["crawl", "site"], NOW + 10, broken)
    assert module.read_ledger(api.issue, NOW + 10)["pending"] is True
    sent = []
    assert module.report(api, config, ["crawl", "site"], NOW + 11, lambda *args: sent.append(args))
    assert len(sent) == 1
    assert not module.read_ledger(api.issue, NOW + 11)["pending"]


def test_unsent_failure_recovers_silently(module, api, config):
    def broken(*args):
        raise OSError()

    with pytest.raises(OSError):
        module.report(api, config, ["site"], NOW, broken)
    assert not module.report(api, config, [], NOW + 1, broken)
    assert not module.read_ledger(api.issue, NOW + 1)["pending"]


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://localhost",
        "https://127.0.0.1",
        "https://example.com:443",
        "https://user@example.com",
        "https://example.com/path",
        "https://example.com?x=1",
    ],
)
def test_origin_is_public_canonical_https(module, url):
    with pytest.raises(ValueError):
        module.public_origin(url)


def test_probe_requires_real_catalog_result_and_never_follows_page_redirects(module, monkeypatch):
    monkeypatch.setattr(module, "public_addresses", lambda host: None)
    calls = []

    def read(url, **kwargs):
        calls.append(url)
        return (
            ("text/html", b"GH Random")
            if url.endswith("/")
            else (
                "application/json",
                b'{"github_id":1,"full_name":"a/b","html_url":"https://github.com/a/b"}',
            )
        )

    monkeypatch.setattr(module, "read_https", read)
    module.probe_site("https://example.com")
    assert len(calls) == 2 and "language=any" in calls[-1]
    monkeypatch.setattr(module, "read_https", lambda url, **kwargs: ("text/html", b"fake"))
    with pytest.raises(ValueError):
        module.probe_site("https://example.com")


def test_enabled_monitor_missing_smtp_fails_closed(module, monkeypatch):
    monkeypatch.delenv("GH_MONITOR_SMTP_CONFIG", raising=False)
    with pytest.raises(ValueError):
        module.smtp_from_environment()


def test_monitor_authenticates_from_environment_without_writing_password(
    module, api, config, tmp_path, monkeypatch
):
    path = tmp_path / "monitor.json"
    private_json(path, {**config, "repository": api.repository})
    monkeypatch.setattr(sys, "argv", ["external_monitor.py", "check", "--config", str(path)])
    monkeypatch.setitem(
        sys.modules,
        "github_api",
        SimpleNamespace(
            Credential=SimpleNamespace(from_env=lambda repository: object()),
            GitHubAPI=lambda *args, **kwargs: api,
        ),
    )
    monkeypatch.setattr(module, "checks", lambda *args: ["site"])
    smtp_config = {
        "smtp_host": "localhost",
        "smtp_port": 587,
        "smtp_security": "starttls",
        "smtp_username": "fixture-user",
        "from_address": "alerts@example.com",
        "to_addresses": ["operator@example.com"],
    }
    monkeypatch.setenv("GH_MONITOR_SMTP_CONFIG", json.dumps(smtp_config))
    monkeypatch.setenv("GH_MONITOR_SMTP_PASSWORD", "fixture-password\n")
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.send_message.return_value = {}
    monkeypatch.setattr(module.notifications.smtplib, "SMTP", lambda *args, **kwargs: smtp)

    def reject_file_write(*args, **kwargs):
        pytest.fail("External SMTP preparation attempted to write a file")

    monkeypatch.setattr(Path, "write_text", reject_file_write)
    monkeypatch.setattr(module.notifications, "atomic_json", reject_file_write)
    assert module.main() == 1  # The simulated outage is reported by exit status.
    assert [call[0] for call in smtp.method_calls if call[0] in {"starttls", "login"}] == [
        "starttls",
        "login",
    ]
    assert smtp.starttls.call_args.kwargs["context"].minimum_version == ssl.TLSVersion.TLSv1_2
    smtp.login.assert_called_once_with("fixture-user", "fixture-password")
    smtp.send_message.assert_called_once()
    assert "fixture-password" not in str(smtp.send_message.call_args.args[0])


def test_publisher_requests_only_deployments_permission(module, api, tmp_path, monkeypatch):
    captured = []

    class Credential:
        def __init__(self, repository, options):
            captured.append((repository, options))

    monkeypatch.setitem(
        sys.modules,
        "github_api",
        SimpleNamespace(Credential=Credential, GitHubAPI=lambda *args, **kwargs: api),
    )
    path = tmp_path / "config.json"
    private_json(
        path,
        {
            "repository": api.repository,
            "credential": {
                "type": "app",
                "app_id": 1,
                "client_id": "Iv1.fixture",
                "installation_id": 2,
                "private_key_file": str(tmp_path / "unused-key"),
                "permissions": {"contents": "read", "deployments": "write"},
            },
        },
    )
    monkeypatch.setattr(sys, "argv", ["external_monitor.py", "publish", "--config", str(path)])
    monkeypatch.setattr(module, "publish", lambda *args: None)
    assert module.main() == 0
    assert captured[0][1]["permissions"] == {"deployments": "write"}
    assert captured[0][1]["client_id"] == "Iv1.fixture"
    private_json(path, {"repository": api.repository, "credential": {"type": "token_file"}})
    assert module.main() == 1


def test_external_failure_and_recovery_are_delivered_over_real_tls(module, api, config, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "external_mail_fixtures", ROOT / "tests/test_notifications.py"
    )
    assert spec is not None and spec.loader is not None
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)
    cert, key = fixtures.certificate.__wrapped__(tmp_path)
    smtp_spec = importlib.util.spec_from_file_location(
        "external_smtp_fixture", ROOT / ".github/scripts/smtp_fixture.py"
    )
    assert smtp_spec is not None and smtp_spec.loader is not None
    smtp = importlib.util.module_from_spec(smtp_spec)
    smtp_spec.loader.exec_module(smtp)
    with smtp.smtp_server(cert, key) as server:
        config["smtp"] = {
            "smtp_host": "127.0.0.1",
            "smtp_port": server.server_address[1],
            "smtp_security": "ssl",
            "smtp_timeout_seconds": 2,
            "smtp_ca_file": str(cert),
            "from_address": "alerts@example.com",
            "to_addresses": ["operator@example.com"],
        }
        assert module.report(api, config, ["backup", "site"], NOW, module.notifications.send_email)
        assert module.report(api, config, [], NOW + 1, module.notifications.send_email)
        server.wait_for_messages(2)
        assert b"failure: external-monitor" in server.messages[0]
        assert b"recovered: external-monitor" in server.messages[1]
        assert not module.read_ledger(api.issue, NOW + 1)["notified"]


def test_private_address_and_missing_catalog_are_failures(module, monkeypatch):
    monkeypatch.setattr(
        module.socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("127.0.0.1", 443))]
    )
    with pytest.raises(ValueError):
        module.public_addresses("example.com")
    monkeypatch.setattr(module, "public_addresses", lambda host: None)

    def read(url, **kwargs):
        return (
            ("text/html", b"GH Random")
            if url.endswith("/")
            else (
                "application/json",
                b'{"detail":"No catalogued repository matches these filters."}',
            )
        )

    monkeypatch.setattr(module, "read_https", read)
    with pytest.raises(ValueError):
        module.probe_site("https://example.com")


def test_https_probe_real_tls_bounded_response_and_redirect_rejection(
    module, tmp_path, monkeypatch
):
    # Reuse the actual loopback TLS certificate fixture builder, not a fake SSL context.
    spec = importlib.util.spec_from_file_location(
        "notification_tests", ROOT / "tests/test_notifications.py"
    )
    assert spec is not None and spec.loader is not None
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)
    cert, key = fixtures.certificate.__wrapped__(tmp_path)
    hosts, sni = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hosts.append(self.headers["Host"])
            self.send_response(302 if self.path == "/redirect" else 200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Location", "https://example.com/private")
            self.end_headers()
            self.wfile.write(b"x" * (1024 * 1024 + 1) if self.path == "/big" else b"GH Random")

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    context.set_servername_callback(lambda connection, name, context: sni.append(name))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(module, "public_addresses", lambda host: ["93.184.216.34"])

    def connect(address, port, timeout):
        assert address == "93.184.216.34"
        return module.socket.create_connection(("127.0.0.1", server.server_port), timeout)

    monkeypatch.setattr(module, "connect_address", connect)
    try:
        origin = f"https://localhost:{server.server_port}"
        assert module.read_https(origin, ca_file=str(cert)) == ("text/html", b"GH Random")
        with pytest.raises(ValueError, match="redirects are refused"):
            module.read_https(origin + "/redirect", ca_file=str(cert))
        with pytest.raises(ssl.SSLCertVerificationError):
            module.read_https(origin)  # Untrusted certificate remains rejected.
        with pytest.raises(ValueError, match="response exceeds limit"):
            module.read_https(origin + "/big", ca_file=str(cert))
        assert hosts and all(host == f"localhost:{server.server_port}" for host in hosts)
        assert sni and all(name == "localhost" for name in sni)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_independent_workflow_is_trusted_serialized_and_least_privilege():
    workflow = yaml.load(
        (ROOT / ".github/workflows/monitor.yaml").read_text(), Loader=yaml.BaseLoader
    )
    assert set(workflow["on"]) == {"schedule", "workflow_dispatch"}
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    job = workflow["jobs"]["monitor"]
    assert job["permissions"] == {"contents": "read", "deployments": "read", "issues": "write"}
    assert (
        job["if"] == "${{ github.ref == 'refs/heads/main' && vars.MONITORING_ENABLED == 'true' }}"
    )
    assert job["environment"] == {"name": "monitoring", "deployment": "false"}
    assert job["timeout-minutes"] == "5"
    assert job["steps"][0]["with"] == {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    for step in job["steps"]:
        if "uses" in step:
            assert len(step["uses"].rsplit("@", 1)[1]) == 40


def test_telemetry_unit_has_no_docker_or_write_access_and_runs_after_local_monitor():
    unit = (ROOT / "deployment/systemd/gh-random-telemetry.service").read_text()
    timer = (ROOT / "deployment/systemd/gh-random-telemetry.timer").read_text()
    assert "ProtectSystem=strict" in unit and "NoNewPrivileges=true" in unit
    assert "ReadWritePaths=" not in unit
    assert "-/run/docker.sock" in unit and "-/etc/gh-random/smtp-password" in unit
    assert "TimeoutStartSec=120s" in unit
    assert "/usr/local/lib/gh-random/external_monitor.py publish" in unit
    assert "OnCalendar=*-*-* *:20:00 UTC" in timer and "Persistent=true" in timer


def test_whole_http_probe_deadline_still_allows_failure_email(
    module, api, config, tmp_path, monkeypatch
):
    # Real subprocess stalls in DNS; the parent must kill/reap it and still report.
    worker = tmp_path / "stalled-probe.py"
    worker.write_text(
        "import socket,time\n"
        "socket.getaddrinfo=lambda *args,**kwargs:time.sleep(30)\n"
        "socket.getaddrinfo('fixture.invalid',443)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "__file__", str(worker))
    monkeypatch.setattr(module, "SITE_TIMEOUT", 1)
    api.heartbeat()
    start = time.monotonic()
    failures = module.checks(api, config, NOW)
    assert failures == ["site"]
    sent = []
    assert module.report(api, config, failures, NOW, lambda *args: sent.append(args))
    assert len(sent) == 1 and sent[0][2] == "failure"
    assert time.monotonic() - start < 5


def test_probe_child_has_no_github_or_smtp_credentials(module, monkeypatch):
    calls = []
    monkeypatch.setenv("GH_TOKEN", "private-token")
    monkeypatch.setenv("GH_MONITOR_SMTP_CONFIG", "private-mailer")
    monkeypatch.setenv("UNRELATED_PRIVATE_SECRET", "private-secret")
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(returncode=0),
    )
    module.probe_site_bounded("https://example.com")
    args, options = calls[0]
    assert args[0][-3:] == ["probe-site", "--origin", "https://example.com"]
    assert options["timeout"] == 35
    assert options["stdout"] == options["stderr"] == module.subprocess.DEVNULL
    assert not any("private-" in value for value in options["env"].values())


def test_validated_public_addresses_are_pinned_without_dns_rebinding(module, monkeypatch):
    resolutions, connections = [], []

    def lookup(*args, **kwargs):
        resolutions.append(args)
        value = "93.184.216.34" if len(resolutions) == 1 else "127.0.0.1"
        return [(2, 1, 6, "", (value, 443))]

    class Socket:
        def settimeout(self, timeout):
            assert timeout == 10

        def connect(self, address):
            connections.append(address)

        def close(self):
            pass

    monkeypatch.setattr(module.socket, "getaddrinfo", lookup)
    monkeypatch.setattr(module.socket, "socket", lambda family: Socket())
    addresses = module.public_addresses("example.com")
    module.connect_address(addresses[0], 443, 10)
    assert len(resolutions) == 1  # The dangerous second hostname lookup never occurs.
    assert connections == [("93.184.216.34", 443)]
    with pytest.raises(ValueError, match="must be public"):
        module.connect_address("127.0.0.1", 443, 10)


def test_pinned_connection_keeps_original_sni_hostname(module, monkeypatch):
    values = []

    class Socket:
        def close(self):
            pass

    raw = Socket()
    monkeypatch.setattr(module, "connect_address", lambda *args: values.append(args) or raw)

    class Context:
        def wrap_socket(self, connection, *, server_hostname):
            assert connection is raw
            values.append(server_hostname)
            return raw

    connection = module.PinnedHTTPS("example.com", 443, "93.184.216.34", Context())
    connection.connect()
    assert values == [("93.184.216.34", 443, 10), "example.com"]
    connection.close()
