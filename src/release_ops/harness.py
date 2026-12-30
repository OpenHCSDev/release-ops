"""Installed-wheel acceptance and multi-surface smoke harness for OpenHCSDev projects."""

from __future__ import annotations

import dataclasses
import importlib.metadata
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from release_ops.boundary import load_release_ops_section
from release_ops.versioning import discover_project_identity

DEFAULT_SMOKE_TIMEOUT_SECONDS = 300.0


class InstalledSmokeError(RuntimeError):
    """Raised when an installed wheel fails import-origin, entry-point, or probe acceptance."""


@dataclass(frozen=True, slots=True)
class InstalledSmokeConfig:
    """Acceptance probe policy decoded from ``[tool.release-ops.harness]``."""

    distribution_name: str
    import_name: str
    require_console_scripts: bool = False
    expected_console_scripts: tuple[str, ...] = ()
    probe_commands: tuple[str, ...] = ()
    timeout_seconds: float = DEFAULT_SMOKE_TIMEOUT_SECONDS

    @classmethod
    def resolve(
        cls,
        repo_root: Path,
        *,
        distribution_override: str = "",
        import_override: str = "",
        timeout_override: float = 0.0,
    ) -> InstalledSmokeConfig:
        cfg = load_release_ops_section(repo_root, "harness")
        if distribution_override and import_override:
            default_dist = distribution_override
            default_imp = import_override
        elif (repo_root / "pyproject.toml").is_file():
            identity = discover_project_identity(repo_root)
            default_dist = distribution_override or identity.package_name
            default_imp = import_override or identity.import_package_name
        else:
            if not distribution_override:
                raise InstalledSmokeError(
                    "Provide --package when pyproject.toml is absent from --forbid-import-root."
                )
            default_dist = distribution_override
            default_imp = import_override or distribution_override.replace("-", "_")

        if cfg.is_empty():
            return cls(
                distribution_name=default_dist,
                import_name=default_imp,
                timeout_seconds=(
                    timeout_override if timeout_override > 0 else DEFAULT_SMOKE_TIMEOUT_SECONDS
                ),
            )
        cfg_timeout = cfg.optional_int("timeout_seconds", default=int(DEFAULT_SMOKE_TIMEOUT_SECONDS))
        effective_timeout = timeout_override if timeout_override > 0 else float(cfg_timeout)
        return cls(
            distribution_name=cfg.optional_str("distribution_name", default=default_dist)
            or default_dist,
            import_name=cfg.optional_str("import_name", default=default_imp) or default_imp,
            require_console_scripts=cfg.optional_bool("require_console_scripts", default=False),
            expected_console_scripts=cfg.optional_str_tuple(
                "expected_console_scripts",
                non_empty_items=True,
            ),
            probe_commands=cfg.optional_str_tuple("probe_commands", non_empty_items=True),
            timeout_seconds=effective_timeout,
        )


@dataclass(frozen=True, slots=True)
class InstalledProbeExecution:
    """Recorded outcome of one external CLI, Studio, ZMQ, or MCP acceptance probe."""

    command: str
    returncode: int
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class InstalledSmokeResult:
    """Structured acceptance receipt written to ``smoke.json``."""

    distribution_name: str
    version: str
    import_name: str
    package_path: str
    console_scripts: tuple[str, ...]
    probes: tuple[InstalledProbeExecution, ...]
    working_directory: str


class _SmokePhaseJournal:
    """Append-only JSONL phase journal flushed on every acceptance step."""

    def __init__(self, evidence_directory: Path) -> None:
        evidence_directory.mkdir(parents=True, exist_ok=True)
        self.path = evidence_directory / "installed-smoke-phases.jsonl"
        self.path.write_text("", encoding="utf-8")
        self._started_at = time.monotonic()

    def record(self, phase: str, *, detail: str = "") -> None:
        payload: dict[str, str | float] = {
            "phase": phase,
            "elapsed_seconds": round(time.monotonic() - self._started_at, 3),
        }
        if detail:
            payload.update({"detail": detail})
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())


def _installed_interpreter_roots() -> tuple[Path, ...]:
    return tuple(
        dict.fromkeys((Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()))
    )


def _is_checkout_owned(candidate: Path, forbidden_root: Path) -> bool:
    resolved_candidate = candidate.resolve()
    for interp_root in _installed_interpreter_roots():
        if resolved_candidate.is_relative_to(interp_root):
            return False
    return resolved_candidate.is_relative_to(forbidden_root)


def _verify_installed_import_origin(import_name: str, forbidden_root: Path) -> Path:
    clean_sys_path = [
        entry
        for entry in sys.path
        if entry and not _is_checkout_owned(Path(entry), forbidden_root)
    ]
    original_sys_path = list(sys.path)
    sys.path[:] = clean_sys_path
    try:
        spec = importlib.util.find_spec(import_name)
    finally:
        sys.path[:] = original_sys_path
    origin = spec.origin or "" if spec else ""
    if not origin:
        raise InstalledSmokeError(f"Installed module {import_name!r} is not importable.")
    package_path = Path(origin).resolve()
    if _is_checkout_owned(package_path, forbidden_root):
        raise InstalledSmokeError(
            f"Smoke test imported {import_name!r} from source checkout instead of installed wheel: "
            f"{package_path}"
        )
    return package_path


def _verify_console_scripts(
    dist: importlib.metadata.Distribution,
    *,
    require_any: bool,
    expected_names: tuple[str, ...],
) -> tuple[str, ...]:
    entry_points = tuple(
        ep for ep in dist.entry_points if ep.group == "console_scripts"
    )
    if require_any and not entry_points:
        raise InstalledSmokeError(
            f"Installed distribution {dist.name!r} declares no console_scripts."
        )
    search_path = os.pathsep.join(
        (str(Path(sys.executable).parent), os.environ.get("PATH", ""))
    )
    discovered = sorted(ep.name for ep in entry_points)
    missing_expected = sorted(set(expected_names) - set(discovered))
    if missing_expected:
        raise InstalledSmokeError(
            f"Missing expected console_scripts: {', '.join(missing_expected)}"
        )
    for ep in entry_points:
        if not shutil.which(ep.name, path=search_path):
            raise InstalledSmokeError(f"Installed console script not on PATH: {ep.name}")
        target = ep.load()
        if not callable(target):
            raise InstalledSmokeError(
                f"Console script does not resolve to a callable: {ep.name}={ep.value}"
            )
    return tuple(discovered)


def _isolated_probe_env(work_dir: Path, forbidden_root: Path) -> dict[str, str]:
    raw_pythonpath = os.environ.get("PYTHONPATH", "")
    clean_entries = [
        entry
        for entry in raw_pythonpath.split(os.pathsep)
        if entry and not _is_checkout_owned(Path(entry), forbidden_root)
    ]
    env = {key: val for key, val in os.environ.items() if key != "PYTHONPATH"}
    xdg_root = work_dir / ".xdg"
    env.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONSAFEPATH": "1",
            "PATH": os.pathsep.join(
                (str(Path(sys.executable).parent), os.environ.get("PATH", ""))
            ),
            "XDG_CACHE_HOME": str(xdg_root / "cache"),
            "XDG_CONFIG_HOME": str(xdg_root / "config"),
            "XDG_DATA_HOME": str(xdg_root / "data"),
        }
    )
    if clean_entries:
        env.update({"PYTHONPATH": os.pathsep.join(clean_entries)})
    ensure_headless_qt_environment(env)
    return env


def ensure_headless_qt_environment(env: MutableMapping[str, str]) -> None:
    """Default Qt to offscreen rendering on headless Linux when unset."""
    qt_key = "QT_QPA_PLATFORM"
    if sys.platform.startswith("linux") and qt_key not in env:
        env.update({qt_key: "offscreen"})


def run_installed_smoke(
    *,
    forbid_import_root: Path,
    evidence_directory: Path,
    config: InstalledSmokeConfig,
    extra_probe_commands: Sequence[str] = (),
) -> InstalledSmokeResult:
    """Prove wheel-origin import, console scripts, and isolated subprocess probes."""
    forbidden_resolved = forbid_import_root.resolve()
    evidence_resolved = evidence_directory.resolve()
    journal = _SmokePhaseJournal(evidence_resolved)
    journal.record("validating_package", detail=config.distribution_name)

    try:
        dist = importlib.metadata.distribution(config.distribution_name)
    except importlib.metadata.PackageNotFoundError as exc:
        journal.record("failed", detail=str(exc))
        raise InstalledSmokeError(
            f"Distribution {config.distribution_name!r} is not installed."
        ) from exc

    package_path = _verify_installed_import_origin(config.import_name, forbidden_resolved)
    journal.record("verifying_console_scripts", detail=config.distribution_name)
    console_scripts = _verify_console_scripts(
        dist,
        require_any=config.require_console_scripts,
        expected_names=config.expected_console_scripts,
    )

    all_probes = (*config.probe_commands, *tuple(extra_probe_commands))
    executed_probes: list[InstalledProbeExecution] = []
    with tempfile.TemporaryDirectory(prefix=f"{config.import_name}-installed-smoke-") as tmp_dir:
        work_dir = Path(tmp_dir).resolve()
        env = _isolated_probe_env(work_dir, forbidden_resolved)
        for template in all_probes:
            rendered = template.format(
                python=shlex.quote(sys.executable),
                evidence_dir=shlex.quote(str(evidence_resolved)),
                forbid_import_root=shlex.quote(str(forbidden_resolved)),
                work_dir=shlex.quote(str(work_dir)),
            )
            journal.record("running_probe", detail=rendered)
            started = time.monotonic()
            try:
                completed = subprocess.run(
                    shlex.split(rendered),
                    cwd=str(work_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=config.timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                journal.record("timed_out", detail=rendered)
                raise InstalledSmokeError(
                    f"Installed smoke probe timed out after {config.timeout_seconds}s: {rendered}"
                ) from exc
            elapsed = round(time.monotonic() - started, 3)
            if completed.returncode != 0:
                journal.record("failed", detail=f"rc={completed.returncode}: {rendered}")
                output_tail = (completed.stdout + "\n" + completed.stderr).strip()[-2000:]
                raise InstalledSmokeError(
                    f"Installed smoke probe exited with {completed.returncode}: {rendered}\n{output_tail}"
                )
            executed_probes.append(
                InstalledProbeExecution(
                    command=rendered,
                    returncode=completed.returncode,
                    duration_seconds=elapsed,
                )
            )
        result = InstalledSmokeResult(
            distribution_name=config.distribution_name,
            version=dist.version,
            import_name=config.import_name,
            package_path=str(package_path),
            console_scripts=console_scripts,
            probes=tuple(executed_probes),
            working_directory=str(work_dir),
        )

    (evidence_resolved / "smoke.json").write_text(
        json.dumps(dataclasses.asdict(result), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    journal.record("complete", detail=f"{config.distribution_name}=={dist.version}")
    return result
