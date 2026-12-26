"""Read license numbers out of whatever someone pastes."""
import re

MAX_LICENSES = 25


def parse_licenses(text):
    """Return (license numbers in order, bits we could not read).

    Every L&I number is 12 characters of A-Z, 0-9 and *, with a letter and a digit.
    Requiring both keeps words like CONSTRUCTION (12 letters) out. Anything that
    looks like a mistyped number is reported back, never silently dropped.
    """
    found, unread = [], []
    for line in text.upper().splitlines():
        tokens = re.findall(r"[A-Z0-9*]+", line)
        mixed = [t for t in tokens if re.search(r"[A-Z]", t) and re.search(r"\d", t)]
        valid = [t for t in mixed if len(t) == 12]
        found += valid
        if valid:
            unread += [t for t in mixed if len(t) != 12 and 8 <= len(t) <= 16]
        elif line.strip():
            unread.append(line.strip()[:60])
    return list(dict.fromkeys(found)), list(dict.fromkeys(unread))
