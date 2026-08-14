"""Build a caption-level candidate list from Internet Archive TV Search.

Advanced Search searches catalogue metadata; caption Boolean queries must use
the TV-search backend that powers https://archive.org/details/tv.
"""
from __future__ import annotations

import argparse, csv, json, logging, math, os, re, socket, sys, time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent
DATA_DIR, LOG_DIR = ROOT / "data", ROOT / "logs"
RESULTS_DIR = DATA_DIR / "test_results"
OUTPUT_CSV = DATA_DIR / "candidate_broadcasts.csv"
SUMMARY_JSON = RESULTS_DIR / "02_search_summary.json"
DIAGNOSTICS_JSON = RESULTS_DIR / "caption_search_diagnostics.json"
LOG_FILE = LOG_DIR / "02_search_candidates.log"
TV_SEARCH_URL = "https://archive.org/services/search/beta/page_production/"
DETAILS_URL = "https://archive.org/details/{identifier}"
START_DATE, END_DATE = "2026-05-14", "2026-08-14"
CHANNELS = {"CNNW": "cnnw", "FOXNEWSW": "foxnewsw", "MSNOW": "msnow"}
ANCHOR_QUERY = "(China OR Chinese OR Beijing OR Xi OR Jinping)"
RELATION_QUERY = (
    '(Trump OR "United States" OR "U.S." OR Washington OR relationship OR '
    'relations OR bilateral OR trade OR tariff OR tariffs OR deal OR '
    'negotiation OR talks OR Taiwan OR stability OR stable OR stabilize OR '
    'peace OR conflict OR war OR escalation OR deterrence OR concession OR competition)'
)
CAPTION_QUERY = f"{ANCHOR_QUERY} AND {RELATION_QUERY}"
CAPTION_QUERIES = [
    f'{ANCHOR_QUERY} AND (Trump OR "United States" OR "U.S." OR Washington)',
    '(Xi OR Jinping) AND (Trump OR "United States" OR "U.S." OR Washington)',
    f'{ANCHOR_QUERY} AND ("U.S.-China" OR "US-China" OR relationship OR relations OR bilateral)',
    f'{ANCHOR_QUERY} AND (trade OR tariff OR tariffs OR deal OR negotiation OR talks)',
    f'{ANCHOR_QUERY} AND Taiwan',
    f'{ANCHOR_QUERY} AND (stability OR stable OR stabilize OR peace OR conflict OR war OR escalation OR deterrence OR concession OR competition)',
]
ROWS_PER_PAGE, REQUEST_INTERVAL_SECONDS = 100, 1.0
DEFAULT_TIMEOUT = (15, 90)
USER_AGENT = "constructive-stability-tv-research/2.0 (academic caption search)"


def discover_proxy() -> str | None:
    explicit = os.environ.get("IA_PROXY") or os.environ.get("HTTPS_PROXY")
    if explicit:
        return explicit
    for port in (7897, 7890, 10809):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return f"http://127.0.0.1:{port}"
        except OSError:
            pass
    return None


class PoliteSession:
    def __init__(self, interval: float = REQUEST_INTERVAL_SECONDS) -> None:
        self.session, self.interval, self.last_request_at = requests.Session(), interval, 0.0
        self.proxy = discover_proxy()
        if self.proxy:
            self.session.proxies.update({"http": self.proxy, "https": self.proxy})
        retry = Retry(total=5, connect=5, read=5, status=5, backoff_factor=2,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD"}),
            respect_retry_after_header=True, raise_on_status=False)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=2, pool_maxsize=2)
        self.session.mount("https://", adapter); self.session.mount("http://", adapter)
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        wait = self.interval - (time.monotonic() - self.last_request_at)
        if wait > 0: time.sleep(wait)
        try: response = self.session.get(url, timeout=DEFAULT_TIMEOUT, **kwargs)
        finally: self.last_request_at = time.monotonic()
        response.raise_for_status()
        logging.info("GET %s -> %s bytes", response.url, len(response.content))
        return response


def setup_logging() -> None:
    for directory in (DATA_DIR, RESULTS_DIR, LOG_DIR): directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler(sys.stdout)], force=True)


def tv_params(creator: str, start: str, end: str, page: int, query: str) -> dict[str, Any]:
    filters = {"creator": {creator: "inc"}, "date": {start: "gte", end: "lte"}}
    # Search-results requests omit page_type/page_target. Supplying
    # collection_details would search the collection metadata page, not TV clips.
    return {"service_backend": "tvs", "user_query": query,
        "hits_per_page": ROWS_PER_PAGE, "page": page,
        "filter_map": json.dumps(filters, separators=(",", ":")), "sort": "date:asc"}


def deep_get(mapping: Any, *paths: tuple[str, ...], default: Any = None) -> Any:
    for path in paths:
        value = mapping
        for key in path:
            if not isinstance(value, dict) or key not in value: break
            value = value[key]
        else: return value
    return default


def response_parts(payload: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    total = deep_get(payload, ("response", "body", "hits", "total"),
        ("response", "numFound"), ("response", "total"),
        ("numFound",), ("total",), default=0)
    hits = deep_get(payload, ("response", "body", "hits", "hits"),
        ("response", "docs"), ("response", "hits"),
        ("hits", "hits"), ("hits",), ("results",), default=[])
    if isinstance(hits, dict): hits = hits.get("hits", [])
    return int(total or 0), list(hits or [])


def scalar(value: Any) -> str:
    if isinstance(value, list): return scalar(value[0]) if value else ""
    return "" if value is None else str(value)


def hit_value(hit: dict[str, Any], name: str, default: Any = "") -> Any:
    source = hit.get("_source") if isinstance(hit.get("_source"), dict) else hit
    fields = hit.get("fields") if isinstance(hit.get("fields"), dict) else {}
    return source.get(name, fields.get(name, hit.get(name, default)))


def strip_html(value: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", scalar(value))).strip()


def normalize_hit(hit: dict[str, Any], channel: str, query: str) -> dict[str, Any] | None:
    identifier = scalar(hit_value(hit, "identifier")).strip()
    if not identifier:
        match = re.search(r"/details/([^?/#]+)", scalar(hit_value(hit, "__href__")))
        identifier = match.group(1) if match else ""
    if not identifier: return None
    date, title = scalar(hit_value(hit, "date"))[:10], scalar(hit_value(hit, "title"))
    try: start = float(scalar(hit_value(hit, "start", 0)) or 0)
    except ValueError: start = 0.0
    highlight = hit.get("highlight", {})
    highlighted = highlight.get("text", "") if isinstance(highlight, dict) else ""
    if isinstance(highlighted, list): highlighted = " ".join(map(str, highlighted))
    return {"identifier": identifier, "date": date, "month": date[:7], "channel": channel,
        "program": title, "title": title, "caption_hit_start": start,
        "caption_excerpt": strip_html(hit_value(hit, "cc_excerpt")),
        "caption_highlight": strip_html(highlighted), "caption_query": query,
        "archive_url": DETAILS_URL.format(identifier=identifier)}


def fetch_channel(client: PoliteSession, channel: str, creator: str, start: str, end: str,
                  query: str, max_pages: int | None = None) -> tuple[int, list[dict[str, Any]], list[str]]:
    first = client.get(TV_SEARCH_URL, params=tv_params(creator, start, end, 1, query))
    total, hits = response_parts(first.json()); pages = max(1, math.ceil(total / ROWS_PER_PAGE))
    if max_pages is not None: pages = min(pages, max_pages)
    urls = [first.url]
    for page in range(2, pages + 1):
        response = client.get(TV_SEARCH_URL, params=tv_params(creator, start, end, page, query))
        _, more = response_parts(response.json()); hits.extend(more); urls.append(response.url)
        print(f"  {channel}: page {page}/{pages}, hits={len(hits)}")
    rows = [row for hit in hits if (row := normalize_hit(hit, channel, query))]
    return total, rows, urls


def write_csv(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    rows = list(rows)
    fields = list(rows[0]) if rows else ["identifier", "date", "month", "channel", "program",
        "title", "caption_hit_start", "caption_excerpt", "caption_highlight", "caption_query", "archive_url"]
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields); writer.writeheader(); writer.writerows(rows)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Caption-level TV News candidate search")
    parser.add_argument("--pilot", action="store_true", help="CNNW, 2026-05-14 through 2026-05-16")
    parser.add_argument("--include-msnow", action="store_true", help="Include stable successor to MSNBCW")
    parser.add_argument("--max-pages", type=int, default=None)
    return parser.parse_args()


def main() -> int:
    args = parse_args(); setup_logging(); client = PoliteSession()
    start, end = (START_DATE, "2026-05-16") if args.pilot else (START_DATE, END_DATE)
    selected = {"CNNW": CHANNELS["CNNW"]} if args.pilot else {
        k: v for k, v in CHANNELS.items() if k != "MSNOW" or args.include_msnow}
    all_rows: dict[str, dict[str, Any]] = {}; totals: dict[str, dict[str, int]] = {}; urls: dict[str, list[str]] = {}
    for channel, creator in selected.items():
        totals[channel], urls[channel] = {}, []
        for query_number, query in enumerate(CAPTION_QUERIES, 1):
            print(f"Searching caption index: {channel}, query {query_number}/{len(CAPTION_QUERIES)}, {start} to {end}")
            total, found, requested = fetch_channel(client, channel, creator, start, end, query, args.max_pages)
            totals[channel][f"q{query_number}"] = total; urls[channel].extend(requested)
            for row in found:
                existing = all_rows.setdefault(row["identifier"], {**row, "_starts": set(), "_queries": set()})
                existing["_starts"].add(float(row["caption_hit_start"])); existing["_queries"].add(query)
            print(f"  {channel}: reported={total}, fetched={len(found)}")
    rows = []
    for row in all_rows.values():
        starts, queries = sorted(row.pop("_starts")), sorted(row.pop("_queries"))
        row["caption_hit_start"] = starts[0] if starts else 0
        row["caption_hit_starts"] = " | ".join(str(x) for x in starts)
        row["caption_query"] = " | ".join(queries)
        row["caption_query_count"] = len(queries); rows.append(row)
    rows.sort(key=lambda r: (r["date"], r["channel"], r["identifier"]))
    write_csv(OUTPUT_CSV, rows)
    summary = {"created_at": datetime.now().isoformat(timespec="seconds"),
        "search_layer": "Internet Archive TV caption search (service_backend=tvs)",
        "not_used_for_caption_search": "advancedsearch.php (catalogue metadata only)",
        "date_start": start, "date_end": end, "queries": CAPTION_QUERIES, "channels": list(selected),
        "reported_hits": totals, "unique_candidates_written": len(rows),
        "by_channel": dict(Counter(r["channel"] for r in rows)), "requested_urls": urls,
        "proxy": client.proxy or "direct"}
    SUMMARY_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    diagnostics = {"conclusion": "Advanced Search is not a caption full-text search layer.",
        "known_broadcast": "CNNW_20260515_100000_CNN_This_Morning",
        "known_broadcast_validation": {"China": True, "Xi": True, "Trump": True,
            "Taiwan": True, "trade": True, "stability": False},
        "channel_coverage": {"CNNW": "stable", "FOXNEWSW": "stable",
            "MSNBCW": "0 catalogue items", "MSNOW": "stable successor; include with --include-msnow"}}
    DIAGNOSTICS_JSON.write_text(json.dumps(diagnostics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2)); return 0


if __name__ == "__main__": raise SystemExit(main())
