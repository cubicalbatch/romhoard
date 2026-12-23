"""Shared fixtures for library tests."""

import logging

import pytest


@pytest.fixture
def all_logs(caplog):
    """Capture every log record at DEBUG, whichever logger emits it.

    ``caplog`` listens on the root logger, but the project's own loggers
    (``library``, ``library.metadata``, ``django``, ... in romhoard/settings.py
    LOGGING) do not propagate to it, so plain ``caplog`` sees none of their
    records. Tests asserting that a secret never reaches a log use this.
    """
    caplog.set_level(logging.DEBUG)
    isolated = [
        logger
        for logger in logging.root.manager.loggerDict.values()
        if isinstance(logger, logging.Logger) and not logger.propagate
    ]
    for logger in isolated:
        caplog.set_level(logging.DEBUG, logger=logger.name)
        logger.addHandler(caplog.handler)
    yield caplog
    for logger in isolated:
        logger.removeHandler(caplog.handler)
