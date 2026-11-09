#!/bin/bash
# Runs on the Mint test VM: unpack the repo from /tmp/ha-src.tgz and run pytest under Python 3.14
# with the Home Assistant test tooling. Usage: mint-test.sh [pytest args]
set -e
export PATH=$HOME/.local/bin:$PATH
if [ ! -x "$HOME/hav/bin/python" ]; then
  if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
  export PATH=$HOME/.local/bin:$PATH
  uv venv --python 3.14 "$HOME/hav"
  uv pip install --python "$HOME/hav/bin/python" -q pytest-homeassistant-custom-component h2 pytest-asyncio ruff
fi
rm -rf "$HOME/hasrc" && mkdir "$HOME/hasrc"
tar xzf /tmp/ha-src.tgz -C "$HOME/hasrc"
cd "$HOME/hasrc"
"$HOME/hav/bin/python" -m pytest -q --tb=short -p no:cacheprovider "$@" 2>&1 | tail -45
