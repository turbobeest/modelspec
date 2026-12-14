"""Subscription plan card and scope parsers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import field

from ..identity import _published_subject, normalise_name
from ..models import Claim, Reading

#: An amount in a currency symbol; ``$ 50``, ``$117.6`` and ``¥99`` included.
_AMOUNTS = {symbol: re.compile(re.escape(symbol) + r"\s?([0-9][0-9,]*(?:\.[0-9]+)?)")
            for symbol in ("$", "¥")}
_PLAN_LABEL = re.compile(r"(?i)(?:monthly|annual) plan:?\s*$")


def _priced(text: str, symbol: str = "$") -> list[tuple[str, str | None]]:
    """Each amount in ``symbol`` in ``text`` with the billing period its own words give.

    An amount's words run to the next amount; a "Monthly plan:" or "Annual plan:"
    label just before it belongs to it. "per month, billed annually" is annual.
    """
    found = list(_AMOUNTS[symbol].finditer(text))
    out = []
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        words = _PLAN_LABEL.sub("", text[m.end():end].split("|", 1)[0])
        label = _PLAN_LABEL.search(text[:m.start()])
        words = (label.group(0) if label else "") + words
        period = ("annual" if re.search(r"(?i)annual|/\s*y(?:ea)?r\b|per year", words)
                  else "monthly" if re.search(r"(?i)month|/\s*(?:user/)?mo\b", words)
                  else None)
        out.append((m.group(1).replace(",", ""), period))
    return out


def _price_readings(subject: str, field: str, text: str) -> list[Reading]:
    """Prices and periods for one plan from ``text``. When the plan publishes a
    monthly price, its annual rate is not read as the plan's price. A dollar price
    is read only from dollars and a yuan price only from yuan."""
    if field == "offering.subscription.billing_period":
        # As for the price: a plan that publishes a monthly price is billed monthly;
        # its annual option does not make "annual" a reading for it.
        periods = {p for symbol in _AMOUNTS for _, p in _priced(text, symbol) if p}
        period = "monthly" if "monthly" in periods else next(iter(periods), None)
        return [Reading(subject=subject, value=period)] if period else []
    symbol = {"offering.subscription.price": "$", "offering.subscription.price_cny": "¥"}.get(field)
    if symbol is None:
        return []
    priced = _priced(text, symbol)
    if symbol == "¥" and len({a for a, _ in priced}) > 1 and any(p is None for _, p in priced):
        return []
    monthly = [a for a, p in priced if p == "monthly"]
    amounts = monthly or [a for a, _ in priced]
    # A yuan monthly equivalent can also say "/month". Without billing labels,
    # distinct amounts cannot identify the plan's monthly subscription price.
    if symbol == "¥" and len(set(amounts)) > 1:
        return []
    return [Reading(subject=subject, value=a) for a in amounts]


def _model_list(cell: str) -> str:
    """A supported-models cell as a comma list: labels and qualifiers dropped."""
    cell = re.sub(r"(?i)only the following exact model versions are supported:|"
                  r"recommended models:|more models:|models not listed above are not "
                  r"supported\.?|\(vision\)", ",", cell)
    items = [i.strip() for i in re.split(r",|\band\b", cell) if i.strip()]
    return ", ".join(items)


#: A line that is page chrome, not plan content: a help centre's skip link, search
#: box and "Updated" stamp (MODEL-240).
_CHROME_LINE = re.compile(
    r"(?i)^(?:skip to (?:main )?content|search|updated (?:this|last) \w+|updated .+ ago)$")
#: A help centre's footer: nothing after it belongs to the article.
_FOOTER_LINE = re.compile(r"(?i)^(?:did this answer your question\??|related articles)$")


def _content_block(text: str) -> str:
    """The region without page chrome, so no reader offers a skip link or footer as
    a plan's value. A reader that finds nothing then says so, instead of reporting
    the page's first line as the value it found (MODEL-240)."""
    kept = []
    for line in text.splitlines():
        if _FOOTER_LINE.match(line.strip()):
            break
        if not _CHROME_LINE.match(line.strip()):
            kept.append(line)
    return "\n".join(kept)


#: "Premium seats: Team plan Premium seats include 6.25x the Pro plan's per-session
#: usage allowance and have a weekly usage limit…": what a labelled plan includes.
_INCLUDES = re.compile(r"\binclude[sd]?\s+(.+?)(?:\s+and\s+|[.;]?$)", re.IGNORECASE)


def _plan_cards(claim: Claim, text: str) -> list[Reading]:
    """Plan facts from generic plan-page layouts (MODEL-201).

    * a card: a line that is exactly the plan's name (markdown heading marks
      allowed), then within six lines its price line(s);
    * a tier line: "$199.99 / month: 20x higher usage limits vs. AI Pro", the tier
      named by its multiplier;
    * a table whose header names the plan as a column, or whose row starts with it;
    * a help article titled "What is the <plan>?", whose sentences are the plan's;
    * "All plans support A, B." and a "### Models" list, which apply to every plan
      on the page.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    aliases = claim.names
    subject, field = claim.names[0], claim.field
    readings: list[Reading] = []

    def heading(line: str) -> str | None:
        return _card_heading(line, aliases)

    for i, line in enumerate(lines):
        if not (published := heading(line)):
            continue
        window: list[str] = [line] if _PRICED_HEADING.match(line) else []
        for j in range(i + 1, min(len(lines), i + 7)):
            later = lines[j]
            if (later.startswith("#") or _PRICED_HEADING.match(later)
                    or (j + 1 < len(lines) and re.match(r"[$¥]\s?[0-9]", lines[j + 1])
                        and _plan_title_boundary(later, aliases))):
                break
            priced = "$" in later or "¥" in later
            if window and not (priced or later.startswith("/")):
                break
            if priced or (window and later.startswith("/")):
                window.append(later)
        readings += _price_readings(published, field, " ".join(window))

    for line in lines:
        m = re.match(r"^\$\s?([0-9.]+)\s*/\s*month:\s*(\d+x)\b\s*(.*)$", line,
                     re.IGNORECASE)
        if m and (published := _published_subject(m.group(2), claim.names)):
            readings += _price_readings(published, field, f"${m.group(1)}/month")
            if field == "offering.subscription.usage_allowance":
                readings.append(Reading(subject=published,
                                        value=f"{m.group(2)} {m.group(3)}".strip()))

    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in [*lines, ""]:
        if "|" in line:
            current.append([cell.strip() for cell in line.split("|")])
        elif current:
            tables.append(current)
            current = []
    for table in tables:
        columns = [j for j, cell in enumerate(table[0]) if _published_subject(cell, aliases)]
        for row in table[1:]:
            label = normalise_name(row[0])
            cells = [(table[0][j], row[j]) for j in columns if j < len(row)]
            if label == "price":
                for published, cell in cells:
                    readings += _price_readings(published, field, cell)
            elif label == "supported models" and field == "offering.subscription.models_covered":
                readings += [Reading(subject=n, value=_model_list(c)) for n, c in cells]
            elif label in {"quota", "quota windows"} \
                    and field == "offering.subscription.usage_allowance":
                readings += [Reading(subject=n, value=c) for n, c in cells]
            if published := _published_subject(row[0], aliases):
                prices = " | ".join(
                    f"{cell} {table[0][j] if j < len(table[0]) else ''}"
                    for j, cell in enumerate(row[1:], start=1))
                readings += _price_readings(published, field, prices)
                if field in {"offering.subscription.programmatic_or_agent_use",
                             "offering.subscription.usage_allowance"}:
                    readings += [Reading(subject=published, value=c) for c in row[1:] if c]

    # A help article about one plan ("What is the Enterprise plan?"): its sentences
    # are that plan's wording.
    title = next((m.group(1) for line in lines[:3]
                  if (m := re.match(r"^What is the (.+?)\?$", line))), None)
    if title and (published := _published_subject(title, aliases)):
        if field in {"offering.subscription.programmatic_or_agent_use",
                     "offering.subscription.usage_allowance"}:
            readings += [Reading(subject=published, value=sentence) for line in lines
                         for sentence in re.split(r"(?<=[.!?])\s+", line) if sentence]
        if field == "offering.subscription.usage_allowance":
            # A line labelled with this plan ("Premium seats: …") states its allowance.
            for line in lines:
                label, sep, statement = line.partition(":")
                if sep and (published := _published_subject(label, aliases)) \
                        and (m := _INCLUDES.search(statement)):
                    readings.append(Reading(subject=published, value=m.group(1)))
        if field == "offering.subscription.billing_period":
            # Only what the plan itself is billed by: a sentence about its seat,
            # plan or subscription ("Billed monthly in arrears" for usage is not).
            for line in lines:
                for sentence in re.split(r"(?<=[.!?])\s+|\s*\|\s*", line):
                    text_ = sentence.casefold()
                    if not re.search(r"\b(?:seats?|plans?|subscriptions?|priced)\b", text_):
                        continue
                    for word, period in (("billed annually", "annual"),
                                         ("billed monthly", "monthly")):
                        if word in text_:
                            readings.append(Reading(subject=published, value=period))

    if field == "offering.subscription.models_covered":
        for i, line in enumerate(lines):
            if m := re.match(r"^All plans support (.+?)\.?$", line):
                readings.append(Reading(subject=subject, value=m.group(1)))
            if re.match(r"^#+\s*Models$", line):
                listed = []
                for later in lines[i + 1:]:
                    if later.startswith("#"):
                        break
                    listed.append(later)
                readings.append(Reading(subject=subject, value=", ".join(listed)))
    return readings


#: A card heading that carries its own price: "Moderato — ¥99/month".
_PRICED_HEADING = re.compile(r"^\S.*?\s[—–-]\s*[$¥]\s?[0-9]")


def _card_heading(line: str, aliases: Sequence[str]) -> str | None:
    """A plan card's heading: the plan's name alone (markdown marks allowed), or its
    name followed by a dash and a price."""
    if published := _published_subject(line.lstrip("#").strip(), aliases):
        return published
    if _PRICED_HEADING.match(line):
        name = re.split(r"\s[—–-]\s", line, maxsplit=1)[0]
        return _published_subject(name, aliases)
    return None


def _plan_title_boundary(line: str, names: Sequence[str]) -> bool:
    """Close a price search at another plan title; this never binds a reading."""
    if _published_subject(line, names):
        return True
    candidate = normalise_name(line.replace("+", " plus "))
    # A name extended by a tier prefix or suffix is only a rejection signal.
    # Generic descriptions before a price, such as "Power use", remain content.
    return any(candidate.startswith(name + " ") or candidate.endswith(" " + name)
               for raw in names if (name := normalise_name(raw.replace("+", " plus "))))


def _card_lines(lines: list[str], aliases: Sequence[str]) -> list[tuple[str, str]]:
    """The lines of the plan's card after its price, up to the next card.

    The next card starts at a markdown heading, a priced heading, or a short line
    (three words or fewer, no amount) that a price follows within four lines.
    """
    out: list[tuple[str, str]] = []
    for i, line in enumerate(lines):
        if not (published := _card_heading(line, aliases)):
            continue
        priced = bool(_PRICED_HEADING.match(line))
        taken = 0
        for j in range(i + 1, min(len(lines), i + 40)):
            later = lines[j]
            has_amount = bool(re.search(r"[$¥]\s?[0-9]", later))
            if (later.startswith("#") or _PRICED_HEADING.match(later)
                    or (j + 1 < len(lines) and re.match(r"[$¥]\s?[0-9]", lines[j + 1])
                        and _plan_title_boundary(later, aliases))):
                break
            if not priced:
                priced = has_amount  # the card's price, a heading line included
                continue
            if (later.startswith("#") or _PRICED_HEADING.match(later)
                    or re.match(r"(?i)compare\b", later) or taken >= 15):
                break
            taken += 1
            short = len(later.split()) <= 3 and not has_amount and not re.search(r"[0-9]", later)
            # A short line with a bare price close after it is the next card's name;
            # a priced heading ("Allegretto — ¥199/month") ends the card itself.
            upcoming = next((n for n in lines[j + 1:j + 5] if re.search(r"[$¥]\s?[0-9]", n)), None)
            if short and upcoming is not None and not _PRICED_HEADING.match(upcoming):
                break
            out.append((published, re.sub(r"^[-*•]\s+", "", later)))
    return out


def _sentences(line: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", line.strip()) if s]


def _statement_subjects(statement: str, names: Sequence[str]) -> list[str]:
    """Published names in a clause's grammatical subject, never its predicate."""
    label, sep, _ = statement.partition(":")
    if sep and (published := _published_subject(label, names)):
        return [published]
    if inverse := re.fullmatch(r"(?i)Codex\s+is\s+(?:not\s+)?included\s+with\s+(.+?)\.?", statement):
        published = _published_subject(inverse.group(1), names)
        return [published] if published else []
    opening = re.sub(r"(?i)^(?:with|your|the)\s+", "", statement.strip())
    subject = re.split(
        r"(?i)\s+(?:also\s+)?(?:include[sd]?|unlock[sd]?|uses?|costs?|has|have|"
        r"is|are|doesn't|don't|does|do|will|can|no longer|never|covers?|provides?|offers?)\b|,",
        opening, maxsplit=1,
    )[0]
    candidates = [part.strip() for part in re.split(r"(?i)\s+(?:and|or)\s+|,\s*", subject)]
    found = []
    for candidate in candidates:
        plan_noun = re.search(r"(?i)\s+plans?$", candidate)
        variants = [candidate, candidate[:plan_noun.start()]] if plan_noun else [candidate]
        for variant in variants:
            if published := _published_subject(variant, names):
                found.append(published)
                break
    return list(dict.fromkeys(found))


def _plan_scope(claim: Claim, lines: list[str], *, articles: bool = True,
                tiers_only: bool = False) -> list[tuple[str, str]]:
    """Sentences and clauses that speak for the claim's plan.

    * every sentence of a help article titled "What is the <plan>?", unless
      ``articles`` is false (an article about a plan family also speaks for each
      of its tiers, so a tier's own number must come from a clause naming it);
    * a clause naming a distinctive alias (two words or more, such as "Max 5x" or
      "Pro $100"; a clause is split at ", while" and ";");
    * a sentence naming a one-word alias followed by "plan" or "plans" ("With Pro
      and Max plans, ...");
    * a sentence about "each plan", "every plan" or "all plans".

    ``tiers_only`` keeps only clauses naming a tier: a distinctive alias that is
    not a family name ("Team plan", "Max plan"), which sibling tiers share. It is
    what a tier's own number (a multiplier) is read from.
    """
    names = tuple(name for name in claim.names if not tiers_only
                  or (len(normalise_name(name).split()) >= 2
                      and not re.search(r"(?i) plans?$", name)))
    title = next((m.group(1) for line in lines[:3]
                  if (m := re.match(r"^What is the (.+?)\?$", line))), None)
    if articles and not tiers_only and title and (published := _published_subject(title, names)):
        return [(published, s) for line in lines for s in _sentences(line)]
    scoped: list[tuple[str, str]] = []
    for line in lines:
        for sentence in _sentences(line):
            normal = normalise_name(sentence)
            if not tiers_only and re.match(r"(?:each|every|all) (?:\w+ )?plans?\b", normal):
                scoped.append((claim.names[0], sentence))
                continue
            for clause in re.split(r",\s*while\s+|;\s+", sentence):
                # A label can introduce another sentence's scoped clause.
                clauses = [clause, clause.partition(":")[2]] if ":" in clause else [clause]
                for piece in clauses:
                    scoped.extend((published, piece)
                                  for published in _statement_subjects(piece, names))
    return scoped


def _without_aliases(clause: str, names: Sequence[str]) -> str:
    for name in sorted(names, key=len, reverse=True):
        clause = re.sub(re.escape(name), " ", clause, flags=re.IGNORECASE)
    return clause
