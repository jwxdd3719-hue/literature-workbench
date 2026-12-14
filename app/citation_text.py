"""Use only independently identifiable bibliographic fields for DOI queries and local matches."""

import json
import re
import unicodedata
from urllib.parse import quote, urlsplit

DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:+\w]+", re.I)
WEB_URL = re.compile(r"""\bhttps?://[^\s<>"'“”]+""", re.I)
CITATION_LINK = re.compile(f"{WEB_URL.pattern}|{DOI.pattern}", re.I)
NUMBERING = re.compile(r"^(?:\[\d+\]|(?!(?:19|20)\d{2}[.)])\d+[.)])\s*")
YEAR_SPLIT = re.compile(r"(?P<authors>.+?)(?:[.]\s*|\s*)\((?P<paren>(?:18|19|20)\d{2})[a-z]?\)[.,]?\s+"
                        r"|(?P<acl>.+?)[.]\s+(?P<year>(?:18|19|20)\d{2})[a-z]?[.]\s+")
END_SENTENCE = re.compile(r"(?<!\b[A-Za-z])[.?!](?=\s|$)")
VANCOUVER = re.compile(r"(?P<names>[^.]{2,300})[.]\s+(?P<rest>.+)$")
VENUES = (
    ("emnlp", r"\bemnlp\b|empirical methods in natural language processing"),
    ("naacl", r"\bnaacl\b|north american chapter"),
    ("eacl", r"\beacl\b|european chapter"),
    ("acl", r"\bacl\b|annual meeting of the association for computational linguistics"),
    ("icml", r"\bicml\b|international conference on machine learning"),
    ("iclr", r"\biclr\b|international conference on learning representations"),
    ("neurips", r"\b(?:nips|neurips)\b|neural information processing systems"),
    ("lrec", r"\blrec\b|language resources and evaluation conference"),
)


def doi_in_text(text):
    if not (match := DOI.search(text or "")):
        return None
    value = match[0].rstrip(".,;:")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1].rstrip(".,;:")
    return value if DOI.fullmatch(value) and not any(p in {".", ".."} for p in value.split("/")) else None


def doi_key(text):
    value = doi_in_text(text)
    return value.casefold() if value and len(value) <= 300 else None


def doi_url(state, value):
    return "https://doi.org/" + quote(value, safe="/") if state == "verified" and value else None


def trim_link(value):
    value = value.rstrip(".,;:!?")
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        while value.endswith(closing) and value.count(closing) > value.count(opening):
            value = value[:-1].rstrip(".,;:!?")
    return value


def citation_parts(text, doi_state=None):
    parts = []
    offset = 0
    for match in CITATION_LINK.finditer(text):
        label = trim_link(match[0])
        if doi_state == "unconfirmed" and doi_in_text(label):
            continue
        if WEB_URL.match(label):
            try:
                url = urlsplit(label)
                href = label if url.hostname and not (url.username or url.password) else None
            except ValueError:
                href = None
        else:
            doi = doi_in_text(label)
            href = "https://doi.org/" + quote(doi, safe="/") if doi else None
        if href:
            if match.start() > offset:
                parts.append({"text": text[offset:match.start()]})
            parts.append({"text": label, "href": href})
            offset = match.start() + len(label)
    if offset < len(text):
        parts.append({"text": text[offset:]})
    return parts


def key(text):
    folded = unicodedata.normalize("NFKD", text.strip().replace("´", "")).casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", "".join(c for c in folded if not unicodedata.combining(c))).split())


def family(name):
    if "," in name:
        return name.split(",", 1)[0].strip()
    pieces = name.strip().split()
    if len(pieces) < 2 or not any(char.isalpha() for char in pieces[-1].strip(".")):
        return ""
    beginning = len(pieces) - 1
    while beginning > 0 and pieces[beginning - 1].casefold() in {"van", "von", "de", "der", "den", "da", "del", "di"}:
        beginning -= 1
    return " ".join(pieces[beginning:]).rstrip(".")


def venue_key(value):
    # Use proceedings names to detect conflict only where recognizable aliases exist.
    normalized = key(value or "")
    return next((alias for alias, pattern in VENUES if re.search(pattern, normalized)), None)


def publication_year(text):
    imprint = re.split(r"https?://|\bdoi\s*:|\b10\.\d{4,9}/", text, maxsplit=1, flags=re.I)[0]
    years = set(re.findall(r"\b(?:18|19|20)\d{2}\b", imprint))
    return int(years.pop()) if len(years) == 1 else None


def parse_citation(raw):
    text = NUMBERING.sub("", raw.strip())
    if re.match(r"^(?:18|19|20)\d{2}[.)]\s", text):
        # An author-year citation starting with a standalone year is a continuation.
        return None, [], None, None, None, None
    left, title, venue, year = "", None, None, None
    if (found := YEAR_SPLIT.match(text)) and found.end() <= 300:
        left = found["authors"] or found["acl"]
        year = int(found["paren"] or found["year"])
        remaining = text[found.end():]
        arxiv = re.search(r"(?i)(?:\barxiv\s+preprint\b|\barxiv\s*:)", remaining)
        cut = END_SENTENCE.search(remaining)
        if arxiv and 3 < arxiv.start() <= 401:
            title, venue = remaining[:arxiv.start()], remaining[arxiv.start():].strip()
        else:
            title = remaining[:cut.end()] if cut else remaining
            venue = remaining[cut.end():].strip() if cut else None
    else:
        quoted = re.search(r'[“"]([^”"]{5,400})[”"]', text)
        if quoted and quoted.start() <= 300:
            left = text[:quoted.start()].strip(" ,.\t")
            title = quoted[1]
            venue = text[quoted.end():].lstrip(" ,.")
            year = publication_year(venue)
        elif (found := VANCOUVER.match(text)) and (cut := END_SENTENCE.search(found["rest"])):
            names = re.sub(r",?\s+et al$", "", found["names"]).split(",")
            inverted = [re.fullmatch(r"\s*(.+?)\s+([A-Z]{1,5})", name) for name in names]
            if all(inverted):
                left = ";".join(f"{m[2]} {m[1]}" for m in inverted)
                title = found["rest"][:cut.end()]
                venue = found["rest"][cut.end():].strip()
                year = publication_year(venue)
    authors = []
    if left:
        # APA lists the family first followed by initials. Other styles typically put given names first.
        if (apa := re.findall(r"(?:^|,\s*|\band\s+|&\s*)([^,]+?),\s*((?:[A-Z][.]\s*)+)(?=,|$)", left)):
            authors = [f"{surname.strip()}, {initials.strip()}" for surname, initials in apa]
        else:
            authors = [part.strip(" ,&") for part in re.split(r"\s*[,;]\s*|\s+and\s+|\s+&\s+", left) if part.strip(" ,&")]
    title = title.strip(' .!?,;"“”') if title else None
    if title and (len(title) > 400 or len(key(title).split()) < 2 or doi_in_text(title)):
        title = None
    return title, authors, year, venue, key(title) if title else None, key(family(authors[0])) or None if authors else None


def index_paper(db, paper):
    authors = json.loads(paper["authors_json"])
    db.execute("UPDATE papers SET title_key=?,first_author_key=?,doi_key=? WHERE id=?",
               (key(paper["title"]) if paper["title"] else None, key(family(authors[0])) or None if authors else None,
                doi_key(paper["raw_doi"]), paper["id"]))


def index_reference(db, ref):
    title, authors, year, venue, title_key, author_key = parse_citation(ref["raw_citation"])
    db.execute("""UPDATE paper_references SET title=?,authors_json=?,year=?,venue=?,title_key=?,first_author_key=?
                  WHERE id=?""", (title, json.dumps(authors, ensure_ascii=False), year, venue, title_key, author_key, ref["id"]))
