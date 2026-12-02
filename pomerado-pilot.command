#!/bin/zsh
set -eu
cd "${0:A:h}"
exec ../../work/pomerado-runtime/node_modules/node/bin/node ./pomerado-pilot.mjs
