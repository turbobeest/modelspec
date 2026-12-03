"""MODEL-590: a page that serves its text only inside <noscript> is not a shell under
the html-noscript recipe, and html-default's reading of every page is unchanged."""

import pytest

from decision.normalise import NORMALISERS, normalise_document
from decision.sources import CopyStore, ShellCheck, ShellPageError, fingerprint_bytes

TEXT = "Gemini pricing: input $1.00 per 1M tokens, output $4.00 per 1M tokens."
PAGE = (
    "<html><head><title>Pricing</title><script>app()</script></head><body>"
    "<div id='root'></div>"
    f"<noscript><main><h2>gemini-x</h2><p>{TEXT}</p></main></noscript>"
    "</body></html>"
).encode()


def test_html_noscript_keeps_noscript_text():
    assert TEXT in normalise_document(PAGE, NORMALISERS["html-noscript"]).text


def test_html_default_still_drops_noscript_text():
    assert normalise_document(PAGE, NORMALISERS["html-default"]).text.strip() == ""


def test_html_noscript_drops_everything_else_html_default_drops():
    assert NORMALISERS["html-noscript"].drop_tags == (
        NORMALISERS["html-default"].drop_tags - {"noscript"})
    assert NORMALISERS["html-noscript"].content == "html"


def test_shell_check_follows_the_source_recipe(tmp_path):
    store = CopyStore(tmp_path)
    url = "https://example.com/docs/pricing"
    with pytest.raises(ShellPageError):
        store.check_shell(PAGE, fingerprint_bytes(PAGE), url, (), ShellCheck("html-default"))
    store.check_shell(PAGE, fingerprint_bytes(PAGE), url, (), ShellCheck("html-noscript"))
