import re
from pathlib import Path

p = Path(__file__).with_name("test_pbs_client.py")
s = p.read_text()
s = re.sub(r"PbsClient\((cfg\(pbs[^\n]*?\))\)", r"PbsClient(\1, http)", s)
s = re.sub(r"async def (test_\w+)\(pbs(, monkeypatch)?\)", lambda m: f"async def {m.group(1)}(pbs, http{m.group(2) or ''})", s)
p.write_text(s)
print(s.count("http)"), "clients patched")
