"""Minimal, reproducible Internet Archive TV News caption access test.

Scope is intentionally fixed to CNNW + 2026-05-15 + China.  This file does
not start the later three-month collection job.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
RAW_DIR = DATA / "raw"
CLEAN_DIR = DATA / "clean"
METADATA_DIR = DATA / "metadata"
RESULTS_DIR = DATA / "test_results"
LOG_DIR = ROOT / "logs"

SEARCH_URL = "https://archive.org/advancedsearch.php"
METADATA_URL = "https://archive.org/metadata/{identifier}"
DOWNLOAD_URL = "https://archive.org/download/{identifier}/{filename}"
DETAILS_URL = "https://archive.org/details/{identifier}"

TEST_DATE = "2026-05-15"
TEST_CHANNEL = "CNNW"
TEST_QUERY = "China"
REQUEST_INTERVAL_SECONDS = 1.0
CAPTION_WINDOW_SECONDS = 60
DEFAULT_TIMEOUT = (10, 30)
USER_AGENT = "constructive-stability-tv-research/1.0 (academic caption test)"

TIMESTAMP_RE = re.compile(
    r"(?P<start>\d{1,2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*"
    r"(?P<end>\d{1,2}:\d{2}:\d{2}[,.]\d{3})"
)
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")


@dataclass
class Cue:
    start_ms: int
    end_ms: int
    text: str


class PoliteSession:
    """One pooled HTTP session with bounded retry and request pacing."""

    def __init__(self, interval: float = REQUEST_INTERVAL_SECONDS) -> None:
        self.session = requests.Session()
        self.interval = interval
        self.last_request_at = 0.0
        self.proxy = discover_proxy()
        if self.proxy:
            self.session.proxies.update({"http": self.proxy, "https": self.proxy})

        retry = Retry(
            total=2,
            connect=2,
            read=2,
            status=2,
            backoff_factor=1.0,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD"}),
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=2, pool_maxsize=2)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        wait = self.interval - (time.monotonic() - self.last_request_at)
        if wait > 0:
            time.sleep(wait)
        logging.info("GET %s", url)
        try:
            response = self.session.get(url, timeout=DEFAULT_TIMEOUT, **kwargs)
        except requests.RequestException as exc:
            logging.error("Network failure: url=%s error=%r", url, exc)
            raise RuntimeError(f"Network failure for {url}: {exc}") from exc
        finally:
            self.last_request_at = time.monotonic()

        if response.status_code >= 400:
            logging.error(
                "HTTP failure: status=%s url=%s body=%r",
                response.status_code,
                response.url,
                response.text[:500],
            )
            raise RuntimeError(
                f"HTTP {response.status_code} for {response.url}: "
                f"{response.text[:500]!r}"
            )
        logging.info(
            "HTTP %s bytes=%s final_url=%s",
            response.status_code,
            len(response.content),
            response.url,
        )
        return response


def discover_proxy() -> str | None:
    """Use explicit settings first, then a locally listening HTTP proxy."""

    explicit = os.environ.get("IA_PROXY") or os.environ.get("HTTPS_PROXY")
    if explicit:
        logging.info("Using proxy from environment: %s", explicit)
        return explicit

    for port in (7897, 7890, 10809):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                proxy = f"http://127.0.0.1:{port}"
                logging.info("Using detected local proxy: %s", proxy)
                return proxy
        except OSError:
            continue
    logging.info("No local proxy detected; using direct connection")
    return None


def setup() -> None:
    for path in (RAW_DIR, CLEAN_DIR, METADATA_DIR, RESULTS_DIR, LOG_DIR):
        path.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.FileHandler(LOG_DIR / "01_test_archive_access.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )


def search_broadcasts(client: PoliteSession) -> tuple[int, list[dict[str, Any]], str]:
    query = (
        f"collection:TV-{TEST_CHANNEL} AND "
        f"date:[{TEST_DATE}T00:00:00Z TO {TEST_DATE}T23:59:59Z] AND {TEST_QUERY}"
    )
    params = [
        ("q", query),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("fl[]", "date"),
        ("fl[]", "collection"),
        ("fl[]", "description"),
        ("fl[]", "subject"),
        ("rows", "50"),
        ("page", "1"),
        ("output", "json"),
    ]
    response = client.get(SEARCH_URL, params=params)
    payload = response.json()
    result = payload["response"]
    return int(result["numFound"]), result["docs"], response.url


def get_metadata(client: PoliteSession, identifier: str) -> dict[str, Any]:
    response = client.get(METADATA_URL.format(identifier=quote(identifier, safe="")))
    payload = response.json()
    if not payload or "metadata" not in payload:
        raise RuntimeError(f"Metadata API returned no item record: {response.url}")
    return payload


def caption_candidates(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keywords = ("caption", "subtitle", "transcript", ".srt", ".vtt", ".ttml")
    return [
        item
        for item in files
        if any(key in f"{item.get('name', '')} {item.get('format', '')}".lower() for key in keywords)
    ]


def choose_caption_file(metadata: dict[str, Any], files: list[dict[str, Any]]) -> str:
    ccnum = str(metadata.get("ccnum", "cc5"))
    preferred_suffixes = (
        f".{ccnum}.srt",
        ".align.srt",
        ".srt",
        ".vtt",
    )
    names = [str(item.get("name", "")) for item in caption_candidates(files)]
    for suffix in preferred_suffixes:
        for name in names:
            if name.lower().endswith(suffix.lower()):
                return name
    raise RuntimeError(f"No SRT/VTT caption candidate found. Candidates: {names}")


def runtime_seconds(value: Any) -> int:
    parts = [int(float(part)) for part in str(value or "01:01:00").split(":")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0]


def timestamp_to_ms(value: str) -> int:
    hours, minutes, remainder = value.replace(",", ".").split(":")
    seconds, millis = remainder.split(".")
    return (((int(hours) * 60 + int(minutes)) * 60) + int(seconds)) * 1000 + int(millis)


def ms_to_timestamp(value: int) -> str:
    value = max(0, value)
    millis = value % 1000
    total_seconds = value // 1000
    seconds = total_seconds % 60
    total_minutes = total_seconds // 60
    minutes = total_minutes % 60
    hours = total_minutes // 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def parse_srt(text: str, offset_seconds: int = 0) -> list[Cue]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    cues: list[Cue] = []
    for block in re.split(r"\n\s*\n", normalized):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        timestamp_index = next((i for i, line in enumerate(lines) if TIMESTAMP_RE.search(line)), None)
        if timestamp_index is None:
            continue
        match = TIMESTAMP_RE.search(lines[timestamp_index])
        assert match is not None
        cue_text = " ".join(lines[timestamp_index + 1 :])
        cue_text = clean_markup(cue_text)
        if cue_text:
            offset_ms = offset_seconds * 1000
            cues.append(
                Cue(
                    timestamp_to_ms(match.group("start")) + offset_ms,
                    timestamp_to_ms(match.group("end")) + offset_ms,
                    cue_text,
                )
            )
    return cues


def clean_markup(text: str) -> str:
    text = html.unescape(TAG_RE.sub(" ", text))
    text = text.replace("♪", " ")
    return SPACE_RE.sub(" ", text).strip()


def render_srt(cues: list[Cue]) -> str:
    blocks = []
    for index, cue in enumerate(cues, 1):
        blocks.append(
            f"{index}\n{ms_to_timestamp(cue.start_ms)} --> {ms_to_timestamp(cue.end_ms)}\n{cue.text}"
        )
    return "\n\n".join(blocks) + "\n"


def token_overlap(left: list[str], right: list[str], maximum: int = 14) -> int:
    for size in range(min(maximum, len(left), len(right)), 1, -1):
        if left[-size:] == right[:size]:
            return size
    return 0


def clean_cues(cues: list[Cue]) -> str:
    """Conservative de-duplication for exact and rolling TV captions."""

    output: list[str] = []
    previous = ""
    for cue in cues:
        current = clean_markup(cue.text)
        if not current:
            continue
        if current.casefold() == previous.casefold():
            continue

        if previous and current.casefold().startswith(previous.casefold()):
            output[-1] = current
        elif previous and previous.casefold().startswith(current.casefold()):
            pass
        elif output:
            left = output[-1].split()
            right = current.split()
            overlap = token_overlap([x.casefold() for x in left], [x.casefold() for x in right])
            if overlap:
                tail = right[overlap:]
                if tail:
                    output[-1] = f"{output[-1]} {' '.join(tail)}"
            else:
                output.append(current)
        else:
            output.append(current)
        previous = current

    # Join cue fragments into readable speaker paragraphs.  A new ``>>``
    # marker is a conservative boundary; otherwise whitespace is safer than
    # inventing sentence punctuation that was not present in the captions.
    paragraphs: list[str] = []
    paragraph: list[str] = []
    for fragment in output:
        if fragment.startswith(">>") and paragraph:
            paragraphs.append(" ".join(paragraph))
            paragraph = []
        paragraph.append(fragment)
    if paragraph:
        paragraphs.append(" ".join(paragraph))

    cleaned = "\n\n".join(paragraphs)
    cleaned = re.sub(r"\bU\s+S\b", "U.S.", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned.strip() + "\n"


def fetch_caption_segments(
    client: PoliteSession,
    identifier: str,
    filename: str,
    duration: int,
) -> tuple[list[Cue], list[dict[str, Any]]]:
    base_url = DOWNLOAD_URL.format(
        identifier=quote(identifier, safe=""), filename=quote(filename, safe="")
    )
    cues: list[Cue] = []
    segment_report: list[dict[str, Any]] = []
    consecutive_empty = 0

    for start in range(0, duration + 1, CAPTION_WINDOW_SECONDS + 1):
        end = min(start + CAPTION_WINDOW_SECONDS, duration)
        response = client.get(base_url, params={"t": f"{start}/{end}"})
        body = response.text.lstrip("\ufeff")
        segment_cues = parse_srt(body, offset_seconds=start)
        segment_report.append(
            {
                "start": start,
                "end": end,
                "status": response.status_code,
                "url": response.url,
                "bytes": len(response.content),
                "cues": len(segment_cues),
            }
        )
        logging.info("Caption window %s/%s: %s cues", start, end, len(segment_cues))
        cues.extend(segment_cues)
        consecutive_empty = consecutive_empty + 1 if not body.strip() else 0
        if consecutive_empty >= 3 and start > duration - 240:
            logging.info("Stopping after three empty windows near declared runtime")
            break

    if not cues:
        raise RuntimeError(
            f"Caption endpoint returned no readable cues: {base_url}; "
            f"windows={segment_report}"
        )
    return cues, segment_report


def main() -> int:
    setup()
    client = PoliteSession()
    logging.info(
        "Starting fixed-scope test: date=%s channel=%s query=%s proxy=%s",
        TEST_DATE,
        TEST_CHANNEL,
        TEST_QUERY,
        client.proxy or "direct",
    )

    count, docs, search_url = search_broadcasts(client)
    print(f"\n搜索结果数量: {count}")
    print(f"搜索 URL: {search_url}\n")
    if not docs:
        raise RuntimeError("Search succeeded but returned no broadcasts")

    for index, item in enumerate(docs[:5], 1):
        identifier = item["identifier"]
        print(
            f"[{index}] identifier={identifier}\n"
            f"    title={item.get('title', '')}\n"
            f"    date={item.get('date', '')}\n"
            f"    channel={TEST_CHANNEL}\n"
            f"    archive_url={DETAILS_URL.format(identifier=identifier)}"
        )

    identifier = docs[0]["identifier"]
    record = get_metadata(client, identifier)
    metadata = record["metadata"]
    candidates = caption_candidates(record.get("files", []))
    print("\n第一个 broadcast 的字幕候选文件:")
    for item in candidates:
        print(
            f"  - {item.get('name')} | format={item.get('format')} | "
            f"size={item.get('size')} | private={item.get('private', 'false')}"
        )

    caption_file = choose_caption_file(metadata, record.get("files", []))
    duration = runtime_seconds(metadata.get("runtime"))
    cues, segment_report = fetch_caption_segments(
        client, identifier, caption_file, duration
    )
    raw_srt = render_srt(cues)
    clean_text = clean_cues(cues)

    raw_path = RAW_DIR / f"{identifier}.srt"
    clean_path = CLEAN_DIR / f"{identifier}.txt"
    metadata_path = METADATA_DIR / f"{identifier}.json"
    report_path = RESULTS_DIR / "01_test_result.json"
    raw_path.write_text(raw_srt, encoding="utf-8")
    clean_path.write_text(clean_text, encoding="utf-8")
    metadata_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    china_mentions = len(re.findall(r"\bchina\b", clean_text, flags=re.IGNORECASE))
    report = {
        "test_date": TEST_DATE,
        "channel": TEST_CHANNEL,
        "query": TEST_QUERY,
        "search_count": count,
        "search_url": search_url,
        "first_five": docs[:5],
        "selected_identifier": identifier,
        "archive_url": DETAILS_URL.format(identifier=identifier),
        "metadata_url": METADATA_URL.format(identifier=identifier),
        "caption_file": caption_file,
        "caption_access": "60-second SRT slices via ?t=start/end",
        "caption_windows": segment_report,
        "cue_count": len(cues),
        "clean_characters": len(clean_text),
        "clean_word_count": len(clean_text.split()),
        "china_mentions": china_mentions,
        "raw_path": str(raw_path.relative_to(ROOT)),
        "clean_path": str(clean_path.relative_to(ROOT)),
        "metadata_path": str(metadata_path.relative_to(ROOT)),
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n选中字幕: {caption_file}")
    print(f"字幕 cues: {len(cues)}")
    print(f"清洗后词数: {report['clean_word_count']}")
    print(f"China 完整词命中: {china_mentions}")
    print("\n清洗文本前 3000 字符:\n")
    print(clean_text[:3000])
    print(f"\nraw: {raw_path}")
    print(f"clean: {clean_path}")
    print(f"metadata: {metadata_path}")
    print(f"report: {report_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        logging.exception("Test failed: %s", exc)
        print(f"\n失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
