"""Subscription page extractor and availability readers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from decision.model import DETERMINISTIC, VerificationActor
from ..catalogue import _covered_model_matches
from ..comparison import _FALSE
from .key_value import _HTML_TAG
from .subscription_cards import (
    _PRICED_HEADING,
    _card_heading,
    _content_block,
    _plan_cards,
    _plan_scope,
    _sentences,
    _statement_subjects,
)
from .subscription_layouts import _plan_facts, _vendor_layouts
from ..identity import _published_subject, normalise_name
from ..models import Claim, ExtractorError, Reading, VERIFY_AGENT

class SubscriptionPageExtractor:
    """Read consumer-plan facts from plan cards and comparison tables."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="subscription-page@1")

    @staticmethod
    def quote_candidates(claim: Claim, text: str) -> list[Reading]:
        """Possible recrawl replacements, each requiring separate verification."""
        if claim.field != "offering.subscription.coverage_quote":
            raise ExtractorError("not a coverage quote")
        if _HTML_TAG.search(text.replace("<API Key>", "")):
            return []
        lines = [line.strip().lstrip("#").strip() for line in _content_block(text).splitlines()
                 if line.strip()]
        candidates = [*lines, *(s for line in lines for s in _sentences(line)),
                      *(c.strip() for line in lines if "|" in line for c in line.split("|"))]
        candidates += ["\n".join(lines[i:i + n]) for n in range(2, 9)
                       for i in range(len(lines) - n + 1)]
        return [Reading(subject=claim.names[0], value=c)
                for c in dict.fromkeys(candidates) if c]

    def accepts(self, text: str) -> bool:
        return self._accepts_layout(text) or bool(re.search(
            r"(?im)\bavailability\b|"
            r"\bnew (?:subscribers|subscriptions|customers|buyers|purchases?|"
            r"sign[- ]ups?|signups)\b|"
            r"\bexisting subscribers\b|\b(?:no longer|not) offered to new\b|"
            r"\bplan\b.{0,80}\bretired\b|"
            r"^\s*retired\.?\s*$|\bdiscontinued for all subscribers\b|\bare legacy plans\b",
            text,
        ))

    def _accepts_layout(self, text: str) -> bool:
        """The established page layouts for every other subscription facet."""
        return bool(re.search(
            r"(?im)(?:\$[0-9.]+/(?:month|year)|billing cycle\s*\||plan\s*\|\s*limit|"
            r"everything in .+?, plus|\bcodex\b|claude code|more usage than pro|"
            r"google ai studio|\$\s?[0-9.]+\s*(?:/\s*(?:user/)?mo|per (?:member|user|seat))|"
            r"^\$[0-9.]+$|^all plans support |^supported models \||^#+ models$|"
            # MODEL-201's plan-fact layouts: a plans table with no price in it, a
            # yuan price, a plan's help article, a per-plan statement, a tier page.
            r"^(?:features|plan)\s*\||¥\s?[0-9]|^what is the .+ plan\?$|"
            r"\beach plan is\b|^quota windows\s*\||\bsupergrok\b)",
            text,
        ))

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        if not claim.field.startswith("offering.subscription."):
            raise ExtractorError("not a subscription claim")
        if claim.field == "offering.subscription.surfaces" and isinstance(claim.value, list) \
                and "coding_tool:*" in claim.value:
            return []
        # Normalized code examples can contain this literal credential placeholder.
        if _HTML_TAG.search(text.replace("<API Key>", "")):
            return []
        if claim.field == "offering.subscription.coverage_quote":
            matching = [r for r in self.quote_candidates(claim, text)
                        if normalise_name(r.value) == normalise_name(str(claim.value))]
            if matching or claim.value is None:
                return matching
            # Missing old wording is a value mismatch only on this plan's page.
            priced = replace(claim, field="offering.subscription.price")
            return [Reading(r.subject, None) for r in self._page_layouts(priced, text)
                    if r.subject and _published_subject(r.subject, claim.names)]
        if re.search(r"\bteams?\b", claim.subject.rsplit("/", 1)[-1]):
            names = tuple(name for name in claim.names
                          if len(normalise_name(name).split()) >= 2
                          or re.search(r"\bteams?\b", name, re.IGNORECASE))
            if not names:
                return []
            claim = replace(claim, names=names)
        text = _content_block(text)
        if claim.field == "offering.subscription.availability":
            return _plan_availability(claim, text)
        readings = self._page_layouts(claim, text)
        for more in (_plan_cards(claim, text), _plan_facts(claim, text),
                     _vendor_layouts(claim, text)):
            readings += [r for r in more if r not in readings]
        if claim.field in {"offering.subscription.usage_allowance",
                           "offering.subscription.programmatic_or_agent_use"}:
            wording = (r"\b(?:usage|allowances?|limits?|credits?|requests?|messages?|"
                       r"tokens?|quota|uses|queries|tasks?|completions?|consumption|"
                       r"windows?|unlimited|more)\b"
                       if claim.field.endswith("usage_allowance") else
                       r"\b(?:codex|claude code|kimi code|kimi claw|goal mode|"
                       r"grok build|ai studio|antigravity|"
                       r"jules|agents?|api|cli|bots?|terminal|coding|tools?|programmatic)\b")
            readings = [r for r in readings if r.value and not re.fullmatch(
                r"(?i)(?:[$¥]\s*[0-9,.]+(?:\s*/\s*(?:mo|month|year))?|"
                r"/\s*(?:mo|month|year).*|get .+|pricing)", r.value.strip()
            ) and re.search(wording, r.value, re.IGNORECASE)]
        if claim.field == "offering.subscription.models_covered":
            readings = [r for r in readings if r.value and (
                normalise_name(r.value) in _FALSE or any(
                _covered_model_matches(item.strip())
                for item in re.split(r",|;|\band\b", r.value) if item.strip()
            ))]
        return readings

    def _page_layouts(self, claim: Claim, text: str) -> list[Reading]:
        """The layouts MODEL-173's pages use (plan cards keyed by a price line)."""
        lines = [line.strip() for line in text.splitlines() if line.strip()]

        def matches(value: str) -> str | None:
            name = re.sub(r"(?i)\s*/(?:mo|month|year)\s*$", "", value).strip()
            return _published_subject(name, claim.names)

        products = (
            ("google ai studio", "Google AI Studio"),
            ("google antigravity", "Google Antigravity"),
            ("jules", "Jules"),
        )
        matrix_header = next(
            ([cell.strip() for cell in line.split("|")] for line in lines
             if normalise_name(line.split("|", 1)[0]) == "features"),
            None,
        )
        if claim.field == "offering.subscription.programmatic_or_agent_use" \
                and matrix_header is not None:
            columns = [i for i, heading in enumerate(matrix_header) if matches(heading)]
            found: list[tuple[str, set[str]]] = []
            for token, label in products:
                section = next(
                    (i for i, line in enumerate(lines) if token in normalise_name(line)),
                    None,
                )
                if section is None:
                    continue
                for line in lines[section + 1:]:
                    if "|" not in line:
                        break
                    row = [cell.strip() for cell in line.split("|")]
                    values = {
                        row[i].casefold() for i in columns if i < len(row) and row[i]
                    }
                    if values:
                        found.append((label, values))
                        break
            if found and len({tuple(sorted(values)) for _, values in found}) == 1:
                levels = set().union(*(values for _, values in found))
                level = " or ".join(sorted(levels))
                product_names = ", ".join(label for label, _ in found[:-1])
                product_names += f", and {found[-1][0]}" if len(found) > 1 else found[0][0]
                suffix = ", depending on subscription" if len(levels) > 1 else ""
                return [Reading(
                    subject=matches(matrix_header[columns[0]]),
                    value=f"{level.capitalize()} {product_names} limits{suffix}",
                )]

        tables: list[list[list[str]]] = []
        current: list[list[str]] = []
        for line in [*lines, ""]:
            if "|" in line:
                current.append([cell.strip().rstrip("*") for cell in line.split("|")])
            elif current:
                tables.append(current)
                current = []

        for table in tables:
            if len(table[0]) == 2 and normalise_name(table[0][0]) == "plan":
                if claim.field == "offering.subscription.usage_allowance":
                    for row in table[1:]:
                        if len(row) == 2 and matches(row[0]):
                            return [Reading(subject=row[0], value=row[1])]
                continue

            columns = [i for i, heading in enumerate(table[0]) if matches(heading)]
            if not columns:
                continue
            if claim.field == "offering.subscription.billing_period":
                for row in table[1:]:
                    if normalise_name(row[0]) == "billing cycle":
                        values = [row[i] for i in columns if i < len(row)]
                        if values and all("monthly" in value.casefold() for value in values):
                            return [Reading(subject=matches(table[0][columns[0]]), value="monthly")]
                if all("mo" in normalise_name(table[0][i]).split() for i in columns):
                    return [Reading(subject=matches(table[0][columns[0]]), value="monthly")]
        price = re.compile(r"^\$[0-9.]+/(?:month|year)$", re.IGNORECASE)
        starts = [i - 1 for i, line in enumerate(lines) if i and price.match(line)]
        sections = {
            lines[start]: (lines[start + 1], lines[start + 2:next_start])
            for start, next_start in zip(starts, [*starts[1:], len(lines)])
        }
        wanted = next((published for start in starts
                       if (published := _published_subject(lines[start], claim.names))), None)

        def features(plan: str, seen: set[str]) -> list[str]:
            key = next((name for name in sections if _published_subject(name, (plan,))), None)
            if key in seen or key not in sections:
                return []
            seen.add(key)
            _, body = sections[key]
            values = list(body)
            for line in body:
                inherited = re.match(r"Everything in (.+?), plus:?$", line, re.IGNORECASE)
                if inherited:
                    values.extend(features(inherited.group(1), seen))
            return values

        if claim.field == "offering.subscription.price":
            if wanted is not None:
                amount = re.match(r"^\$([0-9.]+)", sections[wanted][0])
                if amount:
                    return [Reading(subject=wanted, value=amount.group(1))]
            for published, statement in _plan_scope(claim, lines, articles=False):
                if re.match(r"(?i)^.+? unlocks\b", statement):
                    amount = re.search(r"\$([0-9.]+)", published)
                    if amount:
                        return [Reading(subject=published, value=amount.group(1))]
            for line in lines:
                # One amount, after the plan's name: a line quoting several prices,
                # or naming the plan after the amount ("... vs. AI Pro"), is not
                # the plan's price line.
                amounts = list(re.finditer(r"\$([0-9.]+)", line))
                if len(amounts) == 1 and (published := matches(line[:amounts[0].start()])):
                    return [Reading(subject=published, value=amounts[0].group(1))]
            return []

        if claim.field == "offering.subscription.billing_period":
            if wanted is not None and price.match(sections[wanted][0]):
                period = price.match(sections[wanted][0]).group(0).rsplit("/", 1)[1]
                return [Reading(subject=wanted, value={"month": "monthly", "year": "annual"}[period])]
            for line in lines:
                if price_line := re.fullmatch(
                    r"(?i)(.+?)\s+(?:\$[0-9.]+/month|(?:is )?billed monthly)\.?", line
                ):
                    if published := matches(price_line.group(1)):
                        return [Reading(subject=published, value="monthly")]
            return []

        if claim.field == "offering.subscription.usage_allowance":
            if wanted is not None:
                body = features(wanted, set())
                allowance = next((line for line in body if re.match(
                    r"(?i)(?:more usage|higher rate limits|significantly higher usage)", line
                )), None)
                if allowance is not None:
                    return [Reading(subject=wanted, value=allowance.rstrip("*"))]
            for line in lines:
                choice = re.fullmatch(r"(?i)Choose (\d+x) or (\d+x) more usage than Pro\.?", line)
                if choice:
                    for option in choice.groups():
                        if published := _published_subject(option, claim.names):
                            return [Reading(subject=published, value=f"{option} more usage than Pro")]
            return []

        if claim.field == "offering.subscription.programmatic_or_agent_use":
            if wanted is not None:
                body = features(wanted, set())
                access = next((line for line in body if re.search(
                    r"(?i)(?:bot access|claude code|ai studio|antigravity|jules)", line
                )), None)
                if access is not None:
                    return [Reading(subject=wanted, value=access)]
            codex_lines = [(published, line) for line in lines
                           if "codex" in line.casefold()
                           for published in _statement_subjects(line, claim.names)]
            restriction = next(((published, line) for published, line in codex_lines if re.search(
                r"(?i)(?:\b(?:do|does|did|will) not include\b.{0,80}\bcodex\b|"
                r"\b(?:don't|doesn't|didn't|won't) include\b.{0,80}\bcodex\b|"
                r"\b(?:never|no longer) include\b.{0,80}\bcodex\b|"
                r"\binclude no\b.{0,80}\bcodex\b|"
                r"\bcodex\b.{0,80}\bnot included\b|"
                r"\bexclude(?:s|d)?\b.{0,80}\bcodex\b|"
                r"\bwithout\b.{0,80}\bcodex\b|"
                r"\bcodex\b.{0,80}\bunavailable\b)",
                line,
            )), None)
            if restriction is not None:
                return [Reading(subject=restriction[0], value=restriction[1])]
            access = next((published for published, line in codex_lines if re.search(
                r"(?i)(?:\binclude(?:s|d)?\b.{0,80}\bcodex\b|"
                r"\bcodex\b.{0,80}\bincluded\b|"
                r"\baccess to\b.{0,80}\bcodex\b)",
                line,
            )), None)
            if access:
                return [Reading(subject=access, value="Codex")]
            for published, sentence in _plan_scope(claim, lines):
                claude = re.search(
                    r"(?i)access to both Claude on the web, desktop, and mobile apps and Claude Code "
                    r"in your terminal", sentence,
                )
                if claude:
                    return [Reading(subject=published, value=claude.group(0))]
            return []

        if claim.field == "offering.subscription.models_covered":
            # ChatGPT's comparison rows: "Plan: Plus, Feature: GPT-6 Astra, Yes". Any
            # cell but "No" lists the model for that plan ("Limited access in ...").
            row = re.compile(r"^Plan: (.+?), Feature: (GPT-\d.*?), (.+)$")
            listed = [
                (published, m.group(2)) for line in lines
                if (m := row.match(line)) and (published := matches(m.group(1)))
                and normalise_name(m.group(3)) != "no"
            ]
            if listed:
                return [Reading(subject=listed[0][0],
                                value=", ".join(dict.fromkeys(model for _, model in listed)))]

        if claim.field != "offering.subscription.models_covered" or wanted is None:
            return []

        models = [
            match.group(1).strip() + " model"
            for line in features(wanted, set())
            if (match := re.fullmatch(r"(.+?\d(?:[\w .-]*))\s+model", line, re.IGNORECASE))
        ]
        models = list(dict.fromkeys(models))
        return [Reading(subject=wanted, value=", ".join(models))] if models else []


def _availability_predicate(sentence: str, subjects: Sequence[str]) -> tuple[str, str] | None:
    """Words after a subject that opens the sentence or follows a comma.

    "With the launch of M Plan, Token Plan is no longer ..." names Token Plan.
    The predicate runs to the end of the sentence, so a later qualification
    still has to match an availability phrase exactly. A question has none.
    """
    if "?" in sentence:
        return None
    text = sentence.strip()
    legacy = re.fullmatch(r"(.+?) are legacy plans\.?", text, re.IGNORECASE)
    if legacy:
        plans = re.split(r",\s*(?:and\s+)?|\s+and\s+", legacy.group(1), flags=re.IGNORECASE)
        # This layout lists bare tier names, with no introductory proposition
        # such as "It is false that Andante and Moderato are legacy plans".
        if all(re.fullmatch(r"[A-Za-z][\w-]*", plan.strip()) for plan in plans):
            published = next((name for plan in plans
                              if (name := _published_subject(plan, subjects))), None)
            if published:
                return published, "existing subscribers only"
    for clause in re.split(r"[,;]\s*", text):
        match = re.fullmatch(
            r"(?i)(?:the\s+)?(.+?)\s+((?:is|has been|are|retired|discontinued|"
            r"closed|available|open|existing|no longer|not offered)\b.*)", clause)
        if match and (published := _published_subject(match.group(1), subjects)):
            return published, match.group(2)
    return None


def _availability_value(statement: str) -> str | None:
    """An explicit current availability statement, never a missing price or plan."""
    if "?" in statement:
        return None
    wording = normalise_name(statement)
    wording = re.sub(r"^(?:is (?:now )?|has been )", "", wording)
    if wording in {"open", "existing subscribers only", "retired"}:
        return wording.replace(" ", "_")
    audience = r"new (?:subscribers|customers|buyers)"
    purchases = r"new purchases?"
    signups = r"new sign ?ups|new signups"
    if re.fullmatch(
        rf"(?:open to {audience}|available to {audience}|available for new subscriptions)",
        wording,
    ):
        return "open"
    if re.fullmatch(
        rf"(?:available only to existing subscribers|only available to existing subscribers|"
        rf"closed to (?:{audience}|{signups})|"
        rf"(?:no longer|not) available "
        rf"(?:to {audience}|for new subscriptions|for {purchases})|"
        rf"(?:no longer|not) offered to {audience})",
        wording,
    ):
        return "existing_subscribers_only"
    if wording == "discontinued for all subscribers":
        return "retired"
    return None


def _family_availability_rows(claim: Claim, lines: Sequence[str]) -> list[tuple[str, str]]:
    """Bind a family notice to the tiers its current-plan table explicitly lists."""
    preceding: list[str] = []
    family = None
    notices: list[str] = []
    statements: list[tuple[str, str]] = []
    for line in lines:
        if "|" not in line:
            family = None
            if line.startswith("#"):
                preceding = []
            preceding.extend(_sentences(line))
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        heading = re.fullmatch(r"(?i)current\s+(.+?\s+plan)\s+tiers?", cells[0])
        if heading:
            family = heading.group(1)
            notices = [predicate[1] for sentence in preceding
                       if (predicate := _availability_predicate(sentence, (family,)))]
            continue
        if family:
            # In this header grammar "Plan" is a label; the printed family and
            # tier can also spell a registered slug such as "fixture-plus".
            stem = re.sub(r"(?i)\s+plan$", "", family)
            names = (f"{family} {cells[0]}", f"{stem} {cells[0]}")
            published = next((name for candidate in names
                              if (name := _published_subject(candidate, claim.names))), None)
            if published:
                statements.extend((published, statement) for statement in notices)
    return statements


def _plan_availability(claim: Claim, text: str) -> list[Reading]:
    """Availability in a named statement, plan section or labelled table cell.

    A name must be the statement's subject or an exact heading/cell. A family
    notice also covers a tier explicitly listed in that family's current table.
    """
    aliases = claim.names
    lines = [line.strip() for line in text.splitlines()]
    statements = _family_availability_rows(claim, lines)
    header: list[str] = []
    in_plan = None
    for i, line in enumerate(lines):
        if not line:
            header = []
            continue
        if "|" in line:
            in_plan = None
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            labels = [normalise_name(cell) for cell in cells]
            if not header:
                header = cells
            elif "availability" in labels or labels[0] in {"plan", "features"}:
                if labels[0] == "availability":
                    statements += [(published, cell) for j, cell in enumerate(cells)
                                   if j < len(header)
                                   and (published := _published_subject(header[j], aliases))]
                else:
                    header = cells
            elif published := _published_subject(cells[0], aliases):
                statements += [(published, cell) for j, cell in enumerate(cells)
                               if j < len(header) and normalise_name(header[j]) == "availability"]
            continue
        header = []
        if published := _card_heading(line, aliases):
            in_plan = published
            header = []
            continue
        # Stop at the next plan section/card, including bare plan names.
        if (line.startswith("#") or _PRICED_HEADING.match(line)
                or re.fullmatch(r"[\w -]+ [Pp]lan(?: [\w -]+)?", line.strip("*_"))
                or (len(line.split()) <= 3 and re.fullmatch(r"[\w -]+", line.strip("*_"))
                    and _availability_value(line) is None)
                or (len(line.split()) <= 3 and i + 1 < len(lines)
                    and re.match(r"[$¥]\s?[0-9]", lines[i + 1]))):
            in_plan = None
            header = []
        for sentence in _sentences(line):
            if "?" in sentence:
                continue
            predicate = _availability_predicate(sentence, aliases)
            if predicate is not None:
                statements.append(predicate)
            elif in_plan:
                statements.append((in_plan, sentence))
    values = dict.fromkeys((published, value) for published, statement in statements
                           if (value := _availability_value(statement)) is not None)
    return [Reading(subject=published, value=value) for published, value in values]
