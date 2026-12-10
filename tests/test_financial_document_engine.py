import unittest

from financial_document_engine import (
    classify_scope, classify_statement, detect_business_segment,
    detect_currency_unit, detect_business_segments, fact_identity, period_basis,
    scale_to_millions,
)


class FinancialDocumentEngineTests(unittest.TestCase):
    def test_units_across_financial_formats(self):
        self.assertEqual(detect_currency_unit("(₹ in Million)"), ("INR", "Millions"))
        self.assertEqual(detect_currency_unit("(Rs in Crores)"), ("INR", "Crores"))
        self.assertEqual(detect_currency_unit("Revenue INR 3,273 Mn"), ("INR", "Millions"))
        self.assertEqual(detect_currency_unit("(₹K Cr)"), ("INR", "Thousands of Crores"))
        self.assertEqual(detect_currency_unit("Amounts in thousands"), (None, "Thousands"))
        self.assertEqual(detect_currency_unit("Revenue 3273"), (None, None))

    def test_statement_scope(self):
        self.assertEqual(classify_scope("Statement of Standalone Financial Results"), "Standalone")
        self.assertEqual(classify_scope("Statement of Consolidated Financial Results"), "Consolidated")
        self.assertEqual(classify_scope("Quarterly financial highlights"), "Unknown")
        self.assertEqual(classify_scope("Standalone results followed by consolidated results"), "Unknown")

    def test_statement_type_metric_fallback(self):
        self.assertEqual(classify_statement("", "Total Assets"), "Balance Sheet")
        self.assertEqual(classify_statement("", "Operating Cash Flow"), "Cash Flow")
        self.assertEqual(classify_statement("", "Revenue"), "Income Statement")

    def test_segments_are_explicit_and_independent(self):
        self.assertEqual(detect_business_segment("BASE BUSINESS (EX-IBUPROFEN)"), "Base Business")
        self.assertEqual(detect_business_segment("Ibuprofen Business Revenue"), "Ibuprofen")
        self.assertEqual(detect_business_segment("Overall Business Revenue"), "Overall")
        self.assertEqual(detect_business_segment("Quarterly results"), "Unknown")
        self.assertEqual(detect_business_segments("Base Business | Ibuprofen Business | Overall Business"),
                         ["Base Business", "Ibuprofen", "Overall"])
        self.assertEqual(detect_business_segment("Base Business | Ibuprofen Business"), "Unknown")

    def test_monetary_scales_convert_to_millions_correctly(self):
        self.assertEqual(scale_to_millions(1, "Crores"), 10)
        self.assertEqual(scale_to_millions(1, "Lakhs"), 0.1)
        self.assertEqual(scale_to_millions(1, "Millions"), 1)
        self.assertEqual(scale_to_millions(1, "Billions"), 1000)
        self.assertEqual(scale_to_millions(1, "Thousands"), 0.001)
        self.assertEqual(scale_to_millions(1, "Thousands of Crores"), 10000)
        self.assertIsNone(scale_to_millions(1, None))

    def test_period_basis_is_part_of_fact_identity(self):
        self.assertEqual(period_basis("Q2 FY27"), "Quarter")
        self.assertEqual(period_basis("H1 FY27"), "Half Year")
        self.assertEqual(period_basis("FY26"), "Full Year")
        q = fact_identity(1, "Revenue", "Q2 FY27", "Consolidated", "Income Statement")
        h = fact_identity(1, "Revenue", "H1 FY27", "Consolidated", "Income Statement")
        self.assertNotEqual(q, h)


if __name__ == "__main__":
    unittest.main()
