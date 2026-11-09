"""Generate the HTML for the mockups (Home Assistant screens + text-mode UI). Rendered to PNG by render.ps1."""

from pathlib import Path

OUT = Path(__file__).resolve().parent / "html"
OUT.mkdir(exist_ok=True)

HA_CSS = """
*{box-sizing:border-box}body{margin:0;background:#e9edf1;font-family:Roboto,'Segoe UI',Arial,sans-serif;color:#212121}
.top{background:#03a9f4;color:#fff;height:56px;display:flex;align-items:center;padding:0 24px;font-size:20px}
.top .menu{margin-right:24px;font-size:22px}
.page{padding:24px;display:flex;justify-content:center;gap:24px}
.card{background:#fff;border-radius:12px;box-shadow:0 1px 3px rgba(0,0,0,.2);padding:20px}
.dialog{width:520px}.dialog h2{margin:0 0 8px;font-size:22px;font-weight:500}
.dialog p{color:#5f6368;font-size:14px;line-height:1.5;margin:8px 0 16px}
.field{border-bottom:1px solid #9aa0a6;background:#f5f5f5;border-radius:4px 4px 0 0;padding:8px 12px;margin-bottom:12px}
.field small{display:block;color:#5f6368;font-size:12px}.field span{font-size:16px}
.btns{display:flex;justify-content:flex-end;gap:16px;margin-top:20px;color:#03a9f4;font-weight:500}
.btn{padding:8px 16px;border-radius:18px}.primary{background:#03a9f4;color:#fff}
code{background:#eef2f5;padding:10px 12px;border-radius:6px;display:block;font-family:Consolas,monospace;font-size:13px;word-break:break-all}
.row{display:flex;align-items:center;padding:12px 0;border-bottom:1px solid #eee}
.row .t{flex:1}.row .t b{display:block;font-weight:500}.row .t span{font-size:13px;color:#5f6368}
.sw{width:36px;height:14px;border-radius:7px;background:#bdbdbd;position:relative}
.sw.on{background:#81d4fa}.sw.on::after{content:'';position:absolute;right:-2px;top:-3px;width:20px;height:20px;border-radius:10px;background:#03a9f4}
.sw::after{content:'';position:absolute;left:-2px;top:-3px;width:20px;height:20px;border-radius:10px;background:#fafafa;box-shadow:0 1px 3px rgba(0,0,0,.4)}
.chip{display:inline-block;border-radius:12px;background:#e1f5fe;color:#0277bd;padding:2px 10px;font-size:12px;margin-right:6px}
.chip.g{background:#e8f5e9;color:#2e7d32}
.note{background:#fff8e1;border-left:4px solid #ffb300;padding:10px 14px;border-radius:4px;font-size:13px;margin-top:12px;color:#5d4037}
.cap{position:fixed;left:0;right:0;bottom:0;background:#263238;color:#cfd8dc;padding:10px 24px;font-size:14px}
"""

TUI_CSS = """
*{box-sizing:border-box}body{margin:0;background:#0b0f14;display:flex;justify-content:center;padding:28px;font-family:'Cascadia Mono',Consolas,monospace}
.term{width:1100px;background:#12171e;color:#d6dde6;font-size:15px;line-height:1.45;border:1px solid #2b3440;border-radius:8px;overflow:hidden}
.bar{background:#1d2630;padding:6px 14px;color:#8aa0b5;font-size:13px}
.title{background:#0f62a8;color:#fff;padding:3px 12px;font-weight:bold;display:flex;justify-content:space-between}
.body{padding:10px 14px;white-space:pre}
.hint{background:#1d2630;color:#9fb3c8;padding:4px 12px;font-size:13px}
.k{color:#ffd166;font-weight:bold}.ok{color:#5bd68a}.warn{color:#ffb454}.err{color:#ff6b6b}.dim{color:#6f8296}.sel{background:#264f78;color:#fff}.hl{color:#6cc3ff}
.box{border:1px solid #3a4a5c;padding:2px 10px;margin:4px 0}
.prog{display:inline-block;width:360px;height:14px;background:#26313d;vertical-align:middle;border-radius:2px;overflow:hidden}
.prog i{display:block;height:100%;background:#3da9fc}
.cap{background:#263238;color:#cfd8dc;padding:8px 14px;font-family:Segoe UI,Arial;font-size:13px}
"""


def page(name: str, css: str, body: str) -> None:
    (OUT / f"{name}.html").write_text(
        f"<!doctype html><meta charset=utf-8><style>{css}</style>{body}", encoding="utf-8"
    )


def ha(name: str, title: str, inner: str, caption: str) -> None:
    page(
        name,
        HA_CSS,
        f'<div class=top><span class=menu>&#9776;</span>{title}</div><div class=page>{inner}</div>'
        f'<div class=cap>{caption}</div>',
    )


# ---- Home Assistant screens ------------------------------------------------
ha(
    "ha1-add",
    "Settings &gt; Devices &amp; services",
    """<div class="card dialog"><h2>Proxmox Backup Server</h2>
<p>Home Assistant backups, scheduled ones and the ones made before updates, can be stored on a Proxmox Backup Server. Use an API token. It needs the DatastoreBackup role on the datastore, and Datastore.Prune as well if Home Assistant should delete old backups itself.</p>
<div class=field><small>Host name or address</small><span>pbs.example.com</span></div>
<div class=field><small>Port</small><span>8007</span></div>
<div class=field><small>Datastore</small><span>backup</span></div>
<div class=field><small>Namespace (optional)</small><span>home</span></div>
<div class=field><small>API token ID (user@realm!tokenname)</small><span>ha@pbs!homeassistant</span></div>
<div class=field><small>API token secret</small><span>&#9679;&#9679;&#9679;&#9679;&#9679;&#9679;&#9679;&#9679;&#9679;&#9679;&#9679;&#9679;</span></div>
<div class=field><small>Backup ID (the group name in PBS)</small><span>home-assistant</span></div>
<div class=btns><span class=btn>Cancel</span><span class="btn primary">Submit</span></div></div>""",
    "1 of 3: Add the integration (Settings, Devices &amp; services, Add integration, Proxmox Backup Server)",
)
ha(
    "ha2-trust",
    "Settings &gt; Devices &amp; services",
    """<div class="card dialog"><h2>Trust this server?</h2>
<p>The server's certificate is not signed by a certificate authority this system trusts. Check that this fingerprint matches the one shown in the Proxmox Backup Server (Dashboard, Show Fingerprint), then continue.</p>
<code>07:49:87:ae:76:0f:a8:e7:97:d8:1c:f0:44:1a:65:5d:2c:f3:10:49:00:ea:2c:53:e4:0b:cc:09:95:29:c5:22</code>
<div class=note>Same idea as the first connection to a PBS in its own web interface. The fingerprint is stored, and a changed certificate stops the connection until you confirm again.</div>
<div class=btns><span class=btn>Cancel</span><span class="btn primary">Submit</span></div></div>""",
    "2 of 3: Self-signed certificate, pinned by its fingerprint (skipped when the certificate is trusted)",
)
ha(
    "ha3-settings",
    "Settings &gt; System &gt; Backups",
    """<div class="card" style="width:640px"><h2 style="margin:0 0 4px;font-weight:500">Automatic backups</h2>
<p style="color:#5f6368;font-size:14px;margin:0 0 8px">Used for the schedule and for the backup taken before an update.</p>
<div class=row><div class=t><b>Backup locations</b><span>Where each automatic backup is stored</span></div></div>
<div class=row><div class=t><b>This system</b><span>/backup on the Home Assistant host</span></div><div class="sw"></div></div>
<div class=row><div class=t><b>PBS: pbs.example.com / backup / home</b><span>Proxmox Backup Server (Salvanza). Group host/home-assistant</span></div><div class="sw on"></div></div>
<div class=row><div class=t><b>Number of backups to keep</b><span>Older ones are deleted from every location</span></div><div style="color:#03a9f4">7</div></div>
<div class=row><div class=t><b>Back up before updating</b><span>Core, apps and operating system</span></div><div class="sw on"></div></div>
<div class=note>Deleting needs a PBS token with Datastore.Prune (DatastorePowerUser). With a backup-only token, set retention in a PBS prune job instead and keep this number high.</div></div>""",
    "3 of 3: PBS appears as a backup location next to the local one, for both the schedule and the pre-update backup",
)
ha(
    "ha4-list",
    "Settings &gt; System &gt; Backups",
    """<div class="card" style="width:760px"><h2 style="margin:0 0 12px;font-weight:500">Backups</h2>
<div class=row><div class=t><b>Automatic backup 2026.11.0</b><span>9 Nov 2026, 02:00 &middot; 1.4 GB &middot; Home Assistant, database, 6 apps</span></div><div><span class="chip">This system</span><span class="chip g">PBS home</span></div></div>
<div class=row><div class=t><b>Before updating Core 2026.11.0</b><span>8 Nov 2026, 18:42 &middot; 1.4 GB &middot; pre-update</span></div><div><span class="chip">This system</span><span class="chip g">PBS home</span></div></div>
<div class=row><div class=t><b>Automatic backup 2026.10.4</b><span>6 Nov 2026, 02:00 &middot; 1.3 GB</span></div><div><span class="chip g">PBS home</span></div></div>
<div class=row><div class=t><b>Before updating Mosquitto 7.0.1</b><span>2 Nov 2026, 21:10 &middot; 1.3 GB &middot; pre-update</span></div><div><span class="chip g">PBS home</span></div></div>
<div class=note>Pick a backup, then a location to restore it from. A backup only on PBS restores straight from the server, and the same snapshots are visible in the PBS web interface under host/home-assistant.</div></div>""",
    "Backups on both locations; older ones kept only on PBS. Restore, download and delete work per location",
)

# ---- Text-mode UI -----------------------------------------------------------


def tui(name: str, title: str, right: str, body: str, hint: str, caption: str) -> None:
    page(
        name,
        TUI_CSS,
        f'<div><div class=term><div class=title><span>{title}</span><span>{right}</span></div>'
        f'<div class=body>{body}</div><div class=hint>{hint}</div></div>'
        f'<div class=cap style="width:1100px;margin-top:10px;border-radius:6px">{caption}</div></div>',
    )


tui(
    "tui1-dashboard",
    "Salvanza Backup",
    "service: running   server: pbs-main OK",
    """<span class=hl>Backup Sets</span>                                            <span class=dim>Tab: switch pane</span>
<span class=sel> Name              Next run         Last run          Result        </span>
 Documents         today 18:00      today 02:10       <span class=ok>OK</span>  412 MB
 Machine image     Sun 01:00        Sun 01:07         <span class=ok>OK</span>  38.2 GB
 Photos            tomorrow 02:00   yesterday 02:00   <span class=warn>Partial</span> 2 files
 Web server        <span class=dim>disabled</span>         <span class=dim>3 Nov</span>            <span class=err>Failed</span> no route

<span class=hl>Running now</span>
 Documents   <span class=prog><i style="width:62%"></i></span>  62%   18.4 MB/s   ETA 0:41
             <span class=dim>C:\\Users\\mick\\Documents\\Projects\\notes.docx</span>

<span class=hl>Recent</span>
 <span class=dim>02:10</span> Photos      <span class=warn>Partial</span>  2 files skipped: in use
 <span class=dim>01:07</span> Machine image <span class=ok>OK</span>  1 snapshot, 38.2 GB, dedup 91%""",
    "<span class=k>r</span> run now  <span class=k>p</span> pause  <span class=k>s</span> stop  <span class=k>e</span> edit set  <span class=k>n</span> new set  <span class=k>R</span> restore  <span class=k>u</span> undelete  <span class=k>b</span> roll back  <span class=k>l</span> logs  <span class=k>q</span> quit",
    "Dashboard: the GUI's Backup Sets and progress card in a terminal. Phase 1, built on the existing service API",
)
tui(
    "tui2-editor",
    "Backup Set: Documents",
    "step 2 of 5",
    """ <span class=dim>1 Source</span>   <span class=sel> 2 Schedule </span>   <span class=dim>3 Destination</span>   <span class=dim>4 Options</span>   <span class=dim>5 Review</span>

 <span class=hl>Run this set</span>
   (<span class=k>*</span>) On a schedule     ( ) Manually only     ( ) When a drive is connected

 <span class=hl>Schedule</span>
   <span class=box>Every day            at  18:00                </span>
   <span class=box>Also on weekdays     at  12:30                </span>
   [ ] Run missed backups when the computer is back on

 <span class=hl>Alerts</span>
   [x] E-mail me when a run fails            <span class=dim>to: mick@example.com</span>
   [ ] E-mail me after every run

 <span class=dim>Next run: today 18:00   then tomorrow 12:30</span>""",
    "<span class=k>Tab</span> next field  <span class=k>Space</span> toggle  <span class=k>PgDn</span> next step  <span class=k>PgUp</span> back  <span class=k>Ctrl+S</span> save  <span class=k>Esc</span> cancel",
    "Backup Set editor: the GUI's chevron steps as a form, same fields, same validation",
)
tui(
    "tui3-restore",
    "Restore files",
    "step 3 of 5: Files",
    """ <span class=dim>1 Source</span>  <span class=dim>2 Snapshot</span>  <span class=sel> 3 Files </span>  <span class=dim>4 Destination</span>  <span class=dim>5 Options</span>

 <span class=hl>host/DESKTOP-01</span>  snapshot <span class=hl>2026-11-08 02:10</span>   <span class=dim>412 MB in 3,204 files</span>
 <span class=dim>Search: </span><span class=box>invoice          </span>   <span class=dim>(/ to search, Esc to clear)</span>

 [-] <span class=hl>Documents/</span>
   [-] <span class=hl>Finance/</span>
 <span class=sel>     [x] invoice-2026-10.pdf                  184 KB   3 Nov   </span>
     [x] invoice-2026-09.pdf                  176 KB   2 Oct
     [ ] budget.xlsx                           64 KB   6 Nov
   [+] <span class=hl>Projects/</span>
 [+] <span class=hl>Pictures/</span>

 <span class=ok>2 files selected, 360 KB</span>""",
    "<span class=k>Up/Down</span> move  <span class=k>Space</span> tick  <span class=k>Right/Left</span> open/close  <span class=k>a</span> all  <span class=k>PgDn</span> next step  <span class=k>PgUp</span> back",
    "Restore wizard: browse the snapshot, tick files, then destination and options. Built on the same archive reader as the GUI",
)
tui(
    "tui4-run",
    "Backup running: Machine image",
    "pbs-main",
    """ <span class=hl>Machine image</span>  <span class=dim>(disk 0, 238 GB, snapshot via VSS)</span>

 Data       <span class=prog><i style="width:41%"></i></span>  41%    15.6 of 38.2 GB
 Speed      112 MB/s   <span class=dim>(upload 6 threads, 38 MB/s sent after dedup)</span>
 Elapsed    0:02:21     Left   0:03:20

 <span class=hl>Log</span>
 <span class=dim>01:00:02</span> snapshot created
 <span class=dim>01:00:05</span> connected to pbs-main, backup group host/DESKTOP-01
 <span class=dim>01:01:44</span> 3,712 chunks sent, 9,880 already on the server
 <span class=dim>01:02:10</span> <span class=warn>chunk 4,011 slow, retrying (1/5)</span>
 <span class=dim>01:02:12</span> <span class=ok>chunk 4,011 sent</span>""",
    "<span class=k>p</span> pause  <span class=k>s</span> stop  <span class=k>l</span> full log  <span class=k>Esc</span> back to dashboard (runs on in the service)",
    "Progress view, usable over SSH. The backup keeps running in the service if the window is closed",
)
print("html written to", OUT)
