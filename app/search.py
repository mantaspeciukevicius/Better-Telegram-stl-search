import re
import unicodedata

from rapidfuzz import fuzz

ARCHIVES = {"zip", "rar", "7z"}
MODELS = {"stl", "3mf", "obj", "step", "stp", "blend", "gcode", "f3d"}
EXTENSIONS = ARCHIVES | MODELS
CONTEXT_MARKERS = {"[Album caption]": "Album caption", "[Linked reply]": "Linked reply"}
CAPTION_MATCHES = {"Caption only", *CONTEXT_MARKERS.values()}


def normalize(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W\d_]+|\d+", value))


def compact(value):
    return normalize(value).replace(" ", "")


def split_query(query):
    stem, dot, suffix = query.strip().rpartition(".")
    extension = suffix.casefold()
    if dot and extension in EXTENSIONS:
        return stem.strip(), extension
    return query, None


KRIEG_NAMES = ("krieg", "death korps of krieg", "death korps", "death corps",
               "dkok", "trench infantry", "5 th blitz krops")
KRIEG_NAME = re.compile(r"\b(?:" + "|".join(sorted(KRIEG_NAMES, key=len, reverse=True)) + r")\b")


def query_variants(query, *, aliases=KRIEG_NAMES):
    stem, extension = split_query(query)
    normalized = normalize(stem)
    name = KRIEG_NAME.search(normalized)
    if not name:
        return (query,)
    prefix, suffix = normalized[:name.start()], normalized[name.end():]
    ending = "." + extension if extension else ""
    variants = (prefix + alias + suffix + ending for alias in aliases)
    return tuple(dict.fromkeys((query, *variants)))


def live_query_terms(query):
    """Include up to two useful aliases without expanding the whole alias table on Telegram."""
    variants = query_variants(query, aliases=("krieg", "trench infantry", "death korps", "dkok"))
    distinct = {}
    for variant in variants:
        distinct.setdefault(normalize(variant), variant)
    return tuple(distinct.values())[:3]


def live_rank(variants, filename, caption, extension):
    matches = []
    for index, variant in enumerate(variants):
        match = rank(variant, filename, caption, extension, alias_search=len(variants) > 1)
        if match:
            (strength, tier, score), label = match
            matches.append(((strength, index == 0, score, tier), -index, label))
    if not matches:
        return (0, False, 0, 0), "Telegram match"
    score, index, label = max(matches)
    if index and score[0]:
        label = "Alternate name · " + label.lower()
    return score, label


def rank(query, filename, caption, extension, *, alias_search=False):
    stem, requested_extension = split_query(query)
    if requested_extension and requested_extension != extension:
        return None
    terms = normalize(stem).split()
    if not terms and not requested_extension:
        return None
    target = "".join(terms)
    name = compact(filename.rsplit(".", 1)[0])
    if alias_search and "kriegsmarin" in name:
        name = re.sub(r"kriegsmarin(?:es?)?", "", name)
    if not target or target == extension:
        strength, label, score = 2, "Filename extension", 100
    elif name == target:
        strength, label, score = 3, "Exact filename", 100
    elif target in name or all(term in name for term in terms):
        strength, label, score = 2, "Filename terms", fuzz.partial_ratio(target, name)
    else:
        score = fuzz.partial_ratio(target, name) if len(target) >= 5 and not alias_search else 0
        if score >= 86:
            strength, label = 1, "Fuzzy filename"
        else:
            sections = re.split(r"\n(\[Album caption\]|\[Linked reply\])\n", caption)
            if all(term in compact(sections[0]) for term in terms):
                return (0, 0, 2), "Caption only"
            for marker, context in zip(sections[1::2], sections[2::2]):
                if all(term in compact(context) for term in terms):
                    return (0, 0, 1), CONTEXT_MARKERS[marker]
            return None
    tier = 3 if extension == "stl" else 1 if extension in ARCHIVES else 2
    return (strength, tier, score), label
