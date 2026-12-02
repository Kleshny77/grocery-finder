#!/bin/zsh
set -eu
cd "${0:A:h}"
module=grocery.server
if [[ "${1:-}" == "--stdio" ]]; then
  module=grocery.proxy
  shift
elif [[ "${1:-}" == "--update" ]]; then
  module=ops.update_mac
  shift
fi
if [[ -x ../../work/grocery-venv/bin/python ]]; then
  exec ../../work/grocery-venv/bin/python -m "$module" "$@"
fi
if [[ ! -x .venv/bin/python ]]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
fi
exec .venv/bin/python -m "$module" "$@"
