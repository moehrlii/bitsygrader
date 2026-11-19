from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_PINNED_IPC_FDS: list[int] = []


def _scrub_environment() -> None:
    for key in list(os.environ.keys()):
        if key.startswith("BITSYGRADER_"):
            os.environ.pop(key, None)
    # Point HOME/IPYTHONDIR to ephemeral /tmp inside PrivateTmp=true sandbox
    os.environ["HOME"] = "/tmp"
    os.environ.setdefault("IPYTHONDIR", "/tmp/.ipython")


def _ensure_short_unix_socket_path(connection_file: str) -> str:
    """Prevent Linux's 108-byte AF_UNIX `sun_path` limit from breaking IPC sockets. (s. `_execute_over_ipc`)"""
    conn_path = Path(connection_file)
    if not conn_path.is_file() or not Path("/proc/self/fd").is_dir():
        return connection_file

    try:
        data = json.loads(conn_path.read_text(encoding="utf-8"))
    except Exception:
        return connection_file

    if data.get("transport") != "ipc":
        return connection_file

    ip_prefix = str(data.get("ip", ""))
    if len(ip_prefix) <= 85:
        return connection_file

    prefix_path = Path(ip_prefix)
    parent_dir = prefix_path.parent
    if not parent_dir.is_dir():
        return connection_file

    dir_fd = os.open(parent_dir, os.O_RDONLY | os.O_DIRECTORY)
    _PINNED_IPC_FDS.append(dir_fd)
    data["ip"] = f"/proc/self/fd/{dir_fd}/{prefix_path.name}"
    conn_path.write_text(json.dumps(data), encoding="utf-8")
    return connection_file


def launch_kernel(connection_file: str, workdir: str = "/work", kernel_name: str = "") -> None:
    _scrub_environment()
    connection_file = _ensure_short_unix_socket_path(connection_file)
    work_path = Path(workdir)
    if work_path.is_dir():
        os.chdir(work_path)

    normalized_kernel = (kernel_name or "").strip().lower()
    is_python_kernel = normalized_kernel in {"", "python", "python3"}

    if is_python_kernel:
        from ipykernel.kernelapp import IPKernelApp

        os.umask(0o000)
        app = IPKernelApp.instance()
        app.initialize(["-f", connection_file])
        os.umask(0o077)
        app.start()
        return

    from jupyter_client.kernelspec import KernelSpecManager

    spec = KernelSpecManager().get_kernel_spec(kernel_name)
    argv = [
        connection_file if token == "{connection_file}" else token
        for token in spec.argv
    ]
    os.umask(0o000)
    os.execvp(argv[0], argv)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit("Usage: kernel_bootstrap.py <connection_file> [workdir] [kernel_name]")
    connection_file = args[0]
    workdir = args[1] if len(args) > 1 else "/work"
    kernel_name = args[2] if len(args) > 2 else ""
    launch_kernel(connection_file=connection_file, workdir=workdir, kernel_name=kernel_name)


if __name__ == "__main__":
    main()
