# AGENTS.md

이 문서는 이 레포에서 작업하는 AI 에이전트(Claude Code 등)가 따라야 할 규칙이다.

## 석사 학위 논문 연구의 업무 분담

| 담당 | 작업 위치와 브랜치 | 책임과 산출물 |
| --- | --- | --- |
| Codex · 지도교수 역할 | `~/vagus-codex` · `feat/codex-work` | 연구 질문과 가설을 정리하고 비교 기준, 평가 지표, 완료 조건을 정한다. 제출된 결과를 재현하고, 논문에 쓸 수 있는 주장과 한계를 검토한다. |
| Antigravity · 석사 연구자 역할 | `~/vagus-agy` · `feat/agy-work` | 합의한 설계에 따라 실험을 구현·실행한다. 데이터와 실행 조건을 기록하고, 결과표와 논문 초안을 작성해 검토를 요청한다. |

### 과제 배정부터 결과 검토까지

1. Codex는 착수 전에 과제 설명에 연구 질문, 담당자, 수정할 파일이나 디렉터리, 비교 대상, 평가 지표와 완료 조건을 적는다. 두 사람이 같은 파일을 다뤄야 하면 편집 담당자 한 명을 정하고 다른 사람은 PR에서 의견을 남긴다.
2. 각자는 지정된 워크트리와 브랜치에서 배정된 범위만 수정한다. Antigravity는 실험 도중 가설이나 평가 조건을 바꿀 필요가 생기면 변경 이유를 공유하고, 사후에 추가한 분석을 결과에 표시한다.
3. 작업자는 커밋 전에 변경 범위에 해당하는 테스트와 린트를 실행하고 완료한 변경을 `main` 대상 PR로 제출한다. 실험 PR에는 기준 커밋, 데이터 버전과 분할, 설정과 시드, 재현 명령, 결과 위치를 적는다. 실패한 실험과 가설을 지지하지 않는 결과도 함께 보고한다.
4. Codex는 PR에 적힌 명령으로 핵심 결과를 확인하고 비교 조건, 수치와 논문 초안의 일치 여부를 검토한다. 보완할 내용은 PR에 남기고 Antigravity가 같은 브랜치에서 수정한다. Codex는 검토 결과와 병합 가능 여부를 기록한다.

## 1. 응답 언어

- 사용자에게 하는 모든 응답, 설명, 질문, 작업 요약은 한국어로 작성한다.
- 사용자가 영어로 질문하거나 영어 자료·로그를 다룰 때도 응답은 한국어로 한다.
- 코드, 명령어, 파일 경로, 에러 메시지, 라이브러리·API 이름은 번역하지 않고 원문 그대로 쓴다.
- 코드 주석은 기존 파일의 언어를 따른다.
- 커밋 메시지는 기존 히스토리 형식(`<type>: <설명>`)을 따른다.

## 2. 작업 시작 시

작업을 시작하면 먼저 아래를 실행한다.

```bash
git config --local user.name "wer134"
git config --local user.email "87606833+wer134@users.noreply.github.com"
git config core.hooksPath .githooks
```

## 3. Git 커밋 규칙

### 작성자

- 모든 커밋의 author/committer는 `wer134 <87606833+wer134@users.noreply.github.com>`이다.
- `Claude <noreply@anthropic.com>` 등 AI·봇 계정으로 커밋하지 않는다.

### 커밋 메시지

- 형식: `<type>: <설명>`
  - type: `feat`, `fix`, `docs`, `results`, `chore`
- 다음 내용을 넣지 않는다.
  - `Co-Authored-By: Claude ...`
  - `Generated with Claude Code`
  - `Claude-Session: https://claude.ai/code/session_...`
  - 그 외 AI 도구, 에이전트, 세션 링크를 언급하는 문구
- PR 제목과 설명에도 위 문구를 넣지 않는다.

### 브랜치

- 브랜치 이름에 `claude/` 등 도구 이름 접두사를 쓰지 않는다.
- 형식: `feat/xxx`, `fix/xxx`, `docs/xxx`, `results/xxx`

### 커밋 후 확인

커밋할 때마다 아래로 확인한다.

```bash
git log -1 --format='%an <%ae> | %cn <%ce>%n%B'
```

작성자가 위 계정이 아니거나 메시지에 금지 문구가 있으면 push 전에 `git commit --amend`로 고친다.

### 금지 사항

- 사용자 지시 없이 `git push --force`, `git filter-repo`, `git rebase`로 히스토리를 다시 쓰지 않는다.
- 사용자 지시 없이 브랜치를 삭제하지 않는다.
- `main`에 직접 push하거나 `--no-verify`로 훅을 우회하지 않는다.

## 4. GitHub 운영

Codex는 GitHub 전담 관리자로서 [Git 운영 매뉴얼](docs/git-workflow.md)에 따라 보호 규칙, 훅, CI, PR 검토와 병합, 릴리스와 복구를 관리한다. 두 연구 브랜치는 유지하고 작업마다 별도 PR을 연다. 새 clone은 매뉴얼의 초기 설정을 적용한다. PR 제출 전 `bash .github/check.sh`와 변경 범위별 검사를 실행하고, 병합 시 최신 main 반영과 필수 검사 통과를 확인한 뒤 Squash merge만 사용한다.
