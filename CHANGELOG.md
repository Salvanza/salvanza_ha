# Changelog

## [0.2.1] - 2026-12-04

The first release, installable from the Home Assistant Marketplace (2026.11 and later) or HACS (before 2026.11).

### Fixed

* A backup still being written is left out of the list until it finishes. Before, each refresh of Home Assistant's backup list during an upload tried to read it, was refused by the server, and logged a warning (seen six times during one 3.4 GB backup to PBS 4.2).

### Changed

* README: installing with the Marketplace or HACS, and what the Add service button on the integration's page does.

## [0.2.0]

First version meant for other people. Not released on its own: 0.2.1 is the first release.

### Added

* Backup agent for Home Assistant 2025.2 and later: store, list, download, delete and restore, for scheduled, pre-update and manual backups, on every installation type.
* Pure Python client for the Proxmox Backup Server backup and reader protocols (HTTP/2): four chunks at a time, link watchdog, nothing left behind by a failed transfer.
* Setup with certificate fingerprint pinning, re-authentication, reconfigure, diagnostics, and a repair notice for a token that cannot delete.
* A namespace that does not exist is reported when the connection is tested, not at the first backup.
* Tests: a fake Proxmox Backup Server that follows the real one's rules, fault injection (cuts, stalls, slow and refused connections at many points), a live suite against a real PBS, a real Home Assistant end-to-end run including a restore from the PBS, and a run across Home Assistant versions. GitHub workflows run them on a spread of versions.

### Fixed (found by testing against a real server and real Home Assistant releases)

* A restored chunk is checked against its digest; a damaged one now fails the restore instead of being restored.
* A hung server is given up on after two minutes of silence. Before, the check could itself wait on the stuck connection.
* An answer cut short by a lost connection is never taken for a whole one.
* A failure of Home Assistant's own backup stream is reported as itself, not as an internal error.
* Backups started in the same second, or with the clock a little behind the last backup, take the next free second (the server wants each one newer than the last); a clock far behind is reported.
* Backups for the same group wait for each other (the server allows one at a time) and say so if the group stays busy.
* A backup group that belongs to a different API token is explained instead of failing with a bare 400.
* Deleting a snapshot that is already gone is reported as not found.
* Chunks another client stored compressed (shared through deduplication) can be read back; Python before 3.14 gets the `zstandard` package through the manifest.
* The integration loads and unloads on Home Assistant 2025.2 to 2026.2, which lack some newer hooks (`async_on_state_change`, the backup progress callback).
