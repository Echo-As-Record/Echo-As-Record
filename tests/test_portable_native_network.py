"""Synthetic account and real loopback-only Uvicorn HTTP/TLS generations."""

import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.portable_bootstrap import initialize, installation_port

from deploy.portable.native import lifecycle, site_config
from deploy.portable.native.web_listener import WebLoop, bind_web, verify_tls


def load(tmp_path, text, **kwargs):
    path = tmp_path / "site.toml"
    path.write_text(text)
    path.chmod(0o600)
    return site_config.load({"HOME": str(tmp_path)}, path, None, None, **kwargs)


@pytest.mark.parametrize(
    "text",
    [
        'bind = "0.0.0.0"',
        'bind = "::"\nexternal_origin = "https://ear.example.test"',
        'bind = "192.0.2.1"',
        'bind = "::ffff:127.0.0.1"',
        'bind = "::1%lo"',
        'bind = "localhost"',
        'bind = "127.0.0.1:1"',
        "bind = 1",
        "tls = {}",
        'tls = {cert_file="/a",key_file="/b"}',
        'external_origin = "https://ear.example.test"\ntls = {cert_file="/a"}',
        'external_origin = "https://ear.example.test"\ntls = {cert_file="/a",key_file="b"}',
        'external_origin="https://ear.example.test"\ntls={cert_file="/a",key_file="/b",extra=1}',
    ],
)
def test_invalid_binding_never_falls_back(tmp_path, text):
    with pytest.raises(site_config.ConfigError):
        load(tmp_path, "[server]\n" + text)


def test_web_binding_precedence_and_protocol_families(tmp_path):
    assert load(tmp_path, "").url == "http://127.0.0.1:18186"
    site = load(tmp_path, 'server.bind="::1"\nserver.port=80')
    assert site.url == "http://[::1]"
    env = {"HOME": str(tmp_path), "EAR_BIND": "127.0.0.2"}
    args = (env, tmp_path / "site.toml", None, None)
    assert site_config.load(*args).url == "http://127.0.0.2"
    assert site_config.load(*args, bind="127.0.0.1").url == "http://127.0.0.1"
    assert "EAR_BIND" not in site_config.load(*args).env
    for bind in ("0.0.0.0", "::", "192.0.2.1"):
        direct = load(
            tmp_path,
            f'''[server]
bind = "{bind}"
port = 20001
external_origin = "https://ear.example.test:20001"
[server.tls]
cert_file = "/private/cert.pem"
key_file = "/private/key.pem"
''',
        )
        assert direct.bind == bind and direct.url == direct.origin
    if socket.has_ipv6:
        try:
            web = bind_web(replace(site, port=0))
        except OSError:
            pytest.skip("IPv6 loopback unavailable")
        with web:
            assert web.getsockname()[0] == "::1"
            assert web.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1


@pytest.fixture
def tls_site(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("openssl needed to create an ephemeral test certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=ear.example.test",
            "-addext",
            "subjectAltName=DNS:ear.example.test",
            "-keyout",
            key,
            "-out",
            cert,
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    key.chmod(0o600)
    return load(
        tmp_path,
        f'''[server]
port = 20001
external_origin = "https://ear.example.test:20001"
[server.tls]
cert_file = "{cert}"
key_file = "{key}"
''',
    )


def test_tls_preflight_is_private_and_checks_name(tls_site, tmp_path):
    cert, key = tls_site.tls
    contexts = tls_site.contexts()
    verify_tls(contexts, tls_site.url)
    with pytest.raises(ssl.SSLCertVerificationError):
        verify_tls(contexts, "https://other.example.test")
    key.chmod(0o644)
    with pytest.raises(site_config.ConfigError):
        tls_site.contexts()
    key.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(key)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, mode=0o600)
    for unsafe in (link, fifo, cert, tmp_path / "missing"):
        with pytest.raises(site_config.ConfigError) as error:
            replace(tls_site, tls=(cert, unsafe)).contexts()
        assert str(tmp_path) not in str(error.value)


def test_web_only_reload_keeps_identity_and_rejects_bad_replacements(tmp_path, tls_site):
    data, config, handoff = (tmp_path / leaf for leaf in ("data", "config", "handoff"))
    for path in (data, config, handoff):
        path.mkdir(mode=0o700)
    cfg, owner = config / "api.json", handoff / "owner.json"
    initialize(data, cfg, owner, 18187)
    baseline = cfg.read_bytes(), owner.read_bytes()
    token = json.loads(baseline[1])["credential"]
    first = load(tmp_path, "")
    web = bind_web(replace(first, port=0))
    first = replace(first, port=web.getsockname()[1])
    initialize(data, cfg, owner, installation_port(cfg, first.port))
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        reserved.listen()
        port = reserved.getsockname()[1]
        direct = replace(tls_site, port=port, origin=f"https://ear.example.test:{port}")
        refused = threading.Event()

        class Log:
            def write(self, message, level="info"):
                if level == "error":
                    refused.set()

        def read_site():
            contexts = direct.contexts()
            verify_tls(contexts, direct.url)
            return direct, contexts

        def make_app(*, listener_origin, https_origin):
            doc = json.loads(baseline[0])
            doc["server"]["external_https_origin"] = https_origin
            return create_multiuser_app(
                MultiuserSettings.model_validate(doc), listener_origin=listener_origin
            )

        control = lifecycle.Control(first.port, Log(), None)
        loop = WebLoop(control, read_site, make_app)
        control.runtime = loop, lambda: ({}, True, True)
        address = lifecycle.control_address(data)

        def wait_for(site, old=None):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if control.ready and loop.started and loop.server is not old:
                    status = lifecycle.status(address)
                    if status.get("url") == site.url and status["status"] == "running":
                        return
                time.sleep(0.02)
            pytest.fail("listener did not become ready")

        def exercise():
            try:
                wait_for(first)
                original = loop.server
                assert lifecycle.request(address, b"reload") == b"requested"
                assert refused.wait(5)
                assert loop.server is original and lifecycle.web_live(first.port)
                reserved.close()
                assert lifecycle.request(address, b"reload") == b"requested"
                wait_for(direct, original)
                assert not lifecycle.web_live(first.port)
                generation = loop.server
                # Same address: reuse socket and replace the TLS context.
                assert lifecycle.request(address, b"reload") == b"requested"
                wait_for(direct, generation)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.connect()
                    conn.sock = direct.contexts()[1].wrap_socket(
                        conn.sock, server_hostname="ear.example.test"
                    )
                    conn.request(
                        "GET",
                        "/v1/me",
                        headers={
                            "Host": f"ear.example.test:{port}",
                            "Authorization": f"Bearer {token}",
                        },
                    )
                    reply = conn.getresponse()
                    assert reply.status == 200 and json.loads(reply.read())["subject"] == "owner"
                finally:
                    conn.close()
                assert (cfg.read_bytes(), owner.read_bytes()) == baseline
            finally:
                loop.should_exit = True

        with (
            lifecycle.channel() as operation,
            control.listen(address, operation),
            ThreadPoolExecutor(1) as pool,
        ):
            test = pool.submit(exercise)
            loop.run(
                first,
                None,
                web,
                make_app(listener_origin=first.url, https_origin=None),
            )
            test.result()
