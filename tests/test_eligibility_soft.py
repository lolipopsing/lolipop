import unittest

from radar.details import analyze, evaluate

PROFILE = {"graduation_year": 2029, "available_from": "2027-06", "available_to": "2027-09"}


class FinDEtudes(unittest.TestCase):
    def status(self, title, text=""):
        return evaluate({"title": title, "details": analyze(text, title), "cycle": "Off-cycle"}, PROFILE)["status"]

    def test_fin_d_etudes_next_to_start_date_is_only_a_check(self):
        self.assertEqual(self.status("Analyste M&A - Stage fin d'études - Juillet ou Septembre 2027"), "check")

    def test_explicit_graduation_year_still_excludes(self):
        self.assertEqual(self.status("Summer Analyst", "Candidates graduating in 2027"), "no")
        self.assertEqual(self.status("Stage M&A", "Stage de fin d'études, diplômé en 2027"), "no")


if __name__ == "__main__":
    unittest.main()
