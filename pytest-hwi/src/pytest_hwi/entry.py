"""pytest-hwi's `pytest11` entry point: loads the plugin where pytest-hwi runs, and elsewhere (Windows) registers
nothing but a warning that it's disabled, so other pytest runs in the environment still work."""

from __future__ import annotations

import sys

import pytest

from probectl.support import unsupported

#: Why pytest-hwi can't run here, or None where it can.
UNSUPPORTED = unsupported("pytest-hwi")


class HwiDisabledWarning(pytest.PytestWarning):
    """pytest-hwi is installed on a platform it doesn't support, so its plugin is off."""


if UNSUPPORTED is None:
    pytest_plugins = ["pytest_hwi.plugin"]
else:

    @pytest.hookimpl(trylast=True)
    def pytest_configure(config: pytest.Config) -> None:
        """Warn once that the plugin is off, and why. Where warnings are errors (`filterwarnings = error`), only
        print it, so the run still works."""
        warning = HwiDisabledWarning(f"{UNSUPPORTED}, so its plugin is disabled")
        try:
            config.issue_config_time_warning(warning, stacklevel=2)
        except HwiDisabledWarning:
            line = f"{HwiDisabledWarning.__name__}: {warning}"
            reporter = config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(line)
            else:
                print(line, file=sys.stderr)
