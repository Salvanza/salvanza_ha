"""Constants for the Salvanza PBS Backup integration."""

from collections.abc import Callable

from homeassistant.util.hass_dict import HassKey

DOMAIN = "salvanza_pbs_backup"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_DATASTORE = "datastore"
CONF_NAMESPACE = "namespace"
CONF_AUTH_ID = "auth_id"
CONF_SECRET = "secret"
CONF_FINGERPRINT = "fingerprint"
CONF_BACKUP_ID = "backup_id"

DEFAULT_PORT = 8007

DATA_BACKUP_AGENT_LISTENERS: HassKey[list[Callable[[], None]]] = HassKey(
    f"{DOMAIN}.backup_agent_listeners"
)
