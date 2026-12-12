import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mediaviewer.natsort import file_key, folder_key, natural_key  # noqa: E402


class NatSortTest(unittest.TestCase):
    def test_chapter_folders(self):
        names = [
            "chapter113to151", "chapter_089to112", "extra concept",
            "chapter_001to016", "chapter322to341", "chapter_017to033",
            "prologue", "chapter152to162",
        ]
        got = sorted(names, key=folder_key)
        self.assertEqual(got, [
            "extra concept", "prologue",
            "chapter_001to016", "chapter_017to033", "chapter_089to112",
            "chapter113to151", "chapter152to162", "chapter322to341",
        ])

    def test_files(self):
        names = ["p10.jpg", "p2.jpg", "p1.jpg", "p02b.jpg", "P3.png"]
        self.assertEqual(sorted(names, key=file_key),
                         ["p1.jpg", "p2.jpg", "p02b.jpg", "P3.png", "p10.jpg"])

    def test_zero_padding_and_fullwidth(self):
        self.assertLess(natural_key("img_009"), natural_key("img10"))
        self.assertLess(natural_key("第２話"), natural_key("第10話"))


if __name__ == "__main__":
    unittest.main()
