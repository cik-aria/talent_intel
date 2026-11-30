import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_pathways as bp
import build_succession as bs
from talent_ingest.pocketbase import organisation_names


def role(title, org, year, org_id="", current=False):
    return {"role_title": title, "organization": org, "year_from": year, "org_id": org_id, "is_current": current}


class PathwayTargetTests(unittest.TestCase):
    def test_unit_heads_and_stand_ins_are_not_the_top_seat(self):
        for title in ("Director General of Legal Affairs Division", "Managing Director, Global Markets",
                      "Co-Chief Executive Officers, Group Commercial Banking", "Acting Chief Executive Officer"):
            self.assertFalse(bp.matches_target(title, "ceo"), title)
        for title in ("Acting Chairman (interim)", "Chairman, Audit Committee", "Deputy Chairman"):
            self.assertFalse(bp.matches_target(title, "chairman"), title)

    def test_top_seats_match(self):
        self.assertTrue(bp.matches_target("Group Managing Director / CEO (Executive Director)", "ceo"))
        self.assertTrue(bp.matches_target("Director General", "ceo"))
        self.assertTrue(bp.matches_target("Chairman, Independent Non-Executive Director", "chairman"))


class PathwayMiningTests(unittest.TestCase):
    def test_undated_arrival_is_left_out_not_guessed(self):
        person = {"id": "p1", "full_name": "A", "roles": [
            role("Chief Secretary", "Government", 2020),
            role("Chief Executive Officer", "Alpha Berhad", None)]}
        self.assertEqual(0, bp.mine_target([person], "ceo")["n_people"])

    def test_feeders_merge_spellings_through_org_ids_and_abbreviations(self):
        names = {"ORG9": "PETRONAS"}
        people = [
            {"id": "x", "full_name": "X", "roles": [role("Engineer", "Petroliam Nasional Berhad (PETRONAS)", 2000, "ORG9")]},
            {"id": "a", "full_name": "A", "roles": [role("Head of Finance", "PETRONAS", 2000),
                                                     role("Chief Executive Officer", "Alpha Berhad", 2010)]},
            {"id": "b", "full_name": "B", "roles": [role("Head of Strategy", "Petroliam Nasional Berhad (PETRONAS)", 2001),
                                                     role("Chief Executive Officer", "Beta Berhad", 2012)]},
        ]
        mined = bp.mine_target(people, "ceo", org_names=names)
        self.assertEqual([{"org": "PETRONAS", "count": 2}], mined["feeder_orgs"])

    def test_bracketed_country_is_not_an_abbreviation(self):
        self.assertEqual("", bp.org_acronym("OCBC Bank (Malaysia) Berhad"))
        self.assertEqual("petronas", bp.org_acronym("Petroliam Nasional Berhad (PETRONAS)"))

    def test_stepping_stone_buckets(self):
        cases = {"Independent Non-Executive Director": "Board seat (non-executive)",
                 "Executive Director": "Executive Director",
                 "Founder": "Founder / Owner",
                 "Deputy Secretary-General (Finance and Development)": "Government / Civil Service",
                 "Senior Manager": "Head of Function / Senior Manager",
                 "Mechanical Engineer": "Professional / Specialist"}
        for title, bucket in cases.items():
            self.assertEqual(bucket, bp.role_bucket(title), title)

    def test_zero_width_characters_are_removed(self):
        self.assertEqual("Ashraf Md Hashim", bp.clean_text("Ashraf ​​Md Hashim"))


class SuccessionTests(unittest.TestCase):
    def test_unknown_age_is_unknown_risk_not_low(self):
        self.assertEqual("Unknown", bs.retirement_risk({"estimated_age": 0}))
        self.assertEqual("High", bs.retirement_risk({"estimated_age": 70}))

    def test_top_seat(self):
        self.assertFalse(bs.is_top_seat("Chief Executive Officer, HLB Islamic, a wholly-owned subsidiary of HLB", "ceo"))
        self.assertFalse(bs.is_top_seat("Executive Vice Chairman", "chairman"))
        self.assertTrue(bs.is_top_seat("Group Managing Director and Chief Executive Officer", "ceo"))

    def test_ex_officio_seats(self):
        self.assertTrue(bs.is_ex_officio("chairman", {"current_primary_org": "Khazanah Nasional Berhad",
                                                      "current_primary_role": "Chairman"}))
        self.assertFalse(bs.is_ex_officio("ceo", {"current_primary_org": "Alpha Berhad",
                                                  "current_primary_role": "Chief Executive Officer (Ex-Officio Board Member)"}))


class OrganisationNameTests(unittest.TestCase):
    def test_generic_short_name_falls_back_to_full_name(self):
        names = organisation_names([
            {"org_id": "O1", "name": "Malaysia", "full_name": "Nestle (Malaysia) Berhad"},
            {"org_id": "O2", "name": "Maybank", "full_name": "Malayan Banking Berhad"},
            {"org_id": "", "name": "No id"}])
        self.assertEqual({"O1": "Nestle (Malaysia) Berhad", "O2": "Maybank"}, names)


if __name__ == "__main__":
    unittest.main()


class CurrentAgeTests(unittest.TestCase):
    def test_age_is_brought_forward_from_the_year_it_is_valid_for(self):
        import build_succession as bs
        this_year = date.today().year
        self.assertEqual(bs.current_age({'estimated_age': 58, 'age_valid_year': this_year}), 58)
        self.assertEqual(bs.current_age({'estimated_age': 58, 'age_valid_year': this_year - 1}), 59)
        self.assertEqual(bs.current_age({'estimated_age': 58}), 58)   # no recorded year: used as stored
        self.assertEqual(bs.current_age({'estimated_age': 0, 'age_valid_year': 2020}), 0)   # unknown stays unknown
