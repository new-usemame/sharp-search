"""Query-focused passages: the parts of a page that answer a question, in page order, within a character budget.

The page is split into blocks at blank lines (paragraphs, list runs, table rows grouped), each block is scored with BM25
against the query's words, with a bonus for the query's numbers and for adjacent query words appearing together, and
the best blocks are kept with the heading they sit under. A model reads a few hundred words instead of the page.
"""

import math
import re

STOP = set(
    "a an and are as at be been but by can could did do does for from had has have how i if in into is it its may "
    "of on or our should so than that the their them then there these they this to was we were what when where which "
    "who whom why will with would you your about after all also any each more most not only other over some such".split()
)
WORD = re.compile(r"[a-z0-9][a-z0-9_]*(?:[.\-][a-z0-9_]+)*")
HEADING = re.compile(r"^#{1,6} ")


EMPTY = re.compile(r"^\s*[-*+•·]?\s*$")


def stem(word):
    """Plural to singular, roughly, so "conclusion" finds "Conclusions" and "prices" finds "price"."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")) and not word[-2].isdigit():
        return word[:-1]
    return word


def words(text):
    return [stem(word) for word in WORD.findall(text.lower()) if word not in STOP]


def blocks(text, size=700):
    """Blocks of up to about `size` characters. Paragraphs are split at line breaks when they're longer, and short
    neighbours are merged, so table rows and list items travel in small groups. Each block carries its heading."""
    out, heading = [], ""
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if HEADING.match(para) and "\n" not in para:
            heading = para
            continue
        # Empty list items ("-" alone on a line) are layout, not text.
        lines = [line for line in para.split("\n") if not EMPTY.match(line)]
        if not lines:
            continue
        if HEADING.match(lines[0]):
            heading = lines[0]
            lines = lines[1:]
        piece = ""
        for line in lines:
            while len(line) > size:
                cut = line.rfind(". ", 0, size)
                cut = cut + 1 if cut > size // 3 else size
                if piece:
                    out.append((heading, piece))
                    piece = ""
                out.append((heading, line[:cut].strip()))
                line = line[cut:].strip()
            if piece and len(piece) + len(line) + 1 > size:
                out.append((heading, piece))
                piece = ""
            piece = f"{piece}\n{line}" if piece else line
        if piece:
            out.append((heading, piece))
    # Merge very short blocks into the one before when they share a heading.
    merged = []
    for heading, piece in out:
        if merged and merged[-1][0] == heading and len(piece) < size // 4 and len(merged[-1][1]) + len(piece) < size:
            merged[-1] = (heading, merged[-1][1] + "\n" + piece)
        else:
            merged.append((heading, piece))
    return merged


def select(text, query, budget=3000, size=700):
    """The best passages of `text` for `query`, at most `budget` characters, in page order, joined by "…" lines.
    Returns "" when nothing matches."""
    terms = words(query)
    if not terms or not text:
        return ""
    found = blocks(text, size)
    if not found:
        return ""
    docs = [words(heading + " " + piece) for heading, piece in found]
    n = len(docs)
    average = sum(len(doc) for doc in docs) / n or 1
    unique = list(dict.fromkeys(terms))
    frequency = {term: sum(1 for doc in docs if term in doc) for term in unique}
    numbers = {term for term in unique if any(ch.isdigit() for ch in term)}
    pairs = list(zip(terms, terms[1:]))
    scores = []
    for index, doc in enumerate(docs):
        counts = {}
        for word in doc:
            counts[word] = counts.get(word, 0) + 1
        score = 0.0
        for term in unique:
            tf = counts.get(term, 0)
            if not tf:
                continue
            idf = math.log(1 + (n - frequency[term] + 0.5) / (frequency[term] + 0.5))
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * len(doc) / average))
            if term in numbers:
                score += idf
        if pairs and score:
            joined = " ".join(doc)
            score += sum(0.6 for first, second in pairs if f"{first} {second}" in joined)
        scores.append(score)
    order = sorted(range(n), key=lambda i: -scores[i])
    chosen, used = [], 0
    for index in order:
        if scores[index] <= 0:
            break
        heading, piece = found[index]
        cost = len(piece) + (len(heading) + 1 if heading else 0)
        if used + cost > budget:
            if used:
                continue
            piece = piece[: max(0, budget - len(heading) - 2)]
            cost = budget
        chosen.append(index)
        used += cost
        if used >= budget * 0.95:
            break
    if not chosen:
        return ""
    parts, last_heading, previous = [], None, None
    for index in sorted(chosen):
        heading, piece = found[index]
        if previous is not None and index != previous + 1:
            parts.append("…")
        if heading and heading != last_heading:
            parts.append(heading)
            last_heading = heading
        parts.append(piece)
        previous = index
    return "\n".join(parts)


def focus(text, query, budget):
    """select(), or when no passage matches, the page's start within the budget and a line saying so: an empty match
    must not hand the caller the whole page it asked to be spared."""
    found = select(text, query, budget=budget)
    if found or len(text) <= budget:
        return found or text
    return f"[No passage matched \"{query}\"; the page's first {budget:,} characters follow. Try other words.]\n" + text[:budget]
