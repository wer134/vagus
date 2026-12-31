#!/bin/sh
set -eu
message=$(mktemp)
trap 'rm -f "$message"' EXIT
reject() {
  if "$@" 2>/dev/null; then
    echo "차단 실패 $*" >&2
    exit 1
  fi
}
for title in 'feat: 추가' 'fix: 수정' 'docs: 문서' 'results: 결과' 'chore: 관리'; do
  echo "$title" > "$message"
  .githooks/commit-msg "$message" --pr
done
for title in 'Merge branch x' 'Revert "x"' 'fixup! x' 'squash! x'; do
  echo "$title" > "$message"
  .githooks/commit-msg "$message"
  reject .githooks/commit-msg "$message" --pr
done
for title in 'bad' 'feat:  ' 'feat:설명' 'test: 설명'; do
  echo "$title" > "$message"
  reject .githooks/commit-msg "$message"
done
for line in 'Co-Authored-By: Claude' 'Generated with Claude Code' 'Claude-Session: link' 'codex'; do
  printf 'Revert "x"\n\n%s\n' "$line" > "$message"
  reject .githooks/commit-msg "$message"
done
ok='refs/heads/main a refs/heads/feat/topic b'
echo "$ok" | .githooks/pre-push
printf '%s\n' "$ok" 'refs/heads/x a refs/heads/main b' | reject .githooks/pre-push
echo '(delete) 0 refs/heads/main b' | reject .githooks/pre-push
printf 'docs: 문서\n# On branch feat/codex-work\n' > "$message"
.githooks/commit-msg "$message"
reject .githooks/commit-msg "$message" --pr
