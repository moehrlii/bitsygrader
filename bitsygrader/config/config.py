from traitlets import Bool, Enum, Float, Instance, Integer
from traitlets.config import Configurable, Unicode


class DatabaseConfig(Configurable):
    uri = Unicode(
        "sqlite:///bitsygrader.db",
        help="Database URI for BitsyGrader.",
    ).tag(config=True)
    echo = Bool(False, help="Echo queries to the console for debugging.").tag(config=True)
    auto_migrate = Bool(
        True,
        help="Automatically apply database schema migrations at startup.",
    ).tag(config=True)
    thread_pool_workers = Integer(
        8,
        help="Number of worker threads used to offload synchronous database calls from the asyncio event loop.",
    ).tag(config=True)


class StorageConfig(Configurable):
    backend_class = Unicode(
        "bitsygrader.core.storage.local.LocalStorageBackend",
        help="Python path to the StorageBackend implementation.",
    ).tag(config=True)
    root_path = Unicode(
        "assets",
        help="Root directory or prefix for stored assignment assets.",
    ).tag(config=True)


class LTISyncTaskConfig(Configurable):
    enabled = Bool(
        False,
        help="Enable/disable the LTI sync task.",
    ).tag(config=True)
    interval = Unicode(
        "5m",
        help="Interval for the LTI sync task.",
    ).tag(config=True)


class LTIConfig(Configurable):
    enabled = Bool(False, help="Enable/disable LTI configuration").tag(config=True)

    lms_url = Unicode(
        "",
        help="LMS URL for LTI integration.",
    ).tag(config=True)
    platform = Enum(
        values=["moodle", "canvas"],
        default_value="moodle",
        help="LTI platform type.",
    ).tag(config=True)
    client_id = Unicode("", help="LTI client ID for authentication.").tag(config=True)
    token_url = Unicode(
        "",
        help="Token URL for LTI authentication.",
    ).tag(config=True)
    key_path = Unicode(
        "",
        help="Path to the private key for LTI authentication.",
    ).tag(config=True)
    lti_url = Unicode(
        "",
        help="LTI URL for the application.",
    ).tag(config=True)
    nrps_url = Unicode(
        "",
        help="URL for the Names and Roles Provisioning Service (NRPS).",
    ).tag(config=True)
    auth_state_lms_id_claim = Unicode(
        "",
        allow_none=True,
        help=(
            "Optional dotted path inside JupyterHub auth_state for the LTI user ID (sub), "
            "e.g. 'lti13_user.sub' or 'oauth_user.sub'. Auto-detected when unset."
        ),
    ).tag(config=True)

    sync_task = Instance(
        LTISyncTaskConfig,
        allow_none=True,
    ).tag(config=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if self.sync_task is None:
            self.sync_task = LTISyncTaskConfig(parent=self)


class AutogradeConfig(Configurable):
    enabled = Bool(
        False,
        help="Enable/disable autograding for assignments.",
    ).tag(config=True)
    workers = Integer(
        16,
        help=(
            "Number of concurrent workers for autograding tasks. "
            "More workers can speed up processing but may require more resources."
        ),
    ).tag(config=True)
    cooldown_period = Unicode(
        "1h",
        help=(
            "Cooldown period for autograding after a submission. "
            "Format: <number><unit>, e.g., '1h' for 1 hour, '30m' for 30 minutes."
        ),
    ).tag(config=True)
    executor_class = Unicode(
        "",
        help="Class to handle the execution of autograding tasks. ",
        allow_none=True,
    ).tag(config=True)
    poll_interval = Float(
        1.0,
        help="Interval in seconds between database polls for queued grading jobs.",
    ).tag(config=True)
    lease_seconds = Integer(
        300,
        help="Timeout in seconds before a running grading job is reclaimed as stale.",
    ).tag(config=True)
    max_attempts = Integer(
        8,
        help="Maximum execution attempts for a grading job before marking it failed.",
    ).tag(config=True)
    lti_retry_interval = Unicode(
        "1m",
        help="Interval for retrying pending or failed LTI grade passbacks.",
    ).tag(config=True)

    # TODO: Maybe take a more dynamic approach here instead of using hard rules to protect from targeted overloading 


class BitsyGraderConfig(Configurable):
    database = Instance(DatabaseConfig, allow_none=True).tag(config=True)
    storage = Instance(StorageConfig, allow_none=True).tag(config=True)
    lti = Instance(LTIConfig, allow_none=True).tag(config=True)
    autograde = Instance(AutogradeConfig, allow_none=True).tag(config=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if self.database is None:
            self.database = DatabaseConfig(parent=self)
        if self.storage is None:
            self.storage = StorageConfig(parent=self)
        if self.lti is None:
            self.lti = LTIConfig(parent=self)
        if self.autograde is None:
            self.autograde = AutogradeConfig(parent=self)
