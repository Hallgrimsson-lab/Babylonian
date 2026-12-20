#!/usr/bin/env bash
# Copy the shared JS runtime and the vendored BabylonJS builds from the R package (inst/htmlwidgets)
# into the Python package (python/src/babylonian/lib). Run from anywhere after editing the runtime.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
src="$root/inst/htmlwidgets"
dst="$root/python/src/babylonian/lib"
cp "$src/lib/babylon.js" "$dst/babylon.js"
cp "$src/lib/babylonjs.loaders.min.js" "$dst/babylonjs.loaders.min.js"
cp "$src/babylon.js" "$dst/babylon_widget.js"
cp "$src/lib/babylonian-fieldkit/fieldkit.js" "$dst/babylonian_fieldkit.js"
echo "synced $src -> $dst"
