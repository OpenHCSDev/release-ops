"""Nominal command-line entry point for OpenHCSDev release-ops."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from release_ops.android import (
    AndroidPackagingError,
    assemble_android_app_folder,
    build_android_apk,
    compute_apk_closure,
    discover_android_project_spec,
    provision_android_toolchain,
    run_full_bundle_check,
    verify_apk_python_version,
    verify_apk_qt_build_ids,
)
from release_ops.audit.action_pinning import check_repository_workflows
from release_ops.audit.first_party_deps import (
    FIRST_PARTY_REPOSITORIES,
    collect_declared_first_party_requirements,
    probe_upstream_first_party_status,
    build_release_distributions,
    check_first_party_dependencies,
    dispatch_downstream_first_party_sync,
    first_party_main_override_lines,
    unpin_first_party_dependencies,
)
from release_ops.audit.no_typing_any import ratchet_repository, scan_repository
from release_ops.audit.refactor_r1 import run_r1_cli
from release_ops.audit.test_slop import scan_test_slop
from release_ops.audit.wheel_deployment import validate_wheel_deployment
from release_ops.boundary import (
    BoundaryDecodeError,
    BoundaryMap,
    decode_json_str_tuple,
)
from release_ops.desktop.wheel_signing import sign_wheel, sign_with_powershell
from release_ops.docs_audit import (
    AuthoritySymbolError,
    authority_digest_of,
    validate_repository_docs,
)
from release_ops.harness import (
    InstalledSmokeConfig,
    InstalledSmokeError,
    run_installed_smoke,
)
from release_ops.installed_tests import run_installed_pytest
from release_ops.sphinx_ext import build_project_docs
from release_ops.oidc_publish import (
    DEFAULT_PYPI_AUDIENCE,
    DEFAULT_PYPI_MINT_URL,
    DEFAULT_PYPI_UPLOAD_URL,
    OidcPublishEndpoints,
    PyPIOidcPublishError,
    publish_distributions_via_oidc,
)
from release_ops.pypi import (
    discover_local_projects,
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
    discover_declared_release_workflows,
    git_is_ancestor,
    select_successful_job_baseline,
    verify_checked_out_release_tag,
    workflow_file_from_environment,
)
from release_ops.submodule_sync import (
    _refresh_tracked_uv_lock_if_present,
    SubmoduleSyncStep,
    execute_topological_releases,
    parse_selected_packages,
    plan_origin_main_sync,
    sync_submodules_to_origin_main,
)
from release_ops.versioning import (
    VersionAuthorityError,
    VersionShowField,
    bump_project_version,
    discover_project_identity,
    stage_ci_candidate_version,
)
from release_ops.website import (
    WebsiteBuildError,
    build_project_website,
    read_website_gallery_projection,
)
from release_ops.wheelhouse import (
    CandidateDependencySource,
    build_and_install_candidate,
    build_source_candidate_wheelhouse,
    decode_published_wheel_requirements,
    select_root_wheel_source,
)


def _resolve_workflows_arg(root: Path, raw_workflows: str) -> tuple[str, ...]:
    if not raw_workflows.strip():
        return discover_declared_release_workflows(root)
    try:
        workflows = decode_json_str_tuple(raw_workflows, context="workflows")
    except BoundaryDecodeError as exc:
        raise ValueError("workflows must be a JSON array of non-empty workflow names/files.") from exc
    if not workflows:
        raise ValueError("workflows must contain at least one workflow name/file.")
    return workflows


def _cmd_version_show(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    try:
        identity = discover_project_identity(root)
    except VersionAuthorityError as exc:
        print(f"Version error: {exc}", file=sys.stderr)
        return 1
    field = VersionShowField(args.field)
    print(field.format_identity(identity))
    return 0


def _cmd_version_bump(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    try:
        target, path = bump_project_version(
            root,
            args.new_version,
            commit=args.commit,
        )
    except VersionAuthorityError as exc:
        print(f"Version error: {exc}", file=sys.stderr)
        return 1
    print(f"Updated {path.relative_to(root)} to {target}")
    return 0


def _cmd_version_stage_candidate(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    try:
        staged = stage_ci_candidate_version(root, args.run_id)
    except VersionAuthorityError as exc:
        print(f"Version error: {exc}", file=sys.stderr)
        return 1
    print(staged)
    return 0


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
        workflows = _resolve_workflows_arg(root, args.workflows)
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
        readiness = ReleaseReadiness.prove(
            root,
            required_workflows=workflows,
            pre_check_commands=tuple(args.pre_check_commands),
        )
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
        workflows = _resolve_workflows_arg(root, args.workflows)
        readiness = ReleaseReadiness.prove(
            root,
            required_workflows=workflows,
            pre_check_commands=tuple(args.pre_check_commands),
        )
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
    clean_version = args.version.removeprefix("v")
    result = wait_for_release(
        args.project,
        clean_version,
        timeout_seconds=args.timeout_seconds,
        poll_interval_seconds=args.poll_interval_seconds,
    )
    print(result.detail)
    return result.finish_wait_cli(
        project=args.project,
        version=clean_version,
        wheel_url_output=args.wheel_url_output,
        release_directory=args.release_directory,
    )


def _cmd_check_floors(args: argparse.Namespace) -> int:
    if not args.wait_for_pypi and args.wheel_requirements_output is not None:
        print("--wheel-requirements-output requires --wait-for-pypi", file=sys.stderr)
        return 1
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
            print(f"{pub.release_label}: {pub.probe.detail}")
        if not pubs or any(pub.probe.failure_diagnostics(pub.release_label) for pub in pubs):
            return 1
        if args.wheel_requirements_output is not None:
            args.wheel_requirements_output.write_text(
                json.dumps(
                    [p.probe.require_wheel_url(p.release_label) for p in pubs],
                    separators=(",", ":"),
                )
                + "\n",
                encoding="utf-8",
            )
    return 0


def _cmd_list_local_projects(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    for project in discover_local_projects(root):
        print(project.path.parent)
    return 0


def _cmd_pin_deps_resolve(args: argparse.Namespace) -> int:
    pyproject_path: Path = args.pyproject.resolve()
    pins = release_project_resolve(pyproject_path)
    if pins and pyproject_path.is_file():
        for req in collect_declared_first_party_requirements(pyproject_path):
            pkg_str = str(req.canonical_name)
            if pkg_str not in pins and req.is_published_floor_target:
                status = probe_upstream_first_party_status(
                    req.canonical_name,
                    FIRST_PARTY_REPOSITORIES[req.canonical_name],
                )
                pins[pkg_str] = str(status.require_synced_version(pkg_str))
    json.dump(pins, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def _cmd_pin_deps_apply(args: argparse.Namespace) -> int:
    pyproject_path: Path = args.pyproject.resolve()
    doc = BoundaryMap.from_json(
        args.pins.read_text(encoding="utf-8"),
        context="pins file",
    )
    release_project_apply(pyproject_path, doc.to_str_dict())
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


def _cmd_check_first_party_deps(args: argparse.Namespace) -> int:
    pyproject_path: Path = args.pyproject.resolve()
    if not pyproject_path.is_file():
        print(f"No pyproject.toml at {pyproject_path}; skipping first-party dependency check.")
        return 0
    violations = check_first_party_dependencies(
        pyproject_path,
        verify_upstream_release=bool(args.verify_upstream_release),
    )
    for violation in violations:
        print(violation)
    if violations:
        print(
            f"OpenHCSDev first-party dependency policy failed: {len(violations)} violation(s). "
            "Manual first-party version pins are forbidden in git; run `release-ops unpin-first-party-deps`."
        )
        return 1
    print("All OpenHCSDev first-party dependencies are unpinned in git.")
    return 0


def _cmd_unpin_first_party_deps(args: argparse.Namespace) -> int:
    pyproject_path: Path = args.pyproject.resolve()
    changes = unpin_first_party_dependencies(pyproject_path)
    for change in changes:
        print(change)
    if changes and args.refresh_lock:
        _refresh_tracked_uv_lock_if_present(pyproject_path.parent)
    return _cmd_check_first_party_deps(args)


def _cmd_write_first_party_overrides(args: argparse.Namespace) -> int:
    pyproject_path: Path = args.pyproject.resolve()
    lines = first_party_main_override_lines(pyproject_path)
    payload = "\n".join(lines) + ("\n" if lines else "")
    if args.output:
        out_path: Path = args.output.resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
    return 0


def _cmd_build_release_distributions(args: argparse.Namespace) -> int:
    stamped = build_release_distributions(
        args.root.resolve(),
        dist_directory=args.outdir.resolve() if args.outdir else Path(),
        auto_release_upstream=not bool(args.no_auto_release_upstream),
    )
    for entry in stamped:
        print(f"Stamped ephemeral release floor: {entry}")
    return 0


def _cmd_dispatch_first_party_sync(args: argparse.Namespace) -> int:
    dispatched = dispatch_downstream_first_party_sync(
        source_package=args.package,
        release_tag=args.release_tag,
    )
    if dispatched:
        print(f"Dispatched first-party-main-updated to: {', '.join(dispatched)}")
    else:
        print("No RELEASE_TOKEN configured; skipped cross-repo first-party-main-updated dispatch.")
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


def _require_env_or_arg(arg_value: str | None, env_name: str) -> str:
    if arg_value:
        return arg_value
    if env_name in os.environ and os.environ[env_name]:
        return os.environ[env_name]
    raise RuntimeError(f"Required GitHub Actions environment variable is absent: {env_name}")


def _cmd_resolve_baseline(args: argparse.Namespace) -> int:
    repo_root = args.root.resolve()
    repository = _require_env_or_arg(args.repository, "GITHUB_REPOSITORY")
    workflow = args.workflow if args.workflow else workflow_file_from_environment(os.environ)
    job_name = _require_env_or_arg(args.job, "GITHUB_JOB")
    head_sha = _require_env_or_arg(args.head_sha, "GITHUB_SHA")
    if args.max_runs < 1 or args.max_runs > 100:
        raise ValueError("max-runs must be between 1 and 100")

    raw_runs = subprocess.run(
        (
            "gh",
            "api",
            "--method",
            "GET",
            f"repos/{repository}/actions/workflows/{workflow}/runs",
            "-f",
            f"per_page={args.max_runs}",
        ),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    runs_doc = BoundaryMap.from_json(raw_runs, context="workflow runs response")
    runs = tuple(
        AncestorWorkflowRun.from_boundary(r)
        for r in runs_doc.optional_map_tuple("workflow_runs")
    )

    def _jobs_for_run(run_id: int) -> tuple[AncestorWorkflowJob, ...]:
        out = subprocess.run(
            (
                "gh",
                "api",
                "--method",
                "GET",
                f"repos/{repository}/actions/runs/{run_id}/jobs",
                "-f",
                "per_page=100",
            ),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        jobs_doc = BoundaryMap.from_json(out, context=f"run {run_id} jobs")
        return tuple(
            AncestorWorkflowJob.from_boundary(j)
            for j in jobs_doc.optional_map_tuple("jobs")
        )

    selected = select_successful_job_baseline(
        runs,
        current_head_sha=head_sha,
        job_name=job_name,
        jobs_for_run=_jobs_for_run,
        is_ancestor=lambda cand, head: git_is_ancestor(repo_root, cand, head),
    )
    if selected is None:
        print(f"No successful {job_name!r} job exists on an ancestor workflow run.", file=sys.stderr)
        return 1
    print(selected.head_sha)
    return 0


def _cmd_install_candidate(args: argparse.Namespace) -> int:
    repo_root = args.root.resolve()
    wheel_source = select_root_wheel_source(repo_root, args.candidate_wheel)
    extras = tuple(part for part in args.extras.split(",") if part)
    additional_requirements = tuple(args.requirement)
    local_project_extras = tuple(args.local_project_extra)
    published_reqs = decode_published_wheel_requirements(args.published_wheel_requirements_json)

    if args.build_only:
        if args.dependency_source is not CandidateDependencySource.SUBMODULES:
            print("--build-only requires --dependency-source submodules", file=sys.stderr)
            return 2
        if any((extras, additional_requirements, local_project_extras, published_reqs)):
            print("--build-only does not accept installation requirements", file=sys.stderr)
            return 2
        wheelhouse = build_source_candidate_wheelhouse(
            repo_root,
            wheel_directory=args.wheel_directory.resolve(),
            wheel_source=wheel_source,
        )
        print(wheelhouse.root_wheel)
        return 0

    build_and_install_candidate(
        repo_root,
        extras=extras,
        dependency_source=args.dependency_source,
        wheel_directory=args.wheel_directory.resolve(),
        additional_requirements=additional_requirements,
        local_project_extras=local_project_extras,
        published_wheel_requirements=published_reqs,
        wheel_source=wheel_source,
    )
    return 0


def _cmd_run_installed_tests(args: argparse.Namespace) -> int:
    return run_installed_pytest(
        args.repo_root.resolve(),
        coverage=args.coverage,
        package_name=args.package,
        pytest_arguments=args.pytest_arguments,
    )


def _render_sync_steps(steps: Sequence[SubmoduleSyncStep], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps([step.to_summary_row() for step in steps], indent=2))
        return 0
    for step in steps:
        sha_note = (
            f"{step.recorded_sha[:7]} -> {step.origin_main_sha[:7]}"
            if step.gitlink_changed
            else f"{step.origin_main_sha[:7]} (unchanged)"
        )
        ver_note = (
            f"{step.declared_version} -> {step.planned_version}"
            if step.declared_version != step.planned_version
            else f"{step.planned_version}"
        )
        print(
            f"{step.name:20s} | {sha_note:20s} | {ver_note:18s} | {step.disposition.status_label}"
        )
    return 0


def _cmd_sync_plan(args: argparse.Namespace) -> int:
    steps = plan_origin_main_sync(
        args.root.resolve(),
        fetch=args.fetch,
        selected_names=parse_selected_packages(args.packages),
    )
    return _render_sync_steps(steps, as_json=args.json)


def _cmd_sync_checkout(args: argparse.Namespace) -> int:
    steps = sync_submodules_to_origin_main(
        args.root.resolve(),
        fetch=args.fetch,
        selected_names=parse_selected_packages(args.packages),
    )
    return _render_sync_steps(steps, as_json=args.json)


def _cmd_sync_release(args: argparse.Namespace) -> int:
    steps = execute_topological_releases(
        args.root.resolve(),
        fetch=args.fetch,
        push=args.push,
        timeout_seconds=args.timeout_seconds,
        poll_interval_seconds=args.poll_interval_seconds,
        selected_names=parse_selected_packages(args.packages),
    )
    return _render_sync_steps(steps, as_json=args.json)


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


def _resolve_runtime_python(raw_value: str) -> Path:
    return Path(raw_value).absolute() if raw_value else Path(sys.executable).absolute()


def _optional_path_tuple(raw_value: str) -> tuple[Path, ...]:
    return (Path(raw_value).resolve(),) if raw_value else ()


def _cmd_android_spec(args: argparse.Namespace) -> int:
    try:
        spec = discover_android_project_spec(args.root.resolve())
    except (AndroidPackagingError, VersionAuthorityError) as exc:
        print(f"Android spec error: {exc}", file=sys.stderr)
        return 1
    payload = {
        "package_name": spec.identity.package_name,
        "version": str(spec.identity.version),
        "title": spec.title,
        "package_slug": spec.package_slug,
        "package_domain": spec.package_domain,
        "java_package": spec.java_package,
        "activity_fqcn": spec.activity_fqcn,
        "entrypoint": spec.entrypoint.render(),
        "enter_environment": spec.enter_environment.render(),
        "load_targets": [t.render() for t in spec.load_targets],
        "qt_modules": list(spec.qt_modules),
    }
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_android_toolchain(args: argparse.Namespace) -> int:
    try:
        provision_android_toolchain(args.toolchain_dir.resolve())
    except (AndroidPackagingError, subprocess.CalledProcessError) as exc:
        print(f"Android toolchain provisioning failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_android_closure(args: argparse.Namespace) -> int:
    try:
        spec = discover_android_project_spec(args.root.resolve())
        manifest = compute_apk_closure(
            spec,
            runtime_python=_resolve_runtime_python(args.runtime_python),
            output_path=args.output.resolve(),
        )
    except (AndroidPackagingError, VersionAuthorityError) as exc:
        print(f"Android closure error: {exc}", file=sys.stderr)
        return 1
    names = " ".join(entry.name for entry in manifest.packages)
    print(f"{len(manifest.packages)} packages: {names}")
    return 0


def _cmd_android_assemble(args: argparse.Namespace) -> int:
    try:
        spec = discover_android_project_spec(args.root.resolve())
        shipped = assemble_android_app_folder(
            spec,
            closure_path=args.closure.resolve(),
            app_dir=args.app_dir.resolve(),
            runtime_python=_resolve_runtime_python(args.runtime_python),
            toolchain_dirs=_optional_path_tuple(args.toolchain_dir),
            profile_paths=_optional_path_tuple(args.profile),
        )
    except (AndroidPackagingError, VersionAuthorityError) as exc:
        print(f"Android assemble error: {exc}", file=sys.stderr)
        return 1
    print(f"Assembled {len(shipped)} packages into {args.app_dir.resolve()}")
    return 0


def _cmd_android_bundle_check(args: argparse.Namespace) -> int:
    try:
        spec, shipped, loaded = run_full_bundle_check(
            args.root.resolve(),
            runtime_python=_resolve_runtime_python(args.runtime_python),
            app_dirs=_optional_path_tuple(args.app_dir),
            profile_paths=_optional_path_tuple(args.profile),
        )
    except (AndroidPackagingError, VersionAuthorityError) as exc:
        print(f"Android bundle-check failed:\n{exc}", file=sys.stderr)
        return 1
    print(
        f"Android bundle-check passed for {spec.identity.package_name} "
        f"({len(shipped)} shipped packages, {len(loaded)} loaded modules)"
    )
    return 0


def _cmd_android_verify_apk(args: argparse.Namespace) -> int:
    try:
        verify_apk_python_version(args.apk.resolve(), args.python_version)
        stamp = verify_apk_qt_build_ids(args.apk.resolve(), args.qt_dir.resolve())
    except AndroidPackagingError as exc:
        print(f"APK verification failed: {exc}", file=sys.stderr)
        return 1
    print(f"Verified {args.apk.name}: Python {args.python_version}, Qt ({stamp})")
    return 0


def _cmd_android_build(args: argparse.Namespace) -> int:
    try:
        spec = discover_android_project_spec(args.root.resolve())
        apk_path = build_android_apk(
            spec,
            runtime_python=_resolve_runtime_python(args.runtime_python),
            toolchain_dir=args.toolchain_dir.resolve(),
            app_dir=args.app_dir.resolve(),
            profile_paths=_optional_path_tuple(args.profile),
        )
    except (AndroidPackagingError, VersionAuthorityError, subprocess.CalledProcessError) as exc:
        print(f"Android APK build failed:\n{exc}", file=sys.stderr)
        return 1
    print(apk_path)
    return 0



def _cmd_check_test_slop(args: argparse.Namespace) -> int:
    violations = scan_test_slop(
        args.root.resolve(),
        args.paths,
        strict=args.strict,
        base=args.base,
        head=args.head,
    )
    for violation in violations:
        print(violation.format())
    if violations:
        print(f"test-slop gate failed: {len(violations)} violation(s)")
        return 1
    mode = "strict" if args.strict else ("diff-strict" if (args.base and args.head) else "full-tree")
    print(f"test-slop gate passed ({mode}): 0 violations")
    return 0


def _cmd_smoke_installed(args: argparse.Namespace) -> int:
    forbidden_root = args.forbid_import_root.resolve()
    try:
        cfg = InstalledSmokeConfig.resolve(
            forbidden_root,
            distribution_override=args.package,
            import_override=args.import_name,
            timeout_override=args.timeout_seconds,
        )
        result = run_installed_smoke(
            forbid_import_root=forbidden_root,
            evidence_directory=args.evidence_directory.resolve(),
            config=cfg,
            extra_probe_commands=tuple(args.probe_commands),
        )
    except InstalledSmokeError as exc:
        print(f"Installed smoke failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(dataclasses.asdict(result), indent=2, sort_keys=True))
    return 0


def _cmd_validate_docs(args: argparse.Namespace) -> int:
    if args.authority_digest:
        auth_file, *symbols = args.authority_digest
        try:
            print(authority_digest_of(Path(auth_file).resolve(), tuple(symbols)))
        except (OSError, AuthoritySymbolError) as exc:
            print(f"Authority digest failed: {exc}", file=sys.stderr)
            return 1
        return 0

    repo_root = args.root.resolve()
    target_str = str(args.doc_root.resolve()) if args.doc_root else ""
    if target_str and not Path(target_str).exists():
        print(f"Documentation target does not exist: {target_str}", file=sys.stderr)
        return 2
    report = validate_repository_docs(
        repo_root,
        target_str,
        require_audit_override=args.require_audit,
        require_quadrants_override=args.require_quadrants,
    )
    for finding in report.findings:
        print(finding.render(repo_root))
    if report.findings:
        print(
            f"documentation validation failed: {len(report.findings)} finding(s) "
            f"across {report.file_count} files and {report.block_count} Python blocks",
            file=sys.stderr,
        )
        return 1
    audit_note = (
        f", {report.audited_count} audited documentation sources"
        if report.audited_count > 0
        else ""
    )
    print(
        f"documentation validation passed: {report.file_count} files, "
        f"{report.block_count} Python blocks{audit_note}"
    )
    return 0


def _cmd_validate_gallery(args: argparse.Namespace) -> int:
    try:
        proj = read_website_gallery_projection(args.record_path.resolve())
    except WebsiteBuildError as exc:
        print(f"Gallery validation failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"Gallery projection valid: {len(proj.cards)} card(s), "
        f"{len(proj.published_paths)} verified derivative(s)."
    )
    return 0


def _cmd_build_website(args: argparse.Namespace) -> int:
    try:
        checked = build_project_website(args.root.resolve(), args.output.resolve())
    except (WebsiteBuildError, VersionAuthorityError, BoundaryDecodeError) as exc:
        print(f"Website build failed: {exc}", file=sys.stderr)
        return 1
    print(f"Built validated website at {args.output.resolve()}")
    if checked:
        print("Resolved local targets: " + ", ".join(checked))
    return 0



def _cmd_build_docs(args: argparse.Namespace) -> int:
    doc_override = str(args.doc_root.resolve()) if args.doc_root else ""
    try:
        return build_project_docs(
            args.root.resolve(),
            args.output.resolve(),
            doc_root_override=doc_override,
        )
    except (FileNotFoundError, VersionAuthorityError, BoundaryDecodeError) as exc:
        print(f"Sphinx build failed: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="release-ops", description=__doc__)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_ver = sub.add_parser("version", help="Inspect, bump, or stage package version authority.")
    p_ver.add_argument("--root", type=Path, default=Path("."))
    ver_sub = p_ver.add_subparsers(dest="version_cmd", required=True)
    p_ver_show = ver_sub.add_parser("show")
    p_ver_show.add_argument("--field", choices=("all", "name", "version"), default="all")
    p_ver_show.set_defaults(handler=_cmd_version_show)
    p_ver_bump = ver_sub.add_parser("bump")
    p_ver_bump.add_argument("new_version", nargs="?")
    p_ver_bump.add_argument("--commit", action="store_true")
    p_ver_bump.set_defaults(handler=_cmd_version_bump)
    p_ver_stage = ver_sub.add_parser("stage-candidate")
    p_ver_stage.add_argument("--run-id", required=True)
    p_ver_stage.set_defaults(handler=_cmd_version_stage_candidate)

    p_tag = sub.add_parser("verify-tag", help="Verify checked-out annotated v<version> tag.")
    p_tag.add_argument("--root", type=Path, default=Path("."))
    p_tag.add_argument("--release-version", default="")
    default_gh_out = (
        Path(os.environ["GITHUB_OUTPUT"])
        if "GITHUB_OUTPUT" in os.environ and os.environ["GITHUB_OUTPUT"]
        else None
    )
    p_tag.add_argument("--github-output", type=Path, default=default_gh_out)
    p_tag.set_defaults(handler=_cmd_verify_tag)

    p_ready = sub.add_parser("readiness", help="Prove exact-commit release readiness.")
    p_ready.add_argument("--root", type=Path, default=Path("."))
    p_ready.add_argument("--repository")
    p_ready.add_argument("--commit")
    p_ready.add_argument("--workflows", default="")
    p_ready.add_argument("--wait-seconds", type=float, default=0.0)
    p_ready.add_argument("--pre-check-command", dest="pre_check_commands", action="append", default=[])
    p_ready.set_defaults(handler=_cmd_readiness)

    p_cut = sub.add_parser("cut", help="Prove readiness, create annotated tag, and push.")
    p_cut.add_argument("--root", type=Path, default=Path("."))
    p_cut.add_argument("--workflows", default="")
    p_cut.add_argument("--pre-check-command", dest="pre_check_commands", action="append", default=[])
    p_cut.add_argument("--yes", action="store_true")
    p_cut.set_defaults(handler=_cmd_cut)

    p_wait = sub.add_parser("wait-pypi", help="Wait for exact version propagation on PyPI.")
    p_wait.add_argument("project")
    p_wait.add_argument("version")
    p_wait.add_argument("--timeout-seconds", type=positive_number, default=300.0)
    p_wait.add_argument("--poll-interval-seconds", type=positive_number, default=5.0)
    p_wait.add_argument("--wheel-url-output", default="")
    p_wait.add_argument("--release-directory", default="")
    p_wait.set_defaults(handler=_cmd_wait_pypi)

    p_floors = sub.add_parser("check-floors", help="Validate first-party submodule release floors.")
    p_floors.add_argument("--root", type=Path, default=Path("."))
    p_floors.add_argument("--wait-for-pypi", action="store_true")
    p_floors.add_argument("--timeout-seconds", type=positive_number, default=300.0)
    p_floors.add_argument("--poll-interval-seconds", type=positive_number, default=5.0)
    p_floors.add_argument("--wheel-requirements-output", type=Path)
    p_floors.set_defaults(handler=_cmd_check_floors)

    p_list_local = sub.add_parser("list-local-projects", help="List metadata-discovered external/* package roots.")
    p_list_local.add_argument("--root", type=Path, default=Path("."))
    p_list_local.set_defaults(handler=_cmd_list_local_projects)

    p_pins = sub.add_parser("pin-deps", help="Resolve or apply exact first-party dependency pins.")
    p_pins.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    pins_sub = p_pins.add_subparsers(dest="pin_cmd", required=True)
    p_pins_resolve = pins_sub.add_parser("resolve")
    p_pins_resolve.set_defaults(handler=_cmd_pin_deps_resolve)
    p_pins_apply = pins_sub.add_parser("apply")
    p_pins_apply.add_argument("pins", type=Path)
    p_pins_apply.set_defaults(handler=_cmd_pin_deps_apply)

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

    p_fp_check = sub.add_parser(
        "check-first-party-deps",
        help="Forbid manual OpenHCSDev version/SHA pins in pyproject.toml.",
    )
    p_fp_check.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    p_fp_check.add_argument("--verify-upstream-release", action="store_true", default=False)
    p_fp_check.set_defaults(handler=_cmd_check_first_party_deps)

    p_fp_unpin = sub.add_parser(
        "unpin-first-party-deps",
        aliases=["sync-first-party-deps"],
        help="Strip all manual version specifiers from OpenHCSDev dependencies in pyproject.toml.",
    )
    p_fp_unpin.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    p_fp_unpin.add_argument("--no-uv-lock", dest="refresh_lock", action="store_false", default=True)
    p_fp_unpin.add_argument("--verify-upstream-release", action="store_true", default=False)
    p_fp_unpin.set_defaults(handler=_cmd_unpin_first_party_deps)

    p_fp_ov = sub.add_parser(
        "write-first-party-overrides",
        help="Write uv --override lines pointing all OpenHCSDev packages to live origin/main.",
    )
    p_fp_ov.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    p_fp_ov.add_argument("--output", type=Path, default=None)
    p_fp_ov.set_defaults(handler=_cmd_write_first_party_overrides)

    p_build_rel = sub.add_parser(
        "build-release-distributions",
        help="Verify/auto-release upstream OpenHCSDev mains, ephemerally stamp PyPI floors, and build dist/*.",
    )
    p_build_rel.add_argument("--root", type=Path, default=Path("."))
    p_build_rel.add_argument("--outdir", type=Path, default=None)
    p_build_rel.add_argument("--no-auto-release-upstream", action="store_true", default=False)
    p_build_rel.set_defaults(handler=_cmd_build_release_distributions)

    p_disp = sub.add_parser(
        "dispatch-first-party-sync",
        help="Dispatch first-party-main-updated to downstream OpenHCSDev repositories.",
    )
    p_disp.add_argument("--package", default="")
    p_disp.add_argument("--release-tag", default="")
    p_disp.set_defaults(handler=_cmd_dispatch_first_party_sync)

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
    p_base.add_argument("--repository", default=None)
    p_base.add_argument("--workflow", default=None)
    p_base.add_argument("--job", "--job-name", dest="job", default=None)
    p_base.add_argument("--head-sha", default=None)
    p_base.add_argument("--max-runs", "--maximum-runs", dest="max_runs", type=int, default=100)
    p_base.set_defaults(handler=_cmd_resolve_baseline)

    p_cand = sub.add_parser("install-candidate", help="Build and install CI candidate strictly from wheels.")
    p_cand.add_argument("--root", type=Path, default=Path("."))
    p_cand.add_argument("--extras", default="")
    p_cand.add_argument(
        "--dependency-source",
        type=CandidateDependencySource,
        choices=tuple(CandidateDependencySource),
        default=CandidateDependencySource.PYPI,
    )
    p_cand.add_argument("--build-only", action="store_true")
    p_cand.add_argument("--wheel-directory", type=Path, required=True)
    p_cand.add_argument("--candidate-wheel", type=Path)
    p_cand.add_argument("--requirement", action="append", default=[])
    p_cand.add_argument("--local-project-extra", action="append", default=[])
    p_cand.add_argument("--published-wheel-requirements-json", default="[]")
    p_cand.set_defaults(handler=_cmd_install_candidate)

    p_inst_test = sub.add_parser(
        "run-installed-tests",
        help="Run pytest while proving target package comes from its installed wheel.",
    )
    p_inst_test.add_argument("--coverage", action="store_true")
    p_inst_test.add_argument("--repo-root", type=Path, required=True)
    p_inst_test.add_argument("--package", default="")
    p_inst_test.add_argument("pytest_arguments", nargs=argparse.REMAINDER)
    p_inst_test.set_defaults(handler=_cmd_run_installed_tests)

    p_sync = sub.add_parser("sync-submodules", help="Topologically synchronize or release external/* submodules.")
    p_sync.add_argument("--root", type=Path, default=Path("."))
    sync_sub = p_sync.add_subparsers(dest="sync_cmd", required=True)
    sync_specs: tuple[tuple[str, str, Callable[[argparse.Namespace], int]], ...] = (
        ("plan", "Inspect origin/main drift and topological release requirements.", _cmd_sync_plan),
        ("sync", "Fast-forward external/* checkouts locally without cutting tags.", _cmd_sync_checkout),
        ("release", "Execute topological bumps, annotated tags, PyPI waits, and floor updates.", _cmd_sync_release),
    )
    for cmd_name, help_text, cmd_handler in sync_specs:
        s_parser = sync_sub.add_parser(cmd_name, help=help_text)
        s_parser.add_argument("--no-fetch", dest="fetch", action="store_false", default=True)
        s_parser.add_argument("--packages", default="")
        s_parser.add_argument("--json", action="store_true")
        s_parser.set_defaults(handler=cmd_handler)
        if cmd_name == "release":
            s_parser.add_argument("--push", action="store_true")
            s_parser.add_argument("--timeout-seconds", type=positive_number, default=600.0)
            s_parser.add_argument("--poll-interval-seconds", type=positive_number, default=5.0)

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

    p_android = sub.add_parser(
        "android",
        help="pyproject.toml-driven Android Qt6 bundle verification and APK packaging.",
    )
    android_sub = p_android.add_subparsers(dest="android_cmd", required=True)

    p_and_spec = android_sub.add_parser("spec", help="Inspect resolved Android specification from pyproject.toml.")
    p_and_spec.add_argument("--root", type=Path, default=Path("."))
    p_and_spec.set_defaults(handler=_cmd_android_spec)

    p_and_tc = android_sub.add_parser("toolchain", help="Provision Android SDK, NDK, wheels, buildozer, and patched Qt6 Gui.")
    p_and_tc.add_argument("--toolchain-dir", type=Path, required=True)
    p_and_tc.set_defaults(handler=_cmd_android_toolchain)

    p_and_cl = android_sub.add_parser("closure", help="Compute runtime Python package closure for the Android startup path.")
    p_and_cl.add_argument("--root", type=Path, default=Path("."))
    p_and_cl.add_argument("--runtime-python", default="")
    p_and_cl.add_argument("--output", type=Path, required=True)
    p_and_cl.set_defaults(handler=_cmd_android_closure)

    p_and_asm = android_sub.add_parser("assemble", help="Assemble Android app directory, -O1 bytecode, keepalive AAR, and p4a recipes.")
    p_and_asm.add_argument("--root", type=Path, default=Path("."))
    p_and_asm.add_argument("--closure", type=Path, required=True)
    p_and_asm.add_argument("--app-dir", type=Path, required=True)
    p_and_asm.add_argument("--runtime-python", default="")
    p_and_asm.add_argument("--toolchain-dir", default="")
    p_and_asm.add_argument("--profile", default="")
    p_and_asm.set_defaults(handler=_cmd_android_assemble)

    p_and_chk = android_sub.add_parser("bundle-check", help="Run end-to-end closure, assembly, isolated -S -B -O1 import, and AST lazy-import BFS check.")
    p_and_chk.add_argument("--root", type=Path, default=Path("."))
    p_and_chk.add_argument("--app-dir", default="")
    p_and_chk.add_argument("--runtime-python", default="")
    p_and_chk.add_argument("--profile", default="")
    p_and_chk.set_defaults(handler=_cmd_android_bundle_check)

    p_and_ver = android_sub.add_parser("verify-apk", help="Verify embedded libpython version and patched Qt6 ELF GNU build IDs in an APK.")
    p_and_ver.add_argument("--apk", type=Path, required=True)
    p_and_ver.add_argument("--python-version", required=True)
    p_and_ver.add_argument("--qt-dir", type=Path, required=True)
    p_and_ver.set_defaults(handler=_cmd_android_verify_apk)

    p_and_bld = android_sub.add_parser("build", help="Provision Qt6 libs, bundle-check, build arm64-v8a debug APK, and ELF-verify.")
    p_and_bld.add_argument("--root", type=Path, default=Path("."))
    p_and_bld.add_argument("--toolchain-dir", type=Path, required=True)
    p_and_bld.add_argument("--app-dir", type=Path, required=True)
    p_and_bld.add_argument("--runtime-python", default="")
    p_and_bld.add_argument("--profile", default="")
    p_and_bld.set_defaults(handler=_cmd_android_build)

    p_slop = sub.add_parser(
        "check-test-slop",
        help="Enforce AST test-slop rules (no unit subdirs, mocks, fakes, or runtime patching).",
    )
    p_slop.add_argument("--root", type=Path, default=Path("."))
    p_slop.add_argument("--strict", action="store_true")
    p_slop.add_argument("--base", default="")
    p_slop.add_argument("--head", default="")
    p_slop.add_argument("paths", nargs="*", type=Path)
    p_slop.set_defaults(handler=_cmd_check_test_slop)

    p_smoke = sub.add_parser(
        "smoke-installed",
        help="Verify installed wheel import origin, console scripts, and isolated smoke probes.",
    )
    p_smoke.add_argument("--forbid-import-root", type=Path, required=True)
    p_smoke.add_argument("--evidence-directory", type=Path, required=True)
    p_smoke.add_argument("--package", default="")
    p_smoke.add_argument("--import-name", default="")
    p_smoke.add_argument("--timeout-seconds", type=float, default=0.0)
    p_smoke.add_argument("--probe-command", dest="probe_commands", action="append", default=[])
    p_smoke.set_defaults(handler=_cmd_smoke_installed)

    p_docs = sub.add_parser(
        "validate-docs",
        help="Validate Diataxis editorial audits, AST Python snippets, and repository paths.",
    )
    p_docs.add_argument("--root", type=Path, default=Path("."))
    p_docs.add_argument("--require-audit", action="store_true")
    p_docs.add_argument("--require-quadrants", action="store_true")
    p_docs.add_argument(
        "--authority-digest",
        nargs="+",
        metavar=("PATH", "SYMBOL"),
        default=None,
    )
    p_docs.add_argument("doc_root", nargs="?", type=Path, default=None)
    p_docs.set_defaults(handler=_cmd_validate_docs)

    p_bdocs = sub.add_parser(
        "build-docs",
        help="Build Sphinx HTML docs with strict warnings, projecting zero-copy conf.py when absent.",
    )
    p_bdocs.add_argument("--root", type=Path, default=Path("."))
    p_bdocs.add_argument("--doc-root", type=Path, default=None)
    p_bdocs.add_argument("--output", type=Path, default=Path("_docs_html"))
    p_bdocs.set_defaults(handler=_cmd_build_docs)

    p_gal = sub.add_parser(
        "validate-gallery",
        help="Validate gallery release-media-record.json derivatives and SHA-256 digests.",
    )
    p_gal.add_argument(
        "record_path",
        nargs="?",
        type=Path,
        default=Path("website/assets/gallery/release-media-record.json"),
    )
    p_gal.set_defaults(handler=_cmd_validate_gallery)

    p_site = sub.add_parser(
        "build-website",
        help="Project zero-copy templates and overrides, validate links and gallery, and stage site.",
    )
    p_site.add_argument("--root", type=Path, default=Path("."))
    p_site.add_argument("--output", type=Path, default=Path("_site"))
    p_site.set_defaults(handler=_cmd_build_website)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler: Callable[[argparse.Namespace], int] = args.handler
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
