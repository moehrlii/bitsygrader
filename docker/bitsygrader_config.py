import os

from traitlets.config.loader import DeferredConfigString

c = get_config()

ENVIRONMENT = {
    "BITSYGRADER_DATABASE_URI": ("DatabaseConfig", "uri"),
    "BITSYGRADER_STORAGE_PATH": ("StorageConfig", "root_path"),
    "BITSYGRADER_AUTOGRADE_ENABLED": ("AutogradeConfig", "enabled"),
    "BITSYGRADER_AUTOGRADE_WORKERS": ("AutogradeConfig", "workers"),
    "BITSYGRADER_AUTOGRADE_EXECUTOR": ("AutogradeConfig", "executor_class"),
    "BITSYGRADER_LTI_ENABLED": ("LTIConfig", "enabled"),
    "BITSYGRADER_LTI_PLATFORM": ("LTIConfig", "platform"),
    "BITSYGRADER_LTI_LMS_URL": ("LTIConfig", "lms_url"),
    "BITSYGRADER_LTI_CLIENT_ID": ("LTIConfig", "client_id"),
    "BITSYGRADER_LTI_TOKEN_URL": ("LTIConfig", "token_url"),
    "BITSYGRADER_LTI_URL": ("LTIConfig", "lti_url"),
    "BITSYGRADER_LTI_NRPS_URL": ("LTIConfig", "nrps_url"),
    "BITSYGRADER_LTI_KEY_PATH": ("LTIConfig", "key_path"),
    "BITSYGRADER_LTI_USER_ID_CLAIM": ("LTIConfig", "auth_state_lms_id_claim"),
    "BITSYGRADER_LTI_SYNC_ENABLED": ("LTISyncTaskConfig", "enabled"),
    "BITSYGRADER_LTI_SYNC_INTERVAL": ("LTISyncTaskConfig", "interval"),
}

if not os.environ.get("BITSYGRADER_DATABASE_URI"):
    raise ValueError("BITSYGRADER_DATABASE_URI is not set")

c.StorageConfig.root_path = "/var/lib/bitsygrader/assets"

for variable, (section, trait) in ENVIRONMENT.items():
    if value := os.environ.get(variable):
        c[section][trait] = DeferredConfigString(value)
