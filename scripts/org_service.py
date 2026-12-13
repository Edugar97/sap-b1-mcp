"""Windows service for organization mode (pywin32), run by a virtual service
account (NT SERVICE\\<name>): no password to manage, no administrator rights.

Install / remove (elevated PowerShell, from the project root):

    .venv\\Scripts\\python scripts\\org_service.py install --config C:\\...\\org.toml ^
        --log-dir C:\\...\\logs\\org-service
    .venv\\Scripts\\python scripts\\org_service.py remove

``install`` registers the service STOPPED with manual start; ``--auto`` makes
it start with Windows (delayed). Folder permissions are set separately by
scripts/set_org_permissions.ps1. See docs/operations.md.

How it runs: the Service Control Manager starts the BASE python.exe (not the
venv launcher, whose child process could not talk to the SCM) as

    python.exe -I -S "<this file>" run-service --config ... --log-dir ...

-I -S keep out user site-packages, PYTHON* variables and the base
site-packages; the venv site-packages is added below. If the server stops on
its own (crash, port in use, bad config) the process exits with code 1 without
reporting "stopped", so the SCM applies the restart actions.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import site
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV_SITE = ROOT / ".venv" / "Lib" / "site-packages"
if str(VENV_SITE) not in sys.path:
    site.addsitedir(str(VENV_SITE))     # also runs pywin32.pth (DLL directory)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True          # the service account cannot write in the code

import servicemanager  # noqa: E402
import win32service  # noqa: E402
import win32serviceutil  # noqa: E402

SERVICE_NAME = "SapB1McpOrg"
DISPLAY_NAME = "SAP B1 MCP (organization mode)"
DESCRIPTION = ("Read-only remote MCP connector for SAP Business One, one Service Layer "
               "session per user. Listens on 127.0.0.1 only (behind the tunnel).")
ACCOUNT = f"NT SERVICE\\{SERVICE_NAME}"
LOG_FILE = "org-service.log"
GRACEFUL_STOP_SECONDS = 10
# Restart after 10 s, 60 s, then every 5 minutes; failure count resets after a day.
RESTART_DELAYS_MS = (10_000, 60_000, 300_000)

log = logging.getLogger("sap_b1_mcp.service")


def _options(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="org_service.py")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "run-service"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--config", required=True, help="org.toml (absolute path)")
        cmd.add_argument("--log-dir", required=True, help="folder for org-service.log")
        if name == "install":
            cmd.add_argument("--auto", action="store_true",
                             help="automatic (delayed) start instead of manual")
    sub.add_parser("remove")
    return parser.parse_args(argv)


def setup_logging(log_dir: Path) -> None:
    """Daily log file (30 days kept). stdout / stderr go to the same file."""
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.TimedRotatingFileHandler(
        log_dir / LOG_FILE, when="midnight", backupCount=30, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    log.setLevel(logging.INFO)

    class _ToLog:
        def __init__(self, level: int) -> None:
            self.level = level

        def write(self, text: str) -> int:
            if text.strip():
                logging.getLogger("sap_b1_mcp.console").log(self.level, text.rstrip())
            return len(text)

        def flush(self) -> None:
            pass

    sys.stdout, sys.stderr = _ToLog(logging.INFO), _ToLog(logging.ERROR)


class OrgService(win32serviceutil.ServiceFramework):
    _svc_name_ = SERVICE_NAME
    _svc_display_name_ = DISPLAY_NAME
    _svc_description_ = DESCRIPTION
    options: argparse.Namespace | None = None

    def __init__(self, args):
        super().__init__(args)
        self.server = None
        self.stop_requested = False

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING,
                                 waitHint=(GRACEFUL_STOP_SECONDS + 10) * 1000)
        log.info("Stop requested")
        self.stop_requested = True
        if self.server is not None:
            self.server.should_exit = True

    def SvcDoRun(self):
        opts = self.options
        setup_logging(Path(opts.log_dir))
        log.info("Service starting as %s (config %s)", ACCOUNT, opts.config)
        try:
            from src.org.app import build_server, configure_loggers

            configure_loggers()
            self.server = build_server(opts.config)
            self.server.config.timeout_graceful_shutdown = GRACEFUL_STOP_SECONDS
            if not self.stop_requested:
                self.server.run()
        except BaseException:
            log.exception("Organization mode failed")
            self._crash()
        if not self.stop_requested:
            log.error("Organization mode stopped on its own (see the errors above)")
            self._crash()
        log.info("Service stopped")

    @staticmethod
    def _crash() -> None:
        """Exit without reporting 'stopped': the SCM counts a failure and restarts."""
        logging.shutdown()
        os._exit(1)


def install(opts: argparse.Namespace) -> None:
    config, log_dir = Path(opts.config).resolve(), Path(opts.log_dir).resolve()
    if not config.is_file():
        sys.exit(f"Config not found: {config}")
    python = Path(sys._base_executable)      # the real interpreter, not the venv launcher
    command = (f'"{python}" -I -S "{Path(__file__).resolve()}" run-service '
               f'--config "{config}" --log-dir "{log_dir}"')
    start = (win32service.SERVICE_AUTO_START if opts.auto
             else win32service.SERVICE_DEMAND_START)
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        handle = win32service.CreateService(
            scm, SERVICE_NAME, DISPLAY_NAME, win32service.SERVICE_ALL_ACCESS,
            win32service.SERVICE_WIN32_OWN_PROCESS, start, win32service.SERVICE_ERROR_NORMAL,
            command, None, 0, None, ACCOUNT, None)      # virtual account: no password
        try:
            config2 = win32service.ChangeServiceConfig2
            config2(handle, win32service.SERVICE_CONFIG_DESCRIPTION, DESCRIPTION)
            if opts.auto:
                config2(handle, win32service.SERVICE_CONFIG_DELAYED_AUTO_START_INFO, True)
            config2(handle, win32service.SERVICE_CONFIG_FAILURE_ACTIONS, {
                "ResetPeriod": 24 * 60 * 60, "RebootMsg": None, "Command": None,
                "Actions": [(win32service.SC_ACTION_RESTART, ms) for ms in RESTART_DELAYS_MS]})
            config2(handle, win32service.SERVICE_CONFIG_FAILURE_ACTIONS_FLAG, True)
            # Only the traverse privilege (needed to reach folders it cannot list).
            config2(handle, win32service.SERVICE_CONFIG_REQUIRED_PRIVILEGES_INFO,
                    ["SeChangeNotifyPrivilege"])
            config2(handle, win32service.SERVICE_CONFIG_SERVICE_SID_INFO,
                    win32service.SERVICE_SID_TYPE_UNRESTRICTED)
        finally:
            win32service.CloseServiceHandle(handle)
    finally:
        win32service.CloseServiceHandle(scm)
    print(f"Installed {SERVICE_NAME} ({'automatic, delayed' if opts.auto else 'manual'} start, "
          f"stopped), account {ACCOUNT}")
    print(f"Command: {command}")


def remove() -> None:
    try:
        win32serviceutil.StopService(SERVICE_NAME)
    except Exception:       # noqa: BLE001  not running
        pass
    win32serviceutil.RemoveService(SERVICE_NAME)
    print(f"Removed {SERVICE_NAME}")


def main(argv: list[str]) -> None:
    opts = _options(argv)
    if opts.command == "install":
        install(opts)
    elif opts.command == "remove":
        remove()
    else:
        OrgService.options = opts
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(OrgService)
        servicemanager.StartServiceCtrlDispatcher()


if __name__ == "__main__":
    main(sys.argv[1:])
