#!/bin/zsh
set -eu
cd "${0:A:h}"
task_runtime="${PWD}/../../work/pomerado-runtime/node_modules"
if [[ ! -x "$task_runtime/node/bin/node" ]]; then
  print -u2 'Локальный Pomerado не установлен. Инструкция: POMERADO.md'
  exit 1
fi
exec "$task_runtime/node/bin/node" ./pomerado-background.mjs "$@"
