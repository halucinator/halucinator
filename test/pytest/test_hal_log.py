"""
Unit test for hal logging
"""

import logging
import logging.config

import pytest

from halucinator import hal_log


class TestHalLog:
    def test_hal_logger_set_correctly(self):
        assert hal_log.getHalLogger() == logging.getLogger(hal_log.HAL_LOGGER)


# The loggers tutorial/logging.cfg lists, writing to a file instead of stdout.
# Like the tutorial file it does not name the `halucinator` package logger, so
# the backend loggers are configured by nothing in it.
CFG_WITHOUT_HALUCINATOR_PARENT = """\
[loggers]
keys=root,halucinator.main,HAL_LOG

[handlers]
keys=fileHandler

[formatters]
keys=plain

[logger_root]
level=ERROR
handlers=fileHandler

[logger_halucinator.main]
level=INFO
handlers=fileHandler
propagate=0
qualname=halucinator.main

[logger_HAL_LOG]
level=INFO
handlers=fileHandler
propagate=0
qualname=HAL_LOG

[handler_fileHandler]
class=FileHandler
level=DEBUG
formatter=plain
args=(@LOGFILE@, 'w')

[formatter_plain]
format=%(name)s|%(levelname)s|  %(message)s
"""


@pytest.fixture
def isolated_logging():
    """fileConfig() rewrites process-global logging state: put back every
    logger's level, handlers, propagate and disabled flag afterwards."""
    root = logging.getLogger()
    loggers = [lg for lg in logging.Logger.manager.loggerDict.values()
               if isinstance(lg, logging.Logger)] + [root]
    saved = [(lg, lg.level, list(lg.handlers), lg.propagate, lg.disabled)
             for lg in loggers]
    yield
    for h in root.handlers:
        if all(h not in s[2] for s in saved):
            h.close()
    for lg, level, handlers, propagate, disabled in saved:
        lg.setLevel(level)
        lg.handlers[:] = handlers
        lg.propagate = propagate
        lg.disabled = disabled


class TestCwdLogConfigDoesNotSilenceHalucinator:
    """A `logging.cfg` in the working directory must not disable the
    `halucinator.*` loggers.

    Every module in the package does `log = logging.getLogger(__name__)` at
    import time, so by the time setLogConfig() runs they are all existing
    loggers. The working-directory branch passed disable_existing_loggers=True
    (the packaged-default branch passes False), so a logging.cfg that does not
    name `halucinator` switched off every backend logger, errors included.
    """

    LOGGER = "halucinator.backends.unicorn_backend"

    @pytest.fixture
    def cwd_cfg(self, tmp_path, monkeypatch, isolated_logging):
        logfile = tmp_path / "out.log"
        (tmp_path / hal_log.LOG_CONFIG_NAME).write_text(
            CFG_WITHOUT_HALUCINATOR_PARENT.replace("@LOGFILE@",
                                                   repr(str(logfile))))
        monkeypatch.chdir(tmp_path)
        # As in a fresh `halucinator` process: the backend logger exists (its
        # module is imported) and nothing has configured its parents yet.
        lg = logging.getLogger(self.LOGGER)
        lg.disabled = False
        for name in ("halucinator", "halucinator.backends"):
            logging.getLogger(name).setLevel(logging.NOTSET)
        return lg, logfile

    def test_cwd_config_leaves_backend_logger_enabled(self, cwd_cfg):
        lg, _ = cwd_cfg
        hal_log.setLogConfig()
        assert lg.disabled is False, (
            "a logging.cfg in the working directory disabled halucinator's "
            "own loggers")

    def test_backend_error_reaches_the_configured_handler(self, cwd_cfg):
        """A backend error reaches the file's handler; the file's levels still
        apply, so a warning stays below its root level of ERROR."""
        lg, logfile = cwd_cfg
        hal_log.setLogConfig()
        lg.error("UNINIT-READ: 0x%08x", 0x20000000)
        lg.warning("below the configured level")
        for h in logging.getLogger().handlers:
            h.flush()
        text = logfile.read_text()
        assert "UNINIT-READ: 0x20000000" in text
        assert "below the configured level" not in text
