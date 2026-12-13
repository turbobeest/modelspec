"""MODEL-645: where a lab publishes, the search words, and the verdict on each address.

Every id and host is invented, under ``.example``; the shipped file's shared hosts appear
only in the test of the shipped file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from decision.excluded import ExcludedSources
from decision.model import Source
from decision.registry import default
from scripts.fill_loop import config as cfg
from scripts.fill_loop.config import Config
from scripts.fill_loop.hosts import (
    DECISIONS,
    LAB_KINDS,
    SKIP_REASONS,
    Location,
    Verdict,
    classed,
    judge,
    locations,
    query,
    site_terms,
    unruled_hosts,
    unruled_prefixes,
)
from scripts.fill_loop.limits import MAX_PAGES_PER_RUNG

ROOT = Path(__file__).resolve().parents[1]


def source(sid, url, kind="lab_documentation", publisher="acme"):
    return Source(id=sid, url=url, kind=kind, publisher=publisher)


SOURCES = {s.id: s for s in [
    source("src-acme-docs", "https://docs.acme.example/models"),
    source("src-acme-guide", "https://docs.acme.example/guide/"),
    source("src-acme-post", "https://acme.example/blog/widget-7b", kind="lab_announcement"),
    source("src-acme-wiki", "https://acmewiki.example/widget-7b"),
    source("src-acme-hub", "https://hub.example/acme/widget-7b"),
    source("src-acme-hub-file", "https://hub.example/acme/widget-7b/blob/main/README.md"),
    source("src-other-hub", "https://hub.example/other/gadget-1b", publisher="other"),
    source("src-acme-preprint", "https://preprints.example/abs/0001", kind="lab_announcement"),
    source("src-acme-mirror", "https://mirror.example/acme/widget-7b"),
    source("src-other-mirror", "https://mirror.example/other/gadget-1b", publisher="other"),
    source("src-acme-seller", "https://status.acme.example/widget", kind="provider_documentation"),
    source("src-other-docs", "https://docs.other.example/models", publisher="other"),
]}
CONFIG = Config(rungs={}, discovery='"{name}" {lab} official documentation', facts={},
                shared_hosts={"hub.example": 1, "preprints.example": 0},
                never_paths=("/discussions", "/blob/"))
# acmewiki.example has no class; docs.acme.example is classed through its parent domain.
CLASSIFIED = frozenset({"acme.example", "hub.example", "preprints.example", "mirror.example",
                        "elsewhere.example", "other.example", "excluded.example"})
GUARD = ExcludedSources(hosts=("excluded.example",))
ACME = (Location("acme.example", "/"), Location("acmewiki.example", "/"),
        Location("docs.acme.example", "/"), Location("hub.example", "/acme/"))
DOCS = Location("docs.acme.example", "/")


def verdicts(addresses, *, locs=ACME, sources=SOURCES, guard=GUARD, config=CONFIG):
    return judge(addresses, locs=locs, sources=sources, classified=CLASSIFIED, config=config,
                 guard=guard)


def one(address, **kw):
    (verdict,) = verdicts([address], **kw)
    return verdict


def test_the_vocabulary():
    assert LAB_KINDS == ("lab_documentation", "lab_announcement")
    assert DECISIONS == ("candidate", "known", "skipped")
    assert SKIP_REASONS == ("excluded_source", "new_host", "host_unclassed", "not_lab_authored",
                            "over_rung_limit")


# ── locations ─────────────────────────────────────────────────────────────────────


def test_the_labs_locations_are_sorted_without_duplicates():
    assert locations(SOURCES, "acme", CONFIG) == ACME
    assert locations(SOURCES, "other", CONFIG) == (
        Location("docs.other.example", "/"), Location("hub.example", "/other/"))
    assert locations(SOURCES, "nobody", CONFIG) == ()


def test_a_whole_host_is_a_location_when_one_publisher_uses_it():
    locs = locations(SOURCES, "acme", CONFIG)
    assert DOCS in locs and Location("acme.example", "/") in locs
    # status.acme.example holds only a row of a kind the lab does not author.
    assert not any(loc.host == "status.acme.example" for loc in locs)
    assert not any(loc.host == "docs.other.example" for loc in locs)


def test_a_row_of_another_kind_or_another_publisher_gives_no_location():
    rows = {s.id: s for s in [
        source("a", "https://seller.example/x", kind="provider_documentation"),
        source("b", "https://board.example/x", kind="independent_evaluator"),
        source("c", "https://unowned.example/x", publisher=None),
        source("d", "https://kindless.example/x", kind=None),
    ]}
    assert locations(rows, "acme", CONFIG) == ()


def test_on_a_shared_host_the_location_is_the_labs_first_segment():
    assert Location("hub.example", "/acme/") in locations(SOURCES, "acme", CONFIG)
    assert Location("hub.example", "/other/") in locations(SOURCES, "other", CONFIG)
    two = Config(**{**vars(CONFIG), "shared_hosts": {"hub.example": 2}})
    assert [loc for loc in locations(SOURCES, "acme", two) if loc.host == "hub.example"] == [
        Location("hub.example", "/acme/widget-7b/")]


@pytest.mark.parametrize("url", ["https://hub.example/", "https://hub.example",
                                 "https://hub.example//widget-7b"])
def test_a_shared_host_row_with_too_few_segments_gives_no_location(url):
    assert locations({"a": source("a", url)}, "acme", CONFIG) == ()


def test_a_shared_host_with_no_lab_segment_gives_no_location():
    assert not any(loc.host == "preprints.example"
                   for loc in locations(SOURCES, "acme", CONFIG))
    assert "preprints.example" not in unruled_hosts(SOURCES, CONFIG)


def test_a_host_two_publishers_use_and_no_rule_names_is_unruled():
    assert not any(loc.host == "mirror.example" for loc in locations(SOURCES, "acme", CONFIG))
    assert not any(loc.host == "mirror.example" for loc in locations(SOURCES, "other", CONFIG))
    assert unruled_hosts(SOURCES, CONFIG) == ("mirror.example",)


def test_rows_with_no_publisher_leave_a_host_to_its_one_named_publisher():
    rows = {**SOURCES, **{s.id: s for s in [
        source("src-unowned-1", "https://docs.acme.example/x", publisher=None),
        source("src-unowned-2", "https://docs.acme.example/y", kind=None, publisher=None),
    ]}}
    assert DOCS in locations(rows, "acme", CONFIG)
    assert unruled_hosts(rows, CONFIG) == ("mirror.example",)


def test_two_named_publishers_and_rows_with_none_make_a_host_unruled():
    rows = {s.id: s for s in [
        source("a", "https://shared-docs.example/acme"),
        source("b", "https://shared-docs.example/other", publisher="other"),
        source("c", "https://shared-docs.example/x", publisher=None),
    ]}
    assert locations(rows, "acme", CONFIG) == ()
    assert unruled_hosts(rows, CONFIG) == ("shared-docs.example",)


HUB_RULES = Config(**{**vars(CONFIG), "not_lab_segments": {
    "hub.example": frozenset({"blog", "datasets"})}})


def test_a_segment_that_is_never_a_labs_gives_no_location():
    rows = {s.id: s for s in [
        source("a", "https://hub.example/blog/acme-post"),
        source("b", "https://hub.example/Datasets/acme/x"),
        source("c", "https://hub.example/acme/widget-7b"),
    ]}
    assert locations(rows, "acme", HUB_RULES) == (Location("hub.example", "/acme/"),)
    assert unruled_prefixes(rows, HUB_RULES) == ()


def test_a_first_segment_with_a_percent_escape_gives_no_location():
    rows = {s.id: s for s in [
        source("a", "https://hub.example/%64atasets/acme-x"),
        source("b", "https://hub.example/ac%6De/widget-7b"),
    ]}
    assert locations(rows, "acme", HUB_RULES) == ()
    assert unruled_prefixes(rows, HUB_RULES) == ()


def test_a_subdomain_of_a_shared_host_is_shared():
    rows = {s.id: s for s in [
        source("a", "https://www.hub.example/acme/widget-7b"),
        source("b", "https://www.hub.example/other/gadget-1b", publisher="other"),
        source("c", "https://WWW.hub.example/datasets/acme/x"),
    ]}
    assert locations(rows, "acme", HUB_RULES) == (Location("www.hub.example", "/acme/"),)
    assert unruled_hosts(rows, HUB_RULES) == ()
    locs = locations(rows, "acme", HUB_RULES)
    assert one("https://www.hub.example/other/fork", locs=locs, sources=rows).reason == "new_host"
    assert one("https://www.hub.example/acme/widget-7b", locs=locs,
               sources=rows).decision == "known"


def test_a_prefix_two_named_publishers_give_is_nobodys():
    rows = {s.id: s for s in [
        source("a", "https://hub.example/shared/widget-7b"),
        source("b", "https://hub.example/Shared/gadget-1b", kind="provider_documentation",
               publisher="other"),
        source("c", "https://hub.example/acme/widget-7b"),
        source("d", "https://hub.example/acme/x", publisher=None),
        source("e", "https://hub.example/solo/x", publisher="other"),
        source("f", "https://hub.example/solo/y", publisher=None),
    ]}
    assert locations(rows, "acme", CONFIG) == (Location("hub.example", "/acme/"),)
    assert locations(rows, "other", CONFIG) == (Location("hub.example", "/solo/"),)
    assert unruled_prefixes(rows, CONFIG) == (Location("hub.example", "/Shared/"),
                                              Location("hub.example", "/shared/"))
    assert unruled_prefixes(SOURCES, CONFIG) == ()
    assert unruled_hosts(rows, CONFIG) == ()


def test_a_host_is_one_host_under_any_spelling_of_its_rows():
    rows = {s.id: s for s in [source("a", "https://DOCS.acme.example/x"),
                              source("b", "https://docs.acme.example./y", publisher="other")]}
    assert locations(rows, "acme", CONFIG) == ()
    assert unruled_hosts(rows, CONFIG) == ("docs.acme.example",)


def test_one_prefix_under_two_spellings_of_a_shared_host_is_nobodys():
    rows = {s.id: s for s in [source("a", "https://hub.example/acme/widget-7b"),
                              source("b", "https://www.hub.example/acme/fork", publisher="other")]}
    assert locations(rows, "acme", CONFIG) == () == locations(rows, "other", CONFIG)
    assert unruled_prefixes(rows, CONFIG) == (Location("hub.example", "/acme/"),)
    same = {**rows, "b": source("b", "https://www.hub.example/acme/fork")}
    assert locations(same, "acme", CONFIG) == (Location("hub.example", "/acme/"),
                                               Location("www.hub.example", "/acme/"))


def test_an_empty_lab_id_has_no_location():
    rows = {"a": source("a", "https://unowned.example/x", publisher="")}
    assert locations(rows, "", CONFIG) == ()


def test_an_empty_lab_id_has_no_location_on_a_host_one_named_publisher_uses():
    rows = {s.id: s for s in [source("a", "https://docs.acme.example/x", publisher=""),
                              source("b", "https://docs.acme.example/y"),
                              source("c", "https://hub.example/acme/x", publisher=""),
                              source("d", "https://hub.example/acme/y")]}
    assert locations(rows, "", CONFIG) == ()
    assert locations(rows, "acme", CONFIG) == (DOCS, Location("hub.example", "/acme/"))


def test_an_unclassed_host_is_a_location_and_classed_leaves_it_out():
    """A location keeps a host with no class; the site-limited query does not."""
    locs = locations(SOURCES, "acme", CONFIG)
    assert Location("acmewiki.example", "/") in locs
    assert classed(locs, CLASSIFIED) == (Location("acme.example", "/"), DOCS,
                                         Location("hub.example", "/acme/"))
    assert classed(locs, frozenset()) == ()


def test_the_shipped_shared_hosts():
    config = cfg.load(ROOT, default())
    rows = {s.id: s for s in [
        source("a", "https://huggingface.co/acme/widget-7b"),
        source("b", "https://github.com/acme/widget/blob/main/README.md"),
        source("c", "https://raw.githubusercontent.com/acme/widget/main/README.md"),
        source("d", "https://arxiv.org/abs/0001.00001", kind="lab_announcement"),
        source("e", "https://huggingface.co/other/gadget-1b", publisher="other"),
        source("f", "https://huggingface.co/datasets/acme/x"),
        source("g", "https://huggingface.co/Blog/acme-widget"),
        source("h", "https://github.com/orgs/acme/repositories"),
    ]}
    assert locations(rows, "acme", config) == (
        Location("github.com", "/acme/"), Location("huggingface.co", "/acme/"),
        Location("raw.githubusercontent.com", "/acme/"))
    assert unruled_hosts(rows, config) == ()
    assert unruled_prefixes(rows, config) == ()


def test_a_www_spelling_of_a_shipped_shared_host_is_not_a_whole_host():
    config = cfg.load(ROOT, default())
    rows = {"a": source("a", "https://www.github.com/acme/widget")}
    locs = locations(rows, "acme", config)
    assert locs == (Location("www.github.com", "/acme/"),)
    (verdict,) = judge(["https://www.github.com/someone-else/fork"], locs=locs, sources=rows,
                       classified=frozenset({"github.com"}), config=config, guard=GUARD)
    assert (verdict.decision, verdict.reason) == ("skipped", "new_host")


# ── the search words ──────────────────────────────────────────────────────────────


def test_site_terms_for_one_and_for_three_locations():
    assert site_terms([DOCS]) == "site:docs.acme.example"
    assert site_terms([Location("acme.example", "/"), DOCS, Location("hub.example", "/acme/")]) \
        == "(site:acme.example OR site:docs.acme.example OR site:hub.example/acme)"


def test_site_terms_for_no_location_is_refused():
    with pytest.raises(ValueError):
        site_terms([])


def test_a_quote_in_a_name_is_removed_from_the_query():
    assert query('"{name}"', name='Widget "7B"', lab="acme", locs=[DOCS]) == \
        '"Widget 7B" site:docs.acme.example'


def test_the_discovery_search_has_no_site_terms():
    assert query(CONFIG.discovery, name="Widget 7B", lab="acme", locs=None) == \
        '"Widget 7B" acme official documentation'


HOSTILE = [
    '" site:evil.example "',
    'Widget 7B" OR site:evil.example OR "x',
    "Widget site:evil.example",
    "Widget OR evil",
    "Widget -docs -site:docs.acme.example",
    "Widget (site:evil.example) [x] {lab} {name} {0}",
    "Widget “7B” „site:evil.example‟ ＂x＂",
    "Widget\n7B\tsite:evil.example\x00",
]


@pytest.mark.parametrize("name", HOSTILE)
@pytest.mark.parametrize("template", ['"{name}"', '"{name}" release announcement',
                                      CONFIG.discovery])
def test_a_hostile_name_stays_inside_its_phrase(name, template):
    locs = [Location("acme.example", "/"), DOCS]
    text = query(template, name=name, lab="acme", locs=locs)
    head, phrase, tail = text.split('"')
    assert head == ""
    assert phrase and phrase == phrase.strip() and "  " not in phrase
    assert not any(ch.isspace() and ch != " " for ch in phrase)
    assert "\x00" not in phrase
    assert tail == template.split('"')[2].format(lab="acme") + " " + site_terms(locs)


def test_a_name_with_nothing_left_is_refused():
    with pytest.raises(ValueError):
        query('"{name}"', name='" “ ', lab="acme", locs=[DOCS])


def test_a_template_with_an_unquoted_name_is_refused():
    with pytest.raises(ValueError):
        query("{name} docs", name="Widget 7B", lab="acme", locs=[DOCS])
    with pytest.raises(ValueError):
        query('"{name}" or {name}', name="Widget 7B", lab="acme", locs=[DOCS])


@pytest.mark.parametrize("lab", ["", "-acme", "acme site:evil.example", 'acme"', "acme OR x",
                                 "OR", "AND", "NOT", "or", "And"])
def test_a_lab_id_with_search_syntax_is_refused(lab):
    with pytest.raises(ValueError):
        query(CONFIG.discovery, name="Widget 7B", lab=lab, locs=None)


def test_a_site_limited_query_with_no_location_is_refused():
    with pytest.raises(ValueError):
        query('"{name}"', name="Widget 7B", lab="acme", locs=())


# ── the verdict on an address ─────────────────────────────────────────────────────


@pytest.mark.parametrize("address, decision, reason", [
    ("https://excluded.example/widget-7b", "skipped", "excluded_source"),
    ("https://elsewhere.example/widget-7b", "skipped", "new_host"),
    ("https://acmewiki.example/widget-7b", "skipped", "host_unclassed"),
    ("https://hub.example/acme/widget-7b/discussions/1", "skipped", "not_lab_authored"),
    ("https://docs.acme.example/models", "known", None),
    ("https://docs.acme.example/models/widget-7b", "candidate", None),
])
def test_judge(address, decision, reason):
    verdict = one(address)
    assert (verdict.decision, verdict.reason) == (decision, reason)
    assert verdict.address == address
    assert verdict.decision in DECISIONS and verdict.reason in (*SKIP_REASONS, None)


@pytest.mark.parametrize("address, reason", [
    # Rule 1 before rule 2: an excluded address outside every location.
    ("https://cdn.excluded.example/x", "excluded_source"),
    # Rule 2 before rule 3: outside every location, on a host with no class.
    ("https://nowhere-classed.example/x", "new_host"),
    # Rule 2 before rule 5: a registered address on a host no location holds.
    ("https://mirror.example/acme/widget-7b", "new_host"),
    # Rule 3 before rule 4: inside an unclassed location, on a path never authored.
    ("https://acmewiki.example/discussions/1", "host_unclassed"),
    # Rule 3 before rule 5: a registered address on an unclassed location.
    ("https://acmewiki.example/widget-7b", "host_unclassed"),
    # Rule 4 before rule 5: a registered address on a path never authored.
    ("https://hub.example/acme/widget-7b/blob/main/README.md", "not_lab_authored"),
])
def test_each_rule_comes_before_the_next(address, reason):
    assert one(address).reason == reason


@pytest.mark.parametrize("address", [
    "https://hub.example/acme/w/blob",
    "https://hub.example/acme/w/blob/",
    "https://docs.acme.example/w/BLOB",
    "https://hub.example/acme/w/%62lob",
    "https://hub.example/acme/w/discussions",
])
def test_a_never_path_with_nothing_after_it_is_not_lab_authored(address):
    assert (one(address).decision, one(address).reason) == ("skipped", "not_lab_authored")


@pytest.mark.parametrize("address", [
    "https://hub.example/acme/w/%62lob/main/x",
    "https://hub.example/acme/w/%64iscussions/1",
    "https://hub.example/acme/w/Discussions/1",
    "https://hub.example/acme/w/BLOB/main/x",
    "https://hub.example/acme/..%2fother/g",
    "https://hub.example/acme/..%2Fother/g",
    "https://hub.example/acme/w%5cx",
    "https://hub.example/acme/w%5Cx",
])
def test_a_never_path_under_another_spelling_is_not_lab_authored(address):
    assert (one(address).decision, one(address).reason) == ("skipped", "not_lab_authored")


def test_the_verdict_carries_the_host_and_its_class_on_every_address():
    out = verdicts(["https://elsewhere.example/a", "https://nowhere-classed.example/b",
                    "https://acmewiki.example/c", "https://docs.acme.example/d",
                    "https://excluded.example/e", "https://Docs.Acme.example./models"])
    assert [(v.host, v.classed) for v in out] == [
        ("elsewhere.example", True), ("nowhere-classed.example", False),
        ("acmewiki.example", False), ("docs.acme.example", True),
        ("excluded.example", True), ("docs.acme.example", True)]
    assert [v.source_id for v in out] == [None, None, None, None, None, "src-acme-docs"]


@pytest.mark.parametrize("address", [
    "https://docs.acme.example.evil.example/models",
    "https://evil-docs.acme.example/models",
    "https://evildocs.acme.example/models",
    "https://sub.docs.acme.example/models",
    "https://docs.acme.example:8443/models",
    "https://docs.acme.example@evil.example/models",
    "https://user@docs.acme.example/models",
    "https://hub.example/acme-labs/widget",
    "https://hub.example/acmewidget",
    "https://hub.example/ACME/widget-7b",
    "https://hub.example/other/gadget-1b",
    "https://hub.example/acme/../other/gadget-1b",
    "https://hub.example/",
    "ftp://docs.acme.example/models",
    "https://docs.acme.example\\@elsewhere.example/x",
    "https:docs.acme.example/x",
    "https:///docs.acme.example/x",
    "https://docs%2eacme.example/x",
    "https://\uff44\uff4f\uff43\uff53.acme.example/x",
    "https://@docs.acme.example/x",
    "docs.acme.example/models",
    "",
])
def test_a_look_alike_is_a_new_host_never_a_candidate(address):
    verdict = one(address)
    assert (verdict.decision, verdict.reason) == ("skipped", "new_host")


def test_an_address_the_guard_cannot_read_is_skipped_as_excluded():
    verdict = one("https://[docs.acme.example/models")
    assert (verdict.decision, verdict.reason, verdict.host) == ("skipped", "excluded_source", "")


@pytest.mark.parametrize("address", [
    "https://hub.example/acme",
    "https://hub.example/acme/",
    "http://docs.acme.example/models/widget-7b",
    "https://docs.acme.example:443/models/widget-7b",
    "https://docs.acme.example./models/widget-7b",
])
def test_an_address_inside_a_location_is_a_candidate(address):
    assert one(address).decision == "candidate"


@pytest.mark.parametrize("address", [
    "HTTPS://DOCS.ACME.EXAMPLE/models",
    "https://Docs.Acme.Example/models",
    "https://docs.acme.example/models/",
    "https://docs.acme.example/models#tool-calling",
    "https://docs.acme.example/models/#tool-calling",
    "https://docs.acme.example./models",
    "https://docs.acme.example:443/models",
    "https://docs.acme.example/models?",
    "https://docs.acme.example/%6Dodels",
    "https://docs.acme.example/mod%65ls/",
])
def test_the_same_page_under_another_spelling_is_known(address):
    verdict = one(address)
    assert (verdict.decision, verdict.reason, verdict.source_id) == ("known", None,
                                                                     "src-acme-docs")


def test_a_registered_row_with_a_trailing_slash_is_known_without_it():
    assert one("https://docs.acme.example/guide").source_id == "src-acme-guide"
    assert one("https://docs.acme.example/guide/").source_id == "src-acme-guide"


@pytest.mark.parametrize("address", [
    "https://docs.acme.example/Models",
    "https://docs.acme.example/models//",
    "https://docs.acme.example/models?tab=tools",
])
def test_another_page_is_not_known(address):
    assert one(address).decision == "candidate"


def test_an_escape_of_a_reserved_character_is_another_page():
    rows = {s.id: s for s in [source("a", "https://docs.acme.example/a&b"),
                              source("q", "https://docs.acme.example/models?tab=tools")]}
    assert one("https://docs.acme.example/a%26b", sources=rows).decision == "candidate"
    assert one("https://docs.acme.example/models?tab%3Dtools", sources=rows).decision == "candidate"
    assert one("https://docs.acme.example/models?tab=%74ools", sources=rows).source_id == "q"


def test_a_percent_sign_that_begins_no_escape_leaves_the_page_as_written():
    """Decoding ``%35`` in ``x%2%35`` would spell ``x%25``, the registered page ``x%``."""
    rows = {s.id: s for s in [source("a", "https://docs.acme.example/x%25"),
                              source("q", "https://docs.acme.example/models?tab=%25")]}
    assert one("https://docs.acme.example/x%2%35", sources=rows).decision == "candidate"
    assert one("https://docs.acme.example/models?tab=%2%35", sources=rows).decision == "candidate"
    assert one("https://docs.acme.example/x%25", sources=rows).source_id == "a"


def test_the_fourth_allowed_address_is_over_the_rung_limit():
    assert MAX_PAGES_PER_RUNG == 3
    out = verdicts([
        "https://docs.acme.example/a",
        "https://elsewhere.example/b",
        "https://docs.acme.example/models",
        "https://excluded.example/c",
        "https://docs.acme.example/d",
        "https://docs.acme.example/guide",
        "https://docs.acme.example/e",
        "https://elsewhere.example/f",
        "https://acmewiki.example/g",
    ])
    assert [(v.decision, v.reason) for v in out] == [
        ("candidate", None),
        ("skipped", "new_host"),
        ("known", None),
        ("skipped", "excluded_source"),
        ("candidate", None),
        ("skipped", "over_rung_limit"),
        ("skipped", "over_rung_limit"),
        ("skipped", "new_host"),
        ("skipped", "host_unclassed"),
    ]
    assert out[5].source_id is None
    assert [v.address for v in out][5] == "https://docs.acme.example/guide"


def test_an_excluded_source_is_never_a_candidate():
    guard = ExcludedSources(hosts=("acme.example",))
    out = verdicts(["https://docs.acme.example/models", "https://docs.acme.example/new",
                    "https://acme.example/blog/widget-7b", "https://hub.example/acme/x",
                    "https://docs.acme.example\\@elsewhere.example/x",
                    "https://@docs.acme.example/x"],
                   guard=guard)
    assert [v.reason for v in out] == ["excluded_source"] * 3 + [None, "new_host",
                                                                 "excluded_source"]


def test_with_no_locations_every_address_not_excluded_is_a_new_host():
    out = verdicts(["https://docs.acme.example/models", "https://docs.acme.example/new",
                    "https://excluded.example/x"], locs=())
    assert [v.reason for v in out] == ["new_host", "new_host", "excluded_source"]


def test_judge_returns_frozen_verdicts_in_order():
    out = verdicts(["https://docs.acme.example/b", "https://docs.acme.example/a"])
    assert isinstance(out, tuple) and all(isinstance(v, Verdict) for v in out)
    assert [v.address for v in out] == ["https://docs.acme.example/b",
                                        "https://docs.acme.example/a"]
    with pytest.raises(AttributeError):
        out[0].decision = "known"
