import logging
import sys

from traitlets import Unicode
from traitlets.config import Application

from bitsygrader.cli.commands.serve import ServeCommand
from bitsygrader.cli.commands.worker import WorkerCommand


class BitsyGraderCLI(Application):
    name = "bitsygrader"
    description = "BitsyGrader - JupyterHub assignment management tool with LTI support"

    subcommands = {
        'serve': (ServeCommand, "Start the BitsyGrader JupyterHub service."),
        'worker': (WorkerCommand, "Run grading workers and scheduled LTI tasks."),
    }

    log_level = Unicode('DEBUG', help="Logging level").tag(config=True)
    log_format = Unicode(
        "%(asctime)s [%(name)s] %(levelname)s | %(module)s.%(funcName)s:%(lineno)d | %(message)s",
        help="Logging format").tag(config=False)

    def parse_command_line(self, argv=None):
        if argv is None:
            argv = sys.argv[1:]
        else:
            argv = list(argv)

        if argv and argv[0] not in self.subcommands:
            for idx, token in enumerate(argv):
                if token in self.subcommands:
                    argv = [token] + argv[:idx] + argv[idx + 1:]
                    break

        return super().parse_command_line(argv)

    def start(self):
        self._init_logging()
        self._configure_logger(self)
        self.log.info("Starting BitsyGrader from main")

        if self.subapp is None:
            self.log.info("No subcommand specified. Use --help to see available commands.")
            self.print_help()
            return

        self._configure_logger(self.subapp)
        self.subapp.start()

    def _init_logging(self):
        log_level = getattr(logging, self.log_level)
        logging.basicConfig(
            level=log_level,
            format=self.log_format,
            stream=sys.stdout,
        )
        self.log.setLevel(log_level)

    def _configure_logger(self, app):
        log_level = getattr(logging, self.log_level)
        app.log.setLevel(log_level)
        if app.log.handlers:
            for handler in app.log.handlers:
                handler.setFormatter(logging.Formatter(self.log_format))


def main():
    return BitsyGraderCLI.launch_instance()


if __name__ == "__main__":
    sys.exit(main())