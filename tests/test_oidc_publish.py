"""Tests for native PyPI Trusted Publishing OIDC token exchange and upload."""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from release_ops.oidc_publish import (
    OidcPublishEndpoints,
    PyPIOidcPublishError,
    publish_distributions_via_oidc,
    request_github_oidc_jwt,
)


class _LocalOidcHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        auth = self.headers.get("Authorization", "")
        if auth != "bearer gh-req-secret" or "audience=pypi" not in self.path:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error":"bad auth or audience"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"value": "eyJ.fake.jwt"}).encode("utf-8"))

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if payload.get("token") != "eyJ.fake.jwt":
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b'{"message":"invalid jwt"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"token": "pypi-minted-short-lived"}).encode("utf-8"))

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args


def test_publish_distributions_via_oidc_exchanges_jwt_and_masks_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wheel = tmp_path / "pkg-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")

    server = HTTPServer(("127.0.0.1", 0), _LocalOidcHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    recorded: list[tuple[tuple[Path, ...], str, str]] = []

    def _fake_upload(
        dists: Sequence[Path],
        token: str,
        upload_url: str,
        env: object,
    ) -> None:
        del env
        recorded.append((tuple(dists), token, upload_url))

    try:
        publish_distributions_via_oidc(
            (wheel,),
            endpoints=OidcPublishEndpoints(
                audience="pypi",
                mint_token_url=f"http://127.0.0.1:{port}/mint",
                repository_upload_url="https://upload.pypi.org/legacy/",
            ),
            environ={
                "ACTIONS_ID_TOKEN_REQUEST_URL": f"http://127.0.0.1:{port}/token?foo=1",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "gh-req-secret",
                "GITHUB_ACTIONS": "true",
            },
            uploader=_fake_upload,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert recorded == [((wheel,), "pypi-minted-short-lived", "https://upload.pypi.org/legacy/")]
    assert "::add-mask::pypi-minted-short-lived" in capsys.readouterr().out


def test_request_github_oidc_jwt_requires_id_token_env() -> None:
    with pytest.raises(PyPIOidcPublishError, match="id-token: write"):
        request_github_oidc_jwt({})
