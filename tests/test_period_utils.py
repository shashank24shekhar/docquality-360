import unittest

from period_utils import period_from_header


class IndianFinancialYearPeriodTests(unittest.TestCase):
    def test_quarter_end_dates(self):
        cases = {
            "Three months ended June 30, 2026": "Q1 FY27",
            "Three months ended September 30, 2026": "Q2 FY27",
            "Three months ended December 31, 2026": "Q3 FY27",
            "Three months ended March 31, 2027": "Q4 FY27",
            "Three months ended September 30, 2025": "Q2 FY26",
        }
        for header, expected in cases.items():
            with self.subTest(header=header):
                self.assertEqual(period_from_header(header), expected)

    def test_same_date_different_duration(self):
        self.assertEqual(period_from_header("Three months ended September 30, 2026"), "Q2 FY27")
        self.assertEqual(period_from_header("Six months ended September 30, 2026"), "H1 FY27")
        self.assertEqual(period_from_header("Nine months ended December 31, 2026"), "9M FY27")
        self.assertEqual(period_from_header("Year ended March 31, 2026"), "FY26")

    def test_piramal_ytd_and_annual_column_headers(self):
        # Piramal Pharma Q2 FY27 consolidated results: these columns share
        # September dates but represent different durations.
        self.assertEqual(
            period_from_header("Year to date figures for current period ended September 30, 2026 (Unaudited)"),
            "H1 FY27",
        )
        self.assertEqual(
            period_from_header("Year to date figures for previous period ended September 30, 2025 (Unaudited)"),
            "H1 FY26",
        )
        self.assertEqual(
            period_from_header("For the Previous year ended March 31, 2026 (Audited)"),
            "FY26",
        )
        self.assertEqual(
            period_from_header("Year-to-date figures for previous period ended September 30, 2025"),
            "H1 FY26",
        )
        self.assertEqual(
            period_from_header("Year to date figures for current period ended September 30,2026"),
            "H1 FY27",
        )
        self.assertEqual(
            period_from_header("Year to date figures for previous period ended September 30,2025"),
            "H1 FY26",
        )
        self.assertEqual(
            period_from_header("Year to date figures for current period ended December 31, 2026"),
            "9M FY27",
        )
        self.assertEqual(
            period_from_header("Year to date figures for current period ended March 31, 2027"),
            "FY27",
        )
        self.assertEqual(
            period_from_header("year to date for the period ended September 30, 2026"),
            "H1 FY27",
        )
        self.assertEqual(
            period_from_header("year to date for the period ended September 30, 2025"),
            "H1 FY26",
        )

    def test_day_first_dates(self):
        self.assertEqual(period_from_header("Three months ended 30 September 2026"), "Q2 FY27")
        self.assertEqual(period_from_header("Six months ended 30 September 2026"), "H1 FY27")

    def test_dotted_indian_dates(self):
        self.assertEqual(period_from_header("Quarter ended 30.09.2026"), "Q2 FY27")
        self.assertEqual(period_from_header("Quarter ended 30.09.2025"), "Q2 FY26")
        self.assertEqual(period_from_header("Half year ended 30.09.2026"), "H1 FY27")
        self.assertEqual(period_from_header("Half Year ended 30.09.2025"), "H1 FY26")
        self.assertEqual(period_from_header("Year ended 31.03.2026"), "FY26")
        self.assertEqual(period_from_header("As at March 31, 2026"), "FY26")
        self.assertEqual(period_from_header("As at September 30, 2026"), "Q2 FY27")

    def test_fallback_and_old_comparatives(self):
        self.assertEqual(period_from_header("Comparative quarter", "Q2 FY27"), "Q2 FY27")
        self.assertEqual(period_from_header("Three months ended September 30, 2025", "Q2 FY27"), "Q2 FY26")


if __name__ == "__main__":
    unittest.main()
