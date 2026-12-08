# Salvanza for Proxmox Backup Server - Connector for Home Assistant

The Home Assistant integration of Salvanza for Proxmox Backup Server (in Home Assistant it is simply called Salvanza for Proxmox Backup Server). It works on its own: you do not need the Salvanza backup client for your computers to use it.

Store your Home Assistant backups on a [Proxmox Backup Server](https://www.proxmox.com/en/products/proxmox-backup-server) (PBS), and restore them from it.

[![Open the repository in the Marketplace of my Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Salvanza&repository=salvanza_ha&category=integration)

This is an integration, so it installs from the Marketplace (HACS before Home Assistant 2026.11), not from the app store. The button opens the Marketplace, or HACS on older Home Assistant. See [Install](#install).

The connector adds your PBS as a **backup location** in Home Assistant, next to "This system". Everything Home Assistant backs up can go there:

* the **automatic backups** on your schedule,
* the **backups taken before an update** (Core, apps and the operating system),
* manual backups.

Restoring, downloading and deleting work from Settings, System, Backups like any other location. It works on every installation type (Home Assistant OS, Container, Core and Supervised) and on every CPU, because it is plain Python and needs no extra program.

![The PBS next to "This system" in a backup's locations](docs/screenshots/07-backup-details.png)

> This is not an official Proxmox or Home Assistant product. Proxmox is a trademark of Proxmox Server Solutions GmbH.

## What you get on the server

Each Home Assistant backup is one snapshot in a backup group `host/<backup id>` (the backup id defaults to the name of your Home Assistant location). The snapshot appears in the PBS web interface with a comment such as "Home Assistant 2026.11.0 backup: Automatic backup 2026.11.0". Your PBS then does what it does for everything else: retention by prune jobs, verification, garbage collection and sync to another server.

Home Assistant's backups are already compressed archives, and encrypted when you set a backup password in Home Assistant. For that reason the PBS cannot deduplicate them much. The value is central, verified, offsite-able storage with the rest of your backups, not space saving.

## Compatibility

Home Assistant **2025.2 and later**, every installation type. The test suite passes on Home Assistant 2025.2, 2025.7, 2025.12, 2026.2, 2026.3, 2026.6, 2026.9 and 2026.10, on Python 3.13 and 3.14, and the integration has been run on a real Home Assistant OS 2026.11.0 including a restore (see Testing below). It is tested against Proxmox Backup Server 4.2. It speaks the same backup protocol as the official client, so 3.x should work, but has not been tried.

## Set up the Proxmox Backup Server

Make a user and an API token for Home Assistant, on the PBS (as root, or use the web interface):

```
proxmox-backup-manager user create homeassistant@pbs --password 'choose-a-password'
proxmox-backup-manager user generate-token homeassistant@pbs ha
```

Note the token secret it prints, it is shown once. A token's permissions are the overlap of the user's and the token's, so give **both** the same role on the datastore:

```
proxmox-backup-manager acl update /datastore/DATASTORE DatastorePowerUser --auth-id homeassistant@pbs
proxmox-backup-manager acl update /datastore/DATASTORE DatastorePowerUser --auth-id 'homeassistant@pbs!ha'
```

Which role:

| Role | Home Assistant can | Retention |
|---|---|---|
| `DatastorePowerUser` | store, list, restore and **delete** | Home Assistant's "number of backups to keep" works |
| `DatastoreBackup` | store, list and restore | delete fails: set retention in a PBS prune job, and set a high number of backups to keep in Home Assistant |

To keep Home Assistant in its own area of the datastore, make a namespace and grant the role on `/datastore/DATASTORE/NAMESPACE` instead.

**Use one token for each Home Assistant, and keep it.** PBS records which token wrote a backup group, and only that token may add to it or delete from it. If you later make a new token with a different name for the same Backup ID, the connector tells you the group belongs to another token: either keep using the first token, or choose a new Backup ID for the new one.

## Install

From Home Assistant 2026.11 the community catalog is built in, as the Marketplace. Before 2026.11 it came from HACS, which you installed yourself. Use the one your Home Assistant has. This button opens this repository in the right one:

[![Open the repository in the Marketplace of my Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Salvanza&repository=salvanza_ha&category=integration)

**Home Assistant 2026.11 and later, with the Marketplace:** press the button, or Settings, Marketplace, Add from link, enter `Salvanza/salvanza_ha` (or `https://github.com/Salvanza/salvanza_ha`) and Add. Open it in the list and Install, then Install again to confirm the version. The first time, the Marketplace asks you to connect GitHub and to accept that community projects are not reviewed by the Home Assistant project. The setup below opens straight after the install, with no restart; if Settings, System, Repairs asks for a restart, restart. After an update, restart Home Assistant.

**Before Home Assistant 2026.11, with HACS:** press the button, which opens this repository in HACS, then download it and restart Home Assistant. Without the button: HACS, three dots, Custom repositories, add this repository as an Integration. When you update Home Assistant to 2026.11 or later, the Marketplace takes it over from HACS by itself.

**By hand:** copy the folder `custom_components/salvanza_pbs_backup` into the `custom_components` folder of your Home Assistant configuration and restart.

## Set up in Home Assistant

1. Settings, Devices and services, Add integration, search for **Salvanza**.

   ![Add integration](docs/screenshots/01-add-integration.png)

2. Enter the server address and port (8007), the datastore, an optional namespace, the API token ID (`homeassistant@pbs!ha`) and its secret. The connection is tested, and a namespace that does not exist is reported here.

   ![The connection details](docs/screenshots/02-connection-details.png)

3. If the server's certificate is self-signed, which is the PBS default, the next screen shows its **fingerprint**. Compare it with the one in the PBS web interface (Dashboard, Show Fingerprint) and continue. The fingerprint is stored. If the certificate ever changes, the connection stops until you confirm the new one under Reconfigure.

   ![Trust this server](docs/screenshots/03-fingerprint.png)

4. Settings, System, Backups, Automatic backups: switch the new location on under Locations, and choose how many backups to keep.

   ![Locations for automatic backups](docs/screenshots/05-backup-settings.png)

The backups on the server then show in the list with the PBS as one of their locations:

![My backups](docs/screenshots/06-backups-list.png)

Changing the address or the token later: the integration's menu, Reconfigure. A refused token starts a re-authentication prompt.

Each PBS connection is listed under Services on the integration's page (Settings, Devices and services, Salvanza for Proxmox Backup Server). The **Add service** button there adds another connection, for example a second PBS or another datastore, and each one becomes a backup location of its own. You do not need it for a single server.

## How it behaves

* A backup is stored as it is made. A transfer that is cut off leaves nothing on the server and is tried again at the next backup. A hung connection is given up on after two minutes of silence instead of waiting for ever.
* Every chunk read back is checked against its digest, so a damaged chunk fails the restore instead of being restored.
* Home Assistant runs one backup at a time and does not queue another: while a backup is being made and sent to the PBS, a second request (for example the backup before an add-on update, when you use "update all") is refused with "Backup manager busy". The time a backup keeps Home Assistant busy includes the transfer to the PBS: a typical 3 GB full backup takes about a minute on a local network, but on a slow link it can take much longer, so schedule the automatic backup away from the times you run updates. Add-on backups before an update go only to Home Assistant's default location, not to the PBS. The backup before a Core update is a full automatic backup and does go to the PBS.
* The PBS accepts one backup at a time per backup group. A second backup that starts while one is running waits for its turn (up to a minute), and one that starts in the same second as another gets the next free second.
* The PBS wants each backup to be newer than the last one in its group. If this system's clock is a little behind the last backup the connector takes the next free second; if it is far behind (more than ten minutes) it says so, because the clock needs fixing.
* The first time the backup list is shown, each snapshot's description is read once and remembered.
* Memory use stays small however big the backup is: about 100 MB more than idle while a 1 GB backup is stored.
* PBS client side encryption is not used. Set a backup password in Home Assistant instead, it encrypts the archive before it leaves.
* Backups made by other tools in the same group are ignored.

## Troubleshooting

| Message | Meaning |
|---|---|
| The server refused this token, or it has no permission on the datastore | Wrong token, or only the user or only the token has a role on the datastore |
| This backup group belongs to a different API token | The group was first written by another token: use that token, or choose another Backup ID |
| The datastore or the namespace does not exist | Check the names, and that the namespace was created in PBS |
| Home Assistant cannot delete old backups (repair notice) | The token lacks `Datastore.Prune`, see the roles above |
| The server certificate does not match the pinned fingerprint | The server's certificate changed: check it, then Reconfigure |
| This system's clock is behind the newest backup on the server | Fix the time on this Home Assistant |
| Another backup session is still open for this backup group | A dropped connection the server has not noticed yet: try again in a few minutes |

Known issue in Home Assistant itself (seen on Home Assistant OS 2026.11.0): restoring from a location other than "This system" fails with a `KeyError: '.cloud_backup'` in the Supervisor integration when the same backup is also still stored in "This system". Restore the local copy in that case. When the local copy is gone (the case a PBS is for), restoring from the PBS works.

Diagnostics can be downloaded from the integration's page. Secrets and addresses are removed.

## Testing

* **Unit and integration tests** (`pytest`) run inside a Home Assistant test instance against an in-process fake Proxmox Backup Server (`tests/fake_pbs.py`) that follows the rules of the real one, and are run on GitHub for a spread of Home Assistant versions (`.github/workflows/tests.yml`).
* **Fault injection**: a proxy (`tests/faultproxy.py`) cuts, stalls, slows and refuses the connection while transfers run, at many points, and every case must end clearly with nothing half-stored and the next attempt working.
* **Against a real PBS** (`tests/live_suite.py`) and **on a real Home Assistant** (`tests/ha_e2e.py`, which also drives a restore from the PBS, and `tests/ha_queue.py`, which stores a 3 GB backup, asks for a second backup while it runs and runs a burst of small ones), by hand, with a test server of your own. They take the addresses of your test machines from `.test-config.json` and the environment variables `SALVANZA_TEST_MINT`, `SALVANZA_TEST_HAOS` and `SALVANZA_TEST_PBS_SSH` (ssh targets such as `user@host`), and nothing about any particular network is stored in this repository.

```
python -m venv .venv   # Python 3.14 for current Home Assistant releases
pip install pytest-homeassistant-custom-component pytest-asyncio h2
pytest
```

Licence: GPL-3.0 or later.
