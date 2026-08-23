"""The extractor is where accuracy is won or lost, so it gets the most tests."""

import unittest

from wardswarm.parsing import (classify_kind, entity_key, find_age_range, find_day,
                               find_language, find_times, find_unit_names,
                               html_to_text, normalize_address)


class TestTimes(unittest.TestCase):
    def times(self, text):
        return [h["time"] for h in find_times(text)]

    def test_labelled_sacrament_meeting(self):
        self.assertEqual(self.times("Sacrament Meeting: 9:00 AM"), ["09:00"])

    def test_meridiem_variants(self):
        for text, want in [
            ("Sacrament meeting at 1:00 p.m.", "13:00"),
            ("Sacrament meeting at 1:00pm", "13:00"),
            ("Sacrament meeting at 11:30 a.m.", "11:30"),
            ("Sacrament meeting at 12:30 PM", "12:30"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.times(text), [want])

    def test_bare_afternoon_time_is_not_read_as_1am(self):
        self.assertEqual(self.times("Sacrament meeting 1:00, every Sunday"), ["13:00"])

    def test_bare_morning_time_stays_morning(self):
        self.assertEqual(self.times("Sacrament meeting 9:00 on Sunday"), ["09:00"])

    def test_institute_is_not_a_meeting_time(self):
        self.assertEqual(self.times("Institute meets Tuesday at 7:00 PM"), [])

    def test_break_the_fast_is_not_a_meeting_time(self):
        self.assertEqual(self.times("Break the fast follows at 2:45 pm"), [])

    def test_ward_council_beats_a_nearer_positive_cue(self):
        # "meets at" sits closer to the time than "ward council" does; the
        # negative cue still has to win, or the index fills with meeting times
        # that are not sacrament meetings.
        self.assertEqual(self.times("Ward council meets at 11:30 am"), [])

    def test_a_negative_cue_after_the_time_does_not_veto_it(self):
        got = self.times("Sacrament meeting begins at 11:30 am on Sundays. "
                         "Monthly fireside: 6:00 PM.")
        self.assertEqual(got, ["11:30"])

    def test_office_hours_range_is_ignored(self):
        self.assertEqual(self.times("Stake offices open 9:00 AM to 5:00 PM weekdays."), [])

    def test_unlabelled_numbers_are_not_times(self):
        self.assertEqual(self.times("Unit 1000012 at 450 N 900 E, Provo UT 84604"), [])

    def test_multiple_wards_on_one_page_keep_their_own_times(self):
        text = ("Provo YSA 12th Ward - sacrament meeting 9:00 am "
                "Provo YSA 88th Ward - sacrament meeting 11:00 am")
        self.assertEqual(sorted(self.times(text)), ["09:00", "11:00"])

    def test_scores_rank_a_labelled_time_above_a_vague_one(self):
        strong = find_times("Sacrament meeting 9:00 am")[0]["score"]
        weak = find_times("We meet at 9:00 am")[0]["score"]
        self.assertGreater(strong, weak)

    def test_no_time_returns_empty_rather_than_guessing(self):
        self.assertEqual(self.times("Welcome to our ward. Come as you are."), [])


class TestClassification(unittest.TestCase):
    def test_kinds(self):
        cases = [
            ("Provo YSA 12th Ward", "ysa"),
            ("Young Single Adult Ward", "ysa"),
            ("Orem Mid-Singles Ward", "mid_singles"),
            ("Mid singles ward for ages 31-45", "mid_singles"),
            ("Springville Single Adult Ward", "single_adult"),
            ("Riverside 8th Ward", "family"),
        ]
        for text, want in cases:
            with self.subTest(text=text):
                self.assertEqual(classify_kind(text)[0], want)

    def test_mid_singles_wins_over_plain_singles(self):
        self.assertEqual(classify_kind("Mid-Singles Ward, a singles ward")[0], "mid_singles")

    def test_age_range(self):
        self.assertEqual(find_age_range("young single adults, ages 18-30"), "18-30")
        self.assertEqual(find_age_range("Single adults ages 46+"), "46+")

    def test_language(self):
        self.assertEqual(find_language("Provo Spanish YSA Branch"), "Spanish")
        self.assertIsNone(find_language("Provo YSA 12th Ward"))


class TestUnitNames(unittest.TestCase):
    def test_finds_each_unit_once_in_order(self):
        text = ("Provo YSA 12th Ward - 9:00 am. Provo YSA 88th Ward - 11:00 am. "
                "Provo Spanish YSA Branch - 12:30 pm. Provo YSA 12th Ward again.")
        self.assertEqual(find_unit_names(text),
                         ["Provo YSA 12th Ward", "Provo YSA 88th Ward",
                          "Provo Spanish YSA Branch"])

    def test_lowercase_prose_is_not_a_unit_name(self):
        self.assertEqual(find_unit_names("this is a mid singles ward for you"), [])


class TestMisc(unittest.TestCase):
    def test_html_to_text_drops_scripts_and_keeps_cells(self):
        text = html_to_text("<script>var t='3:00';</script><table><tr>"
                            "<td>Sacrament</td><td>9:00 AM</td></tr></table>")
        self.assertNotIn("var t", text)
        self.assertIn("9:00 AM", text)

    def test_find_day_defaults_to_sunday(self):
        self.assertEqual(find_day("no day mentioned here"), "Sunday")
        self.assertEqual(find_day("we gather on Saturday"), "Saturday")

    def test_entity_key_prefers_unit_number(self):
        self.assertEqual(entity_key(unit_number="1000012", name="whatever"), "unit:1000012")

    def test_entity_key_is_stable_across_formatting(self):
        a = entity_key(name="Provo YSA 12th Ward", address="450 N 900 E")
        b = entity_key(name="  provo ysa 12th ward ", address="450 N 900 E")
        self.assertEqual(a, b)

    def test_normalize_address(self):
        self.assertEqual(normalize_address("450 N 900 E, Provo, UT"),
                         "450 North 900 East, Provo, UT")


if __name__ == "__main__":
    unittest.main()
