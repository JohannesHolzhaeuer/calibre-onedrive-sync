"""Logging configuration behaviour.

``get_logger``/``configure_logging`` are the single place that decides where
plugin records go; both honour the ``Settings.debug`` switch.
"""

from __future__ import annotations

import logging

from onedrive_sync.common import log


def test_get_logger_without_debug_keeps_inherited_level():
    logger = log.get_logger("onedrive_sync.mcdc_probe")
    assert logger.level == logging.NOTSET


def test_get_logger_with_debug_pins_debug_level():
    logger = log.get_logger("onedrive_sync.mcdc_probe_debug", debug=True)
    assert logger.level == logging.DEBUG


def test_configure_logging_switches_the_plugin_level():
    plugin_logger = logging.getLogger("onedrive_sync")
    original = plugin_logger.level
    try:
        log.configure_logging(True)
        assert plugin_logger.level == logging.DEBUG
        log.configure_logging(False)
        assert plugin_logger.level == logging.WARNING
    finally:
        plugin_logger.setLevel(original)
