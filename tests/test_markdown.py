"""The Markdown run summary (`--md-output`): each section, and cells that cannot break the table they sit in."""
import unittest

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline.outputs.markdown import generate_markdown, skip_reason


def row(n, **extra):
    return {"company": f"Acme {n}", "title": f"Engineer {n}", "location": "Remote", "stack": "React", "score": 90,
            "reason": "APPLY: fits", "url": f"https://example.com/{n}", **extra}


class MarkdownTests(unittest.TestCase):
    def test_every_section_lists_its_postings(self):
        text = generate_markdown({
            "top_matches": [row(1), row(2, stack="")],
            "manual_reviews": [row(3, reason="Failed scrape")],
            "ai_skipped": [row(4, score=30, ai_reason="Backend role", blockers=["5+ years Go", "pay tops out at $90k"])],
            "location_filtered": [row(5, score=70, phrase="3 days | week in the office")],
            "source_health": {"line": "Sources: Indeed 10", "warnings": ["Glassdoor returned no rows"]},
        })
        for line in (
            "| Acme 1 | Engineer 1 | Remote | React | APPLY: fits | 90% | [Apply](https://example.com/1) |",
            "| Acme 2 | Engineer 2 | Remote | None | APPLY: fits | 90% | [Apply](https://example.com/2) |",
            "| Acme 3 | Engineer 3 | Remote | Failed scrape | [Apply](https://example.com/3) |",
            "| Acme 4 | Engineer 4 | 30% | Backend role [pay tops out at $90k; 5+ years Go] | [Apply](https://example.com/4) |",
            '| Acme 5 | Engineer 5 | 70% | "3 days / week in the office" | [Apply](https://example.com/5) |',
            "Sources: Indeed 10", "- ⚠️ Glassdoor returned no rows",
        ):
            with self.subTest(line=line):
                self.assertIn(line, text.splitlines())

    def test_empty_sections_are_left_out(self):
        headings = [line for line in generate_markdown({"top_matches": [row(1)]}).splitlines() if "#" in line]
        self.assertEqual(headings, ["## Evaluated Job Matches"])

    def test_pipes_and_line_breaks_stay_inside_their_cell(self):
        text = generate_markdown({"top_matches": [row(1, title="Engineer | Growth\nTeam")],
                                  "location_filtered": [row(2, phrase="based\nin Canada")]})
        [line, dropped] = [line for line in text.splitlines() if "Acme " in line]
        self.assertIn("| Engineer / Growth Team |", line)
        self.assertEqual(line.count("|"), 8)
        self.assertIn('"based in Canada"', dropped)

    def test_a_skip_reason_leads_with_pay_and_names_three_blockers_at_most(self):
        self.assertEqual(skip_reason({"ai_reason": "No", "blockers": ["a", "b", "c", "pay low"]}), "No [pay low; a; b]")
        self.assertEqual(skip_reason({"ai_reason": "No", "blockers": None}), "No")


if __name__ == "__main__":
    unittest.main()
