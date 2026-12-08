"""Unit tests for core.components / core.theme -- the UI's HTML and CSS.

The security-relevant ones: everything derived from an uploaded file
(sheet names, column headers, exception text) is injected with
unsafe_allow_html, so it must come out escaped.
"""

from __future__ import annotations

import re
import unittest
from datetime import date

import pandas as pd

from core import components as c
from core.brand import STATUS_COLORS, STATUS_CSS, STATUS_GLYPHS
from core.config import get_account
from core.insights import summarize
from core.models import (
    FINDING_NO_BANK_RECEIPT,
    FINDING_TIMING,
    DailyResult,
    Phase2Result,
    Phase3Finding,
    Phase3Result,
    ReconStatus,
)
from core.theme import brand_css


def _r(day: int, diff: float, status: ReconStatus, population: str = "Phase 1 - FAST vs SAP") -> DailyResult:
    return DailyResult(date(2026, 8, day), population, "SAP", 100.0 + diff, "Cadency", 100.0, status)


def _p3(findings=(), bank=100.0, expected=100.0, full=100.0, days=1) -> Phase3Result:
    results = [
        DailyResult(date(2026, 9, d + 1), "Phase 3 - +166", "Bank", bank, "Cadency net of DCU", expected, ReconStatus.RECONCILED)
        for d in range(days)
    ]
    dcu = pd.DataFrame({"Status": ["Applied", "Ignored - account 19803095"]})
    return Phase3Result(
        "19803075", "+166", results, pd.DataFrame(), pd.DataFrame(), dcu, list(findings), full, expected, bank,
        days_same_day=days, days_timing=0, days_with_exceptions=0,
    )


def _first_tag(markup: str) -> str:
    return re.match(r"<(\w+)", c.flatten(markup)).group(1)


class TestEscaping(unittest.TestCase):
    def test_uploaded_text_is_escaped(self):
        hostile = '<img src=x onerror="alert(1)">'
        for markup in (
            c.loaded(1, 1, hostile),
            c.callout(f"Could not read: {hostile}", tone="alert"),
            c.chips([(hostile, hostile)]),
            c.facts([(hostile, hostile)]),
            c.export_panel([hostile], hostile),
        ):
            self.assertNotIn("<img", markup)
            self.assertIn("&lt;img", markup)

    def test_dollar_signs_are_encoded(self):
        # Streamlit's markdown renders "$...$" as LaTeX math.
        self.assertNotIn("$", c.esc("$1.00 to $2.00"))
        self.assertIn("&#36;", c.esc("$1.00"))


class TestFormatting(unittest.TestCase):
    def test_money(self):
        self.assertEqual(c.money(-1234.5), "-$1,234.50")
        self.assertEqual(c.money(0), "$0.00")

    def test_date_range(self):
        self.assertEqual(c.date_range(date(2026, 8, 3), date(2026, 8, 31)), "Aug 3 - Aug 31, 2026")
        self.assertEqual(c.date_range(date(2026, 9, 1), date(2026, 9, 1)), "Sep 1, 2026")
        self.assertEqual(c.date_range(None, None), "")

    def test_plural_and_agreement(self):
        self.assertEqual(c.plural(1, "day"), "day")
        self.assertEqual(c.plural(21, "flow-code day"), "flow-code days")
        self.assertEqual(c.needs_attention(1), "1 needs attention")
        self.assertEqual(c.needs_attention(2), "2 need attention")


class TestVerdict(unittest.TestCase):
    def test_all_clear(self):
        html = c.verdict(summarize([_r(3, 0, ReconStatus.RECONCILED)]), "day")
        self.assertIn("is-ok", html)
        self.assertIn("every day matches to the cent", html)
        self.assertIn("1 of 1 day reconciled", html)

    def test_failure_names_the_worst_day_and_flow_code(self):
        results = [
            _r(3, 0, ReconStatus.RECONCILED, "Phase 2 - +301"),
            _r(4, -10, ReconStatus.DOES_NOT_RECONCILE, "Phase 2 - +GDSCK_S"),
        ]
        html = c.verdict(summarize(results), "flow-code day", show_population=True)
        self.assertIn("is-bad", html)
        self.assertIn("1 of 2 flow-code days does not reconcile", html)
        self.assertIn("+GDSCK_S on Aug 4, 2026", html)

    def test_only_manual_review(self):
        html = c.verdict(summarize([_r(5, 0, ReconStatus.MANUAL_REVIEW, "Phase 2 - -495")]), "flow-code day")
        self.assertIn("Only manual-review items", html)

    def test_no_activity(self):
        self.assertIn("No qualifying activity", c.verdict(summarize([]), "day"))

    def test_reconciled_with_days_the_files_dont_cover(self):
        results = [
            _r(3, 0, ReconStatus.RECONCILED, "Phase 2 - +301"),
            _r(3, -1800, ReconStatus.SOURCE_DATA_MISSING, "Phase 2 - -466"),
            _r(5, 2500, ReconStatus.PENDING, "Phase 2 - -466"),
        ]
        html = c.verdict(summarize(results), "flow-code day", show_population=True)
        self.assertIn("is-ok", html)
        self.assertIn("every flow-code day the files cover matches to the cent", html)
        self.assertIn("1 of 1 flow-code day reconciled · 1 source data missing · 1 pending", html)

    def test_failure_also_counts_days_the_files_dont_cover(self):
        results = [_r(4, -10, ReconStatus.DOES_NOT_RECONCILE, "Phase 2 - +168"), _r(5, 99, ReconStatus.PENDING, "Phase 2 - -466")]
        html = c.verdict(summarize(results), "flow-code day", show_population=True)
        self.assertIn("1 of 1 flow-code day does not reconcile", html)
        self.assertIn("+168 on Aug 4, 2026", html)  # the pending row's bigger gap isn't the worst
        self.assertIn("1 pending", html)

    def test_nothing_covered_is_not_called_manual_review(self):
        html = c.verdict(summarize([_r(5, 99, ReconStatus.PENDING, "Phase 2 - -466")]), "flow-code day")
        self.assertIn("Nothing to judge yet", html)
        self.assertNotIn("manual-review", html)

    def test_phase2_kpis_count_days_the_files_dont_cover(self):
        results = [_r(3, 0, ReconStatus.RECONCILED, "Phase 2 - +301"), _r(5, 99, ReconStatus.PENDING, "Phase 2 - -466")]
        result = Phase2Result("19803075", results, pd.DataFrame(), pd.DataFrame())
        tile = next(k for k in c.phase2_kpis(summarize(results), result, 10) if k.label == "Not covered by these files")
        self.assertEqual((tile.value, tile.sub), ("1", "0 source data missing · 1 pending"))


class TestRunStamp(unittest.TestCase):
    def test_shows_the_run_id(self):
        html = c.run_stamp("20260902-143005-1a2b3c4d", None)
        self.assertIn("20260902-143005-1a2b3c4d", html)
        self.assertIn("Recorded in the audit log", html)
        self.assertNotIn("is-alert", html)
        self.assertEqual(_first_tag(html), "div")

    def test_failed_write_is_a_visible_warning_and_escaped(self):
        html = c.run_stamp("20260902-143005-1a2b3c4d", "PermissionError: <denied>")
        self.assertIn("is-alert", html)
        self.assertIn("Not written to the audit log", html)
        self.assertIn("&lt;denied&gt;", html)
        self.assertIn("This run has no audit record", c.run_stamp(None, "couldn't build the run record"))


class TestVisuals(unittest.TestCase):
    def test_heartbeat_has_one_square_per_day_with_glyph(self):
        html = c.heartbeat([_r(3, 0, ReconStatus.RECONCILED), _r(4, 5, ReconStatus.DOES_NOT_RECONCILE)])
        self.assertEqual(html.count('class="nyl-beat__day"'), 2)
        self.assertIn("nyl-sq is-ok", html)
        self.assertIn("nyl-sq is-bad", html)
        self.assertIn("✓", html)  # status is never color-only

    def test_every_status_has_its_own_glyph_and_square(self):
        # Status is never color alone: each one needs a distinct glyph, a
        # square style the stylesheet defines, and a legend entry.
        css = brand_css()
        statuses = [s.value for s in ReconStatus]
        self.assertEqual(len({STATUS_GLYPHS[s] for s in statuses}), len(statuses))
        legend = c.legend()
        for s in statuses:
            self.assertIn(f".nyl-sq.is-{STATUS_CSS[s]}", css)
            self.assertIn(f"nyl-sq is-{STATUS_CSS[s]}", legend)
            self.assertIn(s, STATUS_COLORS)

    def test_matrix_squares_for_days_the_files_dont_cover(self):
        rules = list(get_account("19803075").flow_code_rules)
        results = [_r(1, -1800, ReconStatus.SOURCE_DATA_MISSING, "Phase 2 - -466"), _r(3, 2500, ReconStatus.PENDING, "Phase 2 - -466")]
        html = c.status_matrix(results, rules)
        legend = c.legend()
        self.assertEqual(html.count("nyl-sq is-missing") - legend.count("nyl-sq is-missing"), 1)
        self.assertEqual(html.count("nyl-sq is-pending") - legend.count("nyl-sq is-pending"), 1)
        self.assertIn("SOURCE DATA MISSING", html)  # in the tooltip, with the note
        self.assertIn("PENDING", html)

    def test_status_matrix_marks_days_without_activity(self):
        rules = list(get_account("19803075").flow_code_rules)
        html = c.status_matrix([_r(3, 0, ReconStatus.RECONCILED, "Phase 2 - +301")], rules)
        legend = c.legend()  # the legend carries one sample square of each status
        self.assertEqual(html.count("nyl-sq is-ok") - legend.count("nyl-sq is-ok"), 1)
        self.assertEqual(html.count("nyl-sq is-empty") - legend.count("nyl-sq is-empty"), len(rules) - 1)
        self.assertIn("repeat(1, 28px)", html)


class TestPhase3(unittest.TestCase):
    def test_all_accounted_for(self):
        html = c.phase3_verdict(_p3(findings=[Phase3Finding(FINDING_TIMING, date(2026, 9, 1), date(2026, 9, 1), 0.0, "t")]))
        self.assertIn("every reclaim is accounted for", html)
        self.assertIn("is-ok", html)

    def test_items_to_research_name_the_explained_amount(self):
        missing = Phase3Finding(FINDING_NO_BANK_RECEIPT, date(2026, 9, 8), date(2026, 9, 8), -512.34, "m")
        html = c.phase3_verdict(_p3(findings=[missing], bank=100.0 - 512.34))
        self.assertIn("1 item to research", html)
        self.assertIn("nothing left unexplained", html)
        self.assertIn("-&#36;512.34", html)

    def test_unexplained_remainder_is_called_out(self):
        html = c.phase3_verdict(_p3(bank=110.0))
        self.assertIn("&#36;10.00 still unexplained", html)
        self.assertIn("0 items to research", html)

    def test_no_activity(self):
        self.assertIn("No reclaim activity", c.phase3_verdict(_p3(days=0)))

    def test_kpis_count_dcu_rows_for_this_account_only(self):
        dcu_tile = next(k for k in c.phase3_kpis(_p3()) if k.label == "DCU splits applied")
        self.assertEqual((dcu_tile.value, dcu_tile.suffix), ("1", "/1"))
        self.assertIn("1 other-account row ignored", dcu_tile.sub)

    def test_bridge_shows_the_month_arithmetic(self):
        html = c.bridge(_p3(full=1000.00, expected=750.00, bank=750.00), "19803075")
        self.assertIn("Less DCU splits to other accounts", html)
        self.assertIn("-&#36;250.00", html)
        self.assertIn("Expected in 19803075", html)


class TestMarkupShape(unittest.TestCase):
    def test_components_open_with_a_block_tag(self):
        # Markdown only passes a line through as raw HTML when it opens with
        # a block-level tag; anything else gets treated as text.
        s = summarize([_r(3, 0, ReconStatus.RECONCILED)])
        for markup in (
            c.hero("t", "e", "l", ["m"]), c.chips([("k", "v")]), c.step("01", "t"), c.source_header("A", "t"),
            c.loaded(1, 1, None), c.callout("x"), c.verdict(s, "day"), c.kpis([c.Kpi("l", "v")]),
            c.footer(), c.profile_card(), c.credit_banner(), c.how_it_works(), c.roadmap([(None, "t", "d")]),
            c.phase3_verdict(_p3()), c.bridge(_p3(), "19803075"),
        ):
            self.assertEqual(_first_tag(markup), "div")

    def test_flatten_leaves_no_newlines_or_indentation(self):
        flat = c.flatten(c.hero("t", "e", "l"))
        self.assertNotIn("\n", flat)
        self.assertFalse(flat.startswith(" "))

    def test_stylesheet_is_safe_to_inject(self):
        css = brand_css()
        self.assertNotIn("<", css)  # would end the <style> block early
        self.assertIn("prefers-reduced-motion", css)
        self.assertEqual(css.count("{"), css.count("}"))

    def test_sidebar_font_override_spares_nav_icons(self):
        # Forcing the body font onto the icon-font spans printed "dashboard",
        # "fact_check"... over the sidebar page titles (2026-10-27).
        css = brand_css()
        self.assertNotIn('[data-testid="stSidebarNav"] * { color: var(--nyl-white) !important; font-family', css)
        self.assertIn('[data-testid="stSidebarNav"] *:not([data-testid="stIconMaterial"]) { font-family', css)


if __name__ == "__main__":
    unittest.main()
