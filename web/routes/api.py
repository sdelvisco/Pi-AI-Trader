"""
api.py — REST API routes
=========================
Provides JSON endpoints consumed by the dashboard frontend.
All endpoints are local-only (enforced at the network layer by UFW).

Endpoints:
  GET  /api/status          — LEAN engine and system status
  GET  /api/positions        — current open positions
  GET  /api/trades           — recent trade history
  GET  /api/performance      — portfolio performance metrics
  GET  /api/health           — system resource usage (CPU, RAM, temp)
  POST /api/control/pause    — pause the trading algorithm
  POST /api/control/resume   — resume a paused algorithm
  POST /api/control/stop     — emergency stop (graceful shutdown)
  GET  /api/aggregator-mode  — current Signal Aggregator active mode
  POST /api/aggregator-mode  — set the Signal Aggregator active mode
  GET  /api/universe          — current trading universe (+ locked tickers, source)
  GET  /api/universe/names     — look up + cache missing display names (Name column)
  POST /api/universe/validate — Alpaca checks for ONE candidate ticker
  POST /api/universe          — validate + atomically write the whole universe
                                (applied by universe-apply.path restarting lean-trader)
"""

import os
import json
import time
import threading
import subprocess
from pathlib import Path
from datetime import datetime, timezone

from flask import Blueprint, jsonify, current_app, request, abort, send_file

from .. import universe as uv

api_bp = Blueprint("api", __name__)


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _lean_results_dir() -> Path:
    """Return the path to the LEAN results directory."""
    return current_app.config["LEAN_RESULTS_DIR"]


def _read_json_safe(path: Path) -> dict | list | None:
    """Read and parse a JSON file, returning None on any error."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, PermissionError):
        return None


# ---------------------------------------------------------------------------
# Signal Aggregator mode control (Phase 2, Step 3)
#
# Mirrors the C# side exactly: PiAiTrader.Intelligence.AggregationMode
# (strategies/csharp/Intelligence/AggregationMode.cs) and
# AggregatorConfigReader's DefaultMode.
# ---------------------------------------------------------------------------

AGGREGATOR_MODES = ["WeightedVote", "ConfidenceWeighted", "ConsensusOnly", "CapitalSplit"]
AGGREGATOR_DEFAULT_MODE = "CapitalSplit"


# ---------------------------------------------------------------------------
# Status endpoint
# ---------------------------------------------------------------------------

@api_bp.route("/status")
def status():
    """
    Returns the current status of the LEAN trading engine.

    Checks whether the lean-trader.service systemd unit is active and
    reports its state, uptime, and the active algorithm name.
    """
    lean_active = False
    lean_status = "unknown"

    try:
        result = subprocess.run(
            ["systemctl", "is-active", "lean-trader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        lean_status = result.stdout.strip()
        lean_active = lean_status == "active"
    except (subprocess.TimeoutExpired, FileNotFoundError):
        lean_status = "unavailable"

    return jsonify(
        {
            "lean_active": lean_active,
            "lean_status": lean_status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "paper_trading": os.environ.get("ALPACA_PAPER_TRADING", "unknown"),
        }
    )


# ---------------------------------------------------------------------------
# Positions endpoint
# ---------------------------------------------------------------------------

@api_bp.route("/positions")
def positions():
    """
    Returns current open positions from the LEAN live-state file.

    LEAN writes algorithm state to a JSON file named after the algorithm
    class, e.g. DualMomentumV2.json, under the Launcher's Release output
    directory (LEAN_RESULTS_DIR).

    LEAN uses abbreviated keys in the holdings objects:
      "a"  = average price
      "q"  = quantity
      "p"  = last price
      "v"  = market value (truncated to a whole dollar above 100 by LEAN,
             so it is NOT used for display -- market value is computed
             as q * p instead; see the NOTE in the parsing step below)
      "u"  = unrealized P&L
      "up" = unrealized P&L percent

    Cash is reported under cash.USD.amount; total portfolio value is
    the cash balance plus the sum of q * p over all open positions.
    """
    results_dir = _lean_results_dir()

    # -------------------------------------------------------------------
    # Locate the LEAN live-state file.
    #
    # NOTE (fixed 2026-08-19): LEAN used to name output files using the
    # algorithm's fully-qualified type name, including the namespace prefix
    # (e.g. PiAiTrader.Strategies.DualMomentumV2.json). At some point on or
    # before 2026-07-30, LEAN's output naming convention changed to use only
    # the short class name instead. This was confirmed by a live filesystem
    # inspection on the Pi on 2026-08-19: every result file dated 2026-07-30
    # through 2026-08-20 under Results/ uses the short "DualMomentumV2" name
    # (e.g. Results/DualMomentumV2.json), and NO file anywhere on disk uses
    # the "PiAiTrader.Strategies." prefix any longer. The exact date the
    # naming convention itself changed was not directly observed — only that
    # no namespaced-prefix files remain. Because algo_name below previously
    # still held the old namespaced value, it matched zero files on disk,
    # positions()/trades()/performance() silently fell through to their
    # "no file found" branches, and the dashboard kept rendering whatever
    # stale data it had last successfully loaded (this surfaced as weeks of
    # frozen July 1 data despite the engine running and filling orders
    # normally). See DEVIATIONS.md for the full history, including the
    # original 2026-03-10 entry this is a regression against.
    #
    # NOTE (fixed 2026-08-21): this used to have a "direct_path" fast path
    # that checked results_dir / f"{algo_name}.json" (i.e. a flat
    # Release/DualMomentumV2.json, with NO subdirectory) first, and only
    # fell through to the recursive glob below if that exact flat path
    # didn't exist. That assumption — that the live-state file lives
    # directly in LEAN_RESULTS_DIR rather than under a subdirectory like
    # Results/ — was already wrong as of the 2026-07-30+ naming/location
    # change described above (the real file lives under Results/), but the
    # fast path kept "succeeding" harmlessly as long as no file happened to
    # exist at that flat path, since results_dir.exists() and
    # direct_path.exists() would both be False and control would fall
    # through to the (correct) glob.
    #
    # That silently broke the instant a file DID exist at the flat path.
    # Confirmed via direct file inspection on the Pi on 2026-08-19: TWO
    # files exist with the exact literal name "DualMomentumV2.json" —
    # Release/DualMomentumV2.json (mtime 1772841002) and
    # Release/Results/DualMomentumV2.json (mtime 1787283038). The first is
    # a stale artifact from the algorithm's very first run on 2026-03-06,
    # which crashed immediately with "Algorithm type name not found" (an
    # unrelated, long-since-fixed config issue from initial setup) and
    # wrote an empty holdings:{} / cash.amount:0.0 state file directly into
    # Release/ before ever reaching Results/. It sat there unused and
    # unnoticed for ~166 days. Because direct_path resolved to exactly that
    # stale flat-directory file, and it existed, the fast path was taken
    # unconditionally — BEFORE the recursive glob below (which correctly
    # prefers the current Results/DualMomentumV2.json by mtime) was ever
    # reached. That produced a clean-looking response (no parse error,
    # cash_usd/total_portfolio_value present) but with empty positions and
    # $0 portfolio value, since it was reading a crash-run artifact instead
    # of the live state.
    #
    # Removing the fast path entirely and always using the mtime-max
    # recursive glob fixes this: it naturally prefers
    # Results/DualMomentumV2.json (current) over the stale flat-directory
    # copy, and it remains correct if LEAN's output location changes again
    # in the future, since it no longer hardcodes an assumption about which
    # directory depth is "primary."
    # -------------------------------------------------------------------
    algo_name = "DualMomentumV2"

    # Search recursively for the live-state file by its exact name, in case
    # it lives one or more directories below LEAN_RESULTS_DIR (e.g. under
    # Results/) rather than directly in it.
    #
    # NOTE (fixed 2026-08-19): this glob used to be
    # f"**/*{algo_name}*.json" — wildcarded on BOTH sides of algo_name.
    # That was originally written to "handle date-stamped variants LEAN
    # may write," but the live-state file itself is never date-stamped —
    # only LEAN's chart/order-event/log files are (e.g.
    # DualMomentumV2-2026-08-20_minute.json,
    # DualMomentumV2-2026-08-19_10minute.json,
    # "DualMomentumV2-2026-08-20-14_second_Strategy Equity.json"). Since
    # those files also contain "DualMomentumV2" in their name, the
    # double-wildcard glob matched all of them too, and LEAN rewrites
    # chart snapshots far more often than the live-state file. That let
    # max(candidates, key=mtime) pick a chart snapshot instead of the
    # live-state file whenever a chart file happened to be newer —
    # confirmed on the Pi on 2026-08-19: Results/DualMomentumV2.json
    # (the live-state file, correct XLK qty-1 holding) had mtime
    # 1787195918, while Results/DualMomentumV2-2026-08-20_minute.json
    # and sibling chart files had mtime 1787196398 (480s newer), so the
    # chart file won the max() comparison. Chart JSON has no top-level
    # "holdings" key, so data.get("holdings", {}) silently returned {},
    # producing empty positions and $0 portfolio value with no error.
    # Anchoring the glob to the exact filename (no wildcard around
    # algo_name) excludes every chart/order-event/log variant, since
    # only the literal live-state filename is matched.
    #
    # Now that the direct_path fast path above is gone, this glob (and its
    # mtime-max selection) is the ONLY lookup path, and it doubles as the
    # fix for the stale-duplicate-file problem too: given both the stale
    # March 2026 crash-run file and the current Results/ file, mtime-max
    # deterministically picks the current one.
    candidates = (
        list(results_dir.glob(f"**/{algo_name}.json"))
        if results_dir.exists()
        else []
    )
    if not candidates:
        return jsonify({"positions": [], "message": "No live results file found"})
    state_file = max(candidates, key=lambda p: p.stat().st_mtime)

    data = _read_json_safe(state_file)
    if data is None:
        return jsonify({"positions": [], "message": "Could not parse results file"})

    # -------------------------------------------------------------------
    # Parse holdings using LEAN's abbreviated key schema.
    #
    # NOTE (fixed 2026-10-08): market_value used to be LEAN's "v" field
    # as-is. LEAN does NOT store an exact market value there: the
    # Holding.MarketValue setter passes the value through
    # SmartRoundingShort(), which returns Math.Truncate(value) for any
    # value above 100 (LEAN Common/Global.cs Holding.MarketValue and
    # Common/Extensions.cs SmartRoundingShort, at the LEAN commit pinned
    # in setup/06_lean_build.sh). A 1-share CSCO position at $112.87 was
    # therefore stored as "v": 112, so the dashboard showed Mkt Value
    # $112.00 and Portfolio Value $991.27 while LEAN's own Strategy
    # Equity was $992.14 -- confirmed with the live Pi files on
    # 2026-10-08. "q" (quantity) and "p" (price, rounded only to the
    # symbol's tick size) are not truncated, so the market value is now
    # computed here as q * p. A negative q (short) gives a negative
    # market value, the same sign convention LEAN uses for "v".
    # -------------------------------------------------------------------
    holdings = data.get("holdings", {})
    positions_list = [
        {
            "symbol":           symbol,
            "symbolValue":      symbol.split()[0] if ' ' in symbol else symbol,
            "quantity":         holding.get("q", 0),
            "average_price":    holding.get("a", 0),
            "last_price":       holding.get("p", 0),
            # Exact value from quantity x price, rounded to cents (NOT the
            # whole-dollar-truncated "v" -- see the NOTE above).
            "market_value":     round(holding.get("q", 0) * holding.get("p", 0), 2),
            "unrealized_pnl":   holding.get("u", 0),
            "unrealized_pnl_pct": holding.get("up", 0),
        }
        for symbol, holding in holdings.items()
        if holding.get("q", 0) != 0
    ]

    # -------------------------------------------------------------------
    # Extract cash balance and compute total portfolio value.
    # LEAN stores cash as: cash → USD → amount
    # -------------------------------------------------------------------
    cash_usd = (
        data.get("cash", {})
            .get("USD", {})
            .get("amount", 0)
    )
    # Portfolio value = cash + sum(q * p) over open positions. Summed from
    # the per-position values above (already q * p, not "v"), then rounded
    # once more so float noise (e.g. 992.1400000000001) never reaches the UI.
    total_market_value = sum(p["market_value"] for p in positions_list)
    total_portfolio_value = round(total_market_value + cash_usd, 2)

    return jsonify(
        {
            "positions":            positions_list,
            "cash_usd":             cash_usd,
            "total_portfolio_value": total_portfolio_value,
        }
    )


# ---------------------------------------------------------------------------
# Trade history endpoint
# ---------------------------------------------------------------------------

def _collapse_order_events(events: list) -> list:
    """
    Collapse LEAN order events into ONE row per order (keyed on "orderId").

    Why this exists (fixed 2026-10-06):
      LEAN's order-events file is a list of OrderEvent objects -- one entry
      per STATUS CHANGE, not one per order. LiveTradingResultHandler writes
      TransactionHandler.OrderEvents as-is, and each entry carries "orderId"
      plus a per-order "orderEventId" (see LEAN's SerializedOrderEvent). A
      market order that fills therefore appears at least twice:
        {"orderId": 7, "orderEventId": 1, "status": "submitted", "fillPrice": 0, ...}
        {"orderId": 7, "orderEventId": 2, "status": "filled",    "fillPrice": 112.21, ...}
      The dashboard rendered every entry as its own Recent Trades row, so on
      2026-10-05 each of the two real orders (CSCO buy, XLK sell) showed up
      twice: once "filled" with a price and once "submitted" at $0.00 with
      the same symbol, quantity and minute -- looking like duplicate orders.

    What it returns:
      One dict per order, in the order each order was LAST updated (oldest
      first, matching the input file's chronological order). Each row is a
      copy of the order's most recent event (so "status" and "time" show the
      order's current state), with two fields recomputed across ALL of that
      order's events:
        - "fillQuantity": total quantity filled across every fill event.
        - "fillPrice":    quantity-weighted average fill price across every
                          fill event (0 if nothing has filled yet). For a
                          single complete fill this is just that fill's price;
                          for partial fills it is the true average rather
                          than only the last partial fill's price.
      "quantity" (the order's requested quantity) is the same on every event
      of an order, so it is taken from the latest event unchanged.

    Display only: this reads the file and reshapes the JSON response. It
    does not touch LEAN, the order-events file, or order submission.

    Args:
        events: Parsed contents of a LEAN *-order-events.json file (a list of
                order-event dicts, oldest first).

    Returns:
        A new list of per-order dicts, oldest-updated first.
    """
    # orderId -> collapsed row. A plain dict keeps insertion order, but we
    # re-insert on every event (pop + set) so the final iteration order is
    # "order of each order's LAST event" rather than "first event".
    rows: dict = {}

    # orderId -> [total filled quantity (absolute), sum of |qty| * price].
    # Kept separately so the weighted average can be computed at the end.
    fill_totals: dict = {}

    # Events without an orderId cannot be grouped; keep each one as its own
    # row (under a unique synthetic key) rather than silently dropping it.
    ungrouped_counter = 0

    for event in events:
        # Skip anything that is not an object (defensive: malformed file).
        if not isinstance(event, dict):
            continue

        order_id = event.get("orderId")
        if order_id is None:
            # Unique key so ungrouped events never merge with each other.
            key = ("ungrouped", ungrouped_counter)
            ungrouped_counter += 1
        else:
            key = order_id
            # When two events for one order are out of sequence in the file,
            # keep the one with the higher orderEventId as "latest". Events
            # without an orderEventId fall back to file order (later wins).
            previous = rows.get(key)
            if previous is not None:
                prev_seq = previous.get("orderEventId")
                this_seq = event.get("orderEventId")
                if isinstance(prev_seq, int) and isinstance(this_seq, int) and this_seq < prev_seq:
                    # Older event arriving late: still count its fill below,
                    # but do not let it replace the newer status/time.
                    event_is_latest = False
                else:
                    event_is_latest = True
            else:
                event_is_latest = True

            # Accumulate fills from EVERY event of the order, whichever
            # event ends up being the displayed one. LEAN signs fillQuantity
            # by direction (negative for sells), so use the absolute value
            # for weighting; direction is shown separately.
            try:
                fill_qty = abs(float(event.get("fillQuantity") or 0))
                fill_px = float(event.get("fillPrice") or 0)
            except (TypeError, ValueError):
                fill_qty, fill_px = 0.0, 0.0
            if fill_qty > 0:
                totals = fill_totals.setdefault(key, [0.0, 0.0])
                totals[0] += fill_qty
                totals[1] += fill_qty * fill_px

            if not event_is_latest:
                continue

        # Re-insert so this order moves to the end (most recently updated).
        rows.pop(key, None)
        rows[key] = dict(event)  # copy: never mutate the parsed file data

    # Apply the accumulated fill totals to each grouped row.
    for key, row in rows.items():
        totals = fill_totals.get(key)
        if totals is None:
            # No fills at all (e.g. still "submitted", or "canceled"/"invalid").
            # Leave the latest event's own fillPrice/fillQuantity (normally 0).
            continue
        total_qty, notional = totals
        # Restore the sign convention LEAN uses (negative for sells) using the
        # latest event's own fillQuantity/quantity sign.
        sign_source = row.get("quantity") or row.get("fillQuantity") or 1
        try:
            sign = -1 if float(sign_source) < 0 else 1
        except (TypeError, ValueError):
            sign = 1
        row["fillQuantity"] = sign * total_qty
        row["fillPrice"] = round(notional / total_qty, 6)

    return list(rows.values())


@api_bp.route("/trades")
def trades():
    """
    Returns recent order/trade history from the LEAN order-events file,
    one row per order (the file's per-status-change events are collapsed
    by orderId -- see _collapse_order_events()).

    LEAN writes order events to a file named:
      DualMomentumV2-<date>-order-events.json
    where <date> is a UTC timestamp appended at run start.  If multiple
    files exist (e.g. after engine restarts) the most recently modified
    one is used.

    NOTE (fixed 2026-08-19): this pattern used to be prefixed with the
    algorithm's namespace ("PiAiTrader.Strategies."). LEAN's output naming
    convention changed to the short class name at some point on or before
    2026-07-30 — see the detailed comment in positions() above and
    DEVIATIONS.md for the full explanation.
    """
    results_dir = _lean_results_dir()

    # Find all order-event log files for this algorithm.
    order_event_files = (
        list(results_dir.glob("**/DualMomentumV2-*-order-events.json"))
        if results_dir.exists()
        else []
    )

    if not order_event_files:
        return jsonify({"trades": [], "message": "No order-events file found"})

    # Use the most recently modified file (latest engine run).
    latest = max(order_event_files, key=lambda p: p.stat().st_mtime)
    data = _read_json_safe(latest)

    if data is None:
        return jsonify({"trades": [], "message": "Could not parse order-events file"})

    # The file holds one entry per order STATUS CHANGE (submitted, filled,
    # ...), not one per order. Collapse them to one row per orderId so a
    # filled order no longer also shows a stale "submitted @ $0.00" row
    # (see _collapse_order_events above for details).
    event_list = data if isinstance(data, list) else []
    order_rows = _collapse_order_events(event_list)

    # Return the 50 most recently updated orders, newest first.
    return jsonify({"trades": order_rows[-50:][::-1]})


# ---------------------------------------------------------------------------
# Performance endpoint
# ---------------------------------------------------------------------------

@api_bp.route("/performance")
def performance():
    """
    Returns portfolio performance statistics from LEAN's 10-minute report.

    LEAN writes rolling performance snapshots to files named:
      DualMomentumV2-<date>_10minute.json
    If multiple snapshots exist (engine restarts / multiple runs) the most
    recently modified one is used.

    NOTE (fixed 2026-08-19): this pattern used to be prefixed with the
    algorithm's namespace ("PiAiTrader.Strategies."). LEAN's output naming
    convention changed to the short class name at some point on or before
    2026-07-30 — see the detailed comment in positions() above and
    DEVIATIONS.md for the full explanation.
    """
    results_dir = _lean_results_dir()

    # Find all 10-minute performance snapshot files for this algorithm.
    perf_files = (
        list(results_dir.glob("**/DualMomentumV2-*_10minute.json"))
        if results_dir.exists()
        else []
    )

    if not perf_files:
        return jsonify({"performance": {}, "message": "No performance file found"})

    # Use the most recently modified snapshot (latest engine run).
    latest = max(perf_files, key=lambda p: p.stat().st_mtime)
    data = _read_json_safe(latest)

    if data is None:
        return jsonify({"performance": {}, "message": "Could not parse performance file"})

    return jsonify({"performance": data})


# ---------------------------------------------------------------------------
# System health endpoint
# ---------------------------------------------------------------------------

@api_bp.route("/health")
def health():
    """
    Returns system resource metrics: CPU, RAM, temperature, disk usage.
    Uses /proc and /sys interfaces available on all Linux systems.
    """
    metrics = {}

    # CPU temperature (Raspberry Pi thermal zone)
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            temp_millidegrees = int(f.read().strip())
            metrics["cpu_temp_c"] = round(temp_millidegrees / 1000, 1)
    except (FileNotFoundError, ValueError):
        metrics["cpu_temp_c"] = None

    # Memory usage from /proc/meminfo
    try:
        meminfo = {}
        with open("/proc/meminfo", "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    meminfo[parts[0].rstrip(":")] = int(parts[1])

        total_kb = meminfo.get("MemTotal", 0)
        available_kb = meminfo.get("MemAvailable", 0)
        used_kb = total_kb - available_kb

        metrics["memory_total_mb"] = round(total_kb / 1024, 1)
        metrics["memory_used_mb"] = round(used_kb / 1024, 1)
        metrics["memory_percent"] = round((used_kb / total_kb) * 100, 1) if total_kb else 0
    except (FileNotFoundError, ZeroDivisionError):
        metrics["memory_total_mb"] = None
        metrics["memory_used_mb"] = None
        metrics["memory_percent"] = None

    # Disk usage of the root filesystem
    try:
        stat = os.statvfs("/")
        total = stat.f_blocks * stat.f_frsize
        free = stat.f_bfree * stat.f_frsize
        used = total - free
        metrics["disk_total_gb"] = round(total / (1024 ** 3), 1)
        metrics["disk_used_gb"] = round(used / (1024 ** 3), 1)
        metrics["disk_percent"] = round((used / total) * 100, 1) if total else 0
    except OSError:
        metrics["disk_total_gb"] = None

    metrics["timestamp"] = datetime.now(timezone.utc).isoformat()
    return jsonify(metrics)


# ---------------------------------------------------------------------------
# Log download endpoint
# ---------------------------------------------------------------------------

_LEAN_LOG_PATH = Path("/opt/lean-engine/Launcher/bin/Release/log.txt")


@api_bp.route("/logs/download")
def logs_download():
    """Serve the raw LEAN log file as a downloadable attachment."""
    try:
        return send_file(
            _LEAN_LOG_PATH,
            as_attachment=True,
            download_name="lean-log.txt",
        )
    except FileNotFoundError:
        return jsonify({"error": "Log file not found — is lean-trader running?"}), 404


# ---------------------------------------------------------------------------
# Control endpoints
# ---------------------------------------------------------------------------

@api_bp.route("/control/pause", methods=["POST"])
def control_pause():
    """
    Signals the LEAN algorithm to pause order execution.
    The engine continues running but does not submit new orders.
    """
    # TODO: Implement LEAN pause signal (write a control file that the
    # algorithm checks, or use LEAN's live control API if available).
    return jsonify({"status": "not_implemented", "message": "Pause control coming soon"})


@api_bp.route("/control/resume", methods=["POST"])
def control_resume():
    """Resumes a paused algorithm."""
    return jsonify({"status": "not_implemented", "message": "Resume control coming soon"})


@api_bp.route("/control/stop", methods=["POST"])
def control_stop():
    """
    Emergency stop: gracefully shuts down the lean-trader systemd service.
    This triggers LEAN's shutdown handler, which liquidates positions if
    the algorithm is configured to do so.
    """
    try:
        result = subprocess.run(
            ["sudo", "systemctl", "stop", "lean-trader"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return jsonify({"status": "stopping", "message": "LEAN trader stop initiated"})
        else:
            return jsonify(
                {"status": "error", "message": result.stderr.strip() or "Stop command failed"},
            ), 500
    except subprocess.TimeoutExpired:
        return jsonify({"status": "error", "message": "Stop command timed out"}), 500


# ---------------------------------------------------------------------------
# Signal Aggregator mode endpoints (Phase 2, Step 3)
# ---------------------------------------------------------------------------

@api_bp.route("/aggregator-mode", methods=["GET"])
def aggregator_mode_get():
    """
    Returns the currently active Signal Aggregator mode plus the list of
    all valid modes (for populating the dropdown).

    Reads the same shared config file DualMomentumV2.cs reads fresh on
    every rebalance (via AggregatorConfigReader). Mirrors that reader's own
    fail-safe fallback here too: a missing/empty/malformed/unrecognized
    config reports AGGREGATOR_DEFAULT_MODE rather than erroring, so the
    dashboard never breaks over a config-file problem either.
    """
    config_path = current_app.config["AGGREGATOR_CONFIG_PATH"]
    data = _read_json_safe(config_path)

    active_mode = AGGREGATOR_DEFAULT_MODE
    if isinstance(data, dict):
        candidate = data.get("ActiveMode")
        if candidate in AGGREGATOR_MODES:
            active_mode = candidate

    return jsonify({"active_mode": active_mode, "available_modes": AGGREGATOR_MODES})


@api_bp.route("/aggregator-mode", methods=["POST"])
def aggregator_mode_post():
    """
    Sets the active Signal Aggregator mode by writing it to the shared
    config file. DualMomentumV2 picks this up on its very next rebalance
    (it re-reads the file fresh every time, never cached) -- no
    lean-trader restart required.
    """
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")

    if mode not in AGGREGATOR_MODES:
        return jsonify(
            {
                "status": "error",
                "message": f"Invalid mode {mode!r}. Must be one of: {', '.join(AGGREGATOR_MODES)}",
            }
        ), 400

    config_path = current_app.config["AGGREGATOR_CONFIG_PATH"]
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        # Write-to-temp-then-rename, same atomicity approach the C# side's
        # HighWaterMarkStore.Save() uses for its own state file, so a
        # concurrent DualMomentumV2 rebalance reading this file mid-write
        # never observes a torn/partial config file.
        tmp_path = config_path.with_suffix(config_path.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump({"ActiveMode": mode}, fh)
        tmp_path.replace(config_path)
    except OSError as exc:
        return jsonify({"status": "error", "message": f"Failed to write config: {exc}"}), 500

    return jsonify({"status": "ok", "active_mode": mode})


# ---------------------------------------------------------------------------
# Trading universe endpoints
#
# The universe is the shared file UNIVERSE_CONFIG_PATH
# (/var/lib/tradingpi/headline-news-pipeline/universe.json), same pattern
# as aggregator-config.json above. Validation rules, Alpaca calls and the
# rebalance-window guard live in web/universe.py; these routes only wire
# them to HTTP.
#
# Applying a change: lean-web does NOT restart lean-trader itself (its
# NoNewPrivileges=true makes sudo fail -- see DEVIATIONS.md 2026-11-24).
# Writing the file is the whole action: services/universe-apply.path
# (PathChanged) notices the rename into place and starts
# universe-apply.service, which runs `systemctl try-restart lean-trader`
# as root. One save = one write = one restart.
# ---------------------------------------------------------------------------

# Serializes POST /api/universe so two browser tabs cannot interleave their
# checks and writes (the dashboard runs Flask-SocketIO in threading mode).
_universe_write_lock = threading.Lock()


@api_bp.route("/universe", methods=["GET"])
def universe_get():
    """
    Returns the universe the portal should display and edit:
      tickers         -- current list, in order
      locked          -- tickers that cannot be removed (AGG, SPY)
      source          -- "file" (universe.json is valid and in use) or
                         "default" (universe.json missing/invalid; the repo
                         seed config/universe.default.json is shown, and
                         both C# consumers are on their built-in lists)
      fallback_reason -- why source is "default" (null otherwise)
      max_size        -- largest accepted universe
      names           -- {ticker: display name} from the names cache ONLY
                         (universe-names.json). Never calls Alpaca, so the
                         table renders at once; tickers without a cached
                         name are absent and filled by GET /api/universe/names.
    """
    try:
        current = uv.effective_universe(
            current_app.config["UNIVERSE_CONFIG_PATH"], current_app.config["UNIVERSE_SEED_PATH"]
        )
    except uv.UniverseError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 500

    return jsonify({
        "tickers": current["tickers"],
        "locked": list(uv.UNIVERSE_LOCKED_TICKERS),
        "source": current["source"],
        "fallback_reason": current["fallback_reason"],
        "max_size": uv.UNIVERSE_MAX_TICKERS,
        "names": _cached_names_for(current["tickers"]),
    })


def _names_cache_path() -> Path:
    """The display-name cache file (never the watched universe.json)."""
    return Path(current_app.config["UNIVERSE_NAMES_CACHE_PATH"])


def _cached_names_for(tickers: list[str]) -> dict:
    """Cached names for the given tickers only (fail-safe read; never raises)."""
    cached = uv.read_names_cache(_names_cache_path())
    return {t: cached[t] for t in tickers if t in cached}


@api_bp.route("/universe/names", methods=["GET"])
def universe_names():
    """
    Fills in missing display names for the CURRENT universe (the same list
    GET /api/universe returns). Called by the Settings page after the table
    has rendered, so the table never waits on Alpaca.

    Always 200 (names are display-only), with the backfill_names() result:
      {"names", "looked_up", "failed", "skipped", "remaining", "busy", "error"}
    Bounded: short per-call timeout, total time budget, throttled, one run
    at a time. Writes only universe-names.json, and only when a new name
    was found; universe.json is read, never written.
    """
    try:
        current = uv.effective_universe(
            current_app.config["UNIVERSE_CONFIG_PATH"], current_app.config["UNIVERSE_SEED_PATH"]
        )
    except uv.UniverseError as exc:
        return jsonify({"names": {}, "looked_up": 0, "failed": [], "skipped": [], "remaining": [],
                        "busy": False, "error": str(exc)})
    result = uv.backfill_names(current["tickers"], _names_cache_path(), logger=current_app.logger)
    return jsonify(result)


@api_bp.route("/universe/validate", methods=["POST"])
def universe_validate():
    """
    Validates ONE candidate ticker before the UI adds it to the table.
    Body: {"ticker": "NVDA"}.
    200 -> {"ticker", "ok", "name", "checks": [{"name", "ok", "detail"}, ...]}
           (ok=false still returns 200: the checks ran and some failed)
           "name" is Alpaca's asset name (null if unavailable); when present
           it is also cached in universe-names.json for the Name column.
    400 -> ticker syntax invalid
    503 -> Alpaca not configured/reachable (checks could not run)
    """
    body = request.get_json(silent=True) or {}
    ticker = uv.normalize_ticker(body.get("ticker"))
    if not uv.is_valid_ticker_syntax(ticker):
        return jsonify({
            "status": "error",
            "message": "Not a valid ticker symbol (1-5 letters, optional .X class suffix, e.g. BRK.B).",
        }), 400

    try:
        result = uv.validate_candidate(ticker, logger=current_app.logger)
    except uv.UniverseError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 503
    # Cache the name from the asset response validate_candidate already
    # fetched (no extra Alpaca call). store_names() skips the write when the
    # name is null or unchanged, and logs rather than raises on failure.
    if result.get("name"):
        uv.store_names(_names_cache_path(), {ticker: result["name"]}, current_app.logger)
    return jsonify(result)


@api_bp.route("/universe", methods=["POST"])
def universe_post():
    """
    Validates and saves the WHOLE universe in one atomic write ("Save &
    apply"). Body: {"tickers": ["SPY", ...]}.

    Steps, in order (each failure stops before anything is written):
      400 -- structural rules (syntax, duplicates, size, AGG+SPY present);
             errors are per ticker
      200 -- {"status": "unchanged"} when identical to the current file
             (no write, so no pointless restart)
      429 -- cooldown: the file changed less than
             UNIVERSE_APPLY_COOLDOWN_SECONDS ago (protects lean-trader's
             StartLimitBurst=3 / StartLimitIntervalSec=600 from being
             exhausted by repeated restarts)
      409 -- a rebalance looks in progress (/tmp/force_rebalance pending, or
             inside the window around the scheduled rebalance read from
             DualMomentumV2.cs), or Alpaca reports open orders
      503 -- any of those safety checks could not be completed (fail closed)
      400 -- an ADDED ticker fails the Alpaca checks (per-ticker results)
      200 -- {"status": "ok"}: written; lean-trader restarts via the .path unit
    """
    body = request.get_json(silent=True) or {}
    tickers, errors = uv.validate_ticker_list(body.get("tickers"))
    if errors:
        return jsonify({"status": "error", "message": "The universe is not valid.", "errors": errors}), 400

    universe_path = Path(current_app.config["UNIVERSE_CONFIG_PATH"])

    # Non-blocking: a second concurrent save is told to retry rather than
    # queued behind a request that may take several Alpaca round-trips.
    if not _universe_write_lock.acquire(blocking=False):
        return jsonify({"status": "error", "message": "Another universe save is in progress; try again."}), 409
    try:
        # --- Unchanged? ------------------------------------------------------
        try:
            current = uv.effective_universe(universe_path, current_app.config["UNIVERSE_SEED_PATH"])
        except uv.UniverseError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500
        if current["source"] == "file" and current["tickers"] == tickers:
            return jsonify({"status": "unchanged", "message": "No changes to save; lean-trader was not restarted."})

        # --- Cooldown --------------------------------------------------------
        cooldown = int(current_app.config["UNIVERSE_APPLY_COOLDOWN_SECONDS"])
        try:
            age = time.time() - universe_path.stat().st_mtime
        except FileNotFoundError:
            age = None
        if age is not None and age < cooldown:
            wait = int(cooldown - age) + 1
            return jsonify({
                "status": "error",
                "message": (f"The universe was changed {int(age)} s ago. Wait {wait} s before saving again: "
                            f"each save restarts lean-trader, and systemd stops restarting it after "
                            f"3 starts in 10 minutes."),
            }), 429

        # --- Rebalance / open-order guard (fail closed) ---------------------
        if Path(current_app.config["FORCE_REBALANCE_TRIGGER_PATH"]).exists():
            return jsonify({
                "status": "error",
                "message": "A manual rebalance is pending (/tmp/force_rebalance exists). Try again after it has run.",
            }), 409
        try:
            hour, minute = uv.read_rebalance_schedule(current_app.config["STRATEGY_SOURCE_PATH"])
            now_et = uv.now_exchange_time()
            first_day = uv.first_trading_day_of_month(now_et.date())
            if uv.in_rebalance_window(now_et, first_day, hour, minute):
                return jsonify({
                    "status": "error",
                    "message": (f"The monthly rebalance is scheduled today at {hour:02d}:{minute:02d} ET; saves are "
                                f"blocked from {uv.REBALANCE_GUARD_MINUTES_BEFORE} min before to "
                                f"{uv.REBALANCE_GUARD_MINUTES_AFTER} min after it so a restart cannot interrupt it."),
                }), 409
            open_orders = uv.count_open_orders()
            if open_orders > 0:
                return jsonify({
                    "status": "error",
                    "message": (f"Alpaca reports {open_orders} open order(s). A restart now could interrupt orders "
                                f"in flight; try again once they have filled or expired."),
                }), 409
        except uv.UniverseError as exc:
            return jsonify({
                "status": "error",
                "message": f"Could not confirm it is safe to restart lean-trader, so nothing was saved: {exc}",
            }), 503

        # --- Alpaca checks for tickers being ADDED ---------------------------
        # Tickers already in the current list were validated when they were
        # added (or came from the seed), so only new ones are re-checked.
        added = [t for t in tickers if t not in set(current["tickers"])]
        failures = []
        try:
            for ticker in added:
                result = uv.validate_candidate(ticker, logger=current_app.logger)
                if not result["ok"]:
                    failures.append(result)
        except uv.UniverseError as exc:
            return jsonify({"status": "error", "message": f"Could not validate added tickers: {exc}"}), 503
        if failures:
            return jsonify({
                "status": "error",
                "message": "Some added tickers failed validation; nothing was saved.",
                "errors": [
                    {"ticker": f["ticker"],
                     "message": "; ".join(c["detail"] for c in f["checks"] if not c["ok"])}
                    for f in failures
                ],
            }), 400

        # --- Write (this is what triggers the restart) -----------------------
        try:
            uv.write_universe_atomic(universe_path, tickers)
        except OSError as exc:
            return jsonify({"status": "error", "message": f"Failed to write universe file: {exc}"}), 500

        removed = [t for t in current["tickers"] if t not in set(tickers)]
        current_app.logger.info(
            "Universe saved: %d tickers (added %s, removed %s); universe-apply.path will restart lean-trader",
            len(tickers), added or "none", removed or "none",
        )
        return jsonify({
            "status": "ok",
            "tickers": tickers,
            "added": added,
            "removed": removed,
            "message": ("Saved. lean-trader is restarting to apply the new universe (if it was running). "
                        "Removed tickers that are held will be sold at the next scheduled rebalance."),
        })
    finally:
        _universe_write_lock.release()
