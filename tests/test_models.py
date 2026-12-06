from __future__ import annotations

import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skill" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from sd import models  # noqa: E402
from sd.llm import DeepSeekClient, OpenCodeClient, make_client  # noqa: E402
from sd.models import (  # noqa: E402
    ModelInfo,
    ModelResolutionError,
    excluded_providers,
    filter_models,
    format_catalog,
    parse_spec,
    resolve_model,
    suggestions,
)
import session_debug  # noqa: E402


def make(provider: str, model: str, cin=0.0, cout=0.0, **kwargs) -> ModelInfo:
    return ModelInfo(
        provider=provider,
        model=model,
        name=kwargs.pop("name", model),
        cost_input=cin,
        cost_output=cout,
        context=kwargs.pop("context", 100_000),
        status=kwargs.pop("status", "active"),
        enabled=kwargs.pop("enabled", True),
        **kwargs,
    )


CATALOG = [
    make("opencode", "flint-40b-free"),
    make("opencode", "deepseek-v4.1-flash-free", variants=["low", "high", "max"]),
    make("deepseek", "deepseek-flash", 0.15, 0.6),
    make("deepseek", "deepseek-v4-pro", 0.66, 1.98),
    make("volcengine", "ark-model", 1.0, 2.0),
]


class ModelInfoTests(unittest.TestCase):
    def test_free_detection(self):
        self.assertTrue(make("opencode", "x").is_free)
        self.assertFalse(make("deepseek", "y", 0.1, 0.2).is_free)
        unknown = ModelInfo(provider="p", model="m")
        self.assertIsNone(unknown.is_free)

    def test_parse_spec(self):
        self.assertEqual(parse_spec("opencode/x"), "opencode/x")
        self.assertEqual(parse_spec({"model": "deepseek/y"}), "deepseek/y")
        self.assertEqual(parse_spec({"id": "deepseek/z"}), "deepseek/z")
        self.assertEqual(
            parse_spec({"model": "opencode/x", "variant": "low"}), "opencode/x#low"
        )
        self.assertEqual(
            parse_spec({"model": "opencode/x#high", "variant": "low"}), "opencode/x#high"
        )
        with self.assertRaises(ModelResolutionError):
            parse_spec({"variant": "high"})

    def test_split_variant(self):
        self.assertEqual(models.split_variant("opencode/x#low"), ("opencode/x", "low"))
        self.assertEqual(models.split_variant("opencode/x"), ("opencode/x", None))
        self.assertEqual(models.split_variant("opencode/x#"), ("opencode/x", None))


class CatalogFilterTests(unittest.TestCase):
    def test_exclude_and_filters(self):
        rows = filter_models(CATALOG, excluded={"volcengine"})
        self.assertNotIn("volcengine/ark-model", [m.id for m in rows])
        free = filter_models(CATALOG, free_only=True)
        self.assertTrue(all(m.is_free for m in free))
        only = filter_models(CATALOG, provider="deepseek")
        self.assertEqual({m.provider for m in only}, {"deepseek"})

    def test_excluded_providers_from_config_and_env(self):
        with mock.patch.dict(
            os.environ, {"SESSION_DEBUGGER_EXCLUDE_PROVIDERS": "openai, Ark"}
        ):
            excluded = excluded_providers({"providers": {"exclude": ["volcengine"]}})
        self.assertEqual(excluded, {"openai", "ark", "volcengine"})

    def test_format_catalog_lists_ids(self):
        text = format_catalog(CATALOG)
        self.assertIn("opencode/flint-40b-free", text)
        self.assertIn("free", text)


class ResolutionTests(unittest.TestCase):
    def test_exact_and_case_insensitive(self):
        self.assertEqual(
            resolve_model("DEEPSEEK/DeepSeek-Flash", CATALOG).id,
            "deepseek/deepseek-flash",
        )

    def test_bare_id_maps_to_unique_provider(self):
        self.assertEqual(resolve_model("deepseek-v4-pro", CATALOG).id, "deepseek/deepseek-v4-pro")

    def test_excluded_provider_is_not_resolved(self):
        with self.assertRaises(ModelResolutionError):
            resolve_model("volcengine/ark-model", CATALOG, excluded={"volcengine"})

    def test_typo_suggests_the_real_model(self):
        with self.assertRaises(ModelResolutionError) as caught:
            resolve_model("opencode/flint-40b-fre", CATALOG)
        message = str(caught.exception)
        self.assertIn("did you mean", message)
        self.assertIn("opencode/flint-40b-free", message)

    def test_suggestions_rank_close_match(self):
        hints = suggestions("opencode/flint-40b-fre", CATALOG)
        self.assertEqual(hints[0].id, "opencode/flint-40b-free")

    def test_disabled_model_is_rejected(self):
        catalog = [make("opencode", "off", enabled=False)]
        with self.assertRaises(ModelResolutionError):
            resolve_model("opencode/off", catalog)

    def test_variant_is_kept_after_validation(self):
        resolved = resolve_model("opencode/deepseek-v4.1-flash-free#low", CATALOG)
        self.assertEqual(resolved.id, "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(resolved.spec, "opencode/deepseek-v4.1-flash-free#low")

    def test_object_variant_is_kept(self):
        resolved = resolve_model(
            {"model": "opencode/deepseek-v4.1-flash-free", "variant": "high"}, CATALOG
        )
        self.assertEqual(resolved.spec, "opencode/deepseek-v4.1-flash-free#high")

    def test_unknown_variant_is_rejected(self):
        with self.assertRaises(ModelResolutionError) as caught:
            resolve_model("opencode/deepseek-v4.1-flash-free#turbo", CATALOG)
        self.assertIn("valid variants", str(caught.exception))


class CacheTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            with mock.patch.object(models, "CACHE_PATH", path):
                models._write_cache(CATALOG)
                loaded = models._read_cache(600)
                self.assertIsNotNone(loaded)
                self.assertEqual(
                    {m.id for m in loaded},
                    {m.id for m in CATALOG},
                )
                self.assertIsNone(models._read_cache(0))


class TierResolutionTests(unittest.TestCase):
    def _args(self, **kwargs):
        namespace = argparse.Namespace(model=None, config=None, no_validate_models=False)
        for key, value in kwargs.items():
            setattr(namespace, key, value)
        return namespace

    def test_cli_beats_config_beats_default(self):
        config = {"models": {"cheap": "deepseek/deepseek-flash"}}
        with mock.patch.object(session_debug, "fetch_catalog", return_value=CATALOG):
            with mock.patch.object(session_debug, "load_config", return_value=config):
                self.assertEqual(
                    session_debug._resolve_tier(self._args(), "cheap", "opencode/flint-40b-free"),
                    "deepseek/deepseek-flash",
                )
                self.assertEqual(
                    session_debug._resolve_tier(
                        self._args(model="deepseek/deepseek-v4-pro"),
                        "cheap",
                        "opencode/flint-40b-free",
                    ),
                    "deepseek/deepseek-v4-pro",
                )
                self.assertEqual(
                    session_debug._resolve_tier(self._args(), "strong", "opencode/flint-40b-free"),
                    "opencode/flint-40b-free",
                )

    def test_config_variant_is_preserved(self):
        config = {
            "models": {
                "strong": {
                    "model": "opencode/deepseek-v4.1-flash-free",
                    "variant": "low",
                }
            }
        }
        with mock.patch.object(session_debug, "fetch_catalog", return_value=CATALOG):
            with mock.patch.object(session_debug, "load_config", return_value=config):
                resolved = session_debug._resolve_tier(
                    self._args(), "strong", "opencode/flint-40b-free"
                )
        self.assertEqual(resolved, "opencode/deepseek-v4.1-flash-free#low")

    def test_bad_model_exits_with_suggestions(self):
        with mock.patch.object(session_debug, "fetch_catalog", return_value=CATALOG):
            with mock.patch.object(session_debug, "load_config", return_value={}):
                with self.assertRaises(SystemExit) as caught:
                    with contextlib.redirect_stderr(io.StringIO()):
                        session_debug._resolve_tier(
                            self._args(model="opencode/flint-40b-fre"),
                            "cheap",
                            "opencode/flint-40b-free",
                        )
        self.assertEqual(caught.exception.code, 2)

    def test_validation_can_be_disabled(self):
        with mock.patch.object(session_debug, "fetch_catalog") as fetch:
            resolved = session_debug._resolve_tier(
                self._args(model="made/up", no_validate_models=True),
                "cheap",
                "opencode/flint-40b-free",
            )
        self.assertEqual(resolved, "made/up")
        fetch.assert_not_called()

    def test_missing_catalog_degrades_to_raw_spec(self):
        with mock.patch.object(session_debug, "fetch_catalog", return_value=None):
            with mock.patch.object(session_debug, "load_config", return_value={}):
                with contextlib.redirect_stderr(io.StringIO()):
                    resolved = session_debug._resolve_tier(
                        self._args(model="made/up"), "cheap", "opencode/flint-40b-free"
                    )
        self.assertEqual(resolved, "made/up")


class RoutingTests(unittest.TestCase):
    def test_provider_routing(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "x"}):
            self.assertIsInstance(make_client("opencode/flint-40b-free"), OpenCodeClient)
            self.assertIsInstance(make_client("deepseek/deepseek-v4-pro"), DeepSeekClient)
            self.assertIsInstance(make_client("google/gemini-3-flash"), OpenCodeClient)
            self.assertIsInstance(make_client("deepseek-flash"), DeepSeekClient)

    def test_deepseek_falls_back_to_opencode_without_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsInstance(
                make_client("deepseek/deepseek-v4-pro"), OpenCodeClient
            )

    def test_deepseek_client_strips_provider_prefix(self):
        client = DeepSeekClient(api_key="x")
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(request, timeout):
            captured["body"] = request.data
            return FakeResponse()

        import json

        with mock.patch("sd.llm.urllib.request.urlopen", fake_urlopen):
            client.chat("deepseek/deepseek-flash#low", "s", "u")
        body = json.loads(captured["body"])
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["reasoning_effort"], "low")


if __name__ == "__main__":
    unittest.main()
