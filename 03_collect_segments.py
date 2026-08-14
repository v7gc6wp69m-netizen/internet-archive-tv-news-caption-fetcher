"""Resumable caption download, local filtering, and segment construction."""
from __future__ import annotations

import argparse, csv, hashlib, json, logging, re, statistics, sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from importlib import import_module

stage1 = import_module("01_test_archive_access")
Cue = stage1.Cue
PoliteSession = stage1.PoliteSession
get_metadata, choose_caption_file = stage1.get_metadata, stage1.choose_caption_file
runtime_seconds, parse_srt = stage1.runtime_seconds, stage1.parse_srt
render_srt, clean_cues = stage1.render_srt, stage1.clean_cues
DOWNLOAD_URL, DETAILS_URL = stage1.DOWNLOAD_URL, stage1.DETAILS_URL

ROOT, DATA = Path(__file__).resolve().parent, Path(__file__).resolve().parent / "data"
RAW_DIR, CLEAN_DIR, METADATA_DIR = DATA / "raw", DATA / "clean", DATA / "metadata"
SEGMENT_CACHE_DIR, WINDOW_DIR = DATA / "segments", DATA / "hit_windows"
CHECKPOINT = DATA / "collection_checkpoint.json"
CANDIDATES = DATA / "candidate_broadcasts.csv"
FINAL_SEGMENTS = DATA / "final_segments.csv"
MANIFEST = DATA / "broadcast_manifest.csv"
EXCLUDED = DATA / "excluded_broadcasts.csv"
REPORT_JSON, REPORT_MD = DATA / "collection_report.json", ROOT / "DATA_COLLECTION_REPORT.md"
LOG_FILE = ROOT / "logs" / "03_collect_segments.log"

# User-adjustable, research-transparent segmentation parameters.
COOCCURRENCE_SECONDS = 120
MERGE_GAP_SECONDS = 30
BOUNDARY_EXTENSION_SECONDS = 60
SCREEN_WINDOW_SECONDS = 360
CAPTION_CHUNK_SECONDS = 360
REQUEST_INTERVAL_SECONDS = 0.10

CHINA_TERMS = ["China", "Chinese", "Beijing", "Xi", "Jinping"]
RELATION_TERMS = ["Trump", "United States", "U.S.", "US", "Washington", "U.S.-China",
    "US-China", "relationship", "relations", "bilateral", "trade", "tariff", "tariffs",
    "deal", "negotiation", "talks", "Taiwan", "stability", "stable", "stabilize", "peace",
    "conflict", "war", "escalation", "deterrence", "concession", "competition"]


def term_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(term).replace(r"\ ", r"\s+")
    if term in {"U.S.", "US"}: escaped = r"U\.?\s*S\.?(?![A-Za-z])"
    elif term in {"U.S.-China", "US-China"}: escaped = r"U\.?\s*S\.?[-–—\s]+China"
    return re.compile(r"(?<![A-Za-z])" + escaped + r"(?![A-Za-z])", re.I)


CHINA_PATTERNS = {term: term_pattern(term) for term in CHINA_TERMS}
RELATION_PATTERNS = {term: term_pattern(term) for term in RELATION_TERMS}
CORE_BILATERAL_TERMS = ["U.S.-China", "US-China", "relationship", "relations", "bilateral",
    "trade", "tariff", "tariffs", "Taiwan", "stability", "stable", "stabilize",
    "deterrence", "concession", "competition"]
CORE_BILATERAL_PATTERNS = {term: RELATION_PATTERNS[term] for term in CORE_BILATERAL_TERMS}
DIRECT_BILATERAL_PATTERNS = {term: RELATION_PATTERNS[term] for term in ("U.S.-China", "US-China")}
RELATIONAL_PATTERNS = {term: RELATION_PATTERNS[term] for term in ("relationship", "relations", "bilateral")}
POLICY_PATTERNS = {term: RELATION_PATTERNS[term] for term in ("trade", "tariff", "tariffs", "Taiwan",
    "stability", "stable", "stabilize", "deterrence", "concession", "competition")}
LEADERSHIP_PATTERNS = {term: CHINA_PATTERNS[term] for term in ("Xi", "Jinping")}
US_ACTOR_PATTERNS = {term: RELATION_PATTERNS[term] for term in ("Trump", "United States", "U.S.", "US", "Washington")}


def setup() -> None:
    for path in (RAW_DIR, CLEAN_DIR, METADATA_DIR, SEGMENT_CACHE_DIR, WINDOW_DIR, LOG_FILE.parent):
        path.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler(sys.stdout)], force=True)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists(): return default
    try: return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError): return default


def save_json(path: Path, payload: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def read_candidates() -> list[dict[str, str]]:
    with CANDIDATES.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def dedupe_cues(cues: list[Cue]) -> list[Cue]:
    seen, output = set(), []
    for cue in sorted(cues, key=lambda c: (c.start_ms, c.end_ms, c.text)):
        key = (cue.start_ms, cue.end_ms, cue.text.casefold())
        if key not in seen: seen.add(key); output.append(cue)
    return output


def caption_url(identifier: str, filename: str) -> str:
    return DOWNLOAD_URL.format(identifier=quote(identifier, safe=""), filename=quote(filename, safe=""))


def fetch_slice(client: PoliteSession, identifier: str, filename: str, start: int, end: int) -> tuple[list[Cue], str]:
    response = client.get(caption_url(identifier, filename), params={"t": f"{start}/{end}"})
    body = response.text.lstrip("\ufeff")
    if "<html" in body[:500].casefold(): raise RuntimeError("caption endpoint returned HTML")
    return parse_srt(body, offset_seconds=start), body


def fetch_full(client: PoliteSession, identifier: str, filename: str, duration: int) -> list[Cue]:
    cues: list[Cue] = []
    for start in range(0, max(duration, 1), CAPTION_CHUNK_SECONDS):
        end = min(start + CAPTION_CHUNK_SECONDS, duration)
        part, _ = fetch_slice(client, identifier, filename, start, end)
        cues.extend(part)
        logging.info("%s caption %s/%s: %s cues", identifier, start, end, len(part))
    cues = dedupe_cues(cues)
    if not cues: raise RuntimeError("caption unavailable or empty")
    return cues


def hit_starts(candidate: dict[str, str]) -> list[int]:
    raw = candidate.get("caption_hit_starts") or candidate.get("caption_hit_start") or "0"
    starts = sorted({max(0, int(float(value.strip()))) for value in raw.split("|") if value.strip()})
    clustered: list[int] = []
    for value in starts:
        if not clustered or value - clustered[-1] > SCREEN_WINDOW_SECONDS // 2:
            clustered.append(value)
    if len(clustered) > 2:
        clustered = [clustered[0], clustered[-1]]
    return clustered or [0]


def cue_midpoint(cue: Cue) -> float: return (cue.start_ms + cue.end_ms) / 2000


def terms_found(text: str, patterns: dict[str, re.Pattern[str]]) -> list[str]:
    return [term for term, pattern in patterns.items() if pattern.search(text)]


def term_occurrence_count(text: str, patterns: dict[str, re.Pattern[str]]) -> int:
    return sum(len(pattern.findall(text)) for pattern in patterns.values())


def qualifying_windows(cues: list[Cue], duration: int) -> tuple[list[tuple[float, float]], str]:
    anchors = [(cue_midpoint(c), c) for c in cues if terms_found(c.text, CHINA_PATTERNS)]
    relations = [(cue_midpoint(c), c) for c in cues if terms_found(c.text, RELATION_PATTERNS)]
    if not anchors: return [], "no China anchor"
    if not relations: return [], "no bilateral-context term"
    qualifying = []
    for time, _ in anchors:
        nearby = [c for c in cues if abs(cue_midpoint(c) - time) <= COOCCURRENCE_SECONDS]
        nearby_text = " ".join(c.text for c in nearby)
        # A single incidental mention (for example, an executive merely being
        # "in China") caused false positives in the pilot. Requiring two anchor
        # occurrences remains lexical and reproducible while improving precision.
        close_text = " ".join(c.text for c in cues if abs(cue_midpoint(c) - time) <= 60)
        tight_text = " ".join(c.text for c in cues if abs(cue_midpoint(c) - time) <= 20)
        explicit_bilateral = bool(terms_found(nearby_text, DIRECT_BILATERAL_PATTERNS))
        leader_interaction = (bool(terms_found(nearby_text, LEADERSHIP_PATTERNS)) and
                              bool(terms_found(nearby_text, US_ACTOR_PATTERNS)))
        policy_interaction = (bool(terms_found(close_text, POLICY_PATTERNS)) and
                              bool(terms_found(nearby_text, US_ACTOR_PATTERNS)))
        relational_interaction = (bool(terms_found(tight_text, RELATIONAL_PATTERNS)) and
                                  bool(terms_found(nearby_text, US_ACTOR_PATTERNS)))
        if (term_occurrence_count(nearby_text, CHINA_PATTERNS) >= 2 and
                (explicit_bilateral or leader_interaction or policy_interaction or relational_interaction) and
                any(abs(time - other) <= COOCCURRENCE_SECONDS for other, _ in relations)):
            qualifying.append(time)
    if not qualifying: return [], "terms not within cooccurrence window"
    windows = [(max(0, t - COOCCURRENCE_SECONDS), min(duration, t + COOCCURRENCE_SECONDS)) for t in qualifying]
    merged: list[list[float]] = []
    for start, end in sorted(windows):
        if merged and start - merged[-1][1] <= MERGE_GAP_SECONDS: merged[-1][1] = max(merged[-1][1], end)
        else: merged.append([start, end])
    return [(max(0, s - BOUNDARY_EXTENSION_SECONDS), min(duration, e + BOUNDARY_EXTENSION_SECONDS))
            for s, e in merged], "included"


def make_segments(candidate: dict[str, str], metadata: dict[str, Any], filename: str,
                  cues: list[Cue], duration: int) -> tuple[list[dict[str, Any]], str]:
    windows, reason = qualifying_windows(cues, duration)
    rows: list[dict[str, Any]] = []
    for index, (start, end) in enumerate(windows, 1):
        selected = [c for c in cues if c.end_ms / 1000 >= start and c.start_ms / 1000 <= end]
        text = clean_cues(selected).strip()
        china, relation = terms_found(text, CHINA_PATTERNS), terms_found(text, RELATION_PATTERNS)
        if not text or not china or not relation: continue
        sid = f"{candidate['identifier']}__{int(start):05d}_{int(end):05d}"
        rows.append({"segment_id": sid, "broadcast_id": candidate["identifier"],
            "date": candidate.get("date", ""), "channel": candidate.get("channel", ""),
            "program": candidate.get("program", ""), "broadcast_start": metadata.get("date", ""),
            "segment_start": round(start, 3), "segment_end": round(end, 3),
            "duration_seconds": round(end - start, 3), "matched_china_terms": " | ".join(china),
            "matched_relation_terms": " | ".join(relation),
            "matched_terms_all": " | ".join(china + relation), "segment_text": text,
            "word_count": len(text.split()), "archive_url": candidate.get("archive_url") or DETAILS_URL.format(identifier=candidate["identifier"]),
            "caption_source": caption_url(candidate["identifier"], filename)})
    return rows, reason if rows else "insufficient caption"


def process_one(client: PoliteSession, candidate: dict[str, str], checkpoint: dict[str, Any],
                force_rebuild: bool = False) -> None:
    identifier = candidate["identifier"]; state = checkpoint.setdefault("broadcasts", {}).setdefault(identifier, {})
    cache = SEGMENT_CACHE_DIR / f"{identifier}.json"
    if not force_rebuild:
        if state.get("status") == "complete" and cache.exists(): return
        if state.get("status") == "excluded": return
    try:
        raw_path, clean_path, metadata_path = RAW_DIR/f"{identifier}.srt", CLEAN_DIR/f"{identifier}.txt", METADATA_DIR/f"{identifier}.json"
        if force_rebuild and raw_path.exists() and metadata_path.exists():
            record = load_json(metadata_path, {}); metadata = record["metadata"]
            filename = state.get("caption_file") or choose_caption_file(metadata, record.get("files", []))
            cues = parse_srt(raw_path.read_text(encoding="utf-8")); duration = runtime_seconds(metadata.get("runtime"))
            segments, reason = make_segments(candidate, metadata, filename, cues, duration)
            save_json(cache, segments)
            state.update({"status": "complete" if segments else "excluded", "reason": reason,
                "segment_count": len(segments), "error": ""})
            return
        record: dict[str, Any] | None = None
        metadata: dict[str, Any] = {}
        filename, duration = f"{identifier}.cc5.srt", 3660
        screen_cues: list[Cue] = []
        try:
            for hit in hit_starts(candidate):
                screen_start = max(0, hit - SCREEN_WINDOW_SECONDS // 2)
                screen_end = min(duration, screen_start + SCREEN_WINDOW_SECONDS)
                part, _ = fetch_slice(client, identifier, filename, screen_start, screen_end)
                screen_cues.extend(part)
                (WINDOW_DIR / f"{identifier}_{screen_start}_{screen_end}.srt").write_text(render_srt(part), encoding="utf-8")
        except Exception:
            record = get_metadata(client, identifier); metadata = record["metadata"]
            filename = choose_caption_file(metadata, record.get("files", [])); duration = runtime_seconds(metadata.get("runtime"))
            screen_cues = []
            for hit in hit_starts(candidate):
                screen_start = max(0, hit - SCREEN_WINDOW_SECONDS // 2)
                screen_end = min(duration, screen_start + SCREEN_WINDOW_SECONDS)
                part, _ = fetch_slice(client, identifier, filename, screen_start, screen_end)
                screen_cues.extend(part)
        screen_cues = dedupe_cues(screen_cues)
        windows, reason = qualifying_windows(screen_cues, duration)
        if not windows:
            state.update({"status": "excluded", "reason": reason, "caption_file": filename,
                "caption_status": "screened", "download_status": "not downloaded after local screen", "error": ""})
            return
        if record is None:
            record = get_metadata(client, identifier); metadata = record["metadata"]
            duration = runtime_seconds(metadata.get("runtime"))
        if raw_path.exists():
            cues = parse_srt(raw_path.read_text(encoding="utf-8")); caption_status = state.get("caption_status", "full")
        else:
            # Each caption hit is centered in a 360-second slice, exactly
            # covering ±120 seconds plus the configured 60-second boundaries.
            cues = screen_cues; caption_status = "partial_hit_windows"
            raw_path.write_text(render_srt(cues), encoding="utf-8")
        clean = clean_cues(cues); clean_path.write_text(clean, encoding="utf-8")
        metadata_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        segments, reason = make_segments(candidate, metadata, filename, cues, duration)
        save_json(cache, segments)
        state.update({"status": "complete" if segments else "excluded", "reason": reason,
            "caption_file": filename, "caption_status": caption_status, "caption_word_count": len(clean.split()),
            "segment_count": len(segments), "download_status": "success", "error": ""})
    except Exception as exc:
        logging.exception("Failed %s", identifier)
        state.update({"status": "error", "reason": "technical failure", "download_status": "failed",
            "caption_status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    finally:
        state["updated_at"] = datetime.now().isoformat(timespec="seconds"); save_json(CHECKPOINT, checkpoint)


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore"); writer.writeheader(); writer.writerows(rows)


def aggregate(candidates: list[dict[str, str]], checkpoint: dict[str, Any]) -> dict[str, Any]:
    segments: list[dict[str, Any]] = []
    candidate_ids = {candidate["identifier"] for candidate in candidates}
    for identifier in candidate_ids:
        path = SEGMENT_CACHE_DIR / f"{identifier}.json"
        if path.exists(): segments.extend(load_json(path, []))
    unique, duplicate_count = {}, 0
    for row in segments:
        digest = hashlib.sha256(re.sub(r"\s+", " ", row["segment_text"].casefold()).encode()).hexdigest()
        if digest in unique: duplicate_count += 1
        else: unique[digest] = row
    segments = sorted(unique.values(), key=lambda r: (r["date"], r["channel"], r["segment_id"]))
    segment_fields = ["segment_id", "broadcast_id", "date", "channel", "program", "broadcast_start",
        "segment_start", "segment_end", "duration_seconds", "matched_china_terms", "matched_relation_terms",
        "matched_terms_all", "segment_text", "word_count", "archive_url", "caption_source"]
    write_csv(FINAL_SEGMENTS, segments, segment_fields)
    states = checkpoint.get("broadcasts", {}); manifest, excluded = [], []
    for c in candidates:
        s = states.get(c["identifier"], {})
        manifest.append({**c, "caption_file": s.get("caption_file", ""), "caption_status": s.get("caption_status", "not processed"),
            "caption_word_count": s.get("caption_word_count", 0), "segment_count": s.get("segment_count", 0),
            "download_status": s.get("download_status", "not processed"),
            "error": s.get("error", "") if s.get("status") == "error" else ""})
        if s.get("status") in {"excluded", "error"}: excluded.append({"identifier": c["identifier"], "exclusion_reason": s.get("reason", "")})
    manifest_fields = ["identifier", "date", "channel", "program", "title", "archive_url", "caption_file",
        "caption_status", "caption_word_count", "segment_count", "download_status", "error"]
    write_csv(MANIFEST, manifest, manifest_fields); write_csv(EXCLUDED, excluded, ["identifier", "exclusion_reason"])
    words = [int(r["word_count"]) for r in segments]
    candidate_states = [states.get(identifier, {}) for identifier in candidate_ids]
    failures = sum(s.get("status") == "error" for s in candidate_states)
    report = {"created_at": datetime.now().isoformat(timespec="seconds"), "data_source": "Internet Archive TV News Archive",
        "date_start": min((c.get("date", "") for c in candidates), default=""),
        "date_end": max((c.get("date", "") for c in candidates), default=""),
        "channels": sorted({c.get("channel", "") for c in candidates}), "broad_candidates": len(candidates),
        "caption_success_broadcasts": sum(s.get("download_status") == "success" for s in candidate_states),
        "segment_count": len(segments), "segments_by_channel": dict(Counter(r["channel"] for r in segments)),
        "segments_by_month": dict(Counter(r["date"][:7] for r in segments)), "total_words": sum(words),
        "mean_words": statistics.mean(words) if words else 0, "median_words": statistics.median(words) if words else 0,
        "shortest_words": min(words, default=0), "longest_words": max(words, default=0), "empty_texts": sum(not r["segment_text"].strip() for r in segments),
        "duplicate_segments_removed": duplicate_count, "caption_failures": failures, "excluded_broadcasts": len(excluded),
        "exclusion_reasons": dict(Counter(r["exclusion_reason"] for r in excluded)),
        "html_error_pages": sum("<html" in r["segment_text"].casefold() for r in segments),
        "segments_without_china_anchor": sum(not r["matched_china_terms"] for r in segments),
        "segments_without_relation_term": sum(not r["matched_relation_terms"] for r in segments),
        "encoding_replacement_character_segments": sum("\ufffd" in r["segment_text"] for r in segments),
        "raw_srt_files": len(list(RAW_DIR.glob("*.srt"))),
        "clean_transcript_files": len(list(CLEAN_DIR.glob("*.txt"))),
        "metadata_files": len(list(METADATA_DIR.glob("*.json"))),
        "caption_status_counts": dict(Counter(s.get("caption_status", "") for s in candidate_states)),
        "rules": {"cooccurrence_seconds": COOCCURRENCE_SECONDS, "merge_gap_seconds": MERGE_GAP_SECONDS,
            "boundary_extension_seconds": BOUNDARY_EXTENSION_SECONDS, "caption_chunk_seconds": CAPTION_CHUNK_SECONDS},
        "files": [str(p.relative_to(ROOT)) for p in (FINAL_SEGMENTS, MANIFEST, EXCLUDED, CHECKPOINT)]}
    save_json(REPORT_JSON, report)
    REPORT_MD.write_text("# Data Collection Report\n\n" +
        "This report documents collection and corpus construction only; it contains no substantive media analysis.\n\n" +
        f"- Source: Internet Archive TV News Archive\n- Coverage: {report['date_start']} to {report['date_end']}\n" +
        f"- Channels: {', '.join(report['channels'])}\n- Broad candidates: {report['broad_candidates']}\n" +
        f"- Caption-success broadcasts: {report['caption_success_broadcasts']}\n- Final segments: {report['segment_count']}\n" +
        f"- Total words: {report['total_words']}\n- Caption failures: {report['caption_failures']}\n" +
        f"- Excluded broadcasts: {report['excluded_broadcasts']}\n\n" +
        "Caption search used Internet Archive's `service_backend=tvs`; captions were fetched as public 360-second SRT slices. " +
        "Segments require a China anchor and a bilateral-context term within ±120 seconds; nearby windows are merged and boundaries extended by 60 seconds. " +
        "Cleaning removes SRT structure, markup, entities, and rolling-caption duplication without rewriting the wording.\n\n" +
        "Pilot broadcasts retain full-program captions. Formal-period additions retain at most two 360-second hit windows per broadcast; " +
        "this request-saving design should be considered when assessing within-broadcast exhaustiveness.\n",
        encoding="utf-8")
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect and segment TV captions")
    parser.add_argument("--pilot", action="store_true", help="Only CNNW 2026-05-14 through 2026-05-16 candidates")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--rebuild", action="store_true", help="Rebuild segments from cached raw captions without downloading")
    return parser.parse_args()


def main() -> int:
    args = parse_args(); setup(); candidates = read_candidates()
    if args.pilot: candidates = [c for c in candidates if c.get("channel") == "CNNW" and "2026-05-14" <= c.get("date", "") <= "2026-05-16"]
    if args.limit: candidates = candidates[:args.limit]
    checkpoint = load_json(CHECKPOINT, {"version": 1, "broadcasts": {}}); client = PoliteSession(interval=REQUEST_INTERVAL_SECONDS)
    for number, candidate in enumerate(candidates, 1):
        print(f"[{number}/{len(candidates)}] {candidate['identifier']}"); process_one(client, candidate, checkpoint, args.rebuild)
    report = aggregate(candidates, checkpoint); print(json.dumps(report, ensure_ascii=False, indent=2)); return 0


if __name__ == "__main__": raise SystemExit(main())
