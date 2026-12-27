"""Stage 5 alternative to Notion: write each qualified match as a note in an Obsidian vault.

Each match becomes `<vault>/<folder>/<Company> - <Title>.md` with YAML frontmatter that Obsidian shows as
Properties (and that Dataview or Bases can query like the Notion database). Each run also rewrites one
run-summary note in the same folder. Nothing needs Obsidian to be running: the vault is a plain folder.
"""
import logging
import os
import re
from datetime import UTC, datetime

from job_search_pipeline.core import passed_over
from job_search_pipeline.core.blocklist import (
    applied_note,
    display_company,
    record_applied_companies,
    record_delivered,
    select_new_matches,
    tag_applied,
)
from job_search_pipeline.core.config import CFG, atomic_write_text
from job_search_pipeline.core.errors import OutputFailed
from job_search_pipeline.core.http import log_failure
from job_search_pipeline.outputs.markdown import skip_reason

log = logging.getLogger("job_search_pipeline.outputs.obsidian")

_OBSIDIAN_CFG = CFG["obsidian"]

OBSIDIAN_ENABLED = bool(_OBSIDIAN_CFG["enabled"])
VAULT_PATH = os.path.expanduser(os.environ.get("OBSIDIAN_VAULT") or _OBSIDIAN_CFG.get("vault_path") or "")
FOLDER = _OBSIDIAN_CFG["folder"]
SUMMARY_NOTE = _OBSIDIAN_CFG["summary_note"]
TAG = _OBSIDIAN_CFG["tag"]
MAX_NAME_LEN = 120

# Characters Obsidian (or Windows/macOS sync) does not allow in note names, plus link syntax
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|#^\[\]]+')


def notes_dir(vault_path: str) -> str:
    return os.path.join(vault_path, FOLDER) if FOLDER else vault_path


def note_name(job: dict) -> str:
    """'Company - Title', stripped of characters a note name cannot hold."""
    name = f"{display_company(job.get('company'))} - {job.get('title') or 'Unknown Role'}"
    name = re.sub(r"\s+", " ", _UNSAFE_NAME_RE.sub(" ", name)).strip(" .")
    return name[:MAX_NAME_LEN].rstrip(" .") or "Untitled Role"


def _yaml_str(value) -> str:
    """A double-quoted YAML scalar, safe for any text (colons, quotes, leading dashes, ...)."""
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")
    return f'"{text}"'


def build_note(job: dict) -> str:
    """Frontmatter mirroring the Notion database's properties, then the match reasoning as the body."""
    first_seen = job.get("first_seen")
    added = first_seen[:10] if first_seen else datetime.now(UTC).strftime("%Y-%m-%d")
    lines = [
        "---",
        f"company: {_yaml_str(display_company(job.get('company')))}",
        f"role: {_yaml_str(job.get('title') or 'Unknown Role')}",
        f"location: {_yaml_str(job.get('location') or 'Remote')}",
        f"match: {int(job.get('score', 0))}",
        f"link: {_yaml_str(job.get('url', ''))}",
        f"date_added: {added}",
    ]
    if job.get("posted"):
        lines.append(f"originally_posted: {job['posted'][:10]}")
    if job.get("third_party"):
        lines.append("third_party: true")
    lines += ["status: Prospect", "applied: false", "not_a_match: false", 'mismatch_reason: ""', "tags:", f"  - {TAG}", "---", ""]
    why = " ".join(filter(None, [applied_note(job), job.get("reason") or "Matches target criteria"]))
    lines += ["## Why It Matches", "", why, ""]
    if job.get("direct_link_note"):
        lines += [job["direct_link_note"], ""]
    if job.get("also_open"):
        lines += ["## Also Open at This Company", ""]
        lines += [f"- [{e['title']}]({e['url']}) ({e['score']}%)" for e in job["also_open"]] + [""]
    if job.get("url"):
        lines += [f"[Open the posting]({job['url']})", ""]
    return "\n".join(lines)


_PROPERTY_RE = re.compile(r'^(company|role|match|link|date_added|status|applied|not_a_match|mismatch_reason):[ \t]*(.*?)[ \t]*$'
                          r'((?:\n[ \t]+\S.*)*)', re.MULTILINE)  # the indented lines after it are a longer value's
_PROPERTIES_MAX = 16_384  # characters read from a note: its properties come first


def _properties(text: str) -> dict:
    """The properties of a note that _PROPERTY_RE names, {} when it has none. Obsidian rewrites the block when a
    property is edited, so a value may be quoted or not."""
    if not text.startswith("---\n"):
        return {}
    block, end, _ = text[4:].partition("\n---")
    found = {}
    for name, value, more in _PROPERTY_RE.findall(block) if end else ():
        if more:  # "|-" or ">-" and then the text, or a value that goes on over several lines
            value = " ".join([*([] if re.fullmatch(r"[|>][+-]?", value) else [value]), *more.split()])
        if len(value) > 1 and value[0] == value[-1] == '"':
            value = re.sub(r'\\(.)', r'\1', value[1:-1])
        elif len(value) > 1 and value[0] == value[-1] == "'":
            value = value[1:-1].replace("''", "'")
        found[name] = value.strip()
    return found


def _read_notes(vault_path: str) -> list[dict]:
    """The properties of every note. Subfolders are read too, except when the notes sit in the vault itself."""
    notes = []
    for folder, _, files in os.walk(notes_dir(vault_path)):
        for name in files:
            if not name.endswith(".md"):
                continue
            try:
                with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
                    if found := _properties(f.read(_PROPERTIES_MAX)):
                        notes.append({**found, "id": name})
            except OSError as e:
                log.warning(f"Could not read the note {name!r}: {e}")
        if not FOLDER:
            break
    return notes


def _ticked(note: dict, name: str) -> bool:
    return note.get(name, "").lower() == "true"


def harvest_applied_notes(notes: list[dict]) -> int:
    """Record the companies of notes ticked `applied`, or with `status: Applied`, so a later role at one of them is
    tagged even after its note is deleted. Returns how many companies were new."""
    names = [n.get("company", "") for n in notes if _ticked(n, "applied") or n.get("status", "").lower() == "applied"]
    names = [n for n in names if n]
    return record_applied_companies(names) if names else 0


def harvest_not_a_match_notes(notes: list[dict]) -> int:
    """Save the notes ticked `not_a_match` and their `mismatch_reason`, so both outlive the note. Returns how many
    were new or have a new reason. Only a report reads them, so a problem here never costs the export."""
    rows = [{"id": n["id"], "company": n.get("company", ""), "title": n.get("role", ""), "url": n.get("link", ""),
             "score": passed_over.score_of(n.get("match")), "reason": n.get("mismatch_reason", ""),
             "found": n.get("date_added", "")[:10]} for n in notes if _ticked(n, "not_a_match")]
    try:
        return passed_over.remember(rows) if rows else 0
    except Exception as e:
        log_failure(log, "Could not save the notes marked not a match", e)
        return 0


def _write_new(path: str, content: str) -> bool:
    """Create `path` with `content`; False when it already exists (a note is never overwritten)."""
    try:
        with open(path, "x", encoding="utf-8") as f:
            f.write(content)
        return True
    except FileExistsError:
        return False


SINK = "obsidian"


def sync_jobs_to_obsidian(evaluated_jobs, vault_path=VAULT_PATH, min_score=75, active_sinks=()):
    """Write a note for each qualified job (score >= min_score, not blocklisted); returns their URLs.

    A note that already exists (from an interrupted run, or a same-named role) is left untouched, so
    your edits to it (status, notes) are never lost. Each written role is recorded at once, so later runs only
    add new ones; with other `active_sinks` (this run's outputs) it is blocklisted once they have it too.

    Raises OutputFailed when the vault is missing or none of the notes could be written."""
    if not vault_path:
        log.warning("Skipping Obsidian export: no obsidian.vault_path (or OBSIDIAN_VAULT) configured.")
        return []
    if not os.path.isdir(vault_path):
        raise OutputFailed(f"vault folder {vault_path} does not exist")

    # Even with nothing to write: a note ticked today may be deleted before the next run that has something
    notes = _read_notes(vault_path)
    if harvest_applied_notes(notes):
        print("Recorded the companies of notes newly marked applied.")
    if noted := harvest_not_a_match_notes(notes):
        print(f"Saved {noted} note(s) marked not a match and their reasons.")
    candidates = select_new_matches(evaluated_jobs, min_score, sink=SINK)
    print(f"Found {len(candidates)} jobs eligible for Obsidian export (Score >= {min_score}%, not blocked).")
    if not candidates:
        return []

    candidates = tag_applied(candidates)
    target = notes_dir(vault_path)
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        raise OutputFailed(f"cannot create {target}: {e}") from e

    written, last_error = [], None
    for idx, job in enumerate(candidates, 1):
        prefix = f"[{idx}/{len(candidates)}]"
        name = note_name(job)
        try:
            created = _write_new(os.path.join(target, f"{name}.md"), build_note(job))
        except OSError as e:
            log.warning(f"{prefix} Could not write note {name!r}: {e}")
            last_error = e
            continue
        written.append(job)
        record_delivered([job], SINK, active_sinks)
        print(f"{prefix} {'Wrote' if created else 'Note already exists, kept'}: {name} ({job.get('score', 0)}%)")

    print(f"Obsidian export complete: {len(written)}/{len(candidates)} notes in {target}.")
    if not written:
        raise OutputFailed(f"none of the {len(candidates)} note(s) could be written; the last error: {last_error}")
    return [job["url"] for job in written]


def _link(entry: dict) -> str:
    """'**Company — Title**', linked to the posting when it has an http URL."""
    label = f"{display_company(entry.get('company'))} — {entry.get('title') or 'Role'}"
    label = label.replace("[", "(").replace("]", ")")
    url = entry.get("url", "")
    return f"**[{label}]({url})**" if url.startswith("http") else f"**{label}**"


def build_summary(eval_results, written_urls, min_score=65, history=None) -> str:
    """The run summary as Markdown: the same counts and lists as the Notion callout."""
    from job_search_pipeline.outputs.notion import match_tally, truncate_text

    top_matches = eval_results.get("top_matches", [])
    manual_reviews = eval_results.get("manual_reviews", [])
    ai_skipped = eval_results.get("ai_skipped", [])
    location_filtered = eval_results.get("location_filtered", [])
    total_eval = eval_results.get("total_evaluated", len(top_matches) + len(manual_reviews) + len(ai_skipped))
    tally = match_tally(top_matches, min_score)

    out = [
        "---", f"updated: {datetime.now():%Y-%m-%dT%H:%M:%S}", "tags:", f"  - {TAG}-summary", "---", "",
        f"# 📋 Job Search Run Summary — {datetime.now():%Y-%m-%d %H:%M}", "",
        (f"| Evaluated | Open matches | At {min_score}%+ | Added to vault | Held (AI review failed) | Manual reviews "
         "| AI skipped | Location/onsite dropped |"),
        "|---|---|---|---|---|---|---|---|",
        (f"| {total_eval} | {len(top_matches)} | {tally['at_threshold']} | {len(written_urls)} | {tally['held']} "
         f"| {len(manual_reviews)} | {len(ai_skipped)} | {len(location_filtered)} |"), "",
    ]

    health = eval_results.get("source_health")
    if health:
        out.append(health["line"])
        out += [f"> [!warning] {w}" for w in health["warnings"]]
        out.append("")

    if manual_reviews:
        out += [f"## ⚠️ Manual Reviews Required ({len(manual_reviews)} failed scrapes)", ""]
        out += [f"- {_link(mr)} ({truncate_text(mr.get('reason', 'Failed scrape / missing description'), 80)})"
                for mr in manual_reviews[:5]]
        out.append("")

    if top_matches:
        shown = top_matches[:5]
        out += [f"## 🎯 Open Matches, best first (showing {len(shown)} of {len(top_matches)})", ""]
        out += [f"- {_link(tm)} ({tm.get('score', 0)}%) — {truncate_text(tm.get('reason', ''), 85)}" for tm in shown]
        out.append("")

    if ai_skipped:
        out += [f"## 🚫 Filtered by AI Review ({len(ai_skipped)})", ""]
        out += [f"- {display_company(sk.get('company'))} ({sk.get('title') or 'Role'}): "
                f"{truncate_text(skip_reason(sk), 110)}" for sk in ai_skipped[:4]]
        if len(ai_skipped) > 4:
            out.append(f"- *...and {len(ai_skipped) - 4} more filtered roles*")
        out.append("")

    if history:
        out += ["## 🕒 Recent Runs", ""]
        out += [f"- {h['time']}: {h['summary']}" for h in history[-4:]]
        out.append("")

    return "\n".join(out)


def log_run_summary_to_obsidian(eval_results, written_urls, min_score=65, history=None, vault_path=VAULT_PATH):
    """Rewrite the run-summary note in the vault; returns its path. Raises OutputFailed when it can't be written."""
    if not vault_path or not os.path.isdir(vault_path):
        return None  # sync_jobs_to_obsidian has reported it
    path = os.path.join(notes_dir(vault_path), f"{SUMMARY_NOTE}.md")
    try:
        atomic_write_text(path, build_summary(eval_results, written_urls, min_score=min_score, history=history))
    except OSError as e:
        raise OutputFailed(f"could not write {path}: {e}") from e
    print(f"[Obsidian Log] Run summary written to {path}.")
    return path
