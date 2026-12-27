import unittest

from csv_parser import parse_row


class PublicRegressionTests(unittest.TestCase):
    def test_plain_fields(self):
        self.assertEqual(parse_row("apple, 2,"), ["apple", " 2", ""])

    def test_empty_input(self):
        self.assertEqual(parse_row(""), [""])
