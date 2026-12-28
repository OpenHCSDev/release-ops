"""Nominal command-line entry point for OpenHCSDev release-ops."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from release_ops.audit.action_pinning import check_repository_workflows
from release_ops.audit.no_typing_any import ratchet_repository, scan_repository
from release_ops.audit.refactor_r1 import run_r1_cli
from release_ops.audit.wheel_deployment import validate_wheel_deployment
from release_ops.desktop.wheel_signing import sign_wheel, sign_with_powershell
from release_ops.oidc_publish import (
    DEFAULT_PYPI_AUDIENCE,
    DEFAULT_PYPI_MINT_URL,
    DEFAULT_PYPI_UPLOAD_URL,
    OidcPublishEndpoints,
    PyPIOidcPublishError,
    publish_distributions_via_oidc,
)
from release_ops.pypi import (
    materialize_release_files,
    positive_number,
    release_project_apply,
    release_project_resolve,
    validate_local_floors,
    wait_for_published_candidates,
    wait_for_release,
)
from release_ops.readiness import (
    AncestorWorkflowJob,
    AncestorWorkflowRun,
    ReleaseCommandRunner,
    ReleaseCommit,
    ReleaseReadiness,
    ReleaseReadinessError,
    select_successful_job_baseline,
    verify_checked_out_release_tag,
)
from release_ops.versioning import (
    VersionAuthorityError,
    bump_project_version,
    discover_project_identity,
)


def _parse_workflows_json(raw: str) -> tuple[str, ...]:
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not all(
        isinstance(item, str) and item.strip() for item in parsed
    ):
        raise ValueError("workflows must be a JSON array of non-empty workflow names/files.")
    return tuple(item.strip() for item in parsed)


def _cmd_version(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    try:
        if args.version_cmd == "show":
            identity = discover_project_identity(root)
            if args.field == "name":
                print(identity.package_name)
            elif args.field == "version":
                print(identity.version)
            else:
                print(f"{identity.package_name} {identity.version}")
            return 0
        target, path = bump_project_version(
            root,
            args.new_version,
            commit=args.commit,
        )
        print(f"Updated {path.relative_to(root)} to {target}")
        return 0
    except VersionAuthorityError as exc:
        print(f"Version error: {exc}", file=sys.stderr)
        return 1


def _cmd_verify_tag(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    try:
        sha, tag, version, override = verify_checked_out_release_tag(
            root,
            requested_version=args.release_version or None,
        )
    except (ReleaseReadinessError, VersionAuthorityError, ValueError) as exc:
        print(f"Release tag verification failed: {exc}", file=sys.stderr)
        return 1
    payload = {
        "release_sha": sha,
        "release_tag": tag,
        "release_version": version,
        "owner_override": "true" if override else "false",
    }
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as handle:
            for key, value in payload.items():
                handle.write(f"{key}={value}\n")
    print(json.dumps(payload))
    return 0


def _cmd_readiness(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    try:
        workflows = _parse_workflows_json(args.workflows)
        if args.wait_seconds < 0:
            raise ReleaseReadinessError("--wait-seconds must be non-negative.")
        if (args.repository is None) != (args.commit is None):
            raise ReleaseReadinessError("--repository and --commit must be provided together.")
        if args.repository is not None and args.commit is not None:
            runner = ReleaseCommandRunner(root)
            commit = ReleaseCommit.from_sha(args.commit)
            for run_url in commit.successful_workflow_runs(
                args.repository,
                workflows,
                runner,
                wait_seconds=args.wait_seconds,
            ):
                print(run_url)
            return 0
        readiness = ReleaseReadiness.prove(root, required_workflows=workflows)
    except (ReleaseReadinessError, VersionAuthorityError, ValueError) as exc:
        print(f"Release readiness failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"{readiness.identity.package_name} {readiness.package_version} is ready at "
        f"{readiness.repository.commit.sha}."
    )
    for run_url in readiness.workflow_runs:
        print(run_url)
    return 0


def _cmd_cut(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    try:
        workflows = _parse_workflows_json(args.workflows)
        readiness = ReleaseReadiness.prove(root, required_workflows=workflows)
    except (ReleaseReadinessError, VersionAuthorityError, ValueError) as exc:
        print(f"Release aborted: {exc}", file=sys.stderr)
        return 1

    package_version = readiness.package_version
    if not args.yes:
        response = input(
            f"Create release v{package_version} for {readiness.identity.package_name} "
            f"from {readiness.repository.commit.sha}? [y/N] "
        )
        if response.lower() != "y":
            print("Aborted.")
            return 0

    tag = f"v{package_version}"
    try:
        subprocess.run(
            ("git", "-C", str(root), "tag", "-a", tag, "-m", f"Release version {package_version}"),
            check=True,
        )
        subprocess.run(
            ("git", "-C", str(root), "push", readiness.repository.remote, tag),
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        print(f"Release failed: {exc}", file=sys.stderr)
        return 1

    print(f"Created and pushed {tag} from proven commit {readiness.repository.commit.sha}.")
    print(f"Monitor publication at: https://github.com/{readiness.repository.github_repository}/actions")
    return 0


def _cmd_wait_pypi(args: argparse.Namespace) -> int:
    result = wait_for_release(
        args.project,
        args.version.removeprefix("v"),
        timeout_seconds=args.timeout_seconds,
        poll_interval_seconds=args.poll_interval_seconds,
    )
    print(result.detail)
    if result.available and args.wheel_url_output is not None:
        if result.wheel_url is None:
            raise RuntimeError("Available PyPI release probe returned no wheel URL.")
        args.wheel_url_output.write_text(f"{result.wheel_url}\n", encoding="utf-8")
    if result.available and args.release_directory is not None:
        for path in materialize_release_files(
            args.project,
            args.version.removeprefix("v"),
            args.release_directory,
        ):
            print(path)
    return 0 if result.available else 1


def _cmd_check_floors(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    errors = validate_local_floors(root)
    if errors:
        for err in errors:
            print(err)
        return 1
    print("Local candidate versions satisfy all extracted-package requirements.")
    if args.wait_for_pypi:
        pubs = wait_for_published_candidates(
            root,
            timeout_seconds=args.timeout_seconds,
            poll_interval_seconds=args.poll_interval_seconds,
        )
        for pub in pubs:
            print(f"{pub.project.name}=={pub.project.version}: {pub.probe.detail}")
        if any(not pub.probe.available for pub in pubs):
            return 1
        if args.wheel_requirements_output is not None:
            args.wheel_requirements_output.write_text(
                json.dumps([p.verified_wheel_requirement() for p in pubs], separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
    return 0


def _cmd_pin_deps(args: argparse.Namespace) -> int:
    pyproject_path: Path = args.pyproject.resolve()
    if args.pin_cmd == "resolve":
        json.dump(release_project_resolve(pyproject_path), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        pins = json.loads(args.pins.read_text(encoding="utf-8"))
        if not isinstance(pins, dict):
            raise TypeError("Pins file must contain a JSON object.")
        typed_pins = {str(k): str(v) for k, v in pins.items()}
        release_project_apply(pyproject_path, typed_pins)
    return 0


def _cmd_validate_wheel(args: argparse.Namespace) -> int:
    failed = False
    for wheel in args.wheels:
        errors = validate_wheel_deployment(wheel)
        for err in errors:
            print(f"{wheel}: {err}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


def _cmd_no_typing_any(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    violations = scan_repository(root, args.paths)
    for violation in violations:
        print(violation)
    if violations:
        print(f"typing-any/cast ban failed: {len(violations)} violation(s)")
        return 1
    print("typing-any/cast ban passed: 0 violations")
    return 0


def _cmd_no_typing_any_ratchet(args: argparse.Namespace) -> int:
    regressions = ratchet_repository(args.root.resolve(), base=args.base, head=args.head)
    for line in regressions:
        print(line)
    if regressions:
        print("typing-any/cast ratchet failed: changed files introduced new violations")
        return 1
    print("typing-any/cast ratchet passed: 0 regressions")
    return 0


def _cmd_action_pins(args: argparse.Namespace) -> int:
    errors = check_repository_workflows(args.root.resolve())
    for err in errors:
        print(err)
    if errors:
        print(f"action-pinning check failed: {len(errors)} violation(s)")
        return 1
    print("action-pinning check passed: 0 violations")
    return 0


def _cmd_r1(args: argparse.Namespace) -> int:
    return run_r1_cli(
        args.root.resolve(),
        args.base,
        args.head,
        args.scratch_root,
        budget_seconds=args.budget_seconds,
        roots=tuple(args.source_roots),
    )


def _cmd_resolve_baseline(args: argparse.Namespace) -> int:
    repo_root = args.root.resolve()
    raw_runs = subprocess.run(
        (
            "gh",
            "api",
            "--method",
            "GET",
            f"repos/{args.repository}/actions/workflows/{args.workflow}/runs",
            "-f",
            f"per_page={args.max_runs}",
        ),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    runs_payload = json.loads(raw_runs).get("workflow_runs", [])
    runs = tuple(AncestorWorkflowRun.from_payload(r) for r in runs_payload)

    def _jobs_for_run(run_id: int) -> tuple[AncestorWorkflowJob, ...]:
        out = subprocess.run(
            (
                "gh",
                "api",
                "--method",
                "GET",
                f"repos/{args.repository}/actions/runs/{run_id}/jobs",
                "-f",
                "per_page=100",
            ),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return tuple(AncestorWorkflowJob.from_payload(j) for j in json.loads(out).get("jobs", []))

    def _is_ancestor(candidate: str, head: str) -> bool:
        probe = subprocess.run(
            ("git", "-C", str(repo_root), "merge-base", "--is-ancestor", candidate, head),
            check=False,
        )
        return probe.returncode == 0

    selected = select_successful_job_baseline(
        runs,
        current_head_sha=args.head_sha,
        job_name=args.job,
        jobs_for_run=_jobs_for_run,
        is_ancestor=_is_ancestor,
    )
    if selected is None:
        print("No successful ancestor baseline found.", file=sys.stderr)
        return 1
    print(selected.head_sha)
    return 0


def _cmd_publish_oidc(args: argparse.Namespace) -> int:
    endpoints = OidcPublishEndpoints(
        audience=args.audience,
        mint_token_url=args.mint_url,
        repository_upload_url=args.repository_url,
    )
    try:
        publish_distributions_via_oidc(args.distributions, endpoints=endpoints)
    except PyPIOidcPublishError as exc:
        print(f"PyPI OIDC publish failed: {exc}", file=sys.stderr)
        return 1
    print(f"Published {len(args.distributions)} distribution(s) to {args.repository_url}.")
    return 0


def _cmd_sign_wheel(args: argparse.Namespace) -> int:
    signer_script = args.signer_script.resolve()
    if not signer_script.is_file():
        print(f"Signer script not found: {signer_script}", file=sys.stderr)
        return 1
    for wheel in args.wheels:
        signed = sign_wheel(
            wheel,
            signer=lambda artifact: sign_with_powershell(signer_script, artifact),
        )
        print(f"Signed {len(signed)} native binaries in {wheel.name}: {', '.join(signed)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="release-ops", description=__doc__)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_ver = sub.add_parser("version", help="Inspect or bump package version authority.")
    p_ver.add_argument("--root", type=Path, default=Path("."))
    ver_sub = p_ver.add_subparsers(dest="version_cmd", required=True)
    p_ver_show = ver_sub.add_parser("show")
    p_ver_show.add_argument("--field", choices=("all", "name", "version"), default="all")
    p_ver_bump = ver_sub.add_parser("bump")
    p_ver_bump.add_argument("new_version", nargs="?")
    p_ver_bump.add_argument("--commit", action="store_true")
    p_ver.set_defaults(handler=_cmd_version)

    p_tag = sub.add_parser("verify-tag", help="Verify checked-out annotated v<version> tag.")
    p_tag.add_argument("--root", type=Path, default=Path("."))
    p_tag.add_argument("--release-version", default="")
    p_tag.add_argument(
        "--github-output",
        type=Path,
        default=Path(os.environ["GITHUB_OUTPUT"]) if os.environ.get("GITHUB_OUTPUT") else None,
    )
    p_tag.set_defaults(handler=_cmd_verify_tag)

    p_ready = sub.add_parser("readiness", help="Prove exact-commit release readiness.")
    p_ready.add_argument("--root", type=Path, default=Path("."))
    p_ready.add_argument("--repository")
    p_ready.add_argument("--commit")
    p_ready.add_argument("--workflows", default='["CI"]')
    p_ready.add_argument("--wait-seconds", type=float, default=0.0)
    p_ready.set_defaults(handler=_cmd_readiness)

    p_cut = sub.add_parser("cut", help="Prove readiness, create annotated tag, and push.")
    p_cut.add_argument("--root", type=Path, default=Path("."))
    p_cut.add_argument("--workflows", default='["CI"]')
    p_cut.add_argument("--yes", action="store_true")
    p_cut.set_defaults(handler=_cmd_cut)

    p_wait = sub.add_parser("wait-pypi", help="Wait for exact version propagation on PyPI.")
    p_wait.add_argument("project")
    p_wait.add_argument("version")
    p_wait.add_argument("--timeout-seconds", type=positive_number, default=300.0)
    p_wait.add_argument("--poll-interval-seconds", type=positive_number, default=5.0)
    p_wait.add_argument("--wheel-url-output", type=Path)
    p_wait.add_argument("--release-directory", type=Path)
    p_wait.set_defaults(handler=_cmd_wait_pypi)

    p_floors = sub.add_parser("check-floors", help="Validate first-party submodule release floors.")
    p_floors.add_argument("--root", type=Path, default=Path("."))
    p_floors.add_argument("--wait-for-pypi", action="store_true")
    p_floors.add_argument("--timeout-seconds", type=positive_number, default=300.0)
    p_floors.add_argument("--poll-interval-seconds", type=positive_number, default=5.0)
    p_floors.add_argument("--wheel-requirements-output", type=Path)
    p_floors.set_defaults(handler=_cmd_check_floors)

    p_pins = sub.add_parser("pin-deps", help="Resolve or apply exact first-party dependency pins.")
    p_pins.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    pins_sub = p_pins.add_subparsers(dest="pin_cmd", required=True)
    pins_sub.add_parser("resolve")
    p_pins_apply = pins_sub.add_parser("apply")
    p_pins_apply.add_argument("pins", type=Path)
    p_pins.set_defaults(handler=_cmd_pin_deps)

    p_wheel = sub.add_parser("validate-wheel", help="Validate wheel deployment boundaries.")
    p_wheel.add_argument("wheels", nargs="+", type=Path)
    p_wheel.set_defaults(handler=_cmd_validate_wheel)

    p_any = sub.add_parser("check-no-typing-any", help="Enforce typing.Any and typing.cast AST ban.")
    p_any.add_argument("--root", type=Path, default=Path("."))
    p_any.add_argument("paths", nargs="*", type=Path)
    p_any.set_defaults(handler=_cmd_no_typing_any)

    p_any_ratchet = sub.add_parser(
        "check-no-typing-any-ratchet",
        help="Enforce monotonic non-increasing typing.Any and typing.cast counts on changed files.",
    )
    p_any_ratchet.add_argument("--root", type=Path, default=Path("."))
    p_any_ratchet.add_argument("--base", required=True)
    p_any_ratchet.add_argument("--head", required=True)
    p_any_ratchet.set_defaults(handler=_cmd_no_typing_any_ratchet)

    p_act = sub.add_parser("check-action-pins", help="Verify immutable workflow action pins.")
    p_act.add_argument("--root", type=Path, default=Path("."))
    p_act.set_defaults(handler=_cmd_action_pins)

    p_r1 = sub.add_parser("check-r1", help="Compare changed-file NRA R1 counts.")
    p_r1.add_argument("--root", type=Path, default=Path("."))
    p_r1.add_argument("--base", required=True)
    p_r1.add_argument("--head", required=True)
    p_r1.add_argument("--scratch-root", required=True, type=Path)
    p_r1.add_argument("--budget-seconds", type=float, default=600.0)
    p_r1.add_argument("--source-root", dest="source_roots", action="append", default=[])
    p_r1.set_defaults(handler=_cmd_r1)

    p_base = sub.add_parser("resolve-baseline", help="Find newest ancestor commit with green job.")
    p_base.add_argument("--root", type=Path, default=Path("."))
    p_base.add_argument("--repository", required=True)
    p_base.add_argument("--workflow", required=True)
    p_base.add_argument("--job", required=True)
    p_base.add_argument("--head-sha", required=True)
    p_base.add_argument("--max-runs", type=int, default=50)
    p_base.set_defaults(handler=_cmd_resolve_baseline)

    p_sign = sub.add_parser("sign-windows-wheel", help="Sign native binaries inside Windows wheels.")
    p_sign.add_argument("wheels", nargs="+", type=Path)
    p_sign.add_argument(
        "--signer-script",
        type=Path,
        default=Path("packaging/installers/windows/Sign-Installer.ps1"),
    )
    p_sign.set_defaults(handler=_cmd_sign_wheel)

    p_oidc = sub.add_parser(
        "publish-oidc",
        help="Mint PyPI Trusted Publishing OIDC token and upload distributions via Twine.",
    )
    p_oidc.add_argument("distributions", nargs="+", type=Path)
    p_oidc.add_argument("--audience", default=DEFAULT_PYPI_AUDIENCE)
    p_oidc.add_argument("--mint-url", default=DEFAULT_PYPI_MINT_URL)
    p_oidc.add_argument("--repository-url", default=DEFAULT_PYPI_UPLOAD_URL)
    p_oidc.set_defaults(handler=_cmd_publish_oidc)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = args.handler
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
