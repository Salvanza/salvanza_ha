import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "salvanza_pbs_backup"))
from pbs_client import PbsClient, PbsConfig  # noqa: E402

CFG = json.loads((ROOT / ".test-config.json").read_text())


async def main() -> None:
    cfg = PbsConfig(CFG["host"], CFG["port"], CFG["datastore"], CFG["backup"]["auth_id"], CFG["backup"]["secret"], CFG["fingerprint"], backup_id=sys.argv[1] if len(sys.argv) > 1 else "ha-proto-test")
    c = PbsClient(cfg)
    for s in await c.list_snapshots():
        await c.delete_snapshot(s["backup-time"])
        print("deleted", s["backup-time"])
    await c.close()


asyncio.run(main())
