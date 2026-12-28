"""Native PyPI Trusted Publishing OIDC token exchange and Twine upload.

Avoids nesting ``pypa/gh-action-pypi-publish`` inside composite actions, where
GitHub Actions binds ``GITHUB_ACTION_REPOSITORY`` to the outer composite action
owner/repository rather than ``pypa/gh-action-pypi-publish``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PYPI_MINT_URL = "https://pypi.org/_/oidc/mint-token"
DEFAULT_PYPI_UPLOAD_URL = "https://upload.pypi.org/legacy/"
DEFAULT_PYPI_AUDIENCE = "pypi"


class PyPIOidcPublishError(RuntimeError):
    """Raised when GitHub OIDC token acquisition, PyPI minting, or upload fails."""


@dataclass(frozen=True)
class OidcPublishEndpoints:
    """Endpoints and audience governing one Trusted Publishing exchange."""

    audience: str = DEFAULT_PYPI_AUDIENCE
    mint_token_url: str = DEFAULT_PYPI_MINT_URL
    repository_upload_url: str = DEFAULT_PYPI_UPLOAD_URL


def _append_audience(request_url: str, audience: str) -> str:
    separator = "&" if "?" in request_url else "?"
    encoded_audience = urllib.parse.quote(audience, safe="")
    return f"{request_url}{separator}audience={encoded_audience}"


def _fetch_json_string_field(
    request: urllib.request.Request,
    *,
    field: str,
    stage: str,
    timeout_seconds: float = 30.0,
) -> str:
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            raw_body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise PyPIOidcPublishError(
            f"{stage} failed with HTTP {exc.code}: {detail or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise PyPIOidcPublishError(f"{stage} transport error: {exc.reason}") from exc

    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise PyPIOidcPublishError(f"{stage} returned non-JSON payload.") from exc

    if not isinstance(parsed, dict):
        raise PyPIOidcPublishError(f"{stage} returned unexpected JSON shape.")
    token_value = parsed.get(field)
    if not isinstance(token_value, str) or not token_value.strip():
        raise PyPIOidcPublishError(f"{stage} response missing non-empty {field!r} string.")
    return token_value.strip()


def request_github_oidc_jwt(
    environ: Mapping[str, str],
    *,
    audience: str = DEFAULT_PYPI_AUDIENCE,
) -> str:
    """Fetch a GitHub Actions OIDC JWT for the target Trusted Publisher audience."""
    request_url = environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "").strip()
    request_token = environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "").strip()
    if not request_url or not request_token:
        raise PyPIOidcPublishError(
            "Missing ACTIONS_ID_TOKEN_REQUEST_URL or ACTIONS_ID_TOKEN_REQUEST_TOKEN; "
            "ensure the calling workflow job declares `permissions: id-token: write`."
        )
    full_url = _append_audience(request_url, audience)
    req = urllib.request.Request(
        full_url,
        headers={
            "Authorization": f"bearer {request_token}",
            "Accept": "application/json; api-version=2.0",
            "User-Agent": "OpenHCSDev-release-ops",
        },
        method="GET",
    )
    return _fetch_json_string_field(
        req,
        field="value",
        stage="GitHub Actions OIDC token request",
    )


def mint_pypi_api_token(
    oidc_jwt: str,
    *,
    mint_token_url: str = DEFAULT_PYPI_MINT_URL,
) -> str:
    """Exchange a GitHub OIDC JWT for a short-lived PyPI upload token."""
    body = json.dumps({"token": oidc_jwt}).encode("utf-8")
    req = urllib.request.Request(
        mint_token_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "OpenHCSDev-release-ops",
        },
        method="POST",
    )
    return _fetch_json_string_field(
        req,
        field="token",
        stage="PyPI OIDC token mint",
    )


def upload_distributions_with_twine(
    distributions: Sequence[Path],
    *,
    pypi_api_token: str,
    repository_upload_url: str = DEFAULT_PYPI_UPLOAD_URL,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Upload validated distributions via Twine using environment-scoped credentials."""
    if not distributions:
        raise PyPIOidcPublishError("At least one distribution file is required for upload.")
    missing = [str(path) for path in distributions if not path.is_file()]
    if missing:
        raise PyPIOidcPublishError(f"Distribution file(s) do not exist: {', '.join(missing)}")

    base_env = {
        **(os.environ if environ is None else environ),
        "TWINE_USERNAME": "__token__",
        "TWINE_PASSWORD": pypi_api_token,
    }
    cmd = (
        sys.executable,
        "-m",
        "twine",
        "upload",
        "--non-interactive",
        "--repository-url",
        repository_upload_url,
        *(str(path) for path in distributions),
    )
    completed = subprocess.run(cmd, env=base_env, check=False)
    if completed.returncode != 0:
        raise PyPIOidcPublishError(
            f"twine upload exited with status {completed.returncode}."
        )


def publish_distributions_via_oidc(
    distributions: Sequence[Path],
    *,
    endpoints: OidcPublishEndpoints = OidcPublishEndpoints(),
    environ: Mapping[str, str] | None = None,
    uploader: Callable[[Sequence[Path], str, str, Mapping[str, str]], None] | None = None,
) -> None:
    """End-to-end GitHub OIDC -> PyPI short-lived token -> masked Twine upload."""
    active_env: Mapping[str, str] = os.environ if environ is None else environ
    oidc_jwt = request_github_oidc_jwt(active_env, audience=endpoints.audience)
    pypi_token = mint_pypi_api_token(oidc_jwt, mint_token_url=endpoints.mint_token_url)
    if active_env.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{pypi_token}", flush=True)
    if uploader is not None:
        uploader(distributions, pypi_token, endpoints.repository_upload_url, active_env)
    else:
        upload_distributions_with_twine(
            distributions,
            pypi_api_token=pypi_token,
            repository_upload_url=endpoints.repository_upload_url,
            environ=active_env,
        )
