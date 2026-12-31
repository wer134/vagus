"""네 조건 실험의 동결(freeze), 지속 저널 기반 평가 실행(run), 요약 보고서 생성(report) CLI."""

import argparse
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from types import TracebackType
from typing import Literal, assert_never

from pydantic import ValidationError

from recovery_factorial.aggregation import build_factorial_payload
from recovery_factorial.artifacts import (
    FactorialEpisodeResult,
    FactorialExperimentPayload,
    FactorialRunMetadata,
    FrozenModel,
    write_factorial_json,
)
from recovery_factorial.evaluation import run_factorial_episode
from recovery_factorial.manifest import (
    SOURCE_ROOT,
    FactorialManifest,
    build_factorial_manifest,
    load_factorial_manifest,
    verify_factorial_manifest,
)
from recovery_factorial.policies import POLICY_BY_NAME, FactorialPolicySpec
from recovery_factorial.scenarios import FactorialScenarioCase, FactorialSplit
from recovery_research.manifest import EvaluationError

EpisodeExecutor = Callable[[FactorialScenarioCase, FactorialPolicySpec, int], FactorialEpisodeResult]


class JournalEntry(FrozenModel):
    event: Literal["start", "complete"]
    manifest_digest: str
    split: FactorialSplit
    scenario_id: str
    policy: str
    attempt_no: int = 1
    timestamp: str
    result: FactorialEpisodeResult | None = None


class Arguments(FrozenModel):
    action: Literal["freeze", "run", "report"]
    output_dir: Path | None = None
    manifest: Path | None = None
    split: FactorialSplit = FactorialSplit.DEV
    input_path: Path | None = None
    output_path: Path | None = None


class _ExclusiveDirLock:
    """같은 출력 디렉터리에서 동시에 첫 시도를 중복 생성하지 않도록 배타 잠금을 건다."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._fd: int | None = None

    def __enter__(self) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        lock_path = self._directory / ".factorial.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise EvaluationError(f"output directory is locked by another process: {self._directory}") from exc
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        _ = (exc_type, exc_val, exc_tb)
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _is_git_dirty(root: Path = SOURCE_ROOT) -> bool:
    repository = root.parents[1]
    git = ["git", "-c", f"safe.directory={repository.as_posix()}", "-C", str(repository)]
    out = subprocess.run([*git, "status", "--porcelain"], check=True, capture_output=True, text=True).stdout
    return bool(out.strip())


def _append_journal_entry(journal_path: Path, entry: JournalEntry) -> None:
    line = entry.model_dump_json() + "\n"
    with journal_path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())


def _load_shared_journal(
    journal_path: Path,
    manifest_digest: str,
    split: FactorialSplit,
    scheduled_keys: set[tuple[str, str]],
) -> tuple[set[tuple[str, str]], dict[tuple[str, str], FactorialEpisodeResult], list[FactorialEpisodeResult]]:
    """디렉터리 공용 저널을 읽고, 끝의 미완성 한 줄만 안전 절사하며 중간 손상·중복 분할 충돌은 거부한다."""
    started_primary: set[tuple[str, str]] = set()
    completed_primary: dict[tuple[str, str], FactorialEpisodeResult] = {}
    retry_results: list[FactorialEpisodeResult] = []
    if not journal_path.exists():
        return started_primary, completed_primary, retry_results

    raw_bytes = journal_path.read_bytes()
    if not raw_bytes:
        return started_primary, completed_primary, retry_results

    lines_with_ends = raw_bytes.splitlines(keepends=True)
    valid_byte_length = 0
    total_lines = len(lines_with_ends)
    truncate_needed = False
    append_newline_needed = False

    for index, raw_line in enumerate(lines_with_ends):
        lineno = index + 1
        is_last = lineno == total_lines
        has_newline = raw_line.endswith(b"\n")
        stripped = raw_line.strip()
        if not stripped:
            valid_byte_length += len(raw_line)
            continue
        try:
            text = raw_line.decode("utf-8")
            parsed = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if is_last and not has_newline:
                # 개행 없이 쓰기 도중 잘린 마지막 한 줄만 불완전 기록으로 보고 절사한다.
                truncate_needed = True
                break
            raise EvaluationError(f"corrupted journal line {lineno}: {exc}") from exc

        try:
            entry = JournalEntry.model_validate(parsed)
        except ValidationError as exc:
            if is_last and not has_newline:
                truncate_needed = True
                break
            raise EvaluationError(f"invalid journal schema at line {lineno}: {exc}") from exc

        if entry.manifest_digest != manifest_digest:
            raise EvaluationError(f"journal manifest_digest mismatch at line {lineno}")
        key = (entry.scenario_id, entry.policy)

        if key in scheduled_keys and entry.split != split:
            raise EvaluationError(
                f"overlapping split conflict for {key}: already claimed by {entry.split.value} in {journal_path.name}"
            )
        if entry.split != split:
            valid_byte_length += len(raw_line)
            if is_last and not has_newline:
                append_newline_needed = True
            continue

        if key not in scheduled_keys:
            raise EvaluationError(f"unexpected journal key for split {split.value} at line {lineno}: {key}")

        if entry.attempt_no == 1:
            if entry.event == "start":
                if key in started_primary:
                    raise EvaluationError(f"duplicate attempt_no=1 start in journal for {key}")
                started_primary.add(key)
            else:
                if entry.result is None:
                    raise EvaluationError(f"complete entry missing result at line {lineno}")
                if key in completed_primary:
                    raise EvaluationError(f"duplicate attempt_no=1 complete in journal for {key}")
                completed_primary[key] = entry.result
                started_primary.add(key)
        elif entry.attempt_no > 1 and entry.event == "complete" and entry.result is not None:
            retry_results.append(entry.result)

        valid_byte_length += len(raw_line)
        if is_last and not has_newline:
            append_newline_needed = True

    if truncate_needed:
        with journal_path.open("r+b") as stream:
            stream.truncate(valid_byte_length)
            stream.flush()
            os.fsync(stream.fileno())
    elif append_newline_needed:
        with journal_path.open("ab") as stream:
            stream.write(b"\n")
            stream.flush()
            os.fsync(stream.fileno())

    return started_primary, completed_primary, retry_results


def freeze_factorial(output_dir: Path) -> Path:
    """빈 디렉터리에 새 동결 매니페스트만 생성하고 기존 자료를 덮어쓰지 않는다."""
    if output_dir.exists() and any(p.name != ".factorial.lock" for p in output_dir.iterdir()):
        raise EvaluationError("freeze requires an empty output directory")
    with _ExclusiveDirLock(output_dir):
        if any(p.name != ".factorial.lock" for p in output_dir.iterdir()):
            raise EvaluationError("freeze requires an empty output directory")
        manifest = build_factorial_manifest()
        manifest_digest = manifest.digest
        path = output_dir / "manifest.json"
        write_factorial_json(path, manifest, replace=False)
        write_factorial_json(
            output_dir / "freeze.metadata.json",
            FactorialRunMetadata(
                created_at=datetime.now(UTC).isoformat(),
                manifest_digest=manifest_digest,
                payload_digest=manifest_digest,
                split=None,
            ),
            replace=False,
        )
        return path


def scheduled_pairs_for_split(
    manifest: FactorialManifest,
    split: FactorialSplit,
) -> tuple[tuple[FactorialScenarioCase, str], ...]:
    match split:
        case FactorialSplit.DEV_BASE:
            banks = (manifest.bank(FactorialSplit.DEV_BASE),)
        case FactorialSplit.DEV_MID97:
            banks = (manifest.bank(FactorialSplit.DEV_MID97),)
        case FactorialSplit.DEV:
            banks = (manifest.bank(FactorialSplit.DEV_BASE), manifest.bank(FactorialSplit.DEV_MID97))
        case FactorialSplit.TEST:
            banks = (manifest.bank(FactorialSplit.TEST),)
        case unreachable:
            assert_never(unreachable)
    return tuple((case, name) for bank in banks for case in bank.cases for name in bank.policy_names)


def evaluate_factorial_split_journaled(
    manifest: FactorialManifest,
    manifest_digest: str,
    split: FactorialSplit,
    journal_path: Path,
    executor: EpisodeExecutor = run_factorial_episode,
) -> FactorialExperimentPayload:
    """각 첫 시도의 시작과 완료를 공용 저널에 지속 기록하며, 재개 시 시작만 남은 건은 미상 처리한다."""
    scheduled = scheduled_pairs_for_split(manifest, split)
    scheduled_keys = {(case.scenario_id, name) for case, name in scheduled}
    started_primary, completed_primary, retry_results = _load_shared_journal(
        journal_path,
        manifest_digest,
        split,
        scheduled_keys,
    )

    ordered_primary: list[FactorialEpisodeResult] = []
    for case, name in scheduled:
        key = (case.scenario_id, name)
        if key in completed_primary:
            ordered_primary.append(completed_primary[key])
            continue
        if key in started_primary:
            interrupted = FactorialEpisodeResult(
                scenario_id=case.scenario_id,
                scenario_digest=case.digest,
                workload_profile=case.workload_profile,
                cell=case.cell,
                seed=case.config.seed,
                policy=name,
                attempt_no=1,
                status="unknown",
                error="InterruptedBeforeCompletion: attempt_no=1 started in journal without completion record",
            )
            _append_journal_entry(
                journal_path,
                JournalEntry(
                    event="complete",
                    manifest_digest=manifest_digest,
                    split=split,
                    scenario_id=case.scenario_id,
                    policy=name,
                    attempt_no=1,
                    timestamp=datetime.now(UTC).isoformat(),
                    result=interrupted,
                ),
            )
            ordered_primary.append(interrupted)
            continue

        _append_journal_entry(
            journal_path,
            JournalEntry(
                event="start",
                manifest_digest=manifest_digest,
                split=split,
                scenario_id=case.scenario_id,
                policy=name,
                attempt_no=1,
                timestamp=datetime.now(UTC).isoformat(),
                result=None,
            ),
        )
        result = executor(case, POLICY_BY_NAME[name], 1)
        _append_journal_entry(
            journal_path,
            JournalEntry(
                event="complete",
                manifest_digest=manifest_digest,
                split=split,
                scenario_id=case.scenario_id,
                policy=name,
                attempt_no=1,
                timestamp=datetime.now(UTC).isoformat(),
                result=result,
            ),
        )
        ordered_primary.append(result)

    return build_factorial_payload(
        manifest_digest,
        split,
        scheduled,
        [*ordered_primary, *retry_results],
        manifest.bootstrap,
    )


def _recover_missing_metadata(
    manifest: FactorialManifest,
    manifest_digest: str,
    split: FactorialSplit,
    journal_path: Path,
    output: Path,
    metadata: Path,
) -> Path:
    """결과 JSON 작성 직후 메타데이터 작성 전 중단된 상태를 완료 저널 원자료와 내용까지 대조 후 복구한다."""
    try:
        payload = FactorialExperimentPayload.model_validate_json(output.read_text(encoding="utf-8"))
    except (ValidationError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise EvaluationError(f"existing {output.name} is corrupted and cannot be recovered: {exc}") from exc
    if payload.manifest_digest != manifest_digest or payload.split != split:
        raise EvaluationError(f"existing {output.name} provenance does not match frozen manifest/split")
    if not journal_path.exists():
        raise EvaluationError(f"cannot verify {output.name} without completed journal {journal_path.name}")
    scheduled = scheduled_pairs_for_split(manifest, split)
    expected_keys = {(case.scenario_id, name) for case, name in scheduled}
    _, completed_primary, retry_results = _load_shared_journal(
        journal_path,
        manifest_digest,
        split,
        expected_keys,
    )
    if set(completed_primary) != expected_keys:
        raise EvaluationError(f"journal is incomplete for {output.name}; cannot verify recovery")
    ordered_primary = [completed_primary[(case.scenario_id, name)] for case, name in scheduled]
    expected_payload = build_factorial_payload(
        manifest_digest,
        split,
        scheduled,
        [*ordered_primary, *retry_results],
        manifest.bootstrap,
    )
    if payload != expected_payload:
        raise EvaluationError(f"existing {output.name} content does not match completed journal records")
    digest = sha256(payload.model_dump_json().encode()).hexdigest()
    write_factorial_json(
        metadata,
        FactorialRunMetadata(
            created_at=datetime.now(UTC).isoformat(),
            manifest_digest=manifest_digest,
            payload_digest=digest,
            split=split,
        ),
        replace=False,
    )
    return output


def run_frozen_factorial(
    manifest_path: Path,
    split: FactorialSplit,
    executor: EpisodeExecutor = run_factorial_episode,
) -> Path:
    """동결 매니페스트를 검증하고 배타 잠금·공용 저널 하에 1차 평가를 실행한다."""
    run_dir = manifest_path.parent
    with _ExclusiveDirLock(run_dir):
        manifest = load_factorial_manifest(manifest_path)
        manifest_digest = manifest.digest
        frozen = FactorialRunMetadata.model_validate_json(
            (run_dir / "freeze.metadata.json").read_text(encoding="utf-8")
        )
        if frozen.split is not None or frozen.manifest_digest != manifest_digest or frozen.payload_digest != manifest_digest:
            raise EvaluationError("manifest changed after freeze")
        if split == FactorialSplit.TEST and (manifest.git_dirty or _is_git_dirty()):
            raise EvaluationError("final test split requires a manifest frozen from a clean git commit (git_dirty=False)")

        output = run_dir / f"{split.value}.json"
        metadata = run_dir / f"{split.value}.metadata.json"
        if output.exists() and metadata.exists():
            raise EvaluationError(f"existing {split.value} output is preserved; create a new run directory")
        if metadata.exists() and not output.exists():
            raise EvaluationError(f"orphaned metadata without {output.name}")
        verify_factorial_manifest(manifest)

        journal_path = run_dir / "attempts.journal.jsonl"
        if output.exists() and not metadata.exists():
            return _recover_missing_metadata(manifest, manifest_digest, split, journal_path, output, metadata)

        payload = evaluate_factorial_split_journaled(
            manifest,
            manifest_digest,
            split,
            journal_path,
            executor=executor,
        )
        digest = sha256(payload.model_dump_json().encode()).hexdigest()
        write_factorial_json(output, payload, replace=False)
        write_factorial_json(
            metadata,
            FactorialRunMetadata(
                created_at=datetime.now(UTC).isoformat(),
                manifest_digest=manifest_digest,
                payload_digest=digest,
                split=split,
            ),
            replace=False,
        )
        return output


def write_factorial_report(input_path: Path, output_path: Path) -> Path:
    """기존 파일 및 원자료(.json/.jsonl/.lock) 경로를 덮어쓰지 않고 요약 보고서를 저장한다."""
    if output_path.suffix.lower() in {".json", ".jsonl", ".lock"}:
        raise EvaluationError(f"report output must not target raw data extension: {output_path}")
    if output_path.exists() or output_path.is_symlink():
        raise EvaluationError(f"report output already exists and is preserved: {output_path}")
    if output_path.resolve() == input_path.resolve():
        raise EvaluationError("report output path collides with input path")
    payload = FactorialExperimentPayload.model_validate_json(input_path.read_text(encoding="utf-8"))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(render_factorial_report(payload))
    return output_path


def _fmt_rate(count: int, denom: int, unknown: int) -> str:
    pct = 100.0 * count / denom if denom else 0.0
    if unknown == 0:
        return f"`{count}/{denom}` ({pct:.1f}%)"
    upper = 100.0 * (count + unknown) / denom if denom else 0.0
    return f"`{count}/{denom}` ({pct:.1f}%–{upper:.1f}%, 미상 {unknown})"


def _fmt_opt(value: float | None, digits: int = 3) -> str:
    return "결측" if value is None else f"{value:.{digits}f}"


def render_factorial_report(payload: FactorialExperimentPayload) -> str:
    lines: list[str] = [
        f"# 네 조건 복귀 제어 평가 요약 (`{payload.split.value}`)",
        "",
        f"- **manifest_digest**: `{payload.manifest_digest}`",
        f"- **예정 1차 에피소드 수**: `{payload.scheduled_primary_count}` (`attempt_no=1` 관측 `{len(payload.primary_episodes)}`, 재시도 `{len(payload.retry_episodes)}`)",
        "",
        "## 1. 조건·정책별 요약 (분모 = 예정 에피소드 수)",
        "",
        "| 프로필 | 셀 | 정책 | 위험 복귀 (`k/N`) | 기한 내 안전 복귀 (`k/N`) | 시간 초과 | 잘못된 완료 | 미우회 / 우회후미복귀 | 시도당 위험 (`k/att`) | 평균 선언 지연 (관측) | 평균 과부하 면적 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in payload.summaries:
        att = s.conditional_unsafe_per_attempt
        att_txt = f"`{att.unsafe_among_attempts}/{att.attempts}` ({100.0 * att.rate:.1f}%)" if att.rate is not None else "`0/0` (결측)"
        delay_txt = f"{_fmt_opt(s.declaration_delay.mean, 2)} ({s.declaration_delay.observed})"
        lines.append(
            f"| `{s.workload_profile.value}` | `{s.cell.value}` | `{s.policy}` | "
            f"{_fmt_rate(s.unsafe_restore.count, s.scheduled_episodes, s.unknown_episodes)} | "
            f"{_fmt_rate(s.timely_safe_restoration.count, s.scheduled_episodes, s.unknown_episodes)} | "
            f"`{s.timeout.count}/{s.scheduled_episodes}` | `{s.false_completion.count}/{s.scheduled_episodes}` | "
            f"`{s.no_detour.count}` / `{s.detour_without_restore.count}` | {att_txt} | {delay_txt} | {_fmt_opt(s.overload_area.mean, 3)} |"
        )

    lines.extend(
        [
            "",
            "## 2. 복합 셀(`C11`) 주요 시드 군집 대응 차이 (95% 퍼센타일 구간)",
            "",
            "| 프로필 | 비교 (`후보 − 기준`) | 지표 | 평균 차이 | 95% 구간 | 유효 쌍 (`paired/total`) | 시드 수 |",
            "|---|---|---|---:|---|---:|---:|",
        ]
    )
    for c in payload.comparisons:
        if c.cell.value != "C11":
            continue
        if c.metric.value not in ("unsafe_restore", "timely_safe_restoration", "declaration_delay", "overload_area"):
            continue
        est = c.estimate
        ci_txt = f"[{_fmt_opt(est.ci_low, 4)}, {_fmt_opt(est.ci_high, 4)}]"
        lines.append(
            f"| `{c.workload_profile.value}` | `{c.candidate}` − `{c.baseline}` | `{c.metric.value}` | "
            f"{_fmt_opt(est.mean_difference, 4)} | {ci_txt} | `{est.paired_episodes}/{est.total_pairs}` | `{est.seed_count}` |"
        )

    lines.extend(
        [
            "",
            "## 3. 2×2 셀 상호작용 `(C11−C10)−(C01−C00)` (동일 시드 재표집 95% 구간)",
            "",
            "| 프로필 | 정책 | 지표 | 평균 상호작용 | 95% 구간 | 완전 시드 (`paired/total`) |",
            "|---|---|---|---:|---|---:|",
        ]
    )
    for it in payload.interactions:
        if it.metric.value not in ("unsafe_restore", "timely_safe_restoration"):
            continue
        est = it.estimate
        ci_txt = f"[{_fmt_opt(est.ci_low, 4)}, {_fmt_opt(est.ci_high, 4)}]"
        lines.append(
            f"| `{it.workload_profile.value}` | `{it.policy}` | `{it.metric.value}` | "
            f"{_fmt_opt(est.mean_difference, 4)} | {ci_txt} | `{est.paired_episodes}/{est.total_pairs}` |"
        )
    lines.append("")
    return "\n".join(lines)


def parse_arguments(argv: Sequence[str] | None = None) -> Arguments:
    parser = argparse.ArgumentParser(description="네 조건 복귀 제어 동결·평가·보고 CLI")
    commands = parser.add_subparsers(dest="action", required=True)

    freeze_p = commands.add_parser("freeze", help="정책·시나리오·소스를 동결")
    freeze_p.add_argument("--output-dir", type=Path, required=True)

    run_p = commands.add_parser("run", help="동결된 매니페스트로 지정 split 실행(기존 완료 결과 덮어쓰기 금지)")
    run_p.add_argument("--manifest", type=Path, required=True)
    run_p.add_argument("--split", choices=tuple(s.value for s in FactorialSplit), required=True)

    rep_p = commands.add_parser("report", help="저장된 평가 JSON에서 한국어 요약표 생성(기존 파일 덮어쓰기 금지)")
    rep_p.add_argument("--input", dest="input_path", type=Path, required=True)
    rep_p.add_argument("--output", dest="output_path", type=Path, required=True)

    return Arguments.model_validate(vars(parser.parse_args(list(argv) if argv is not None else None)))


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = parse_arguments(argv)
        match args.action:
            case "freeze":
                if args.output_dir is None:
                    raise EvaluationError("freeze requires --output-dir")
                output = freeze_factorial(args.output_dir)
                print(f"네 조건 평가 설정 동결 완료: {output}")
            case "run":
                if args.manifest is None:
                    raise EvaluationError("run requires --manifest")
                output = run_frozen_factorial(args.manifest, args.split)
                print(f"네 조건 {args.split.value} 평가 저장 완료: {output}")
            case "report":
                if args.input_path is None or args.output_path is None:
                    raise EvaluationError("report requires --input and --output")
                out_path = write_factorial_report(args.input_path, args.output_path)
                print(f"네 조건 요약 보고서 생성 완료: {out_path}")
            case unreachable:
                assert_never(unreachable)
    except (EvaluationError, ValidationError, OSError, subprocess.CalledProcessError) as error:
        print(f"네 조건 연구 실행 거부: {error}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
