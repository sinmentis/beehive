import pytest

from beehive.connectors.text import html_to_text, single_line


@pytest.mark.parametrize("html, text", [
    (
        "<p>Bank said so.</p><h2>Next steps</h2><ul><li>One</li><li>Two</li></ul>"
        "<table><tr><th>Term</th><th>Old</th></tr><tr><td>1 year</td><td>4.5</td><td>5.0</td></tr></table>",
        "Bank said so.\nNext steps\nOne\nTwo\nTerm Old\n1 year 4.5 5.0",
    ),
    ("Before<div>inside</div>after", "Before\ninside\nafter"),
    ("One<br>two<br/>three", "One\ntwo\nthree"),
    ("A <b>bold</b>er <a href='#'>claim</a>.", "A bolder claim."),
    ("<style>p{color:red}</style>Text<script>var x = '<p>';</script> goes on", "Text goes on"),
    ("Kept<script>never closed", "Kept"),
])
def test_blocks_and_cells_separate_words_and_code_is_dropped(html, text):
    assert html_to_text(html, cap=1000) == text


def test_single_line_folds_blocks_into_one_line():
    assert single_line("<h1>Rates</h1><p>rise</p>", cap=50) == "Rates rise"
