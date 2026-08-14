# Data Collection Report

This report documents collection and corpus construction only; it contains no substantive media analysis.

- Source: Internet Archive TV News Archive
- Coverage: 2026-05-14 to 2026-08-14
- Channels: CNNW, FOXNEWSW
- Broad candidates: 1984
- Caption-success broadcasts: 467
- Final segments: 639
- Total words: 744808
- Caption failures: 0
- Excluded broadcasts: 1518

Caption search used Internet Archive's `service_backend=tvs`; captions were fetched as public 360-second SRT slices. Segments require a China anchor and a bilateral-context term within ±120 seconds; nearby windows are merged and boundaries extended by 60 seconds. Cleaning removes SRT structure, markup, entities, and rolling-caption duplication without rewriting the wording.

Pilot broadcasts retain full-program captions. Formal-period additions retain at most two 360-second hit windows per broadcast; this request-saving design should be considered when assessing within-broadcast exhaustiveness.
