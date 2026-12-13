"""The Markdown summary of a run (`--md-output`), and the one-line reason for an AI skip that other outputs show too."""
from job_search_pipeline.evaluate import STRONG_FLOOR


def _cell(value):
    return str(value).replace("|", "/").replace("\n", " ")


def generate_markdown(result):
    top_matches = result.get("top_matches", [])[:25]
    manual_reviews = result.get("manual_reviews", [])[:10]

    lines = [
        "## Evaluated Job Matches",
        "",
        "| Company | Title | Location | Skills | Alignment Reason | Match % | Link |",
        "|---|---|---|---|---|---|---|"
    ]

    for r in top_matches:
        stack = r['stack'] if r['stack'] else 'None'
        lines.append(
            f"| {_cell(r['company'])} | {_cell(r['title'])} | {_cell(r['location'])} | {_cell(stack)} "
            f"| {_cell(r['reason'])} | {r['score']}% | [Apply]({r['url']}) |"
        )

    if manual_reviews:
        lines.extend([
            "",
            "### Manual Review Required (Failed Scrapes)",
            "",
            "| Company | Title | Location | Reason | Link |",
            "|---|---|---|---|---|"
        ])
        for r in manual_reviews:
            lines.append(
                f"| {_cell(r['company'])} | {_cell(r['title'])} | {_cell(r['location'])} | {_cell(r['reason'])} | [Apply]({r['url']}) |"
            )

    ai_skipped = result.get("ai_skipped", [])
    if ai_skipped:
        lines.extend([
            "",
            "### Filtered Out by AI Review",
            "",
            "| Company | Title | Score | Why skipped | Link |",
            "|---|---|---|---|---|"
        ])
        for r in ai_skipped:
            lines.append(
                f"| {_cell(r['company'])} | {_cell(r['title'])} | {r['score']}% | {_cell(skip_reason(r))} | [Apply]({r['url']}) |"
            )

    location_filtered = result.get("location_filtered", [])
    if location_filtered:
        lines.extend([
            "",
            "### Dropped Before AI Review (onsite / hybrid / location wording)",
            "",
            "| Company | Title | Keyword % | Phrase | Link |",
            "|---|---|---|---|---|"
        ])
        for r in location_filtered:
            phrase = r['phrase'].replace('|', '/')[:140]
            lines.append(f"| {_cell(r['company'])} | {_cell(r['title'])} | {r['score']}% | \"{phrase}\" | [Apply]({r['url']}) |")

    near_misses = result.get("title_near_misses", [])
    if near_misses:
        lines.extend([
            "",
            (f"<details><summary>Dropped by a Title Rule Despite a Keyword Score of {STRONG_FLOOR}%+ "
             f"({len(near_misses)})</summary>"),
            "",
            "| Company | Title | Keyword % | Rule | Link |",
            "|---|---|---|---|---|"
        ])
        for r in near_misses:
            lines.append(f"| {_cell(r['company'])} | {_cell(r['title'])} | {r['score']}% | {_cell(r['detail'])} "
                         f"| [Apply]({r['url']}) |")
        lines.extend(["", "</details>"])

    funnel =[*result.get("prefilter_drops", []), *result.get("dropped_by_rule", [])]
    if funnel:
        lines.extend([
            "",
            ("<details><summary>Dropped by Deterministic Rules "
             f"({sum(d['count'] for d in funnel)})</summary>"),
            "",
            "| Stage | Rule | Count | Example |",
            "|---|---|---|---|"
        ])
        for d in funnel:
            ex = (d.get("examples") or [None])[0]
            example = (f"[{_cell(ex['company'])} · {_cell(ex['title'])}]({ex['url']}): {_cell(ex['detail'])[:120]}"
                       if ex else "")
            lines.append(f"| {_cell(d.get('stage', ''))} | {_cell(d['label'])} | {d['count']} | {example} |")
        lines.extend(["", "</details>"])

    health = result.get("source_health")
    if health:
        lines.extend(["", "### Sources", "", health["line"]])
        lines.extend(f"- ⚠️ {w}" for w in health["warnings"])

    if result.get("ai_spend"):
        from job_search_pipeline.review import (
            spend_line,  # deferred: notion.py and obsidian.py need skip_reason, not the review stage
        )
        lines.extend(["", "### AI Review Spend", "", spend_line(result["ai_spend"])])

    return "\n".join(lines)


def skip_reason(job):
    """The AI's reason plus any blocker that capped the score."""
    reason = job.get('ai_reason', '')
    blockers = job.get('blockers') or []
    blockers = sorted(blockers, key=lambda b: not b.startswith('pay '))
    return f"{reason} [{'; '.join(blockers[:3])}]" if blockers else reason
