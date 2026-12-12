"""
test_universe_api.py — tests for the trading-universe routes and helpers
========================================================================
The repo had no Python test pattern before this file (no pytest config,
requirements.txt is empty), so these use the standard library's unittest
only -- no new dependency. Run from the repo root with the project venv:

    venv/bin/python -m unittest discover -s tests -t . -v

What is covered:
  - GET  /api/universe           file / default(seed) sources, cached names
  - GET  /api/universe/names     name backfill (cache, failures, budget,
                                 throttle, never touches universe.json)
  - POST /api/universe/validate  the three Alpaca checks + base-URL rules
  - POST /api/universe           structural validation, unchanged, cooldown,
                                 rebalance/open-order guard (409/503),
                                 added-ticker validation, atomic write
  - helpers: rebalance window, schedule parsed from DualMomentumV2.cs
  - consistency: the repo seed equals both C# built-in fallback lists

Alpaca is never called: web.universe.alpaca_get_json is patched with a fake
that answers by URL. Only a minimal Flask app with the api blueprint is
built (web.app's module-level SocketIO setup is not imported).
"""

import json
import logging
import os
import re
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from flask import Flask

from web import universe as uv
from web.routes.api import api_bp

# Repo root: tests/web/ -> tests/ -> repo.
REPO_ROOT = Path(__file__).resolve().parents[2]
SEED_PATH = REPO_ROOT / "config" / "universe.default.json"
STRATEGY_PATH = REPO_ROOT / "strategies" / "csharp" / "DualMomentumV2.cs"
PIPELINE_UNIVERSE_PATH = REPO_ROOT / "services" / "HeadlineNewsPipeline" / "TickerUniverse.cs"

# Environment the routes see: all five ALPACA_* variables set, like the Pi.
# Values are dummies; nothing leaves the process.
ALPACA_ENV = {
    "ALPACA_KEY_ID": "test-key",
    "ALPACA_SECRET_KEY": "test-secret",
    "ALPACA_PAPER_TRADING": "true",
    "ALPACA_BASE_URL": "https://paper.example.test",
    "ALPACA_DATA_URL": "https://data.example.test",
}


class FakeAlpaca:
    """
    Stands in for web.universe.alpaca_get_json. Answers by URL path:
      /v2/assets/<T>           -> self.assets[T] (200) or 404
      /v2/stocks/<T>/snapshot  -> self.snapshots[T] (200) or 404
      /v2/orders               -> self.open_orders (200)
      /v2/calendar             -> self.calendar (200)
    Records every URL requested in self.urls.
    self.asset_errors[T] makes /v2/assets/<T> fail instead: an int is
    returned as that HTTP status, anything else (e.g. "timeout") raises
    UniverseError the way the real helper does for network errors.
    """

    def __init__(self):
        self.urls = []
        self.assets = {}
        self.snapshots = {}
        self.open_orders = []
        self.orders_status = 200
        # Default calendar: first trading day of the month is the 1st.
        self.calendar = None
        self.asset_errors = {}
        # Timeout passed with each call (None = the helper's default).
        self.timeouts = []

    def add_good(self, ticker, exchange="NASDAQ"):
        """Registers a ticker that passes all three checks."""
        self.assets[ticker] = {
            "symbol": ticker, "status": "active", "tradable": True,
            "fractionable": True, "class": "us_equity", "exchange": exchange,
        }
        self.snapshots[ticker] = {"latestTrade": {"p": 123.45}, "dailyBar": {"c": 120.0}}

    def add_named(self, ticker, name):
        """Registers a ticker whose asset response carries this "name"."""
        self.add_good(ticker)
        self.assets[ticker]["name"] = name

    def asset_urls(self):
        return [u for u in self.urls if "/v2/assets/" in u]

    def __call__(self, url, env=None, timeout=None):
        self.urls.append(url)
        self.timeouts.append(timeout)
        path = url.split("://", 1)[1].split("/", 1)[1]
        path, _, query = path.partition("?")
        parts = path.split("/")
        if parts[:2] == ["v2", "assets"]:
            error = self.asset_errors.get(parts[2])
            if isinstance(error, int):
                return error, {"message": "error"}
            if error is not None:
                raise uv.UniverseError(f"Could not reach Alpaca at example.test: {error}")
            asset = self.assets.get(parts[2])
            return (200, asset) if asset else (404, {"message": "not found"})
        if parts[:2] == ["v2", "stocks"] and parts[3] == "snapshot":
            snap = self.snapshots.get(parts[2])
            return (200, snap) if snap else (404, {"message": "no data"})
        if parts[:2] == ["v2", "orders"]:
            return self.orders_status, self.open_orders
        if parts[:2] == ["v2", "calendar"]:
            if self.calendar is not None:
                return 200, self.calendar
            start = re.search(r"start=([\d-]+)", query).group(1)
            return 200, [{"date": start, "open": "09:30", "close": "16:00"}]
        raise AssertionError(f"unexpected URL {url}")


class UniverseApiTestBase(unittest.TestCase):
    """Builds a minimal app with temp paths and patched Alpaca/time."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        self.universe_path = tmp / "universe.json"
        self.force_path = tmp / "force_rebalance"
        self.names_path = tmp / "universe-names.json"

        app = Flask(__name__)
        app.config.update(
            TESTING=True,
            UNIVERSE_CONFIG_PATH=self.universe_path,
            UNIVERSE_SEED_PATH=SEED_PATH,
            STRATEGY_SOURCE_PATH=STRATEGY_PATH,
            FORCE_REBALANCE_TRIGGER_PATH=self.force_path,
            UNIVERSE_APPLY_COOLDOWN_SECONDS=600,
            UNIVERSE_NAMES_CACHE_PATH=self.names_path,
        )
        app.register_blueprint(api_bp, url_prefix="/api")
        self.client = app.test_client()

        # Fake Alpaca.
        self.alpaca = FakeAlpaca()
        patcher = mock.patch.object(uv, "alpaca_get_json", self.alpaca)
        patcher.start()
        self.addCleanup(patcher.stop)

        # Environment like the Pi's.
        env_patcher = mock.patch.dict(os.environ, ALPACA_ENV, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        # Name backfill: no real sleeping between lookups in tests, and no
        # in-memory failure state carried over from another test.
        interval_patcher = mock.patch.object(uv, "NAME_LOOKUP_MIN_INTERVAL_SECONDS", 0)
        interval_patcher.start()
        self.addCleanup(interval_patcher.stop)
        uv.reset_name_failures()
        self.addCleanup(uv.reset_name_failures)

        # "Now" = mid-month afternoon, well away from any rebalance window.
        self.set_now(datetime(2026, 11, 18, 14, 0, tzinfo=uv.EXCHANGE_TZ))

    def set_now(self, value):
        """Patches the exchange clock the guard uses."""
        patcher = mock.patch.object(uv, "now_exchange_time", return_value=value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_universe(self, tickers, age_seconds=3600):
        """Writes universe.json and back-dates it past the cooldown."""
        self.universe_path.write_text(json.dumps({"Tickers": tickers}), encoding="utf-8")
        old = time.time() - age_seconds
        os.utime(self.universe_path, (old, old))

    def seed_tickers(self):
        return json.loads(SEED_PATH.read_text(encoding="utf-8"))["Tickers"]


class GetUniverseTests(UniverseApiTestBase):

    def test_valid_file_is_reported_as_file_source(self):
        self.write_universe(["SPY", "AGG", "NVDA"])
        data = self.client.get("/api/universe").get_json()
        self.assertEqual(data["tickers"], ["SPY", "AGG", "NVDA"])
        self.assertEqual(data["source"], "file")
        self.assertEqual(data["locked"], ["AGG", "SPY"])
        self.assertIsNone(data["fallback_reason"])
        self.assertEqual(data["max_size"], uv.UNIVERSE_MAX_TICKERS)

    def test_missing_file_falls_back_to_seed(self):
        data = self.client.get("/api/universe").get_json()
        self.assertEqual(data["source"], "default")
        self.assertEqual(data["tickers"], self.seed_tickers())
        self.assertIn("does not exist", data["fallback_reason"])

    def test_file_without_spy_falls_back_to_seed(self):
        self.write_universe(["AGG", "QQQ"])
        data = self.client.get("/api/universe").get_json()
        self.assertEqual(data["source"], "default")
        self.assertIn("SPY", data["fallback_reason"])

    def test_malformed_file_falls_back_to_seed(self):
        self.universe_path.write_text("{ nope", encoding="utf-8")
        data = self.client.get("/api/universe").get_json()
        self.assertEqual(data["source"], "default")


class ValidateTickerTests(UniverseApiTestBase):

    def post(self, ticker):
        return self.client.post("/api/universe/validate", json={"ticker": ticker})

    def test_good_ticker_passes_all_three_checks(self):
        self.alpaca.add_good("AMD")
        response = self.post("amd")  # lower-case is normalized
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual([c["name"] for c in data["checks"]], ["exists_tradable", "fractionable", "has_price"])
        # Uses ALPACA_BASE_URL / ALPACA_DATA_URL and the free IEX feed.
        self.assertIn("https://paper.example.test/v2/assets/AMD", self.alpaca.urls)
        self.assertIn("https://data.example.test/v2/stocks/AMD/snapshot?feed=iex", self.alpaca.urls)

    def test_bad_syntax_is_400(self):
        self.assertEqual(self.post("NOT A TICKER").status_code, 400)
        self.assertEqual(self.post(None).status_code, 400)

    def test_unknown_asset_fails_exists_check(self):
        data = self.post("ZZZZ").get_json()
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"][0]["ok"])

    def test_inactive_or_untradable_fails_exists_check(self):
        self.alpaca.add_good("OLD")
        self.alpaca.assets["OLD"].update(status="inactive", tradable=False)
        data = self.post("OLD").get_json()
        self.assertFalse(data["checks"][0]["ok"])
        self.assertIn("inactive", data["checks"][0]["detail"])

    def test_non_fractionable_fails_fractionable_check(self):
        self.alpaca.add_good("WHOLE")
        self.alpaca.assets["WHOLE"]["fractionable"] = False
        data = self.post("WHOLE").get_json()
        self.assertFalse(data["ok"])
        self.assertTrue(data["checks"][0]["ok"])
        self.assertFalse(data["checks"][1]["ok"])

    def test_no_price_fails_price_check(self):
        self.alpaca.add_good("NOPX")
        del self.alpaca.snapshots["NOPX"]
        data = self.post("NOPX").get_json()
        self.assertFalse(data["checks"][2]["ok"])

    def test_price_falls_back_to_previous_daily_bar(self):
        self.alpaca.add_good("PREV")
        self.alpaca.snapshots["PREV"] = {"latestTrade": None, "prevDailyBar": {"c": 9.5}}
        data = self.post("PREV").get_json()
        self.assertTrue(data["checks"][2]["ok"])
        self.assertIn("prevDailyBar", data["checks"][2]["detail"])

    def test_empty_base_url_derives_paper_host(self):
        self.alpaca.add_good("AMD")
        with mock.patch.dict(os.environ, {"ALPACA_BASE_URL": "", "ALPACA_PAPER_TRADING": "TRUE"}):
            self.assertEqual(self.post("AMD").status_code, 200)
        self.assertIn(f"{uv.ALPACA_PAPER_BASE_URL}/v2/assets/AMD", self.alpaca.urls)

    def test_empty_base_url_derives_live_host(self):
        self.alpaca.add_good("AMD")
        with mock.patch.dict(os.environ, {"ALPACA_BASE_URL": "", "ALPACA_PAPER_TRADING": "false"}):
            self.assertEqual(self.post("AMD").status_code, 200)
        self.assertIn(f"{uv.ALPACA_LIVE_BASE_URL}/v2/assets/AMD", self.alpaca.urls)

    def test_empty_base_url_and_unrecognized_paper_flag_refuses(self):
        with mock.patch.dict(os.environ, {"ALPACA_BASE_URL": "", "ALPACA_PAPER_TRADING": "maybe"}):
            response = self.post("AMD")
        self.assertEqual(response.status_code, 503)
        self.assertIn("refusing to guess", response.get_json()["message"])
        self.assertEqual(self.alpaca.urls, [])

    def test_base_url_with_trailing_v2_is_flagged(self):
        with mock.patch.dict(os.environ, {"ALPACA_BASE_URL": "https://paper.example.test/v2"}):
            response = self.post("AMD")
        self.assertEqual(response.status_code, 503)
        self.assertIn("malformed", response.get_json()["message"])
        self.assertEqual(self.alpaca.urls, [])

    def test_base_url_trailing_slash_is_accepted(self):
        self.alpaca.add_good("AMD")
        with mock.patch.dict(os.environ, {"ALPACA_BASE_URL": "https://paper.example.test/"}):
            self.assertEqual(self.post("AMD").status_code, 200)
        self.assertIn("https://paper.example.test/v2/assets/AMD", self.alpaca.urls)

    def test_validation_logs_scheme_and_host_but_never_keys(self):
        # Owner requirement: log only the scheme+host used, never keys.
        self.alpaca.add_good("AMD")
        app = self.client.application
        with self.assertLogs(app.logger, level="INFO") as captured:
            self.assertEqual(self.post("AMD").status_code, 200)
        text = "\n".join(captured.output)
        self.assertIn("https://paper.example.test", text)
        self.assertIn("https://data.example.test", text)
        self.assertNotIn(ALPACA_ENV["ALPACA_KEY_ID"], text)
        self.assertNotIn(ALPACA_ENV["ALPACA_SECRET_KEY"], text)

    def test_missing_keys_refuses(self):
        with mock.patch.dict(os.environ, {"ALPACA_KEY_ID": ""}):
            # The real header builder runs inside alpaca_get_json, which is
            # patched here, so call it directly to check the refusal.
            with self.assertRaises(uv.UniverseError):
                uv._auth_headers(os.environ)


class UniverseNamesTests(UniverseApiTestBase):
    """The Name column: names cache, backfill endpoint and add-validation."""

    def setUp(self):
        super().setUp()
        self.write_universe(["SPY", "AGG", "AAPL"])

    def write_cache(self, data):
        self.names_path.write_text(json.dumps(data), encoding="utf-8")

    def cache(self):
        return json.loads(self.names_path.read_text(encoding="utf-8"))

    def universe_snapshot(self):
        """Bytes + nanosecond mtime of universe.json, to prove it is untouched."""
        return self.universe_path.read_bytes(), self.universe_path.stat().st_mtime_ns

    # -- GET /api/universe never calls Alpaca ------------------------------
    def test_get_universe_returns_cached_names_without_alpaca(self):
        self.write_cache({"SPY": "SPDR S&P 500 ETF Trust", "AAPL": "Apple Inc. Common Stock",
                          "QQQ": "not in the universe"})
        data = self.client.get("/api/universe").get_json()
        # Only tickers in the universe; AGG has no cached name -> absent.
        self.assertEqual(data["names"], {"SPY": "SPDR S&P 500 ETF Trust", "AAPL": "Apple Inc. Common Stock"})
        self.assertEqual(self.alpaca.urls, [])

    def test_get_universe_without_cache_file_has_empty_names(self):
        data = self.client.get("/api/universe").get_json()
        self.assertEqual(data["names"], {})
        self.assertEqual(self.alpaca.urls, [])
        self.assertFalse(self.names_path.exists())

    # -- backfill --------------------------------------------------------
    def test_backfill_with_full_cache_makes_no_alpaca_calls_and_no_write(self):
        self.write_cache({"SPY": "S", "AGG": "A", "AAPL": "P"})
        before = self.names_path.stat().st_mtime_ns
        data = self.client.get("/api/universe/names").get_json()
        self.assertEqual(data["names"], {"SPY": "S", "AGG": "A", "AAPL": "P"})
        self.assertEqual(data["looked_up"], 0)
        self.assertEqual(self.alpaca.urls, [])
        self.assertEqual(self.names_path.stat().st_mtime_ns, before)

    def test_missing_names_are_looked_up_cached_then_not_looked_up_again(self):
        self.write_cache({"SPY": "SPDR S&P 500 ETF Trust"})
        self.alpaca.add_named("AGG", "iShares Core U.S. Aggregate Bond ETF")
        self.alpaca.add_named("AAPL", "Apple Inc. Common Stock")
        before = self.universe_snapshot()

        data = self.client.get("/api/universe/names").get_json()
        self.assertEqual(data["names"], {
            "SPY": "SPDR S&P 500 ETF Trust",
            "AGG": "iShares Core U.S. Aggregate Bond ETF",
            "AAPL": "Apple Inc. Common Stock",
        })
        self.assertEqual(data["looked_up"], 2)
        # Only the missing two, via the same asset endpoint, short timeout.
        self.assertEqual(self.alpaca.asset_urls(), [
            "https://paper.example.test/v2/assets/AGG",
            "https://paper.example.test/v2/assets/AAPL",
        ])
        self.assertEqual(set(self.alpaca.timeouts), {uv.NAME_LOOKUP_TIMEOUT_SECONDS})
        self.assertEqual(self.cache()["AAPL"], "Apple Inc. Common Stock")
        self.assertFalse(self.names_path.with_suffix(".json.tmp").exists())

        # Second request: everything cached -> zero Alpaca calls.
        self.alpaca.urls.clear()
        data = self.client.get("/api/universe/names").get_json()
        self.assertEqual(data["looked_up"], 0)
        self.assertEqual(self.alpaca.urls, [])
        # And GET /api/universe now serves them from the cache.
        self.assertEqual(len(self.client.get("/api/universe").get_json()["names"]), 3)
        self.assertEqual(self.alpaca.urls, [])
        self.assertEqual(self.universe_snapshot(), before)

    def test_one_failing_ticker_does_not_stop_the_others(self):
        self.write_universe(["SPY", "AGG", "AAPL", "NF", "TMO", "BAD", "LONG", "EMPTY"])
        self.alpaca.add_named("SPY", "SPDR S&P 500 ETF Trust")
        self.alpaca.add_named("AAPL", "Apple Inc. Common Stock")
        self.alpaca.add_named("BAD", 12345)          # non-string name
        self.alpaca.add_named("LONG", "x" * 201)     # over 200 characters
        self.alpaca.add_named("EMPTY", "   ")        # blank
        self.alpaca.asset_errors["AGG"] = 500        # HTTP error
        self.alpaca.asset_errors["TMO"] = "timeout"  # network error / timeout
        # "NF" is not registered -> 404.
        before = self.universe_snapshot()

        response = self.client.get("/api/universe/names")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["names"], {"SPY": "SPDR S&P 500 ETF Trust", "AAPL": "Apple Inc. Common Stock"})
        self.assertEqual(sorted(data["failed"]), ["AGG", "BAD", "EMPTY", "LONG", "NF", "TMO"])
        self.assertEqual(data["looked_up"], 8)
        # Nothing bad persisted: only the two good names are in the cache.
        self.assertEqual(self.cache(), {"SPY": "SPDR S&P 500 ETF Trust", "AAPL": "Apple Inc. Common Stock"})
        self.assertEqual(self.universe_snapshot(), before)

        # Failed tickers are not retried right away (in-memory only).
        self.alpaca.urls.clear()
        data = self.client.get("/api/universe/names").get_json()
        self.assertEqual(self.alpaca.urls, [])
        self.assertEqual(data["looked_up"], 0)
        self.assertEqual(sorted(data["skipped"]), ["AGG", "BAD", "EMPTY", "LONG", "NF", "TMO"])
        self.assertEqual(data["remaining"], [])

    def test_all_lookups_failing_writes_no_cache_file(self):
        self.alpaca.asset_errors.update(SPY="timeout", AGG="timeout", AAPL=503)
        data = self.client.get("/api/universe/names").get_json()
        self.assertEqual(data["names"], {})
        self.assertFalse(self.names_path.exists())

    def test_missing_alpaca_config_returns_200_with_error_and_no_calls(self):
        with mock.patch.dict(os.environ, {"ALPACA_KEY_ID": ""}):
            response = self.client.get("/api/universe/names")
        self.assertEqual(response.status_code, 200)
        self.assertIn("ALPACA_KEY_ID", response.get_json()["error"])
        self.assertEqual(self.alpaca.urls, [])

    def test_backfill_stops_starting_lookups_when_budget_is_spent(self):
        # Fake clock: each lookup "takes" 4 s. Budget 10 s, per-call timeout
        # 3 s -> calls start at t=0 and t=4; at t=8, 8+3 > 10 so no more.
        tickers = ["SPY", "AGG", "AAPL", "MSFT"]
        for t in tickers:
            self.alpaca.add_named(t, f"{t} name")
        now = [0.0]
        real_fake = self.alpaca

        def slow_fake(url, env=None, timeout=None):
            now[0] += 4
            return real_fake(url, env, timeout)

        with mock.patch.object(uv, "alpaca_get_json", slow_fake):
            result = uv.backfill_names(tickers, self.names_path, env=ALPACA_ENV,
                                       budget_seconds=10, clock=lambda: now[0], sleep=lambda s: None)
        self.assertEqual(result["looked_up"], 2)
        self.assertEqual(result["remaining"], ["AAPL", "MSFT"])
        self.assertEqual(sorted(self.cache()), ["AGG", "SPY"])

    def test_backfill_throttles_between_lookups(self):
        tickers = ["SPY", "AGG", "AAPL"]
        for t in tickers:
            self.alpaca.add_named(t, f"{t} name")
        sleeps = []
        with mock.patch.object(uv, "NAME_LOOKUP_MIN_INTERVAL_SECONDS", 0.6):
            uv.backfill_names(tickers, self.names_path, env=ALPACA_ENV,
                              clock=lambda: 100.0, sleep=sleeps.append)
        # Frozen clock -> a full interval is slept before each call but the first.
        self.assertEqual(sleeps, [0.6, 0.6])

    def test_second_concurrent_backfill_returns_busy_without_calls(self):
        self.assertTrue(uv._backfill_lock.acquire(blocking=False))
        try:
            data = self.client.get("/api/universe/names").get_json()
        finally:
            uv._backfill_lock.release()
        self.assertTrue(data["busy"])
        self.assertEqual(self.alpaca.urls, [])

    def test_only_valid_upper_case_tickers_build_urls(self):
        with self.assertRaises(ValueError):
            uv.fetch_asset_name("../orders", "https://paper.example.test", ALPACA_ENV)
        with self.assertRaises(ValueError):
            uv.fetch_asset_name("aapl", "https://paper.example.test", ALPACA_ENV)
        # backfill_names silently ignores invalid entries.
        uv.backfill_names(["../x", "spy", "AAPL"], self.names_path, env=ALPACA_ENV)
        self.assertEqual(self.alpaca.asset_urls(), ["https://paper.example.test/v2/assets/AAPL"])

    # -- cache file robustness -------------------------------------------
    def test_corrupt_or_wrong_shape_cache_is_treated_as_empty(self):
        for content in ("{ nope", "", "[\"SPY\"]", "\"SPY\"", "null", "42", "\xff\xfe"):
            with self.subTest(content=content):
                self.names_path.write_text(content, encoding="latin-1")
                self.assertEqual(uv.read_names_cache(self.names_path), {})
                data = self.client.get("/api/universe").get_json()
                self.assertEqual(data["names"], {})

    def test_bad_entries_in_cache_are_dropped_individually(self):
        self.write_cache({"SPY": "SPDR S&P 500 ETF Trust", "AGG": None, "aapl": "lower-case key",
                          "QQQ": ["list"], "DIA": "", "IWM": "y" * 201})
        self.assertEqual(uv.read_names_cache(self.names_path), {"SPY": "SPDR S&P 500 ETF Trust"})

    def test_backfill_over_corrupt_cache_rewrites_it_cleanly(self):
        self.names_path.write_text("{ nope", encoding="utf-8")
        self.alpaca.add_named("SPY", "SPDR S&P 500 ETF Trust")
        self.client.get("/api/universe/names")
        self.assertEqual(self.cache()["SPY"], "SPDR S&P 500 ETF Trust")

    def test_cache_is_not_pruned_when_a_ticker_leaves_the_universe(self):
        self.write_cache({"SPY": "S", "AGG": "A", "AAPL": "P", "OLD": "Removed Ticker Inc."})
        self.alpaca.add_named("AAPL", "P")
        self.client.get("/api/universe/names")
        self.assertIn("OLD", self.cache())

    # -- add-validation --------------------------------------------------
    def test_validate_returns_and_caches_name(self):
        self.alpaca.add_named("AMD", "Advanced Micro Devices, Inc. Common Stock")
        before = self.universe_snapshot()
        data = self.client.post("/api/universe/validate", json={"ticker": "amd"}).get_json()
        self.assertEqual(data["name"], "Advanced Micro Devices, Inc. Common Stock")
        self.assertEqual(self.cache(), {"AMD": "Advanced Micro Devices, Inc. Common Stock"})
        # Still exactly one asset call (the name reuses the existing lookup).
        self.assertEqual(len(self.alpaca.asset_urls()), 1)
        self.assertEqual(self.universe_snapshot(), before)

    def test_validate_without_usable_name_returns_null_and_writes_nothing(self):
        self.alpaca.add_good("NONM")     # add_good sets no "name" at all
        data = self.client.post("/api/universe/validate", json={"ticker": "NONM"}).get_json()
        self.assertIn("name", data)
        self.assertIsNone(data["name"])
        self.assertTrue(data["ok"])      # a missing name never fails validation
        self.assertFalse(self.names_path.exists())

        data = self.client.post("/api/universe/validate", json={"ticker": "ZZZZ"}).get_json()
        self.assertIsNone(data["name"])  # 404 -> null
        self.assertFalse(self.names_path.exists())

    def test_validate_unchanged_name_does_not_rewrite_cache(self):
        self.alpaca.add_named("AMD", "Advanced Micro Devices, Inc. Common Stock")
        self.client.post("/api/universe/validate", json={"ticker": "AMD"})
        old = time.time() - 3600
        os.utime(self.names_path, (old, old))
        before = self.names_path.stat().st_mtime_ns
        self.client.post("/api/universe/validate", json={"ticker": "AMD"})
        self.assertEqual(self.names_path.stat().st_mtime_ns, before)

    def test_unwritable_cache_never_breaks_validation_or_backfill(self):
        # Cache path is a directory -> every write fails with OSError.
        self.names_path.mkdir()
        self.alpaca.add_named("AMD", "Advanced Micro Devices, Inc. Common Stock")
        self.alpaca.add_named("AAPL", "Apple Inc. Common Stock")
        response = self.client.post("/api/universe/validate", json={"ticker": "AMD"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["name"], "Advanced Micro Devices, Inc. Common Stock")
        data = self.client.get("/api/universe/names").get_json()
        self.assertEqual(data["names"].get("AAPL"), "Apple Inc. Common Stock")

    def test_markup_in_name_is_stored_verbatim_as_json_text(self):
        # Names are data, never markup: the API returns the raw string in
        # JSON and universe.js inserts it with textContent (see the static
        # check below). Stored exactly as Alpaca returned it (decision 1).
        evil = '<img src=x onerror="alert(1)">Evil & Co'
        self.alpaca.add_named("EVIL", evil)
        response = self.client.post("/api/universe/validate", json={"ticker": "EVIL"})
        self.assertEqual(response.mimetype, "application/json")
        self.assertEqual(response.get_json()["name"], evil)
        self.assertEqual(self.cache()["EVIL"], evil)


class NamesCacheSafetyTests(unittest.TestCase):
    """The cache can never be the file that restarts lean-trader."""

    def test_cache_and_temp_names_are_not_the_watched_path(self):
        unit = (REPO_ROOT / "services" / "universe-apply.path").read_text(encoding="utf-8")
        watched = re.findall(r"^\s*Path\w+=(\S+)\s*$", unit, re.M)
        self.assertEqual(watched, ["/var/lib/tradingpi/headline-news-pipeline/universe.json"])
        try:
            from web.app import create_app
        except ImportError as exc:  # pragma: no cover - only without the venv
            self.skipTest(f"web.app not importable here: {exc}")
        app = create_app()
        cache = Path(app.config["UNIVERSE_NAMES_CACHE_PATH"])
        self.assertEqual(str(cache), "/var/lib/tradingpi/headline-news-pipeline/universe-names.json")
        tmp = cache.with_suffix(cache.suffix + ".tmp")
        for path in (cache, tmp):
            self.assertNotIn(str(path), watched)
            self.assertNotEqual(path, Path(app.config["UNIVERSE_CONFIG_PATH"]))

    def test_universe_js_never_inserts_markup(self):
        # Static guard for the textContent-only rule: no HTML-parsing sinks
        # anywhere in the universe editor's script.
        source = (REPO_ROOT / "web" / "static" / "js" / "universe.js").read_text(encoding="utf-8")
        code = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)  # drop comments
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                     "createContextualFragment", "DOMParser"):
            self.assertNotIn(sink, code, f"{sink} found in universe.js")


class SaveUniverseTests(UniverseApiTestBase):

    def setUp(self):
        super().setUp()
        self.write_universe(["SPY", "AGG", "QQQ"])

    def save(self, tickers):
        return self.client.post("/api/universe", json={"tickers": tickers})

    def saved(self):
        return json.loads(self.universe_path.read_text(encoding="utf-8"))["Tickers"]

    # -- structural rules ------------------------------------------------
    def test_missing_locked_ticker_is_400_with_per_ticker_error(self):
        response = self.save(["AGG", "QQQ"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("SPY", [e["ticker"] for e in response.get_json()["errors"]])
        self.assertEqual(self.saved(), ["SPY", "AGG", "QQQ"])

    def test_duplicate_is_400(self):
        response = self.save(["SPY", "AGG", "QQQ", "qqq"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("Duplicate", json.dumps(response.get_json()["errors"]))

    def test_over_max_is_400(self):
        tickers = ["SPY", "AGG"] + [f"Z{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(uv.UNIVERSE_MAX_TICKERS)]
        self.assertEqual(self.save(tickers).status_code, 400)

    def test_bad_syntax_is_400(self):
        self.assertEqual(self.save(["SPY", "AGG", "BRK/B"]).status_code, 400)
        self.assertEqual(self.save("SPY,AGG").status_code, 400)

    # -- unchanged -------------------------------------------------------
    def test_unchanged_list_is_not_rewritten(self):
        before = self.universe_path.stat().st_mtime
        response = self.save(["SPY", "AGG", "QQQ"])
        self.assertEqual(response.get_json()["status"], "unchanged")
        self.assertEqual(self.universe_path.stat().st_mtime, before)

    # -- success ---------------------------------------------------------
    def test_successful_save_writes_atomically_and_validates_only_added(self):
        self.alpaca.add_good("NVDA")
        response = self.save(["SPY", "AGG", "nvda"])  # QQQ removed, NVDA added
        data = response.get_json()
        self.assertEqual(response.status_code, 200, data)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["added"], ["NVDA"])
        self.assertEqual(data["removed"], ["QQQ"])
        self.assertEqual(self.saved(), ["SPY", "AGG", "NVDA"])
        # No temp file left behind.
        self.assertFalse(self.universe_path.with_suffix(".json.tmp").exists())
        # Only the added ticker was looked up (not SPY/AGG).
        asset_urls = [u for u in self.alpaca.urls if "/v2/assets/" in u]
        self.assertEqual(asset_urls, ["https://paper.example.test/v2/assets/NVDA"])

    def test_save_from_default_source_creates_file(self):
        self.universe_path.unlink()
        seed = self.seed_tickers()
        response = self.save(seed)  # identical to the seed, but no file yet
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.saved(), seed)

    def test_added_ticker_failing_validation_is_400_and_nothing_written(self):
        self.alpaca.add_good("WHOLE")
        self.alpaca.assets["WHOLE"]["fractionable"] = False
        response = self.save(["SPY", "AGG", "QQQ", "WHOLE"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["errors"][0]["ticker"], "WHOLE")
        self.assertEqual(self.saved(), ["SPY", "AGG", "QQQ"])

    # -- cooldown --------------------------------------------------------
    def test_save_within_cooldown_is_429(self):
        self.write_universe(["SPY", "AGG", "QQQ"], age_seconds=60)
        response = self.save(["SPY", "AGG"])
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.saved(), ["SPY", "AGG", "QQQ"])

    # -- rebalance / open-order guard ---------------------------------------
    def test_pending_force_rebalance_is_409(self):
        self.force_path.write_text("", encoding="utf-8")
        self.assertEqual(self.save(["SPY", "AGG"]).status_code, 409)
        self.assertEqual(self.saved(), ["SPY", "AGG", "QQQ"])

    def test_inside_scheduled_rebalance_window_is_409(self):
        # First trading day = Nov 2 (calendar), now = 10:05 ET that day.
        self.alpaca.calendar = [{"date": "2026-11-02"}, {"date": "2026-11-03"}]
        self.set_now(datetime(2026, 11, 2, 10, 5, tzinfo=uv.EXCHANGE_TZ))
        response = self.save(["SPY", "AGG"])
        self.assertEqual(response.status_code, 409)
        self.assertIn("10:00 ET", response.get_json()["message"])

    def test_first_trading_day_outside_window_is_allowed(self):
        self.alpaca.calendar = [{"date": "2026-11-02"}]
        self.set_now(datetime(2026, 11, 2, 13, 0, tzinfo=uv.EXCHANGE_TZ))
        self.assertEqual(self.save(["SPY", "AGG"]).status_code, 200)

    def test_open_orders_is_409(self):
        self.alpaca.open_orders = [{"id": "1"}, {"id": "2"}]
        response = self.save(["SPY", "AGG"])
        self.assertEqual(response.status_code, 409)
        self.assertIn("2 open order", response.get_json()["message"])
        self.assertEqual(self.saved(), ["SPY", "AGG", "QQQ"])

    def test_open_orders_unknown_fails_closed_503(self):
        self.alpaca.orders_status = 500
        self.assertEqual(self.save(["SPY", "AGG"]).status_code, 503)
        self.assertEqual(self.saved(), ["SPY", "AGG", "QQQ"])

    def test_unreadable_schedule_fails_closed_503(self):
        broken = Path(self.tmp.name) / "Broken.cs"
        broken.write_text("// no schedule constants here", encoding="utf-8")
        self.client.application.config["STRATEGY_SOURCE_PATH"] = broken
        self.assertEqual(self.save(["SPY", "AGG"]).status_code, 503)


class AppLoggingTests(unittest.TestCase):
    """The real app factory must let INFO lines through (Pi finding 2026-11-25)."""

    def test_create_app_logger_emits_info(self):
        try:
            # web.app imports flask_socketio (installed in the Pi's venv).
            from web.app import create_app
        except ImportError as exc:  # pragma: no cover - only without the venv
            self.skipTest(f"web.app not importable here: {exc}")
        app = create_app()
        self.assertTrue(app.logger.isEnabledFor(logging.INFO))


class HelperTests(unittest.TestCase):

    def test_schedule_is_read_from_strategy_source(self):
        self.assertEqual(uv.read_rebalance_schedule(STRATEGY_PATH), (10, 0))

    def test_rebalance_window_boundaries(self):
        day = date(2026, 12, 1)
        at = lambda h, m: datetime(2026, 12, 1, h, m, tzinfo=uv.EXCHANGE_TZ)
        self.assertFalse(uv.in_rebalance_window(at(9, 49), day, 10, 0))
        self.assertTrue(uv.in_rebalance_window(at(9, 50), day, 10, 0))
        self.assertTrue(uv.in_rebalance_window(at(10, 30), day, 10, 0))
        self.assertFalse(uv.in_rebalance_window(at(10, 31), day, 10, 0))
        # Not the first trading day -> never in the window.
        self.assertFalse(uv.in_rebalance_window(at(10, 0), date(2026, 12, 2), 10, 0))
        self.assertFalse(uv.in_rebalance_window(at(10, 0), None, 10, 0))


class ConsistencyTests(unittest.TestCase):
    """The seed and both C# fallback lists must be the same list, in order."""

    @staticmethod
    def csharp_array(path, declaration):
        text = path.read_text(encoding="utf-8")
        start = text.index(declaration)
        end = text.index("};", start)
        return re.findall(r'^\s*"([A-Z.]+)",', text[start:end], re.M)

    def test_seed_matches_both_builtin_lists(self):
        seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))["Tickers"]
        strategy = self.csharp_array(STRATEGY_PATH, "BuiltInUniverseTickers = new[]")
        pipeline = self.csharp_array(PIPELINE_UNIVERSE_PATH, "BuiltInTickers = new[]")
        self.assertEqual(seed, strategy)
        self.assertEqual(seed, pipeline)
        self.assertEqual(len(seed), 44)

    def test_seed_passes_validation(self):
        seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))["Tickers"]
        _, errors = uv.validate_ticker_list(seed)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
