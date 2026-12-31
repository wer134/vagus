# vagus Git 운영 매뉴얼 v1.0 · 2026-12-31

GitHub Flow를 사용한다. main은 항상 실행 가능한 상태로 유지하고 PR로만 변경한다. 한 작업을 한 PR에 담고 가급적 1~2일 안에 검토와 병합을 마친다. 연구 역할과 실험 검토 절차는 [AGENTS.md](../AGENTS.md)를 따른다.

## 관리자와 저장소 설정

GitHub 전담 관리자는 저장소 설정, 훅과 CI, PR 검토·병합, 릴리스 태그와 문제 변경 복구를 맡는다. 권한이나 협업자가 바뀔 때 다음 항목을 확인한다.

- 관리자 포함 main 보호를 적용한다. 최신 main 반영과 GitHub Actions의 `vagus-ci` 성공을 요구하며 강제 push와 삭제를 막는다.
- 쓰기 권한이 있는 사람이 한 명일 때도 PR은 필수다. 두 명 이상이 되면 관리자가 Settings → Branches에서 승인 최소 1명을 설정한다. 같은 계정을 쓰는 두 작업 환경은 독립 승인자로 계산하지 않는다.
- Squash merge만 허용한다. 기본 제목은 PR 제목이며 본문은 비운다. 병합한 원격 작업 브랜치는 자동 삭제한다. 고정 브랜치 `feat/codex-work`, `feat/agy-work`는 `Keep research worktrees` 규칙으로 삭제와 강제 갱신을 막는다.

## clone 후 1회 설정

저장소 루트에서 실행한다. 연결된 워크트리는 로컬 Git 설정을 공유하며 각 체크아웃의 `.githooks`를 사용한다.

```bash
git config --local user.name "wer134"
git config --local user.email "87606833+wer134@users.noreply.github.com"
git config --local core.hooksPath .githooks
git config --local pull.rebase false
git config --local pull.ff only
git config --local fetch.prune true
git config --local rebase.autoStash true
git config --local push.autoSetupRemote true  # Git 2.37+
sh .github/test-hooks.sh
```

## 작업과 제출

일반 작업은 최신 원격 main에서 시작한다. `~/vagus`가 main을 사용하므로 다른 워크트리에서 main을 체크아웃할 필요가 없다.

```bash
git fetch origin
git switch -c docs/topic --no-track origin/main
```

연구 담당자는 지정된 워크트리의 고정 브랜치를 사용한다. 이전 PR의 병합 여부와 미제출 변경을 확인한다. 작업 트리가 깨끗할 때 `git fetch origin` 후 `git merge origin/main`으로 동기화한다. Squash 병합 후에도 같은 절차로 공통 기준점을 갱신하고 `git diff origin/main...HEAD`로 이번 변경만 남았는지 확인한다. 충돌을 해결하면 `git add <파일>`과 `git merge --continue`를 실행한다. 취소하려면 `git merge --abort`를 사용한다.

- 브랜치는 `feat/`, `fix/`, `docs/`, `results/` 중 하나로 시작한다. 도구 이름을 접두사로 쓰지 않는다.
- 커밋과 PR 제목은 `<type>: <설명>`으로 쓴다. type은 feat, fix, docs, results, chore 중 하나다. 자동 생성된 Merge, Revert, fixup!, squash! 커밋은 제목 형식만 예외다.
- 커밋과 PR 전체에서 AI 도구, 에이전트 서명, 세션 링크를 제외한다. 훅은 대표 문구만 탐지하므로 직접 검토한다. 훅 우회는 금지한다.

Python 3.11 가상환경에서 다음 검사를 수행한다. CI는 훅, 복구 연구 코드의 Ruff 검사와 Python 컴파일, 회귀 검사, 보고서·도판 테스트를 실행한다. PR에서는 브랜치와 제목·본문도 검사한다. 서비스 빌드나 전체 실험 재현은 변경 범위에 따라 별도로 실행해 PR에 기록한다.

```bash
python -m pip install ruff==0.17.6 -r autonomous-network-mgmt/requirements-research.txt
bash .github/check.sh
git add -p                      # 새 파일은 git add <파일>
git diff --staged --check
git diff --staged
git commit -m "docs: 작업 절차 설명"
git log -1 --format='%an <%ae> | %cn <%ce>%n%B'
git fetch origin
git merge origin/main
git diff --stat origin/main...HEAD
git push -u origin HEAD
gh pr create --base main
```

동기화로 코드가 바뀌면 검사를 다시 실행한다. main과 공유 브랜치의 이력은 보존한다. 사용자 지시 없는 rebase, filter-repo, 강제 push를 금지한다. 개인 브랜치에서 명시적으로 허가받은 rebase에 한해 충돌 해결 후 `git add <파일>`, `git rebase --continue`를 사용한다. 취소는 `git rebase --abort`, 허가받은 원격 갱신은 `git push --force-with-lease`로 한다.

## 검토와 병합

- [ ] 변경 이유와 내용, 검증 명령과 결과가 명확하며 한 가지 작업만 포함한다.
- [ ] 실험은 재현 조건과 실패 결과를 기록하고 수치와 논문 주장을 대조했다.
- [ ] 비밀번호, 토큰, .env 파일이 없고 제목·본문과 최종 Squash 메시지가 규칙을 따른다.
- [ ] 최신 main을 반영했고 필수 검사와 필요한 승인이 완료됐다.

병합 후 `git -C ~/vagus pull --ff-only`로 깨끗한 main을 갱신한다. 로컬 브랜치 삭제는 사용자 지시와 병합 확인 후에만 한다. Squash 병합은 `-d`가 거부될 수 있으므로 미제출 커밋과 연결된 워크트리를 확인한 뒤 승인된 임시 브랜치에만 `git branch -D <브랜치>`를 쓴다. 타인의 브랜치는 동의 없이 수정하거나 삭제하지 않는다.

## 릴리스와 문제 대응

릴리스 요청 시 검증된 main 커밋과 버전을 확인한 뒤 main 워크트리에서 실행한다. 아래 버전은 예시다.

```bash
git pull --ff-only
git tag -a v1.0.0 -m "v1.0.0"
git push origin v1.0.0
```

| 상황 | 대응 |
| --- | --- |
| 병합 후 결함 | 최신 main에서 fix 브랜치를 만들고 `git revert <Squash 해시>` 후 검증과 PR을 진행한다. |
| 커밋 분실 | `git reflog`에서 찾아 `git branch fix/recover <해시>`로 보존한다. |
| 로컬 main에 실수로 커밋 | `git switch -c feat/rescue`로 보존한다. 원격과 차이를 검토하고 사용자의 지시를 받아 로컬 main을 복원한다. |
| 비밀정보 노출 | 즉시 키를 폐기·재발급하고 관리자에게 알린다. 사용 이력과 노출 범위도 확인한다. |
| 회귀 지점 추적 | 깨끗한 작업 트리에서 `git bisect start <bad> <good>` 후 good/bad 판정을 반복하고 `git bisect reset`으로 돌아온다. |
