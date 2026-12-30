#!/usr/bin/env bash
# Пуш коммитов прогона в master с повторами: при отказе — fetch + rebase на свежий
# origin/master. Код выхода не 0, если пуш так и не прошёл или rebase упёрся в конфликт:
# раньше цикл в workflow всегда кончался успехом, и прогон «success» молча терял свои
# коммиты (SR-67, 26.10.2026: CONFLICT в state/lock.json — прогон зелёный).
set -u
if [[ -n "${PUSH_TOKEN:-}" ]]; then
  _token=$(printf '%s' "$PUSH_TOKEN" | tr -d '\r\n')
  _auth=$(printf 'x-access-token:%s' "$_token" | base64 | tr -d '\r\n')
  export GIT_CONFIG_COUNT=2
  export GIT_CONFIG_KEY_0=credential.helper
  export GIT_CONFIG_VALUE_0=
  export GIT_CONFIG_KEY_1=http.https://github.com/.extraheader
  export GIT_CONFIG_VALUE_1="AUTHORIZATION: basic $_auth"
  unset _token _auth
fi
for i in 1 2 3; do
  git push origin HEAD:master && exit 0
  echo "push retry $i (fetch+rebase)"
  git fetch origin master || continue
  if ! git rebase origin/master; then
    git status --short | head -20
    git rebase --abort
    echo "::error::rebase на origin/master: конфликт — коммиты прогона НЕ запушены"
    exit 1
  fi
done
echo "::error::push в master не прошёл после 3 попыток — коммиты прогона НЕ запушены"
exit 1
