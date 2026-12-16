import unittest

import pandas as pd

from scripts.preprocess_itbi import normalize_proporcao_pct, to_numeric


class LeituraNumerica(unittest.TestCase):
    def test_numeros_do_excel_e_texto_brasileiro(self):
        # Sheets are read with dtype=object: Excel numbers arrive as int/float, a few cells as text.
        celulas = pd.Series([573915.07, 625100, "573.915,07", "1.234", "1.234.567", "12,5", None, "", "abc"],
                            dtype=object)
        self.assertEqual(to_numeric(celulas).tolist()[:6], [573915.07, 625100, 573915.07, 1234, 1234567, 12.5])
        self.assertTrue(to_numeric(celulas).iloc[6:].isna().all())

    def test_proporcao_em_percentual(self):
        p = normalize_proporcao_pct(pd.Series([100, 0.01, 50.0, 1.0, 0, 150, None], dtype=object))
        self.assertEqual(p.iloc[:4].tolist(), [100, 0.01, 50, 1])
        self.assertTrue(p.iloc[4:].isna().all())


if __name__ == "__main__":
    unittest.main()
