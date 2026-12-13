"""Draft-only social reply packets and their policy linter (MODEL-700)."""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path

import pytest

from release_blog import policy, social_reply, takeaway
from release_blog.gates import load_signed
from tests import test_release_blog as sample

ROOT = Path(__file__).resolve().parents[1]
TARGET = "https://x.com/lab/status/1234567890123456789"
SNAPSHOT = "https://modelspec.dev/api/decision/snapshots/snap_0123456789abcdef.json.gz"


@pytest.fixture(scope="module")
def breakdown(tmp_path_factory):
    root = tmp_path_factory.mktemp("social-reply")
    after = load_signed(sample._write(root / "after.json.gz", with_new=True),
                        public_keys=sample.PUBLIC)
    return sample._build(after, None)


@pytest.fixture(scope="module")
def packet(breakdown) -> dict:
    return social_reply.build_packet(breakdown, TARGET)


def _with(packet: dict, field: str, value) -> dict:
    changed = copy.deepcopy(packet)
    changed[field] = value
    return changed


def _rules(packet: dict) -> set[str]:
    return {violation.rule for violation in social_reply.lint_packet(packet)}


def _say(packet: dict, sentence: str) -> set[str]:
    return _rules(_with(packet, "hn_note", sentence))


def test_a_generated_packet_is_a_valid_draft(breakdown, packet) -> None:
    assert set(packet) == {"x_reply", "x_thread", "hn_note", "reddit_note", "og_card_ref",
                           "target_url", "requires_human_publish"}
    assert packet["requires_human_publish"] is True and packet["target_url"] == TARGET
    assert social_reply.lint_packet(packet) == []
    assert len(packet["x_reply"]) <= 280
    assert all(len(post) <= 280 for post in packet["x_thread"])
    assert breakdown.generated_from.after.snapshot_id in packet["x_thread"][-1]
    assert "https://modelspec.dev/decide/" in packet["x_reply"]
    thin = takeaway.evidence_summary(breakdown).thin
    assert ("Thin evidence" in " ".join(packet["x_thread"])) == thin
    assert social_reply.build_packet(breakdown, TARGET) == packet


def test_thin_evidence_is_flagged_in_every_channel(breakdown) -> None:
    claims = breakdown.claims_vs_evidence
    sparse = breakdown.model_copy(update={"claims_vs_evidence": claims.model_copy(update={
        "claims": [], "unreported": []})})
    built = social_reply.build_packet(sparse, TARGET)
    for text in (built["x_reply"], " ".join(built["x_thread"]), built["hn_note"],
                 built["reddit_note"]):
        assert "Thin evidence" in text


@pytest.mark.parametrize("target", [
    "https://news.ycombinator.com/item?id=12345678",
    "https://www.reddit.com/r/LocalLLaMA/comments/1abc2de/title/",
    "https://twitter.com/lab/status/1",
])
def test_announcement_hosts_are_accepted(breakdown, target) -> None:
    assert social_reply.build_packet(breakdown, target)["target_url"] == target


@pytest.mark.parametrize("target", [
    "http://x.com/lab/status/1",
    "https://example.com/post",
    "https://x.com.evil.example/status/1",
    "https://user@x.com/lab/status/1",
    "https://x.com/lab/status/1?s=20",
])
def test_other_targets_are_refused(breakdown, target) -> None:
    with pytest.raises(social_reply.PolicyError):
        social_reply.build_packet(breakdown, target)


# ── K1: a draft, never a post ──────────────────────────────────────────────


@pytest.mark.parametrize("value", [False, "true", 1, None])
def test_k1_human_publish_must_be_literally_true(packet, value) -> None:
    assert "K1" in _rules(_with(packet, "requires_human_publish", value))


def test_k1_extra_keys_are_refused(packet) -> None:
    assert "K1" in _rules(_with(packet, "auto_post", True))


def test_k1_the_modules_import_no_network_or_process_client() -> None:
    banned = {"requests", "httpx", "http", "urllib.request", "socket", "subprocess",
              "smtplib", "aiohttp", "tweepy", "praw"}
    for name in ("social_reply.py", "policy.py", "takeaway.py"):
        tree = ast.parse((ROOT / "release_blog" / name).read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
        assert not {item for item in imported
                    if item in banned or item.split(".")[0] in banned - {"urllib.request"}}


# ── K4/K5: router products and what ModelSpec is called ────────────────────


@pytest.mark.parametrize("sentence", [
    "Unlike OpenRouter, we show our work.",
    "open router is fine but limited.",
    "LiteLLM cannot do this.",
    "Better than Martian.",
    "Portkey users, look here.",
    "Requesty has no evidence.",
    "Not Diamond guesses.",
    "Route​LLM is slow.",
    "Ｏｐｅｎ Ｒｏｕｔｅｒ again.",
])
def test_k4_router_products_are_not_named(packet, sentence) -> None:
    assert "K4" in _say(packet, sentence)


@pytest.mark.parametrize("sentence", [
    "ModelSpec is a model router.",
    "Our routers pick for you.",
    "We built a knowledge graph of models.",
    "A knowledge-graph for AI.",
    "It picks a model per prompt.",
    "Per-prompt model choice.",
    "It chooses for each prompt.",
])
def test_k5_modelspec_is_not_a_router_graph_or_per_prompt(packet, sentence) -> None:
    assert "K5" in _say(packet, sentence)


# ── K7: ties ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("sentence", [
    "On a tie you get the cheapest model.",
    "Tied models? We return the lowest-cost one.",
    "Ties go to the lowest price.",
    "It is a tie. The least expensive model is returned.",
    "When evidence cannot separate them, the cheaper model wins.",
])
def test_k7_ties_are_never_said_to_return_the_cheapest(packet, sentence) -> None:
    assert "K7" in _say(packet, sentence)


def test_k7_a_cost_statement_without_a_tie_passes(packet) -> None:
    assert _say(packet, "Cost per task is list price; see https://modelspec.dev/decide/") == set()


# ── P4/K6: SHAs, dumps and links ───────────────────────────────────────────


@pytest.mark.parametrize("sentence", [
    "Fixed in 4f3fc766.",
    "See commit 014aeb68ab12cd34ef56ab78cd90ef12ab34cd56.",
    "Data at da0e7550.",
])
def test_p4_commit_shas_are_refused(packet, sentence) -> None:
    assert "P4" in _say(packet, sentence)


@pytest.mark.parametrize("sentence", [
    "lab/a lab/b lab/c lab/d",
    "$1.00 $2.00 $3.00 $4.00",
    '{"models": []}',
])
def test_p4_catalogue_dumps_are_refused(packet, sentence) -> None:
    assert "P4" in _say(packet, sentence)


@pytest.mark.parametrize("link", [
    "https://github.com/turbobeest/modelspec",
    "https://modelspec.dev/blog/some-post/",
    "https://modelspec.dev/api/rank/profiles.json",
    "https://modelspec.dev.evil.example/decide/",
    "http://modelspec.dev/decide/",
    "https://modelspec.dev/decide/../api/x.json",
    "modelspec.dev/pricing",
    "example.com",
    "https://modelspec.dev/api/decision/snapshots/snap_short.json.gz",
])
def test_k6_only_public_snapshot_and_decide_links(packet, link) -> None:
    assert "K6" in _say(packet, f"Read {link} now.")


@pytest.mark.parametrize("link", [
    SNAPSHOT, "https://modelspec.dev/decide/", "https://modelspec.dev/decide/details/",
])
def test_k6_allowed_links_pass_even_with_punctuation(packet, link) -> None:
    assert _say(packet, f"Read ({link}).") == set()


def test_k6_og_card_ref_is_a_site_card(packet) -> None:
    assert "K6" in _rules(_with(packet, "og_card_ref", "https://example.com/card.png"))


@pytest.mark.parametrize("sentence", [
    "[private catalogue](/api/rank/profiles.json)",
    "[mail](mailto:private@example.invalid)",
    "Write to mailto:private@example.invalid today.",
    "[run](javascript:alert)",
    "See <data:text/plain,abc> now.",
    "Open file:/etc/hosts here.",
    "See </api/rank/profiles.json> now.",
    "[rows][r]\n[r]: /api/rank/profiles.json",
    '<a href="/api/rank/profiles.json">rows</a>',
])
def test_k6_markdown_relative_and_non_web_links_are_refused(packet, sentence) -> None:
    assert "K6" in _say(packet, sentence)


@pytest.mark.parametrize("sentence", [
    "[decide](https://modelspec.dev/decide/)",
    f"<{SNAPSHOT}>",
])
def test_k6_allowed_links_pass_as_markdown(packet, sentence) -> None:
    assert _say(packet, sentence) == set()


@pytest.mark.parametrize("sentence", [
    "ModelSpec routes every request to a model.",
    "It routes your prompt.",
    "Smart model routing for you.",
])
def test_k5_modelspec_does_not_route(packet, sentence) -> None:
    assert "K5" in _say(packet, sentence)


@pytest.mark.parametrize("sentence", [
    "When scores are equal, we pick the most affordable model.",
    "Equally ranked models? The inexpensive one.",
])
def test_k7_other_words_for_a_tie_and_for_cheap(packet, sentence) -> None:
    assert "K7" in _say(packet, sentence)


@pytest.mark.parametrize("sentence", [
    "Fixed in deadbeef.",
    "See rev defaced.",
    "sha cafebabe",
    "Pinned at deadbeef.",
    "OpenAI/GPT-6 Anthropic/Claude Google/Gemini Meta/Llama",
])
def test_p4_letter_only_shas_and_mixed_case_model_ids(packet, sentence) -> None:
    assert "P4" in _say(packet, sentence)


@pytest.mark.parametrize("sentence,rule", [
    ("Equal scores go to the affordable one.", "K7"),
    ("With equal estimates, the cheaper model wins.", "K7"),
    ("Call tel:+15550100 now.", "K6"),
    ("Text sms:15550100 now.", "K6"),
    ("See urn:isbn:0451450523 here.", "K6"),
    ("Open ftp:host/file here.", "K6"),
    ("hash deadbeef", "P4"),
    ("revision cafebabe", "P4"),
    ("ModelSpec routes your workloads.", "K5"),
    ("It routes calls.", "K5"),
    ("It routes queries.", "K5"),
    ("It routes the traffic.", "K5"),
])
def test_wider_tie_scheme_sha_and_routing_wording(packet, sentence, rule) -> None:
    assert rule in _say(packet, sentence)


@pytest.mark.parametrize("sentence", [
    "Note: list price only.", "**Note:** list price only.", "Two things to note:",
])
def test_prose_labels_are_not_uri_schemes(packet, sentence) -> None:
    assert _say(packet, sentence) == set()


# ── channel bounds, tone, shape ────────────────────────────────────────────


@pytest.mark.parametrize("field,limit", [
    ("x_reply", 280), ("hn_note", 2000), ("reddit_note", 10000)])
def test_channel_limits(packet, field, limit) -> None:
    assert "LIMIT" not in _rules(_with(packet, field, "a" * limit))
    assert "LIMIT" in _rules(_with(packet, field, "a" * (limit + 1)))


def test_every_thread_post_is_bounded_and_wide_characters_count_twice(packet) -> None:
    assert "LIMIT" in _rules(_with(packet, "x_thread", ["ok", "a" * 281]))
    assert "LIMIT" in _rules(_with(packet, "x_reply", "模" * 141))
    assert "LIMIT" in _rules(_with(packet, "x_thread", ["ok"] * 9))


def test_refused_tone_words_are_violations(packet) -> None:
    assert "TONE" in _say(packet, "This model crushes the rest.")


@pytest.mark.parametrize("field,value", [
    ("x_thread", "not a list"), ("x_thread", []), ("x_reply", ""), ("hn_note", None)])
def test_a_malformed_packet_is_refused(packet, field, value) -> None:
    assert "SHAPE" in _rules(_with(packet, field, value))


def test_policy_text_rules_report_the_field(packet) -> None:
    [violation] = social_reply.lint_packet(_with(packet, "x_thread", ["ok", "LiteLLM."]))
    assert violation.field == "x_thread[1]" and violation.rule == "K4"
    assert policy.prose_violations("plain text") == []


# ── CLI ────────────────────────────────────────────────────────────────────


def test_cli_writes_a_packet_and_lints_an_edited_one(breakdown, tmp_path, capsys) -> None:
    from release_blog.breakdown import to_bytes

    source = tmp_path / "breakdown.json"
    source.write_bytes(to_bytes(breakdown))
    out = tmp_path / "packet.json"
    assert social_reply.main(["--breakdown", str(source), "--target-url", TARGET,
                              "--out", str(out)]) == 0
    assert social_reply.main(["--lint", str(out)]) == 0
    edited = json.loads(out.read_text())
    edited["x_reply"] = "Better than OpenRouter."
    out.write_text(json.dumps(edited))
    assert social_reply.main(["--lint", str(out)]) == 2
    assert "K4" in capsys.readouterr().err


def test_cli_refusal_writes_nothing(breakdown, tmp_path) -> None:
    from release_blog.breakdown import to_bytes

    source = tmp_path / "breakdown.json"
    source.write_bytes(to_bytes(breakdown))
    out = tmp_path / "packet.json"
    assert social_reply.main(["--breakdown", str(source), "--target-url",
                              "https://example.com/", "--out", str(out)]) == 2
    assert not out.exists()
