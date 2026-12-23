"""Fixed argv benchmark harness protocol, shared across engineering domains."""

from __future__ import annotations

import asyncio
import hashlib
import json
import statistics
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import perf_counter

from .continuous_bench import build_continuous_bench_adapter
from .hardware import capture_environment
from .models import BenchmarkResult, EvalRole, coerce_eval_role, nonnegative_number
from .process import spawn_command


def _path_is_under(path: Path, root: Path) -> bool:
    """True when ``path`` is ``root`` or a descendant (after resolve)."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class IndependentReevalOutcome:
    """Observable result of a sealed-path independent correctness re-eval."""

    passed: bool
    correctness: bool
    attestation_ok: bool
    result: BenchmarkResult | None
    reasons: list[str] = field(default_factory=list)
    eval_root: str = ""


async def run_command(
    command: list[str],
    cwd: str,
    timeout_seconds: float = 300,
    env: dict[str, str] | None = None,
) -> str:
    if (
        not isinstance(command, list)
        or not command
        or any(not isinstance(arg, str) or not arg for arg in command)
    ):
        raise ValueError("Commands must be nonempty argv lists")
    proc, tree = await spawn_command(
        command,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def read(stream: asyncio.StreamReader) -> bytes:
        chunks, size = [], 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return b"".join(chunks)
            size += len(chunk)
            if size > 1024 * 1024:
                raise RuntimeError("Command output exceeds 1 MiB")
            chunks.append(chunk)

    readers = asyncio.gather(read(proc.stdout), read(proc.stderr), proc.wait())
    try:
        stdout, stderr, code = await asyncio.wait_for(
            readers,
            timeout_seconds,
        )
        if code:
            raise RuntimeError(
                f"Command failed with exit {code}: {stderr.decode(errors='replace')[-500:]}"
            )
        return stdout.decode("utf-8")
    except BaseException:
        tree.close()
        readers.cancel()
        await asyncio.gather(readers, return_exceptions=True)
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except asyncio.TimeoutError:
            pass
        raise
    finally:
        tree.close()


@dataclass(frozen=True)
class BenchmarkSpec:
    command: list[str]
    workload_id: str
    timeout_seconds: float = 300
    compile_command: list[str] | None = None
    profile_command: list[str] | None = None
    protected_paths: list[str] = field(default_factory=list)
    baseline_command: list[str] | None = None
    warmup_runs: int = 1
    repetitions: int = 3
    environment: dict[str, str] = field(default_factory=dict)
    #: What this workload may be used for (D11). The spec is authoritative: a
    #: workload's own emitted ``eval_role`` is overridden, because the workload
    #: is the thing under measurement, not the policy that governs it.
    eval_role: EvalRole = EvalRole.SELECT

    def __post_init__(self) -> None:
        if not isinstance(self.workload_id, str) or not self.workload_id:
            raise ValueError("workload_id is required")
        object.__setattr__(self, "eval_role", coerce_eval_role(self.eval_role))
        for command in (
            self.command,
            self.compile_command,
            self.profile_command,
            self.baseline_command,
        ):
            if command is not None and (
                not isinstance(command, list)
                or not command
                or any(not isinstance(arg, str) or not arg for arg in command)
            ):
                raise ValueError("Benchmark commands must be nonempty argv lists")
        if nonnegative_number(self.timeout_seconds, "timeout_seconds") == 0:
            raise ValueError("timeout_seconds must be positive")
        for name, value, lower in (
            ("warmup_runs", self.warmup_runs, 0),
            ("repetitions", self.repetitions, 3),
        ):
            if type(value) is not int or not lower <= value <= 100:
                raise ValueError(f"{name} must be an integer between {lower} and 100")


class BenchmarkRunner:
    def __init__(self, spec: BenchmarkSpec) -> None:
        self.spec = spec
        self._fingerprints: dict[Path, str] | None = None
        self._continuous_bench = build_continuous_bench_adapter()

    def _calibrate_result(
        self, result: BenchmarkResult, started: float
    ) -> BenchmarkResult:
        if self._continuous_bench is None:
            return result
        wall_clock_ms = max(1, int(round((perf_counter() - started) * 1000)))
        try:
            report = self._continuous_bench.record_benchmark(result, wall_clock_ms)
        except Exception:
            return result
        if report is None:
            return result
        return replace(
            result,
            statistics={**result.statistics, "continuous_bench": report},
        )

    def protect(self, root: str) -> None:
        paths = [
            Path(p) if Path(p).is_absolute() else Path(root) / p for p in self.spec.protected_paths
        ]
        if not paths:
            raise ValueError("protected_paths must identify the immutable benchmark harness")
        self._fingerprints = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}

    def verify_harness(self) -> None:
        if not self._fingerprints:
            # Fail closed: an unarmed runner cannot verify the harness it
            # claims is immutable. Measuring anyway would silently drop the
            # protection (and crash later while building the environment
            # identity), so say what is missing up front.
            raise RuntimeError(
                "Benchmark harness is not protected; call protect() before measuring"
            )
        for path, expected in self._fingerprints.items():
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise RuntimeError(f"Benchmark harness changed: {path.name}")

    def checkpoint(self) -> dict[str, str]:
        return {str(path): digest for path, digest in (self._fingerprints or {}).items()}

    def restore_checkpoint(self, root: str, data: dict[str, str]) -> None:
        expected = {str((Path(root) / path).resolve()) for path in self.spec.protected_paths}
        actual = {str(Path(path).resolve()) for path in data}
        if actual != expected:
            raise ValueError("Checkpoint harness identity differs from configured protected paths")
        self._fingerprints = {Path(path): digest for path, digest in data.items()}
        self.verify_harness()

    async def measure(self, root: str, *, baseline: bool = False) -> BenchmarkResult:
        self.verify_harness()
        started = perf_counter()
        environment = await asyncio.to_thread(capture_environment, self.spec.environment)
        if self.spec.compile_command:
            await run_command(self.spec.compile_command, root, self.spec.timeout_seconds)
        command = (
            self.spec.baseline_command
            if baseline and self.spec.baseline_command
            else self.spec.command
        )
        samples = []
        for index in range(self.spec.warmup_runs + self.spec.repetitions):
            stdout = await run_command(command, root, self.spec.timeout_seconds)
            try:
                result = BenchmarkResult.from_dict(json.loads(stdout.strip().splitlines()[-1]))
            except (ValueError, TypeError, KeyError, IndexError) as exc:
                raise ValueError("Benchmark must emit a final JSON BenchmarkResult") from exc
            if result.workload_id != self.spec.workload_id:
                raise ValueError("Benchmark workload_id differs from the configured workload")
            self.verify_harness()
            if not result.compile_success or not result.correctness:
                return self._calibrate_result(
                    replace(result, eval_role=self.spec.eval_role), started
                )
            if index >= self.spec.warmup_runs:
                samples.append(result)
        if any(sample.metrics.keys() != samples[0].metrics.keys() for sample in samples):
            raise ValueError("Benchmark samples report different metrics")
        values = {key: [sample.metrics[key] for sample in samples] for key in samples[0].metrics}
        medians = {key: statistics.median(series) for key, series in values.items()}
        if "peak_memory_gb" in values:
            medians["peak_memory_gb"] = max(values["peak_memory_gb"])
        dispersion = {
            key: (
                100 * statistics.stdev(series) / statistics.mean(series)
                if statistics.mean(series)
                else 0
            )
            for key, series in values.items()
        }
        after = await asyncio.to_thread(capture_environment, self.spec.environment)
        if after["identity"] != environment["identity"]:
            raise ValueError("Benchmark hardware/runtime identity changed during measurement")
        identity = {
            **environment["identity"],
            "harness": sorted((path.name, digest) for path, digest in self._fingerprints.items()),
        }
        result = replace(
            samples[0],
            metrics=medians,
            numerical_error=(
                max(sample.numerical_error for sample in samples)
                if all(sample.numerical_error is not None for sample in samples)
                else None
            ),
            statistics={
                "count": len(samples),
                "warmup_runs": self.spec.warmup_runs,
                "samples": values,
                "dispersion_pct": dispersion,
                "environment": environment,
                "conditions_after": after["conditions"],
            },
            environment_id=hashlib.sha256(
                json.dumps(identity, sort_keys=True).encode()
            ).hexdigest(),
            eval_role=self.spec.eval_role,
        )
        self.verify_harness()
        if self.spec.profile_command:
            profile = await run_command(self.spec.profile_command, root, self.spec.timeout_seconds)
            self.verify_harness()
            result = replace(result, profile=profile)
        return self._calibrate_result(result, started)

    async def independent_reeval(
        self,
        eval_root: str,
        *,
        agent_workspace: str | None = None,
        agent_reported: BenchmarkResult | None = None,
    ) -> IndependentReevalOutcome:
        """Re-measure correctness under a sealed ``eval_root``.

        Fingerprint attestation always runs first and fail-closes. ``agent_reported``
        never flips ``passed`` — only the sealed measure result does. When
        ``agent_workspace`` is supplied, ``eval_root`` must resolve outside that
        tree (Agent-writable paths are not sealed). Dual-gate accept
        (``UC_DUAL_GATE_ENFORCE`` / ticket 04) calls this API; callers may also
        gate on ``independent_reeval_enforce_enabled``.
        """
        resolved_root = str(Path(eval_root).resolve())
        # Intentionally unused for the pass decision (Agent self-report is not
        # authoritative). Kept on the signature so T4 can pass it for logging.
        _ = agent_reported

        if agent_workspace is not None and _path_is_under(
            Path(eval_root), Path(agent_workspace)
        ):
            return IndependentReevalOutcome(
                passed=False,
                correctness=False,
                attestation_ok=False,
                result=None,
                reasons=[
                    "eval_root must be outside the agent workspace; "
                    "a sealed root cannot live under Agent-writable trees"
                ],
                eval_root=resolved_root,
            )

        try:
            self.verify_harness()
        except RuntimeError as exc:
            return IndependentReevalOutcome(
                passed=False,
                correctness=False,
                attestation_ok=False,
                result=None,
                reasons=[str(exc)],
                eval_root=resolved_root,
            )

        try:
            result = await self.measure(resolved_root)
        except RuntimeError as exc:
            message = str(exc)
            if "harness" in message.lower() or "not protected" in message.lower():
                return IndependentReevalOutcome(
                    passed=False,
                    correctness=False,
                    attestation_ok=False,
                    result=None,
                    reasons=[message],
                    eval_root=resolved_root,
                )
            raise

        reasons: list[str] = []
        if not result.compile_success:
            reasons.append("compile_success is false")
        if not result.correctness:
            reasons.append("correctness is false")
        passed = bool(result.compile_success and result.correctness)
        return IndependentReevalOutcome(
            passed=passed,
            correctness=result.correctness,
            attestation_ok=True,
            result=result,
            reasons=reasons,
            eval_root=resolved_root,
        )
