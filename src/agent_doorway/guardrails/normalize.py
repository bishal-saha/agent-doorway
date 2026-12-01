"""Text normalisation, so simple tricks don't slip past the injection rules.

"ignore" in full-width letters, "IGNORE", "ig<zero-width space>nore", "ig<right-to-left
mark>nore" and "ig<combining accent>nore" all become "ignore" before any rule runs.
Look-alike letters from other alphabets (the Cyrillic letter U+043E) are not folded: a known limit.
"""

import re
import unicodedata

# Invisible characters outside Unicode's "format" category (Cf) that still split a word, as they
# look after NFKD: Hangul fillers (U+3164 and U+FFA0 become U+1160; U+115F) and the Mongolian vowel
# separator (Cf in some Unicode versions, not others).
EXTRA_INVISIBLE = frozenset("\u115f\u1160\u3164\uffa0\u180e")
WHITESPACE = re.compile(r"\s+")


def _visible(char: str) -> bool:
    # Cf: format characters (zero-width spaces and joiners, bidi controls, soft hyphen, tags).
    # Mn: combining marks (accents, variation selectors, the combining grapheme joiner).
    return unicodedata.category(char) not in ("Cf", "Mn") and char not in EXTRA_INVISIBLE


def normalize(text: str) -> str:
    # NFKD splits letters from their accents and folds full-width and compatibility forms, so the
    # accents can be dropped; NFKC then recombines what is left. The result is only ever used for
    # matching the rules, never sent anywhere, so losing accents (or Indic vowel signs) is fine.
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if _visible(char))
    text = unicodedata.normalize("NFKC", text)
    # casefold is a stronger lower() that also handles letters like the German ß.
    return WHITESPACE.sub(" ", text.casefold()).strip()
