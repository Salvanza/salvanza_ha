# Salvanza Home Assistant Connector for Proxmox Backup Server

Store your Home Assistant backups on a [Proxmox Backup Server](https://www.proxmox.com/en/products/proxmox-backup-server) (PBS), and restore them from it.

The connector adds your PBS as a **backup location** in Home Assistant, next to "This system". Everything Home Assistant backs up can go there:

* the **automatic backups** on your schedule,
* the **backups taken before an update** (Core, apps and the operating system),
* manual backups.

Restoring, downloading and deleting work from Settings, System, Backups like any other location. It works on every installation type (Home Assistant OS, Container, Core and Supervised) and on every CPU, because it is plain Python and needs no extra program.

> This is not an official Proxmox or Home Assistant product. Proxmox is a trademark of Proxmox Server Solutions GmbH.

## What you get on the server

Each Home Assistant backup is one snapshot in a backup group `host/<backup id>` (the backup id defaults to the name of your Home Assistant location). The snapshot appears in the PBS web interface with a comment such as "Home Assistant 2026.11.0 backup: Automatic backup 2026.11.0". Your PBS then does what it does for everything else: retention by prune jobs, verification, garbage collection and sync to another server.

Home Assistant's backups are already compressed archives, and encrypted when you set a backup password in Home Assistant. For that reason the PBS cannot deduplicate them much. The value is central, verified, offsite-able storage with the rest of your backups, not space saving.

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

Use one token for each Home Assistant. PBS records which token wrote a snapshot and only that token may delete it.

## Install

**With HACS:** HACS, three dots, Custom repositories, add this repository as an Integration, then download it and restart Home Assistant.

**By hand:** copy the folder `custom_components/salvanza_pbs_backup` into the `custom_components` folder of your Home Assistant configuration and restart.

## Set up in Home Assistant

1. Settings, Devices and services, Add integration, **Salvanza Home Assistant Connector for Proxmox Backup Server**.
2. Enter the server address and port (8007), the datastore, an optional namespace, the API token ID (`homeassistant@pbs!ha`) and its secret.
3. If the server's certificate is self-signed, which is the PBS default, the next screen shows its **fingerprint**. Compare it with the one in the PBS web interface (Dashboard, Show Fingerprint) and continue. The fingerprint is stored. If the certificate ever changes, the connection stops until you confirm the new one under Reconfigure.
4. Settings, System, Backups: switch the new location on under Automatic backups, and choose how many backups to keep.

Changing the address or the token later: the integration's menu, Reconfigure. A refused token starts a re-authentication prompt.

## Limits to know

* A backup is stored as it is made. A transfer that is cut off leaves nothing on the server and is tried again at the next backup.
* The first time the backup list is shown, each snapshot's description is read once and remembered.
* PBS client side encryption is not used. Set a backup password in Home Assistant instead, it encrypts the archive before it leaves.
* Backups made by other tools in the same group are ignored.

## Troubleshooting

| Message | Meaning |
|---|---|
| The server refused this token, or it has no permission on the datastore | Wrong token, or only the user or only the token has a role on the datastore |
| The datastore or the namespace does not exist | Check the names, and that the namespace was created in PBS |
| Home Assistant cannot delete old backups (repair notice) | The token lacks `Datastore.Prune`, see the roles above |
| The server certificate does not match the pinned fingerprint | The server's certificate changed: check it, then Reconfigure |

Diagnostics can be downloaded from the integration's page. Secrets and addresses are removed.

## Development

```
python -m venv .venv314   # Python 3.14 for Home Assistant 2026.11
pip install pytest-homeassistant-custom-component pytest-asyncio h2
pytest
```

The tests run the integration inside a Home Assistant test instance against an in-process fake Proxmox Backup Server (`tests/fake_pbs.py`). Licence: GPL-3.0 or later.
