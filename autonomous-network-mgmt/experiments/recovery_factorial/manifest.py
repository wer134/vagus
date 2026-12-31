"""네 조건 실험의 소스·정책·시나리오·부트스트랩 설정 동결 및 검증."""

from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from typing import Final

from recovery_factorial.artifacts import FrozenModel
from recovery_factorial.policies import (
    ALL_POLICIES,
    BASE_POLICY_NAMES,
    MID97_POLICY_NAMES,
    FactorialPolicySpec,
)
from recovery_factorial.scenarios import (
    DEV_SEEDS,
    TEST_SEEDS,
    FactorialScenarioCase,
    FactorialSplit,
    WorkloadProfile,
    bank_schedule_digest,
    profile_cases,
    verify_profile_exogenous_pairing,
    verify_seed_disjointness,
)
from recovery_research.manifest import EvaluationError, SourceHash
from recovery_research.statistics import BootstrapConfig

SOURCE_ROOT: Final = Path(__file__).resolve().parents[1]
PACKAGES: Final = (
    "recovery_control",
    "recovery_lifecycle",
    "recovery_completion",
    "recovery_research",
    "recovery_factorial",
)
SUPPORT_FILES: Final = (
    "../scripts/run_factorial_research.sh",
    "../requirements-research.txt",
)


class FactorialBank(FrozenModel):
    bank_name: FactorialSplit
    workload_profile: WorkloadProfile
    policy_names: tuple[str, ...]
    cases: tuple[FactorialScenarioCase, ...]
    schedule_digest: str


class FactorialManifest(FrozenModel):
    schema_version: str = "recovery_factorial.manifest.v1"
    contract: str = "observations_only_controller;paired_exogenous_by_profile_v1;timely_safe_restoration_v1;attempt1_primary"
    git_base: str
    git_dirty: bool
    python_version: str
    policies: tuple[FactorialPolicySpec, ...]
    banks: tuple[FactorialBank, ...]
    sources: tuple[SourceHash, ...]
    bootstrap: BootstrapConfig

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    def bank(self, name: FactorialSplit) -> FactorialBank:
        matches = tuple(b for b in self.banks if b.bank_name == name)
        if len(matches) != 1:
            raise EvaluationError(f"bank {name} requires exactly one frozen entry")
        return matches[0]


def factorial_source_hashes(root: Path = SOURCE_ROOT) -> tuple[SourceHash, ...]:
    files = sorted(path for package in PACKAGES for path in (root / package).glob("*.py"))
    if not files:
        raise EvaluationError("no factorial research source files found")
    sources = [
        SourceHash(path=path.relative_to(root).as_posix(), sha256=sha256(path.read_bytes()).hexdigest())
        for path in files
    ]
    sources.extend(
        SourceHash(path=name, sha256=sha256((root / name).read_bytes()).hexdigest())
        for name in SUPPORT_FILES
        if (root / name).is_file()
    )
    return tuple(sources)


def build_factorial_banks() -> tuple[FactorialBank, ...]:
    verify_seed_disjointness()
    dev_base_cases = profile_cases(DEV_SEEDS, WorkloadProfile.BASE)
    dev_mid97_cases = profile_cases(DEV_SEEDS, WorkloadProfile.MID97)
    test_base_cases = profile_cases(TEST_SEEDS, WorkloadProfile.BASE)

    verify_profile_exogenous_pairing(dev_base_cases)
    verify_profile_exogenous_pairing(dev_mid97_cases)
    verify_profile_exogenous_pairing(test_base_cases)
    verify_profile_exogenous_pairing(dev_base_cases + dev_mid97_cases)

    return (
        FactorialBank(
            bank_name=FactorialSplit.DEV_BASE,
            workload_profile=WorkloadProfile.BASE,
            policy_names=BASE_POLICY_NAMES,
            cases=dev_base_cases,
            schedule_digest=bank_schedule_digest(dev_base_cases),
        ),
        FactorialBank(
            bank_name=FactorialSplit.DEV_MID97,
            workload_profile=WorkloadProfile.MID97,
            policy_names=MID97_POLICY_NAMES,
            cases=dev_mid97_cases,
            schedule_digest=bank_schedule_digest(dev_mid97_cases),
        ),
        FactorialBank(
            bank_name=FactorialSplit.TEST,
            workload_profile=WorkloadProfile.BASE,
            policy_names=BASE_POLICY_NAMES,
            cases=test_base_cases,
            schedule_digest=bank_schedule_digest(test_base_cases),
        ),
    )


def build_factorial_manifest(root: Path = SOURCE_ROOT) -> FactorialManifest:
    repository = root.parents[1]
    git = ["git", "-c", f"safe.directory={repository.as_posix()}", "-C", str(repository)]
    base = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run([*git, "status", "--porcelain"], check=True, capture_output=True, text=True).stdout.strip())
    return FactorialManifest(
        git_base=base,
        git_dirty=dirty,
        python_version=sys.version,
        policies=ALL_POLICIES,
        banks=build_factorial_banks(),
        sources=factorial_source_hashes(root),
        bootstrap=BootstrapConfig(),
    )


def load_factorial_manifest(path: Path) -> FactorialManifest:
    return FactorialManifest.model_validate_json(path.read_text(encoding="utf-8"))


def verify_factorial_manifest(manifest: FactorialManifest, root: Path = SOURCE_ROOT) -> None:
    """현재 구현·정책·시나리오 뱅크·부트스트랩 설정이 동결본과 정확히 일치해야 실행한다."""
    if manifest.sources != factorial_source_hashes(root):
        raise EvaluationError("frozen factorial source hashes differ")
    if manifest.policies != ALL_POLICIES:
        raise EvaluationError("frozen factorial policy configuration differs")
    if manifest.banks != build_factorial_banks():
        raise EvaluationError("frozen factorial scenario banks differ")
    if manifest.bootstrap != BootstrapConfig():
        raise EvaluationError("frozen bootstrap configuration differs")
    if manifest.schema_version != "recovery_factorial.manifest.v1":
        raise EvaluationError("unsupported factorial manifest schema")
    if manifest.contract != "observations_only_controller;paired_exogenous_by_profile_v1;timely_safe_restoration_v1;attempt1_primary":
        raise EvaluationError("factorial evaluation contract differs")
    if manifest.python_version != sys.version:
        raise EvaluationError("Python runtime differs from frozen provenance")
