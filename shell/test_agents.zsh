#!/usr/bin/env zsh
#
# test_agents.zsh — tests for the `agents` shortcut.
#
# Run:  zsh shell/test_agents.zsh
#
# HOME is a temp dir and a fake `claude` first on PATH prints its folder and arguments, so no
# real session list is opened.

emulate -L zsh
setopt no_unset

HERE="${0:A:h}"
TMP="$(mktemp -d)"
TMP="${TMP:A}"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/bin" "$TMP/home/Projects"
print -r -- '#!/bin/sh
echo "$PWD|$*"' > "$TMP/bin/claude"
chmod +x "$TMP/bin/claude"

typeset -g fail=0
check() {
  if [[ "$2" == "$3" ]]; then
    printf '  ok   %s\n' "$1"
  else
    fail=1
    printf '  FAIL %s\n       expected: %s\n       actual:   %s\n' "$1" "$2" "$3"
  fi
}

run() { ( cd / && HOME="$TMP/home" PATH="$TMP/bin:$PATH" "$HERE/agents" "$@" 2>&1 ) }

check "opens the list in ~/Projects from anywhere" "$TMP/home/Projects|agents" "$(run)"
check "passes its arguments on" "$TMP/home/Projects|agents --model opus" "$(run --model opus)"

rmdir "$TMP/home/Projects"
run >/dev/null; rc=$?
check "fails when ~/Projects is missing" "1" "$rc"

exit $fail
