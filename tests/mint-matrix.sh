#!/bin/bash
# Runs on the Mint test VM: for each Home Assistant version given, build a throwaway venv with that version and the
# matching test plugin, run the whole suite, print one result line, then delete the venv and the uv cache again
# (the VM has little disk). Usage: mint-matrix.sh 2025.2.5 2026.3.4 ...
export PATH=$HOME/.local/bin:$PATH
rm -rf "$HOME/mxsrc" && mkdir "$HOME/mxsrc"
tar xzf /tmp/ha-src.tgz -C "$HOME/mxsrc"
mkdir -p "$HOME/mxlogs"
for V in "$@"; do
  free_mb=$(df --output=avail -m / | tail -1 | tr -d ' ')
  if [ "$free_mb" -lt 700 ]; then echo "$V  SKIPPED (only ${free_mb} MB free)"; continue; fi
  case "$V" in
    2025.*|2026.1.*|2026.2.*) PY=3.13 ;;
    *) PY=3.14 ;;
  esac
  rm -rf "$HOME/mx"
  uv venv -q --python "$PY" "$HOME/mx" >"$HOME/mxlogs/$V.install" 2>&1
  EXTRA=""
  if [ "$PY" = "3.13" ]; then EXTRA="zstandard"; fi
  # older Home Assistant releases pin an aiodns that breaks with the newest pycares
  case "$V" in 2025.*) EXTRA="$EXTRA pycares<5" ;; esac
  if ! uv pip install -q --python "$HOME/mx/bin/python" "homeassistant==$V" pytest-homeassistant-custom-component h2 pytest-asyncio $EXTRA >>"$HOME/mxlogs/$V.install" 2>&1; then
    echo "$V  INSTALL FAILED: $(tail -2 "$HOME/mxlogs/$V.install" | tr '\n' ' ' | cut -c1-200)"
    rm -rf "$HOME/mx"; uv cache clean -q >/dev/null 2>&1
    continue
  fi
  PLUG=$("$HOME/mx/bin/python" -m pip list 2>/dev/null | grep -i '^pytest-homeassistant-custom-component' | tr -s ' ' | cut -d' ' -f2)
  [ -z "$PLUG" ] && PLUG=$(uv pip list --python "$HOME/mx/bin/python" 2>/dev/null | grep -i '^pytest-homeassistant-custom-component' | tr -s ' ' | cut -d' ' -f2)
  cd "$HOME/mxsrc"
  "$HOME/mx/bin/python" -m pytest ${PYTEST_ARGS:--q --tb=short --show-capture=no} -p no:cacheprovider >"$HOME/mxlogs/$V.test" 2>&1
  rc=$?
  summary=$(grep -E "passed|failed|error" "$HOME/mxlogs/$V.test" | tail -1)
  [ -z "$summary" ] && summary="no summary: $(tail -3 "$HOME/mxlogs/$V.test" | tr '\n' ' ' | cut -c1-200)"
  echo "$V  py$PY  plugin $PLUG  exit $rc  $summary"
  cd "$HOME"
  rm -rf "$HOME/mx"; uv cache clean -q >/dev/null 2>&1
done
echo "matrix done"
