import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_leader_moves as lm

NOW = lm.NOW


def role(title, org, year=None, current=True, category="executive", year_to=None, **kw):
    return {"role_title": title, "organization": org, "year_from": year, "year_to": year_to, "is_current": current,
            "role_category": category, **kw}


def person(roles, **kw):
    return {"id": "p", "slug": "p", "full_name": "Test Person", "roles": roles, **kw}


class LadderTests(unittest.TestCase):
    def test_levels_order_the_executive_ladder(self):
        order = ["Manager, Finance", "Head of Finance", "Chief Financial Officer", "Deputy Chief Executive Officer",
                 "Group Chief Executive Officer"]
        levels = [lm.level(t) for t in order]
        self.assertEqual(levels, sorted(levels))
        self.assertEqual(6, lm.level("Chairman"))
        self.assertEqual(3.5, lm.level("Independent Non-Executive Director"))

    def test_committee_and_deputy_titles_are_not_top_seats(self):
        self.assertLess(lm.level("Chairman, Audit Committee"), 6)
        self.assertLess(lm.level("Deputy Chairman"), 6)


class FlagTests(unittest.TestCase):
    def test_promotion_within_two_years_is_climbing(self):
        row = lm.build_row(person([role("Head of Finance", "Alpha Bank Berhad", NOW - 4, current=False, year_to=NOW - 1),
                                   role("Chief Financial Officer", "Alpha Bank Berhad", NOW - 1)]))
        self.assertIn("climbing", row["tags"])
        self.assertIn("recent_move", row["tags"])
        self.assertEqual("Head of Finance", row["from"]["role"])

    def test_an_old_promotion_is_not_climbing(self):
        row = lm.build_row(person([role("Head of Finance", "Alpha Bank Berhad", NOW - 9, current=False, year_to=NOW - 6),
                                   role("Chief Financial Officer", "Alpha Bank Berhad", NOW - 6)]))
        self.assertIsNone(row)

    def test_a_board_appointment_is_not_a_climb_up_the_executive_ladder(self):
        row = lm.build_row(person([role("Head of Strategy", "Alpha Bank Berhad", NOW - 8, current=False, year_to=NOW - 1),
                                   role("Chairman", "Beta Berhad", NOW - 1, category="board")]))
        self.assertNotIn("climbing", row["tags"])
        self.assertIn("recent_move", row["tags"])

    def test_a_recorded_promotion_counts_even_without_the_category(self):
        row = lm.build_row(person([role("Manager", "Alpha Berhad", NOW - 5, current=False, year_to=NOW - 1),
                                   role("Senior Vice President", "Alpha Berhad", NOW - 1, category="", move_type="promotion")]))
        self.assertIn("climbing", row["tags"])
        self.assertIn("recorded as a promotion", row["tags"]["climbing"])

    def test_two_recent_board_seats_are_adding_boards(self):
        row = lm.build_row(person([role("Director", "A Berhad", NOW - 1, category="board"),
                                   role("Director", "B Berhad", NOW - 2, category="board")]))
        self.assertIn("adding_boards", row["tags"])

    def test_executive_to_board_needs_age_and_a_recent_executive_end(self):
        roles = [role("Chief Executive Officer", "A Berhad", NOW - 12, current=False, year_to=NOW - 2),
                 role("Independent Director", "B Berhad", NOW - 1, category="board")]
        self.assertIn("exec_to_board", lm.build_row(person(roles, estimated_age=61))["tags"])
        self.assertNotIn("exec_to_board", lm.build_row(person(roles, estimated_age=45))["tags"])

    def test_no_current_role_and_a_recent_end_is_between_roles(self):
        row = lm.build_row(person([role("Chief Operating Officer", "A Berhad", NOW - 6, current=False, year_to=NOW - 1)]))
        self.assertEqual({"between_roles"}, set(row["tags"]))

    def test_someone_with_no_dates_and_no_move_is_not_listed(self):
        self.assertIsNone(lm.build_row(person([role("Director", "A Berhad")])))

    def test_sector_change_is_flagged(self):
        row = lm.build_row(person([role("Head of Risk", "Maybank Berhad", NOW - 5, current=False, year_to=NOW - 1),
                                   role("Head of Strategy", "MIMOS Digital Berhad", NOW - 1)]))
        self.assertIn("cross_sector", row["tags"])

    def test_themes_are_read_from_the_earlier_career(self):
        row = lm.build_row(person([role("Head of Digital Banking", "Alpha Bank Berhad", NOW - 6, current=False, year_to=NOW - 1),
                                   role("Chief Executive Officer", "Beta Insurance Berhad", NOW - 1)]))
        self.assertIn("digital_tech", row["themes_before"])
        self.assertNotIn("islamic_finance", row["themes_now"])


class ReachTierTests(unittest.TestCase):
    def test_tiers_are_relative_to_the_whole_network(self):
        reach = {str(i): i for i in range(1, 101)}
        tier = lm.reach_tiers(reach)
        self.assertEqual("wide", tier(90))
        self.assertEqual("medium", tier(60))
        self.assertEqual("narrow", tier(5))
        self.assertEqual("none", tier(0))

    def test_no_network_means_no_tiers(self):
        self.assertIsNone(lm.reach_tiers(None)(5))


if __name__ == "__main__":
    unittest.main()
