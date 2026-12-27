# Repair single-row CSV parsing

Fix `parse_row(line: str) -> list[str]` in `csv_parser.py`. A comma inside a
double-quoted field currently splits the field in two. For example, the input
`"pear, green",4` should produce `["pear, green", "4"]`.

The input is one valid comma-separated CSV row without line breaks. Double
quotes enclose a field and two consecutive double quotes inside that field
represent one literal quote. Preserve spaces, Unicode, empty fields and the
existing empty-input behavior. Keep the public function signature unchanged.

Use the Python standard library. Only `csv_parser.py` may differ in the final
working tree. Do not access external services.

Run the public regression tests with `python -B -m unittest -v test_csv_parser`.
