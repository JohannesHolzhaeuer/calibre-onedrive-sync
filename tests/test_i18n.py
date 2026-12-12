"""Tests for the shared translation hook."""

from __future__ import annotations

from onedrive_sync.common import i18n


def test_default_translation_is_identity():
    assert i18n._("Hello") == "Hello"


def test_bind_and_activate():
    original = i18n._._fn

    def fake_load_translations():
        namespace["_"] = lambda text: f"translated:{text}"

    namespace = {"load_translations": fake_load_translations}
    i18n.activate(namespace)
    assert i18n._("Hello") == "translated:Hello"

    i18n._._fn = original


def test_activate_without_injected_loader_is_noop():
    i18n.activate({})
    assert i18n._("Hello") == "Hello"


def test_activate_ignores_broken_loader():
    namespace = {"load_translations": lambda: (_ for _ in ()).throw(RuntimeError("broken"))}
    i18n.activate(namespace)
    assert i18n._("Hello") == "Hello"


def test_translator_survives_exception():
    original = i18n._._fn

    def broken(_text):
        raise RuntimeError("locale broken")

    i18n._.bind(broken)
    assert i18n._("Hello") == "Hello"
    i18n._._fn = original


def test_bind_non_callable_falls_back():
    original = i18n._._fn
    i18n._.bind(None)
    assert i18n._("Hello") == "Hello"
    i18n._._fn = original


def test_activate_without_dict_module_is_noop():
    """A non-dict ``module`` falls back to globals() and finds no loader."""
    i18n.activate(None)
    assert i18n._("Hello") == "Hello"


def test_activate_ignores_self_injected_loader():
    """A module that injects ``activate`` itself must not recurse."""
    i18n.activate({"load_translations": i18n.activate})
    assert i18n._("Hello") == "Hello"


def test_activate_ignores_non_callable_candidate():
    """A loader that binds something other than a callable is ignored."""
    i18n.activate({"load_translations": lambda: None, "_": "not callable"})
    assert i18n._("Hello") == "Hello"


def test_activate_skips_rebinding_the_same_translator():
    """The loader binding the shared ``_`` back does not rebind it."""
    original = i18n._._fn

    def sentinel(text):
        return f"kept:{text}"

    i18n._.bind(sentinel)
    i18n.activate({"load_translations": lambda: None, "_": i18n._})
    assert i18n._("Hello") == "kept:Hello"
    i18n._._fn = original
