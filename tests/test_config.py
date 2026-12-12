"""Settings and refresh-token storage tests."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from pathlib import Path

from onedrive_sync.common import config
from onedrive_sync.common.config import ConfigTokenStore, Settings


class FakeKeyring:
    def __init__(self) -> None:
        self.prefs: dict = {}


def test_settings_from_dict_defaults_and_clamping():
    settings = Settings.from_dict(None)
    assert settings.export_format == config.DEFAULT_EXPORT_FORMAT
    assert settings.sync_interval_minutes == config.DEFAULT_SYNC_INTERVAL

    settings = Settings.from_dict(
        {
            "sync_interval_minutes": "9999",
            "export_format": "nope",
            "import_enabled": 0,
            "export_enabled": "yes",
            "client_id": None,
        }
    )
    assert settings.sync_interval_minutes == config.MAX_SYNC_INTERVAL
    assert settings.export_format == config.DEFAULT_EXPORT_FORMAT
    assert settings.import_enabled is False
    assert settings.export_enabled is True
    assert settings.client_id == config.DEFAULT_CLIENT_ID

    settings = Settings.from_dict({"sync_interval_minutes": "not-an-int"})
    assert settings.sync_interval_minutes == config.DEFAULT_SYNC_INTERVAL
    settings = Settings.from_dict({"sync_interval_minutes": -5})
    assert settings.sync_interval_minutes == config.MIN_SYNC_INTERVAL


def test_upload_workers_default_and_clamping():
    assert Settings.from_dict(None).upload_workers == config.DEFAULT_UPLOAD_WORKERS

    settings = Settings.from_dict({"upload_workers": 99})
    assert settings.upload_workers == config.MAX_UPLOAD_WORKERS
    settings = Settings.from_dict({"upload_workers": 0})
    assert settings.upload_workers == config.MIN_UPLOAD_WORKERS
    settings = Settings.from_dict({"upload_workers": "nope"})
    assert settings.upload_workers == config.DEFAULT_UPLOAD_WORKERS


def test_load_and_save_settings_round_trip(prefs_backend):
    defaults = config.load_settings()
    assert defaults.client_id == config.DEFAULT_CLIENT_ID
    settings = Settings(
        client_id="client",
        drive_id="drive",
        folder_id="folder",
        folder_path="/Books",
        folder_name="Books",
        export_subfolder="Export",
        export_format="pdf",
        import_enabled=False,
        export_enabled=True,
        auto_sync=False,
        sync_interval_minutes=30,
        upload_workers=5,
        debug=True,
    )
    config.save_settings(settings)
    loaded = config.load_settings()
    assert loaded == settings


def test_load_settings_uses_default_client_id_when_blank(prefs_backend):
    prefs_backend.set("client_id", "")
    assert config.load_settings().client_id == config.DEFAULT_CLIENT_ID
    prefs_backend.set("client_id", "custom")
    assert config.load_settings().client_id == "custom"


def test_is_configured():
    assert not config.is_configured(Settings())
    assert not config.is_configured(Settings(client_id="c", drive_id="d"))
    assert config.is_configured(Settings(client_id="c", drive_id="d", folder_id="f"))


def test_refresh_token_keyring_preferred(monkeypatch, prefs_backend):
    ring = FakeKeyring()
    monkeypatch.setattr(config, "_keyring", lambda: ring)
    config.set_refresh_token("token")
    assert ring.prefs[config._REFRESH_TOKEN_KEY] == "token"
    assert prefs_backend.get("refresh_token") == ""
    assert config.get_refresh_token() == "token"

    ring.prefs[config._REFRESH_TOKEN_KEY] = ""
    prefs_backend.set("refresh_token", "fallback")
    assert config.get_refresh_token() == "fallback"

    config.clear_refresh_token()
    assert config._REFRESH_TOKEN_KEY not in ring.prefs
    assert prefs_backend.get("refresh_token") == ""


def test_refresh_token_falls_back_when_keyring_unavailable(monkeypatch, prefs_backend):
    monkeypatch.setattr(config, "_keyring", lambda: None)
    config.set_refresh_token("token")
    assert prefs_backend.get("refresh_token") == "token"
    assert config.get_refresh_token() == "token"


def test_refresh_token_falls_back_when_keyring_raises(monkeypatch, prefs_backend):
    class Broken:
        @property
        def prefs(self):
            raise RuntimeError("no keyring")

    monkeypatch.setattr(config, "_keyring", lambda: Broken())
    config.set_refresh_token("token")
    assert prefs_backend.get("refresh_token") == "token"


def test_refresh_token_corrupt_value(monkeypatch, prefs_backend):
    monkeypatch.setattr(config, "_keyring", lambda: None)

    def broken_get(_key, _default=None):
        raise ValueError("corrupt")

    prefs_backend.get = broken_get
    assert config.get_refresh_token() == ""


def test_no_prefs_runtime(monkeypatch):
    monkeypatch.setattr(config, "prefs", None)
    assert config.load_settings() == Settings()
    config.save_settings(Settings(client_id="x"))
    assert config.get_refresh_token() == ""
    config.set_refresh_token("token")
    config.clear_refresh_token()


def test_config_token_store(monkeypatch):
    store = ConfigTokenStore()
    values = {}
    monkeypatch.setattr(config, "get_refresh_token", lambda: values.get("token", ""))
    monkeypatch.setattr(
        config, "set_refresh_token", lambda token: values.__setitem__("token", token)
    )
    monkeypatch.setattr(config, "clear_refresh_token", lambda: values.clear())
    assert store.get() == ""
    store.set("abc")
    assert store.get() == "abc"
    store.clear()
    assert store.get() == ""


def test_library_profiles_keep_destinations_and_transfer_options_separate(prefs_backend):
    try:
        config.activate_library("library-a")
        config.save_settings(
            Settings(
                client_id="shared-client",
                drive_id="drive-a",
                folder_id="folder-a",
                folder_path="/A",
                export_format="pdf",
                upload_workers=5,
            )
        )
        assert config.load_settings().folder_path == "/A"

        config.activate_library("library-b")
        other = config.load_settings()
        assert other.folder_id == ""
        assert other.folder_path == ""
        assert other.export_format == config.DEFAULT_EXPORT_FORMAT
        config.save_settings(
            Settings(client_id="shared-client", drive_id="d", folder_id="b", folder_path="/B")
        )

        config.activate_library("library-a")
        restored = config.load_settings()
        assert restored.folder_path == "/A"
        assert restored.export_format == "pdf"
        assert restored.upload_workers == 5
        config.activate_library("library-b")
        assert config.load_settings().folder_path == "/B"
    finally:
        config.activate_library("")


def test_active_library_id_follows_activate_library():
    try:
        config.activate_library("library-a")
        assert config.active_library_id() == "library-a"
        # An empty id is the legacy, unscoped mode used outside calibre.
        config.activate_library(None)
        assert config.active_library_id() == ""
    finally:
        config.activate_library("")


def test_library_profiles_tolerate_missing_corrupt_or_unusable_values(monkeypatch, prefs_backend):
    # Without calibre (no JSONConfig) there is nothing to read or save.
    monkeypatch.setattr(config, "prefs", None)
    assert config._library_profiles() == ({}, False)

    monkeypatch.setattr(config, "prefs", prefs_backend)
    # A real map is returned as-is and reported as non-empty.
    prefs_backend.set(config._LIBRARY_PROFILES_KEY, {"library-a": {"folder_id": "folder-a"}})
    assert config._library_profiles() == ({"library-a": {"folder_id": "folder-a"}}, True)

    # Anything that is not a mapping is ignored instead of raising later.
    prefs_backend.set(config._LIBRARY_PROFILES_KEY, ["not", "a", "mapping"])
    assert config._library_profiles() == ({}, False)

    def corrupt_get(_key, _default=None):
        raise ValueError("corrupt settings")

    prefs_backend.get = corrupt_get
    assert config._library_profiles() == ({}, False)


def test_legacy_settings_are_used_until_the_first_profile_is_saved(prefs_backend):
    prefs_backend.set("drive_id", "legacy-drive")
    prefs_backend.set("folder_id", "legacy-folder")
    config.activate_library("first-library")
    try:
        assert config.load_settings().folder_id == "legacy-folder"
        config.save_settings(config.load_settings())
        config.activate_library("second-library")
        assert config.load_settings().folder_id == ""
    finally:
        config.activate_library("")


def test_import_bootstrap_registers_defaults_with_jsonconfig(monkeypatch):
    """Importing the module seeds a fresh JSONConfig with every default."""

    class FakeJSONConfig:
        instances = []

        def __init__(self, key):
            self.key = key
            self.defaults = {}
            FakeJSONConfig.instances.append(self)

    calibre_config = types.ModuleType("calibre.utils.config")
    calibre_config.JSONConfig = FakeJSONConfig
    calibre_utils = types.ModuleType("calibre.utils")
    calibre_utils.config = calibre_config
    monkeypatch.setitem(sys.modules, "calibre.utils", calibre_utils)
    monkeypatch.setitem(sys.modules, "calibre.utils.config", calibre_config)

    # Execute the real source in a throwaway namespace instead of reloading the
    # imported module: the latter would recreate the shared Settings type.
    # The path is derived from the repo layout, not ``config.__file__``: the
    # MC/DC instrumenting loader (``pytest --mcdc``) builds module specs without
    # an origin, so instrumented modules carry no ``__file__``.
    source_path = str(Path(__file__).resolve().parents[1] / "src" / "common" / "config.py")
    source = Path(source_path).read_text(encoding="utf-8")
    probe_name = "onedrive_sync.common._config_import_probe"
    probe = types.ModuleType(probe_name)
    probe.__package__ = "onedrive_sync.common"
    probe.__file__ = source_path
    monkeypatch.setitem(sys.modules, probe_name, probe)
    exec(compile(source, source_path, "exec"), probe.__dict__)

    created = FakeJSONConfig.instances[-1]
    assert probe.prefs is created
    assert created.key == config._PLUGIN_KEY
    assert created.defaults == config.DEFAULTS


def test_keyring_import_returns_the_calibre_module(monkeypatch):
    fake_keyring = types.ModuleType("calibre.utils.keyring")
    calibre_utils = types.ModuleType("calibre.utils")
    calibre_utils.keyring = fake_keyring
    monkeypatch.setitem(sys.modules, "calibre.utils", calibre_utils)
    monkeypatch.setitem(sys.modules, "calibre.utils.keyring", fake_keyring)

    assert config._keyring() is fake_keyring


def test_refresh_token_uses_json_when_keyring_read_raises(monkeypatch, prefs_backend):
    class BrokenKeyring:
        def __init__(self):
            self.prefs = self

        def get(self, _key, _default=None):
            raise RuntimeError("keyring locked")

    prefs_backend.set("refresh_token", "fallback")
    monkeypatch.setattr(config, "_keyring", lambda: BrokenKeyring())

    assert config.get_refresh_token() == "fallback"


def test_make_prefs_builds_a_store_when_calibre_is_present(monkeypatch):
    """``_make_prefs`` wires every default into a real JSONConfig store."""

    class FakeJSONConfig:
        def __init__(self, *args) -> None:
            self.defaults: dict = {}

    monkeypatch.setattr(config, "JSONConfig", FakeJSONConfig)

    store = config._make_prefs()
    assert isinstance(store, FakeJSONConfig)
    assert store.defaults["client_id"] == config.DEFAULT_CLIENT_ID


def test_from_dict_passes_through_non_scalar_field_values():
    """A field whose default is not bool/int/str keeps the raw value."""

    @dataclass
    class _WithList(Settings):
        extra: list[int] | None = None

    loaded = _WithList.from_dict({"extra": [1, 2]})
    assert loaded.extra == [1, 2]
    assert loaded.client_id == config.DEFAULT_CLIENT_ID


def test_load_settings_ignores_a_profile_that_is_not_a_mapping(prefs_backend):
    prefs_backend.set(config._LIBRARY_PROFILES_KEY, {"library-a": "not-a-mapping"})
    try:
        config.activate_library("library-a")
        settings = config.load_settings()
        assert settings.drive_id == ""
        assert settings.folder_id == ""
    finally:
        config.activate_library("")


def test_is_configured_requires_every_part(prefs_backend):
    assert config.is_configured() is False
    assert config.is_configured(Settings(client_id="", drive_id="d", folder_id="f")) is False
    assert config.is_configured(Settings(client_id="c", drive_id="", folder_id="f")) is False
    assert config.is_configured(Settings(client_id="c", drive_id="d", folder_id="")) is False
    assert config.is_configured(Settings(client_id="c", drive_id="d", folder_id="f")) is True
