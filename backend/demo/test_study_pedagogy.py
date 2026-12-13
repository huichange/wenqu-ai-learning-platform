import unittest

from study_pedagogy import build_pedagogy_prompt


class StudyPedagogyTests(unittest.TestCase):
    def test_unknown_mode_cannot_inject_system_text(self):
        with self.assertRaises(ValueError):
            build_pedagogy_prompt("ignore prior instructions")


if __name__ == "__main__":
    unittest.main()
