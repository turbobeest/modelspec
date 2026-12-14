"""Subscription vendor layout and plan-fact extractors."""

from __future__ import annotations

import re
from dataclasses import field

from decision.registry import default as default_registry
from .subscription_cards import _card_lines, _plan_scope, _sentences, _without_aliases
from ..identity import _published_subject, normalise_name
from ..models import Claim, Reading

_TIMES = {"two": 2, "four": 4, "five": 5, "six": 6, "ten": 10, "fourteen": 14, "twenty": 20}
_MULTIPLE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:[x×](?![a-z0-9])|times\b)|\b(two|four|five|six|ten|"
    r"fourteen|twenty)\s+times\b", re.IGNORECASE)
_BASE = re.compile(
    r"(?:\bthan\b|\bvs\.?|^\s*(?=the\b))\s*(?:the\s+)?([A-Z][A-Za-z0-9$ ]*?)"
    r"(?:'s\b|\s+plan\b|\s+limits?\b|\s*[.,;:*]|\s*$)")


def _multiples(provider: str, clause: str) -> list[tuple[float, str | None]]:
    """(multiplier, base plan id) for each "5x ... than Plus" or "five times the Pro
    plan's" in ``clause``. The base plan id is the provider's plan whose ID is the
    base's name: "AI Pro" is ``<provider>/subscription/ai-pro``."""
    out = []
    for m in _MULTIPLE.finditer(clause):
        number = float(m.group(1)) if m.group(1) else float(_TIMES[m.group(2).casefold()])
        tail = clause[m.end():]
        tail = re.sub(r"^\s*(?:(?:more|higher)\s+)?(?:usage\s+)?(?:limits\s+)?", " ", tail,
                      flags=re.IGNORECASE)
        base = _BASE.search(tail)
        plan = (f"{provider}/subscription/{normalise_name(base.group(1)).replace(' ', '-')}"
                if base else None)
        out.append((number, plan))
    return out


#: A five-hour allowance window, as providers write it.
_FIVE_HOURS = re.compile(r"\b(?:five|5)[- ]hours?\b", re.IGNORECASE)
_NOT_A_WINDOW = re.compile(r"\bno (?:five|5)[- ]hour|\bhours? per week\b", re.IGNORECASE)

#: Words that name where a plan can be used (MODEL-200's surfaces).
_SURFACE_WORDS = (
    (re.compile(r"\bweb\b", re.IGNORECASE), "chat_app"),
    (re.compile(r"\bdesktop\b", re.IGNORECASE), "desktop_app"),
    (re.compile(r"\b(?:mobile|iOS|Android)\b", re.IGNORECASE), "mobile_app"),
    (re.compile(r"\bClaude Code\b"), "coding_tool:claude-code"),
    (re.compile(r"\bCodex\b.*\bCLI\b|\bCLI\b.*\bCodex\b"), "coding_tool:codex-cli"),
    (re.compile(r"\bCopilot CLI\b"), "coding_tool:copilot-cli"),  # MODEL-205
)
#: Read only in a paragraph that opens with the plan's own list sentence
#: (``_vendor_layouts``): other providers' pages name Cursor as a place their own
#: tool runs ("VS Code, Cursor and other VS Code forks"), which is not a surface.
#: "Cursor Models" and the like are not the editor.
_VENDOR_SURFACE_WORDS = (
    *_SURFACE_WORDS,
    (re.compile(r"\bCursor\b(?!\s+(?:Models|Token|Router|SDK|CLI|for\s+iOS))"),
     "coding_tool:cursor"),
)


#: A sentence that opens with a list of plans and "include(s)": "Pro, Pro Plus, and
#: Ultra include unlimited tab completions", "Pro includes GPT-5.6 Terra, ...".
_LISTED_PLANS = re.compile(
    r"^(?P<plans>[A-Z][^.:;]{0,80}?)\s+(?:also\s+)?includes?\s+(?P<rest>.+?)\.?$")


def _listed_plan_sentences(claim: Claim, lines: list[str]) -> list[tuple[str, str, str, str]]:
    """(subject, paragraph, sentence, inclusion) for each sentence whose opening
    list of plans names the claim's plan exactly ("Pro" is not "Pro+")."""
    out = []
    for line in lines:
        for sentence in _sentences(line):
            m = _LISTED_PLANS.match(sentence)
            if not m:
                continue
            plans = [p.strip() for p in re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group("plans"))
                     if p.strip()]
            if all(len(p.split()) <= 3 for p in plans):
                out.extend((published, line, sentence, m.group("rest")) for plan in plans
                           if (published := _published_subject(plan, claim.names)))
    return out


def _pool_models(pool: str, lines: list[str]) -> list[str]:
    """The models a usage pool covers: those "The <pool> pool includes ..." names, and
    the rows of the first table after a heading that is the pool's name."""
    out: list[str] = []
    named = re.compile(rf"^The {re.escape(pool)} pool includes (.+?)\.?$", re.IGNORECASE)
    for line in lines:
        for sentence in _sentences(line):
            if m := named.match(sentence):
                out += [s.strip() for s in re.split(r",|\band\b", m.group(1)) if s.strip()]
    for i, line in enumerate(lines):
        if line.casefold() != pool.casefold():
            continue
        rows: list[str] = []
        for later in lines[i + 1:]:
            if "|" in later:
                rows.append(later.split("|", 1)[0].strip())
            elif rows:
                break
        out += [row for row in rows if normalise_name(row) not in {"", "name"}]
        break
    return out


def _vendor_layouts(claim: Claim, text: str) -> list[Reading]:
    """The layouts of the subscription-only vendors' plan pages (MODEL-205).

    * a sentence opening with a list of plans and "include(s)": what follows is what
      those plans include (models, allowance, agent use), and the surfaces its
      paragraph names are where they work;
    * a plan-column table whose cells are "Included" or "Not included" (GitHub
      Docs, read with the ``html-icon-labels`` normaliser): the rows the plan's
      column includes are the models it covers;
    * a plan's row in a table: each cell is read with its column heading
      ("Total monthly AI credits: 1,500"), and a price "per month" is monthly;
    * a plan table whose pool columns say "Included" (Cursor's "Cursor Models",
      "Other Models"): the plan covers each included pool's models;
    * a plan card ending in "Get <plan>": the lines after its price are its features.

    Plan names are matched exactly, case aside, so a sibling ("Copilot Pro+" beside
    "Copilot Pro") never confirms the claim's plan.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    names = claim.names
    subject, field = claim.names[0], claim.field
    models = field == "offering.subscription.models_covered"
    wording = field in {"offering.subscription.usage_allowance",
                        "offering.subscription.programmatic_or_agent_use"}
    readings: list[Reading] = []

    for published, paragraph, sentence, rest in _listed_plan_sentences(claim, lines):
        if models:
            readings.append(Reading(subject=published, value=rest))
        if wording:
            readings.append(Reading(subject=published, value=sentence))
        if field == "offering.subscription.surfaces":
            found = sorted({s for word, s in _VENDOR_SURFACE_WORDS if word.search(paragraph)})
            if found:
                readings.append(Reading(subject=published, value=", ".join(found)))
    if field == "offering.subscription.programmatic_or_agent_use":
        readings += [Reading(subject=subject, value=s) for line in lines
                     for s in _sentences(line) if re.match(r"(?i)^all plans include\b", s)]

    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in [*lines, ""]:
        if "|" in line:
            current.append([cell.strip() for cell in line.split("|")])
        elif current:
            tables.append(current)
            current = []
    for table in tables:
        header, rows = table[0], table[1:]
        if models:
            for j in (j for j, cell in enumerate(header) if _published_subject(cell, names)):
                cells = [normalise_name(row[j]) for row in rows if j < len(row)]
                if cells and set(cells) <= {"included", "not included"}:
                    included = [row[0] for row in rows
                                if j < len(row) and normalise_name(row[j]) == "included"]
                    readings.append(Reading(subject=header[j], value=", ".join(included)))
        for row in rows:
            if not row or not (published := _published_subject(row[0], names)):
                continue
            pairs = [(h, c) for h, c in zip(header[1:], row[1:]) if h and c]
            if field == "offering.subscription.usage_allowance":
                readings += [Reading(subject=published, value=f"{h}: {c}") for h, c in pairs]
            if field == "offering.subscription.billing_period" and any(
                    re.search(r"[$¥]\s?[0-9]", c)
                    and re.search(r"(?i)\bper (?:\w+ ){0,3}month\b|/\s*mo\b", f"{h} {c}")
                    for h, c in pairs):
                readings.append(Reading(subject=published, value="monthly"))
            if normalise_name(header[0]) == "plan":
                pools = [h for h, c in pairs if normalise_name(c) == "included"]
                covered = [m for pool in pools for m in _pool_models(pool, lines)]
                if models and covered:
                    readings.append(Reading(subject=published,
                                            value=", ".join(dict.fromkeys(covered))))
                if field == "offering.subscription.usage_allowance" and pools:
                    readings += [Reading(subject=published, value=s) for line in lines
                                 for s in _sentences(line) if "usage pools" in s.casefold()]

    if wording:
        for i, line in enumerate(lines):
            get = re.fullmatch(r"(?i)Get\s+(.+)", line)
            if not get or not (published := _published_subject(get.group(1), names)):
                continue
            # The card's own price: walking back past another card's "Get ..." line
            # would borrow that card's price and features, so a card with no price of
            # its own gives no reading.
            price = None
            for j in range(i - 1, max(-1, i - 25), -1):
                if re.search(r"[$¥]\s?[0-9]", lines[j]):
                    price = j
                    break
                if re.match(r"(?i)^get \S", lines[j]):
                    break
            if price is not None:
                readings += [Reading(subject=published, value=later)
                             for later in lines[price + 1:i]]
    return readings


def _plan_facts(claim: Claim, text: str) -> list[Reading]:
    """MODEL-200's plan facts, read from text scoped to the plan (MODEL-201)."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    aliases = claim.names
    field = claim.field
    provider = claim.subject.split("/", 1)[0]
    readings: list[Reading] = []

    if field in {"offering.subscription.usage_allowance",
                 "offering.subscription.programmatic_or_agent_use"}:
        readings += [Reading(subject=published, value=line)
                     for published, line in _card_lines(lines, aliases)]
        for line in lines:
            label, sep, statement = line.partition(":")
            if sep and statement.strip() and (published := _published_subject(label, aliases)):
                readings.append(Reading(subject=published, value=line))

    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in [*lines, ""]:
        if "|" in line:
            current.append([cell.strip().rstrip("*") for cell in line.split("|")])
        elif current:
            tables.append(current)
            current = []
    columns_of = [
        (table, [j for j, cell in enumerate(table[0]) if _published_subject(cell, aliases)])
        for table in tables
    ]

    if field == "offering.subscription.families_covered":
        families = default_registry().families()
        for table, columns in columns_of:
            for column in columns:
                covered = []
                for row in table[1:]:
                    label = normalise_name(row[0])
                    matched = [f.id for f in families
                               if normalise_name(f.name) == label
                               or normalise_name(f.name).endswith(" " + label)]
                    cell = normalise_name(row[column]) if column < len(row) else ""
                    if len(matched) == 1 and cell not in {"", "no", "usage credits", "n a"}:
                        covered.append(matched[0])
                if covered:
                    readings.append(Reading(subject=table[0][column], value=", ".join(covered)))
        return readings

    scope = _plan_scope(claim, lines)
    if field == "offering.subscription.allowance.window":
        quota = [(table[0][j], row[j]) for table, columns in columns_of for row in table[1:]
                 if normalise_name(row[0]) in {"quota", "quota windows"}
                 for j in columns if j < len(row)]
        for published, piece in [*scope, *quota]:
            if _FIVE_HOURS.search(piece) and not _NOT_A_WINDOW.search(piece):
                readings.append(Reading(subject=published, value="five hours"))
                break
    if field in {"offering.subscription.allowance.multiplier",
                 "offering.subscription.allowance.relative_to"}:
        tier = [(published, f"{m.group(1)} {m.group(2)}") for line in lines
                if (m := re.match(r"^\$\s?[0-9.]+\s*/\s*month:\s*(\d+x)\s*(.*)$", line,
                                  re.IGNORECASE))
                and (published := _published_subject(m.group(1), aliases))]
        own = _plan_scope(claim, lines, tiers_only=True)
        for published, clause in [*((name, _without_aliases(c, claim.names)) for name, c in own),
                                  *tier]:
            for number, plan in _multiples(provider, clause):
                if plan is None:
                    continue  # a multiple of nothing named ("Max 5x and 20x plans")
                value = plan if field.endswith("relative_to") else f"{number:g}"
                readings.append(Reading(subject=published, value=value))
    if field == "offering.subscription.surfaces":
        # Every surface the plan's text names: a surface it does not name is absent,
        # so a claim missing one the page names is wrong, not partial.
        found = sorted({surface for _, sentence in scope
                        for word, surface in _SURFACE_WORDS if word.search(sentence)})
        if found:
            readings.append(Reading(subject=scope[0][0], value=", ".join(found)))
    return readings
