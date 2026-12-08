# -*- coding: utf-8 -*-
"""Human-readable instrument names for portfolio holdings and look-through rows.

The positions table and the look-through card used to show bare symbols
(``510300``, ``NVDA``, ``WMP_HZ2401``). This module resolves a display name from
three layers, in order:

1. the curated map that ships with the repository
   (:mod:`src.data.instrument_names`), covering bank wealth products, the gold
   deposit, the funds/ETFs currently held and the US tickers of the current
   look-through basket;
2. a JSON cache with a ``fetched_at`` timestamp per entry, written under the
   data directory (``<database dir>/cache/portfolio_names.json``). Entries are
   served for ``CACHE_TTL_SECONDS`` as fresh and up to ``CACHE_STALE_SECONDS``
   as stale; after that the curated/code fallback wins again;
3. an explicit online refresh (``refresh_names()`` / ``?refresh_names=true``)
   that queries Eastmoney fund pages, the Eastmoney quote name field, or the
   Tencent quote feed for US/HK tickers.

Normal reads never touch the network: a snapshot or look-through request must
not gain a multi-second tail just because a name is missing. When no layer can
answer, the caller keeps the raw symbol (``name`` stays ``null``) and a warning
is logged - names are never guessed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.data.instrument_names import CURATED_INSTRUMENT_NAMES

logger = logging.getLogger(__name__)

CACHE_FILENAME = "portfolio_names.json"
CACHE_VERSION = 1
#: An entry younger than this is considered fresh; it is served without any
#: attempt to re-fetch. TTL only gates refreshes, never the read path.
CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
#: A stale-but-known name is still better than a bare symbol, so cached entries
#: keep being served up to this age before the curated/code fallback returns.
CACHE_STALE_SECONDS = 90 * 24 * 60 * 60
FETCH_TIMEOUT_SECONDS = 3.0
MAX_FETCH_WORKERS = 6
#: Only the head of the look-through stock list is rendered (Top 20 plus the
#: aggregated rest), so resolving more than this many names per refresh buys
#: nothing but outbound requests.
LOOKTHROUGH_NAME_LIMIT = 60

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CN_CODE_RE = re.compile(r"^\d{6}$")
_HK_CODE_RE = re.compile(r"^\d{5}$")
_GLOBAL_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_PSEUDO_SYMBOL_RE = re.compile(r"^(?:WMP_|GOLD_)", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_FUND_NAME_RE = re.compile(r'fS_name\s*=\s*"([^"]*)"')

_cache_path_override: Optional[Path] = None
_state_lock = threading.RLock()


@dataclass(frozen=True)
class NameEntry:
    """One resolved display name and where it came from."""

    name: str
    source: str
    fetched_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"name": self.name, "source": self.source}
        if self.fetched_at:
            payload["fetched_at"] = self.fetched_at
        return payload


# ---------------------------------------------------------------------------
# Cache plumbing
# ---------------------------------------------------------------------------
def configure_cache_path(path: Optional[Path]) -> None:
    """Override the cache location (tests and one-off tooling)."""
    global _cache_path_override
    _cache_path_override = Path(path) if path is not None else None


def get_cache_path() -> Path:
    """Return the JSON cache path used by this process.

    The packaged app stores its database in ``<install>/data`` and expects the
    cache next to it; running from a checkout without a configured database
    falls back to the repository ``data/cache`` directory (gitignored, same
    convention as the other local caches).
    """
    if _cache_path_override is not None:
        return _cache_path_override
    try:
        from src.config import get_config

        database_path = getattr(get_config(), "database_path", "") or ""
        if database_path:
            return Path(database_path).expanduser().resolve().parent / "cache" / CACHE_FILENAME
    except Exception as exc:  # pragma: no cover - defensive, config may be partial
        logger.debug("Cannot resolve the database directory for name cache: %s", exc)
    return Path(__file__).resolve().parents[2] / "data" / "cache" / CACHE_FILENAME


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _entry_age_seconds(entry: NameEntry, now: float) -> Optional[float]:
    fetched_at = _parse_timestamp(entry.fetched_at)
    if fetched_at is None:
        return None
    return max(0.0, now - fetched_at)


def _entry_is_usable(entry: Optional[NameEntry], now: float) -> bool:
    """A known name stays usable up to the stale window; unknown age is usable."""
    if entry is None:
        return False
    age = _entry_age_seconds(entry, now)
    if age is None:
        return True
    return age <= CACHE_STALE_SECONDS


def _load_cache() -> Dict[str, Any]:
    """Read the cache file; a missing/corrupt file is an empty cache, not an error."""
    path = get_cache_path()
    empty: Dict[str, Any] = {"version": CACHE_VERSION, "fetched_at": None, "entries": {}}
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return empty
    except (OSError, ValueError) as exc:
        logger.warning("Instrument-name cache unreadable at %s: %s", path, exc)
        return empty
    if not isinstance(raw, dict):
        logger.warning("Instrument-name cache has an unexpected shape at %s; ignoring it", path)
        return empty
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        entries = {}
    return {
        "version": raw.get("version") or CACHE_VERSION,
        "fetched_at": raw.get("fetched_at"),
        "entries": entries,
    }


def _cache_entry(raw: Any) -> Optional[NameEntry]:
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    source = raw.get("source")
    fetched_at = raw.get("fetched_at")
    return NameEntry(
        name=name.strip(),
        source=source.strip() if isinstance(source, str) and source.strip() else "cache",
        fetched_at=fetched_at if isinstance(fetched_at, str) and fetched_at.strip() else None,
    )


def _write_cache_entries(entries: Dict[str, NameEntry]) -> bool:
    """Merge freshly fetched names into the cache file atomically."""
    if not entries:
        return False
    with _state_lock:
        data = _load_cache()
        merged = dict(data["entries"])
        for symbol, entry in entries.items():
            merged[symbol] = entry.to_dict()
        now = time.time()
        for symbol, raw_entry in list(merged.items()):
            parsed = _cache_entry(raw_entry)
            age = _entry_age_seconds(parsed, now) if parsed else None
            if age is not None and age > CACHE_STALE_SECONDS:
                merged.pop(symbol, None)
        payload = {
            "version": CACHE_VERSION,
            "fetched_at": _utc_now_iso(),
            "ttl_seconds": CACHE_TTL_SECONDS,
            "stale_seconds": CACHE_STALE_SECONDS,
            "entries": merged,
        }
        path = get_cache_path()
        temp_path = path.with_name(f".{path.name}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with temp_path.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=1, sort_keys=True)
            os.replace(temp_path, path)
        except OSError as exc:
            logger.warning("Cannot write instrument-name cache at %s: %s", path, exc)
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        logger.info("Instrument-name cache updated with %d entries at %s", len(entries), path)
        return True


# ---------------------------------------------------------------------------
# Symbol classification
# ---------------------------------------------------------------------------
def normalize_symbol(symbol: Any) -> Optional[str]:
    text = str(symbol or "").strip().upper()
    return text or None


def is_pseudo_symbol(symbol: str) -> bool:
    """Synthetic holdings (bank products, gold) never come from a quote feed."""
    return bool(_PSEUDO_SYMBOL_RE.match(symbol or ""))


def is_online_resolvable(symbol: str) -> bool:
    code = symbol or ""
    if is_pseudo_symbol(code):
        return False
    return bool(
        _CN_CODE_RE.match(code) or _HK_CODE_RE.match(code) or _GLOBAL_SYMBOL_RE.match(code)
    )


def _curated_entry(symbol: str) -> Optional[NameEntry]:
    raw = CURATED_INSTRUMENT_NAMES.get(symbol)
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    return NameEntry(name=name.strip(), source=str(raw.get("source") or "curated"))


def _is_meaningful_name(name: Any, symbol: str) -> bool:
    if not isinstance(name, str):
        return False
    cleaned = name.strip()
    if not cleaned:
        return False
    return cleaned.upper() != symbol.upper()


def _names_compatible(left: str, right: str) -> bool:
    """Whether two sources describe the same instrument.

    Eastmoney sometimes returns a truncated/shortened name from the quote
    endpoint and the full name from the fund page, so prefix containment counts
    as a match. ``000001`` is the dangerous case: the fund page says
    ``华夏成长混合`` while the quote says ``平安银行`` - not compatible, so the
    caller refuses to guess.
    """
    first = re.sub(r"\s+", "", left).casefold()
    second = re.sub(r"\s+", "", right).casefold()
    if not first or not second:
        return False
    return first == second or first.startswith(second) or second.startswith(first)


# ---------------------------------------------------------------------------
# Online lookup
# ---------------------------------------------------------------------------
def _http_get_text(url: str, *, encoding: str = "utf-8") -> Optional[str]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "*/*"},
    )
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
        status = getattr(response, "status", 200)
        if isinstance(status, int) and status >= 400:
            logger.debug("Instrument-name source returned HTTP %s for %s", status, url)
            return None
        return response.read().decode(encoding, "replace")


def _fetch_fund_page_name(code: str) -> Optional[str]:
    """Eastmoney fund page: ``fS_name`` covers ETFs, LOFs and OTC funds."""
    try:
        text = _http_get_text(f"https://fund.eastmoney.com/pingzhongdata/{code}.js")
    except Exception as exc:
        logger.debug("Fund-page name lookup failed for %s: %s", code, exc)
        return None
    if not text:
        return None
    match = _FUND_NAME_RE.search(text)
    return match.group(1).strip() if match else None


def _eastmoney_secid(code: str) -> str:
    # Shanghai-listed codes start with 5/6/9; everything else is Shenzhen/Beijing.
    market = "1" if code[:1] in {"5", "6", "9"} else "0"
    return f"{market}.{code}"


def _fetch_cn_quote_name(code: str) -> Optional[str]:
    """Eastmoney quote ``f58`` is the exchange short name (single small call)."""
    url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={_eastmoney_secid(code)}&fields=f58"
    try:
        text = _http_get_text(url)
    except Exception as exc:
        logger.debug("Quote name lookup failed for %s: %s", code, exc)
        return None
    if not text:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    name = data.get("f58")
    return name.strip() if isinstance(name, str) and name.strip() else None


def _fetch_tencent_name(prefix: str, symbol: str) -> Optional[str]:
    """Tencent quote feed carries Chinese names for US and HK tickers."""
    url = f"https://qt.gtimg.cn/q={prefix}{symbol}"
    try:
        text = _http_get_text(url, encoding="gbk")
    except Exception as exc:
        logger.debug("Tencent name lookup failed for %s%s: %s", prefix, symbol, exc)
        return None
    if not text:
        return None
    match = re.match(r'v_[^=]+="[^~]*~([^~]*)~', text)
    return match.group(1).strip() if match else None


def _resolve_online(symbol: str) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(name, source)`` for one symbol, or ``(None, None)``."""
    if _CN_CODE_RE.match(symbol):
        fund_name = _fetch_fund_page_name(symbol)
        quote_name = _fetch_cn_quote_name(symbol)
        fund_ok = _is_meaningful_name(fund_name, symbol)
        quote_ok = _is_meaningful_name(quote_name, symbol)
        if fund_ok and quote_ok and not _names_compatible(fund_name, quote_name):
            logger.warning(
                "Ambiguous instrument name for %s (fund=%r, quote=%r); keeping the symbol",
                symbol,
                fund_name,
                quote_name,
            )
            return None, None
        if fund_ok:
            return fund_name, "eastmoney-fund-page"
        if quote_ok:
            return quote_name, "eastmoney-quote"
        return None, None
    if _HK_CODE_RE.match(symbol):
        name = _fetch_tencent_name("hk", symbol)
        return (name, "tencent-quote") if _is_meaningful_name(name, symbol) else (None, None)
    if _GLOBAL_SYMBOL_RE.match(symbol):
        name = _fetch_tencent_name("us", symbol)
        return (name, "tencent-quote") if _is_meaningful_name(name, symbol) else (None, None)
    return None, None


def _fetch_entries(symbols: Iterable[str]) -> Dict[str, NameEntry]:
    """Resolve several symbols concurrently; individual failures are swallowed."""
    candidates = [symbol for symbol in symbols if is_online_resolvable(symbol)]
    if not candidates:
        return {}
    fetched_at = _utc_now_iso()
    results: Dict[str, NameEntry] = {}
    workers = min(MAX_FETCH_WORKERS, len(candidates))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="portfolio-names") as pool:
        futures = {pool.submit(_resolve_online, symbol): symbol for symbol in candidates}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                name, source = future.result()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Instrument-name lookup failed for %s: %s", symbol, exc)
                continue
            if name:
                results[symbol] = NameEntry(name=name, source=source or "online", fetched_at=fetched_at)
    return results


# ---------------------------------------------------------------------------
# Public resolution API
# ---------------------------------------------------------------------------
def resolve_details(
    symbols: Iterable[Any],
    *,
    refresh: bool = False,
) -> Dict[str, Optional[NameEntry]]:
    """Resolve display names for ``symbols``.

    ``refresh=True`` bypasses the curated/cache layers for quote-backed symbols
    and queries the network once; cached/curated values still serve as the
    fallback when the network cannot answer.
    """
    requested: List[str] = []
    for raw in symbols:
        symbol = normalize_symbol(raw)
        if symbol and symbol not in requested:
            requested.append(symbol)
    if not requested:
        return {}

    cache = _load_cache()
    now = time.time()
    results: Dict[str, Optional[NameEntry]] = {}
    pending: List[str] = []
    cached_usable: Dict[str, NameEntry] = {}

    for symbol in requested:
        cached_entry = _cache_entry(cache["entries"].get(symbol))
        curated_entry = _curated_entry(symbol)
        if cached_entry is not None and _entry_is_usable(cached_entry, now):
            cached_usable[symbol] = cached_entry
        if refresh and is_online_resolvable(symbol):
            pending.append(symbol)
            continue
        if symbol in cached_usable:
            # A refreshed name wins over the shipped bootstrap map, so fixing a
            # renamed fund/product only needs one refresh instead of a release.
            results[symbol] = cached_usable[symbol]
        elif curated_entry is not None:
            results[symbol] = curated_entry
        elif is_online_resolvable(symbol):
            pending.append(symbol)
        else:
            results[symbol] = None

    if pending:
        try:
            fetched = _fetch_entries(pending)
        except Exception as exc:  # pragma: no cover - defensive, names must never break a response
            logger.warning("Instrument-name lookup failed for %d symbols: %s", len(pending), exc)
            fetched = {}
        if fetched:
            _write_cache_entries(fetched)
        for symbol in pending:
            entry = fetched.get(symbol) or cached_usable.get(symbol) or _curated_entry(symbol)
            results[symbol] = entry
            if entry is None:
                logger.warning(
                    "No display name for %s from any source; falling back to the symbol",
                    symbol,
                )
    return results


def resolve_names(symbols: Iterable[Any], *, refresh: bool = False) -> Dict[str, Optional[str]]:
    """Convenience wrapper returning ``symbol -> name | None``."""
    details = resolve_details(symbols, refresh=refresh)
    return {symbol: (entry.name if entry else None) for symbol, entry in details.items()}


def attach_position_names(
    positions: Iterable[Dict[str, Any]],
    *,
    refresh: bool = False,
) -> None:
    """Attach ``name`` to every position dict in place.

    ``name`` is always present and may be ``None``; existing fields are never
    rewritten. Any resolution problem degrades to ``None`` (the UI then shows
    the raw symbol) instead of breaking the snapshot response.
    """
    rows = [row for row in positions if isinstance(row, dict)]
    if not rows:
        return
    details = resolve_details([row.get("symbol") for row in rows], refresh=refresh)
    for row in rows:
        symbol = normalize_symbol(row.get("symbol"))
        entry = details.get(symbol) if symbol else None
        row["name"] = entry.name if entry else None


def apply_lookthrough_names(payload: Any, *, refresh: bool = False) -> Any:
    """Backfill Chinese names on the look-through stock list.

    Only rows whose ``name`` is missing or equal to the raw ticker are touched,
    and only the head of the list that the card actually renders. Rows that
    already carry a readable name are left untouched; unresolved rows keep
    their ticker (no invented names).
    """
    if not isinstance(payload, dict):
        return payload
    stocks = payload.get("stocks")
    if not isinstance(stocks, list):
        return payload

    candidates: List[Tuple[Dict[str, Any], str]] = []
    for item in stocks:
        if not isinstance(item, dict):
            continue
        if len(candidates) >= LOOKTHROUGH_NAME_LIMIT:
            break
        symbol = normalize_symbol(item.get("code"))
        if not symbol or not is_online_resolvable(symbol):
            continue
        current = item.get("name")
        current_text = current.strip() if isinstance(current, str) else ""
        if current_text and _is_meaningful_name(current_text, symbol):
            continue
        candidates.append((item, symbol))
    if not candidates:
        return payload

    details = resolve_details([symbol for _, symbol in candidates], refresh=refresh)
    for item, symbol in candidates:
        entry = details.get(symbol)
        if entry is not None and _is_meaningful_name(entry.name, symbol):
            item["name"] = entry.name
    return payload


def _current_portfolio_symbols() -> List[str]:
    try:
        from src.services.portfolio_service import PortfolioService

        snapshot = PortfolioService().get_portfolio_snapshot(
            include_realtime=False,
            read_only=True,
        )
    except Exception as exc:
        logger.warning("Cannot read portfolio symbols for the name refresh: %s", exc)
        return []
    symbols: List[str] = []
    for account in snapshot.get("accounts") or []:
        for position in account.get("positions") or []:
            symbol = normalize_symbol(position.get("symbol"))
            if symbol and symbol not in symbols:
                symbols.append(symbol)
    return symbols


def refresh_names(
    symbols: Optional[Iterable[Any]] = None,
    *,
    force: bool = True,
) -> Dict[str, Optional[str]]:
    """Refresh the named cache (manual path).

    ``symbols=None`` reads the current portfolio in read-only mode. ``force``
    keeps the explicit-refresh semantics: curated entries are still kept for
    pseudo symbols, quote-backed symbols are fetched again even when the cached
    entry is younger than the TTL.
    """
    requested = [normalize_symbol(s) for s in (symbols or [])]
    requested = [symbol for symbol in requested if symbol]
    if not requested:
        requested = _current_portfolio_symbols()
        if not requested:
            requested = sorted(CURATED_INSTRUMENT_NAMES)
    details = resolve_details(requested, refresh=force)
    # The manual refresh also snapshots the curated answers, so the cache file
    # is a complete, timestamped record of what the current portfolio shows.
    refreshed: Dict[str, NameEntry] = {}
    fetched_at = _utc_now_iso()
    for symbol, entry in details.items():
        if entry is None:
            continue
        refreshed[symbol] = NameEntry(
            name=entry.name,
            source=entry.source,
            fetched_at=entry.fetched_at or fetched_at,
        )
    if refreshed:
        _write_cache_entries(refreshed)
    resolved = sum(1 for entry in details.values() if entry)
    logger.info(
        "Instrument-name refresh finished: %d resolved, %d unresolved",
        resolved,
        len(details) - resolved,
    )
    return {symbol: (entry.name if entry else None) for symbol, entry in details.items()}


def _print_name_table(symbols: Iterable[Any], details: Dict[str, Optional[NameEntry]]) -> None:
    print("symbol\tname\tsource\tfetched_at")
    for raw in symbols:
        symbol = normalize_symbol(raw)
        if not symbol:
            continue
        entry = details.get(symbol)
        print(
            "%s\t%s\t%s\t%s"
            % (
                symbol,
                entry.name if entry else "",
                entry.source if entry else "",
                (entry.fetched_at or "curated") if entry else "",
            )
        )


if __name__ == "__main__":  # pragma: no cover - operator entry point
    import argparse

    parser = argparse.ArgumentParser(description="Resolve and cache portfolio instrument names")
    parser.add_argument("--refresh", action="store_true", help="Fetch names online before printing")
    parser.add_argument("--symbols", help="Comma-separated symbols; default: current portfolio")
    parser.add_argument("--cache-path", help="Override the JSON cache path")
    args = parser.parse_args()

    if args.cache_path:
        configure_cache_path(Path(args.cache_path))
    symbol_list = (
        [item.strip() for item in args.symbols.split(",") if item.strip()]
        if args.symbols
        else _current_portfolio_symbols()
    )
    if args.refresh:
        refresh_names(symbol_list, force=True)
    _print_name_table(symbol_list, resolve_details(symbol_list))
