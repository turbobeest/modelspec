"""Model identity, effort qualifiers, name normalisation, and date parsing."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime

# --- identity and conditions ---------------------------------------------------------------------

EFFORT_LEVELS = frozenset(
    {"minimal", "low", "medium", "high", "xhigh", "max", "maximum", "default"})
_EFFORT_ALIASES = {"maximum": "max", "standard": "default"}
_QUALIFIER = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")
_EFFORT_QUALIFIER = re.compile(
    r"^(?:(?:(?:reasoning|thinking)\s+)?effort\s*[:=]?\s*)?(\w+)"
    r"(?:\s+(?:(?:reasoning|thinking)\s+)?effort)?$")
#: A level named inside a longer phrase: "adaptive thinking at max effort".
_EFFORT_IN_PHRASE = re.compile(r"\b(\w+)\s+(?:(?:reasoning|thinking)\s+)?effort\b")
#: A phrase with a negation in it ("without adaptive thinking at max effort")
#: names no level: which words it negates is not decided here.
_NEGATION = re.compile(
    r"\b(no|not|without|non|never|except|excluding|unlike|rather than|instead of|other than)\b")


def normalise_name(name: str) -> str:
    return re.sub(r"[^0-9a-z]+", " ", name.casefold()).strip()


#: Effort words ``structured_name_effort`` reads. A hyphenated slug is not in this set.
_COMPOUND_EFFORT = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})


def _compound_token(part: str) -> bool:
    token = part.casefold()
    if token in _COMPOUND_EFFORT or token == "thinking":
        return True
    if re.fullmatch(r"\d+k", token):
        return True
    return re.fullmatch(r"\d{8}", part) is not None


def _compound_parts(qualifier: str) -> list[str] | None:
    """Tokens inside one compound qualifier, or None when the paren is not one.

    A compound qualifier is a comma- or space-separated list of at least two
    tokens. Each token is an effort word, ``Thinking``, a context size such as
    ``32K``, or an eight-digit date. ``Thinking`` counts only with a context
    size. A single effort word is not compound: ``(High)`` stays the old split.
    """
    parts = [part for part in re.split(r"[\s,]+", qualifier.strip()) if part]
    if len(parts) < 2 or not all(_compound_token(part) for part in parts):
        return None
    thinking = any(part.casefold() == "thinking" for part in parts)
    sized = any(re.fullmatch(r"\d+k", part.casefold()) for part in parts)
    if thinking and not sized:
        return None
    return parts


def _compound_qualifier(text: str) -> str | None:
    """The inside of the one compound parenthesis, or None."""
    groups = _QUALIFIER.findall(text)
    if len(groups) != 1 or _compound_parts(groups[0]) is None:
        return None
    return groups[0]


def _effort_word_in_compound(qualifier: str) -> str | None:
    """The one effort word in a compound qualifier, canonical, or None.

    ``Thinking`` is not an effort word. Two effort words is not one level.
    """
    parts = _compound_parts(qualifier)
    if parts is None:
        return None
    levels = [
        _EFFORT_ALIASES.get(part.casefold(), part.casefold())
        for part in parts
        if part.casefold() in _COMPOUND_EFFORT
    ]
    if len(levels) != 1:
        return None
    return levels[0]


def _compound_effort_stays_in_identity(text: str) -> bool:
    """True when a compound parenthesis names an effort and the tokens stay."""
    qualifier = _compound_qualifier(text)
    return qualifier is not None and _effort_word_in_compound(qualifier) is not None


def _ordered_tokens(text: str) -> tuple[str, ...]:
    return tuple(normalise_name(text.replace("+", " plus ")).split())


def _valid_date_token(token: str) -> bool:
    """An eight-digit token that is a real calendar date, YYYYMMDD."""
    if not re.fullmatch(r"\d{8}", token):
        return False
    try:
        date(int(token[:4]), int(token[4:6]), int(token[6:]))
    except ValueError:
        return False
    return True


def _compound_identity(text: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Ordered name tokens and the qualifier multiset, or None.

    A display name has exactly one compound parenthesis. Tokens outside it are
    the name, in order. Tokens inside it are the qualifier, as a multiset. The
    parenthesis must hold exactly one valid calendar date.

    A slug has no parenthesis. It must hold exactly one eight-digit token that
    is a valid calendar date. The slug is cut at that date: tokens before it
    are the name, in order. Tokens after it, plus the date, are the qualifier
    multiset. An effort word, ``thinking``, a size or a non-date eight-digit
    token before the date stays in the name.
    """
    qualifier = _compound_qualifier(text)
    if qualifier is not None:
        name = _ordered_tokens(_QUALIFIER.sub(" ", text, count=1))
        qual = _ordered_tokens(qualifier)
        if not name or sum(_valid_date_token(t) for t in qual) != 1:
            return None
        return name, tuple(sorted(qual))
    if "(" in text or ")" in text:
        return None
    tokens = _ordered_tokens(text)
    dates = [i for i, token in enumerate(tokens) if _valid_date_token(token)]
    if len(dates) != 1 or dates[0] == 0:
        return None
    cut = dates[0]
    return tokens[:cut], tuple(sorted(tokens[cut:]))


def _published_subject(published: str, names: Sequence[str]) -> str | None:
    """Match a whole published name to a registered name, retaining its spelling.

    A plus sign distinguishes plans such as Pro and Pro+. It is part of their
    identity even though other presentation punctuation is interchangeable.
    Callers parse a subject cell or title before passing it here, never a page.
    """
    identity = normalise_name(published.replace("+", " plus "))
    if identity and any(identity == normalise_name(name.replace("+", " plus "))
                        for name in names):
        return published.strip()
    return None


def _batch_subject(published: str, names: Sequence[str]) -> str | None:
    """A batch billing qualifier is separate from the complete model identity."""
    matched = re.fullmatch(r"(?i)(.+?)\s+\(batch\)", published.strip())
    if matched and _published_subject(matched.group(1), names):
        return published.strip()
    return None


def split_model_cell(cell: str) -> tuple[str, str | None]:
    """A model cell as (normalised identity, effort named in it, or ``None``).

    Only an effort qualifier is split off: "GPT-6 Sol (max effort)" is GPT-6 Sol at
    max effort, but "GPT-6 Sol (thinking)" stays a different identity.
    A compound parenthesis names its effort word and keeps every token, High
    included, in the identity. ``Thinking 16K`` is not an effort level.
    """
    effort = None

    def take(m: re.Match[str]) -> str:
        nonlocal effort
        raw = m.group(1).strip()
        q = _EFFORT_QUALIFIER.match(raw.casefold())
        if q and q.group(1) in EFFORT_LEVELS:
            effort = _EFFORT_ALIASES.get(q.group(1), q.group(1))
            return " "
        named = _effort_word_in_compound(raw)
        if named is not None and effort is None:
            effort = named
        return m.group(0)

    return normalise_name(_QUALIFIER.sub(take, cell)), effort


def _effort_levels_in(text: str) -> set[str]:
    """The effort levels ``text`` names as an effort: "max effort", "high reasoning effort"."""
    text = text.casefold()
    if _NEGATION.search(text):
        return set()
    return {_EFFORT_ALIASES.get(level, level)
            for level in _EFFORT_IN_PHRASE.findall(text) if level in EFFORT_LEVELS}


def _condition(key: str, value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    s = str(value).strip().casefold()
    if key == "effort":
        # "max effort", "maximum thinking effort": the level, as a table cell would give it.
        q = _EFFORT_QUALIFIER.match(s)
        if q and q.group(1) in EFFORT_LEVELS:
            s = q.group(1)
        else:
            # A caption's phrase names one level; a phrase naming two stays as written.
            named = _effort_levels_in(s)
            if len(named) == 1:
                s = named.pop()
        return _EFFORT_ALIASES.get(s, s)
    if key == "date":
        parsed = _parse_date(str(value).strip())
        return parsed.isoformat() if parsed else s
    return s


#: Effort inside a subject cell. A hyphen is not a separator.
_STRUCTURED_NAME_EFFORT = re.compile(
    r"(?:[_\s\(\[])(minimal|low|medium|high|xhigh|max)(?:\)|\]|$)",
    re.IGNORECASE,
)


def structured_name_effort(name: str, names: Sequence[str] = ()) -> str | None:
    """Effort the structured reader finds in a subject, or None.

    ``Example Model (High)`` names ``High``. ``example-model-high`` names none.
    ``names`` are the card's registered names: a last word that belongs to one
    of them is the name, not an effort (``effort_word_is_name``, MODEL-568).
    """
    match = _STRUCTURED_NAME_EFFORT.search(str(name))
    if match is None or effort_word_is_name(str(name), names):
        return None
    return match.group(1)


#: A plain trailing effort word: a space after a letter or digit. A separator
#: form, " - Max", "_max", "-max" or "(Max)", is always an effort label.
_SPACED_LAST_WORD = re.compile(
    r"(?<=[^\W_])\s+(minimal|low|medium|high|xhigh|max)\s*$", re.IGNORECASE)


def effort_word_is_name(subject: str, names: Sequence[str]) -> bool:
    """True when the effort word that ends ``subject`` is part of a registered name.

    "Mistral Medium" is a model, not Mistral at medium effort (MODEL-568). The
    word belongs to the name when ``subject`` spells one of ``names`` (or the
    first words of one, "Mistral Medium" of "Mistral Medium (latest)") and the
    subject without the word is none of them. "Example Model high" for a card
    named "Example Model" still names ``high``. Only a plain trailing word counts:
    "(High)", "_high", "-high" and " - High" are read as before. ``names`` are
    the card's own registered names and aliases, never the label being read.
    """
    match = _SPACED_LAST_WORD.search(subject)
    if match is None or not names:
        return False

    def tokens(text: str) -> tuple[str, ...]:
        return tuple(normalise_name(text.replace("+", " plus ")).split())

    whole, stem = tokens(subject), tokens(subject[:match.start()])
    registered = {tokens(name) for name in names} - {()}
    if not stem or stem in registered:
        return False
    return any(name[:len(whole)] == whole for name in registered)


_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y/%m/%d")


def _parse_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None
