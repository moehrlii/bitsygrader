from traitlets import Bool, Integer, Unicode
from traitlets.config import Configurable


class SystemdExecutorConfig(Configurable):

    user_mode = Bool(
        False,
        help=(
            "Runs systemd commands with --user. Requires an active user session "
            "(e.g., via 'loginctl enable-linger <user>')."
        ),
    ).tag(config=True)

    unit_name_template = Unicode(
        "bitsygrader-{job_id}",
        help=(
            "Template for naming transient systemd units. The placeholder "
            "'{job_id}' is substituted with the generated job identifier."
        ),
    ).tag(config=True)

    job_root = Unicode(
        "/var/lib/bitsygrader/jobs",
        help="Filesystem root where job bundles are materialised during grading.",
    ).tag(config=True)

    runtime_directory_root = Unicode(
        "/run/bitsygrader",
        help="Base directory used for transient runtime files consumed by systemd.",
    ).tag(config=True)

    working_directory = Unicode(
        "/work",
        help="Working directory exposed to the runner process inside the unit.",
    ).tag(config=True)

    python_executable = Unicode(
        "",
        allow_none=True,
        help=(
            "Optional Python executable inside the grading environment used to launch the Jupyter-kernel. "
        ),
    ).tag(config=True)

    runner_entrypoint = Unicode(
        "python3 -m bitsygrader_systemd.kernel_bootstrap",
        help="Command/interpreter prefix used to launch the sandboxed kernel bootstrap inside systemd.",
    ).tag(config=True)

    unit_slice = Unicode(
        default_value="",
        allow_none=True,
        help="Optional systemd slice that should host the transient unit.",
    ).tag(config=True)

    start_timeout = Integer(
        120,
        help="Maximum seconds allowed for notebook execution before terminating the unit.",
    ).tag(config=True)

    kernel_startup_timeout = Integer(
        30,
        help="Maximum seconds to wait for the Jupyter kernel to bind.",
    ).tag(config=True)

    stop_timeout = Integer(
        30,
        help="Grace period before forcefully tearing down lingering units.",
    ).tag(config=True)

    private_network = Bool(
        True,
        help=(
            "Isolate the transient unit in a private network namespace (PrivateNetwork=yes) "
            "and restrict sockets to AF_UNIX."
        ),
    ).tag(config=True)

    memory_max = Unicode(
        default_value="",
        allow_none=True,
        help="Optional systemd MemoryMax cgroup limit (e.g. '1G') for the transient unit.",
    ).tag(config=True)

    cpu_quota = Unicode(
        default_value="",
        allow_none=True,
        help="Optional systemd CPUQuota cgroup limit (e.g. '100%') for the transient unit.",
    ).tag(config=True)

    preserve_job_artifacts = Bool(
        False,
        help="Keep job bundles on disk instead of cleaning them.",
    ).tag(config=True)

    result_filename = Unicode(
        "results.json",
        help="Relative filename storing execution outcomes",
    ).tag(config=True)

    journal_max_lines = Integer(
        200,
        help="Limit the number of journald log lines captured when a unit fails.",
    ).tag(config=True)