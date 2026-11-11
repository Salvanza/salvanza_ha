"""Pull the throwaway test tokens from the test PBS into .test-config.json (git-ignored).

Never prints a secret."""

import json
import os
import re
import subprocess
from pathlib import Path

try:
    HOST = os.environ["SALVANZA_TEST_PBS_SSH"]  # ssh target of the test PBS, user@host
except KeyError:
    raise SystemExit("set SALVANZA_TEST_PBS_SSH (an ssh target, user@host) before running this") from None


def ssh_cat(path: str) -> str:
    return subprocess.run(["ssh", HOST, f"cat {path}"], capture_output=True, text=True, check=True).stdout


def token(path: str) -> tuple[str, str]:
    text = ssh_cat(path)
    tid = re.search(r'"tokenid"\s*:\s*"([^"]+)"', text)
    val = re.search(r'"value"\s*:\s*"([^"]+)"', text)
    if not tid or not val:
        raise SystemExit(f"could not parse token file {path}")
    return tid.group(1), val.group(1)


fp = re.search(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){31})", ssh_cat("/tmp/ha-fp.txt"))
if not fp:
    raise SystemExit("no fingerprint")
b_id, b_secret = token("/tmp/ha-token-backup.txt")
f_id, f_secret = token("/tmp/ha-token-full.txt")
cfg = {
    "host": HOST.split("@")[-1],
    "port": 8007,
    "datastore": "teststore",
    "fingerprint": fp.group(1),
    "backup": {"auth_id": b_id, "secret": b_secret},
    "full": {"auth_id": f_id, "secret": f_secret},
}
out = Path(__file__).resolve().parent.parent / ".test-config.json"
out.write_text(json.dumps(cfg, indent=2))
print("wrote", out.name, "tokens:", b_id, f_id)
