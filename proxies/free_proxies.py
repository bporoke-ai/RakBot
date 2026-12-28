"""Free public SOCKS5 candidates for the proxy pool.

Lists are just candidates: the game protocol needs UDP ASSOCIATE, which most
free proxies do not provide, so every candidate is UDP-verified at runtime
(`verify`) before it is allowed into the pool. `free_proxies.txt` is a bundled
seed used when the live lists cannot be fetched.

The module is stdlib-only and safe to import on the bot host.
"""
import ipaddress
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SEED = Path(__file__).with_name("free_proxies.txt")

SOURCES = (
    "https://raw.githubusercontent.com/hookzof/socks5_list/master/proxy.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt",
    "https://raw.githubusercontent.com/roosterkid/openproxylist/main/SOCKS5_RAW.txt",
)

ENTRY_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})")
MAX_CANDIDATES = 2000
VERIFY_WORKERS = 40


def parse_entries(text):
    found, seen = [], set()
    for match in ENTRY_RE.finditer(str(text or "")):
        try:
            address = ipaddress.IPv4Address(match.group(1))
        except ValueError:
            continue
        if not address.is_global:
            continue
        port = int(match.group(2))
        if not 1 <= port <= 65535:
            continue
        entry = f"{address}:{port}"
        if entry not in seen:
            seen.add(entry)
            found.append(entry)
    return found


def load_seed():
    try:
        return parse_entries(SEED.read_text(encoding="utf-8"))
    except OSError:
        return []


def fetch_source(url, timeout=15):
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Bbot-proxy-refresh"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return parse_entries(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return []


def gather(state=None, timeout=15, max_candidates=MAX_CANDIDATES):
    """Live lists plus the bundled seed, deduplicated and SHUFFLED — every run
    must probe a different slice of the pool, never the same stale head.
    `state` receives provenance: {"live": n, "seed": n, "sources_ok": k}."""
    import random

    combined, seen = [], set()
    sources_ok = 0
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        for entries in pool.map(lambda url: fetch_source(url, timeout), SOURCES):
            if entries:
                sources_ok += 1
            for entry in entries:
                if entry not in seen:
                    seen.add(entry)
                    combined.append(entry)
    live = len(combined)
    for entry in load_seed():
        if entry not in seen:
            seen.add(entry)
            combined.append(entry)
    seed = len(combined) - live
    random.shuffle(combined)
    if state is not None:
        state.update(live=live, seed=seed, sources_ok=sources_ok)
    return combined[:max(1, int(max_candidates))]


def verify(candidates, check, state=None, deadline=None, limit=None, want=None):
    """Run `check(url)` on candidates in parallel; return working addresses
    with their measured ping in milliseconds: [(address, ping_ms), ...].
    Failed checks are retried (up to 3 attempts) so flaky working proxies are
    not dropped. EVERY proxy whose check passes is accepted regardless of its
    ping — the measured ping is informational only, it never rejects.

    `limit` caps how many candidates are checked (the rest are skipped).
    `want` stops early once that many proxies have passed (the rest are not
    checked at all).
    `state` is an optional dict updated from the worker threads:
    {"done": int, "total": int, "passed": [(address, ping_ms)]}.
    """
    import time as _time

    passed = []
    items = list(dict.fromkeys(str(item) for item in candidates))
    if limit is not None:
        items = items[:max(0, int(limit))]
    if state is not None:
        state.update(done=0, total=len(items), passed=passed)
    if not items:
        return passed

    def one(address):
        # Verify reliably: a working proxy must not be dropped because of one
        # flaky check — retry failed checks up to 3 attempts total. The ping
        # does not matter: anything that passes the check is accepted.
        best = None
        for attempt in range(3):
            start = _time.perf_counter()
            try:
                ok = bool(check("socks5://" + address))
            except Exception:
                ok = False
            ping_ms = int((_time.perf_counter() - start) * 1000)
            if ok:
                best = ping_ms if best is None else min(best, ping_ms)
                break
            if attempt < 2:
                _time.sleep(0.5)
        return best is not None, (best if best is not None else 0)

    stop_at = (deadline or (_time.monotonic() + 300.0))
    with ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as pool:
        futures = [(address, pool.submit(one, address)) for address in items]
        for address, future in futures:
            if want is not None and len(passed) >= int(want):
                future.cancel()
                continue
            if _time.monotonic() > stop_at:
                future.cancel()
                continue
            ok, ping_ms = future.result()
            if ok:
                passed.append((address, ping_ms))
            if state is not None:
                state["done"] = state.get("done", 0) + 1
    return passed


def udp_check_factory(configured_test):
    """Adapt proxy_check.configured_test into a boolean `check(url)`."""
    def check(url):
        lines = configured_test(url)
        return len(lines) == 4 and all(line.startswith("✅") for line in lines)
    return check
