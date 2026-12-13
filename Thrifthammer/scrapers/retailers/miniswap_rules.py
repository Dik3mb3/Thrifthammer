"""
Which Miniswap listing is "the price" for one product page.

Miniswap is a marketplace: a product page lists many one-off listings written by sellers, so the
cheapest card is often a partial kit ("Wulfen Bits"), one sprue, half a box, or a lot. These
rules are the layered filter that was used for the first capture of the Miniswap rows (December
2026), written as plain functions so they can be tested without the network.

Layers (each rejection carries a reason, so every decision can be audited):
  1. The card has a price, a shipping figure, and does not ship from abroad.
  1b. The product's own Miniswap negative list (Product.miniswap_negative_keywords, kept apart from
     the eBay list) does not hit: a whole word or quoted phrase in the title, or the listing id.
     Product.miniswap_search_name is a second name the title may match instead of the page name.
  2. No negative keyword in the title (bits, parts, only, without, built, assembled, ...).
  3. No quantity in the title: "x3", "(5)", "squad of 5", "10 models". A count cannot be checked
     against the real box, so a listing that names one is never used.
  4. The title holds at least 60% of the product's own name words and no extra words that point
     to a different or combined kit.
  5. The item price is at least 45% of the page's MSRP, and at least 60% of the median price of
     the other listings that survived (when there are three or more).
The winner is the lowest item price + shipping among the survivors.

Shipping is not in the page: it is looked up in one batched request (see miniswap.py), so the
checks are split in two. ``shortlist`` applies everything that does not need shipping and keeps
the few cheapest cards; ``pick_winner`` then applies the shipping checks and chooses.
"""

import re
import shlex
import statistics
import unicodedata
from decimal import Decimal

FLOOR = Decimal('0.45')            # item price must be at least this share of the page MSRP
MEDIAN_FLOOR = Decimal('0.60')     # ... and of the median item price of the surviving listings
MAX_SHORTLIST = 6                  # cheapest surviving cards whose shipping is looked up
MIN_FOR_MEDIAN = 3                 # the median rule needs this many surviving listings

NEGATIVE = [
    r'\bbits?\b', r'\bbitz\b', r'\bparts?\b', r'\bspares?\b', r'\bsprues? [a-z0-9]\b',
    r'\b[a-z0-9] sprue\b', r'\bsprues? only\b', r'\bsingle\b', r'\bindividual\b', r'\bloose\b', r'\bpieces?\b',
    r'\bonly\b', r'\bheads?\b', r'\btorsos?\b', r'\barms?\b', r'\blegs?\b', r'\bweapons?\b', r'\bupgrade',
    r'\bconversion', r'\bproxy\b', r'\bproxies\b', r'\bcustom\b', r'\b3d print', r'\bresin\b', r'\bbundle\b',
    r'\blot\b', r'\bmystery\b', r'\brandom\b', r'\bchoose\b', r'\bpick\b', r'\boptions?\b', r'\bmulti[- ]?listing\b',
    r'\bpaint', r'\bdecals?\b', r'\btransfers?\b', r'\bbases? only\b', r'\bcards? only\b', r'\bbook only\b',
    r'\binstructions?\b', r'\bempty\b', r'\bbox only\b', r'\bno (models?|minis?|miniatures?)\b', r'\bincomplete\b',
    r'\bmissing\b', r'\bdamaged\b', r'\bbroken\b', r'\bwarped\b', r'\bcracked\b', r'\bdupl',
    r'\bhalf\b', r'\bpartial\b', r'\bpart of\b', r'\bsplit\b', r'\bcombat patrol\b.*\bonly\b',
    r'\bno\b', r'\bwithout\b', r'\bw/o\b', r'\bminus\b', r'\bexcl', r'\bpre-?orders?\b', r'\bwip\b', r'\bbuilt\b',
    r'\bassembled\b', r'\bprimed\b', r'\bglued\b', r'\bbased\b', r'\bmagnet', r'\bkit-?bash', r'\bunbuilt\b.*\bbag',
]
NEG_RE = re.compile('|'.join(NEGATIVE), re.I)

# Fewer models than a box (1 to 5), or any count at all: such a title is never used.
SMALL_QTY = [
    r'\bx\s?[1-5]\b(?!\d)', r'\b[1-5]\s?x\b(?!\s?\d)', r'\(\s?[1-5]\s?\)', r'\bsquad of [1-5]\b',
    r'\b[1-5]\s?(?:x\s)?(?:models?|minis?|miniatures?|figures?|units?)\b', r'\bset of [1-5]\b',
]
SMALL_RE = re.compile('|'.join(SMALL_QTY), re.I)
COUNT_RE = re.compile(r'\bx\s?\d+\b|\b\d+\s?x\b|\(\s?\d+\s?\)|\b\d+\s?(?:x\s)?(?:models?|minis?|miniatures?|figures?)\b', re.I)

CONDITION_WORDS = {'on', 'sprue', 'new', 'in', 'box', 'nib', 'nos', 'sealed', 'oop'}
STOP = {'the', 'of', 'and', 'a', 'an', 'with', 'for', 'in', 'to', 'box', 'set', 'kit', 'unit', 'pack', 'edition', 'new'}
# Words that may appear in a title without changing which product it is.
HARMLESS = {'warhammer', 'aos', '40k', '40000', '40', '000', 'age', 'sigmar', 'gw', 'games', 'workshop', 'models',
            'model', 'miniatures', 'miniature', 'minis', 'figures', 'nib', 'oop', 'sealed', 'nos', 'sprue', 'on',
            'complete', 'full', 'brand', 'unopened', 'shrink', 'wrapped'}


def tokens(text):
    """Lower-case ASCII word tokens of ``text`` without stop words."""
    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode().lower().replace("'", '')
    return [word for word in re.findall(r'[a-z0-9]+', text) if word not in STOP]


def _title_problem(title, product_name):
    """Reason when the title is a partial kit, a count, or another product; else None (layers 2 to 4)."""
    found = NEG_RE.search(title)
    if found:
        return f'negative keyword: {found.group(0).lower()}'
    found = SMALL_RE.search(title) or COUNT_RE.search(title)
    if found:
        return f'quantity in title: {found.group(0)}'
    need, have = set(tokens(product_name)), set(tokens(title)) - CONDITION_WORDS
    if need and len(need & have) / len(need) < 0.6:
        return 'title does not match the product name'
    extra = [word for word in have - need if word not in HARMLESS and not re.fullmatch(r'x?\d+x?', word)]
    if extra:
        return f'title has words not in the product name: {" ".join(sorted(extra)[:3])}'
    return None


LISTING_ID_RE = re.compile(r'item_[A-Za-z0-9]+')


def parse_negatives(text):
    """(words and phrases, listing ids) from a product's Miniswap negative list; double quotes keep a phrase whole."""
    try:
        parts = shlex.split(text or '')
    except ValueError:
        parts = (text or '').split()
    ids = {part for part in parts if LISTING_ID_RE.fullmatch(part)}
    return [part for part in parts if part not in ids], ids


def _has_word(title, word):
    """True when ``word`` (a word or phrase) is in ``title`` as whole words, ignoring case: "5" is not in "2025"."""
    return re.search(r'(?<![a-z0-9])' + re.escape(word.lower()) + r'(?![a-z0-9])', (title or '').lower()) is not None


def negative_problem(card, negatives):
    """Reason when the card hits the product's own negative list (its listing id or a word in its title), else None."""
    if not negatives:
        return None
    words, ids = parse_negatives(negatives)
    if card.get('id') in ids:
        return f'blocked listing: {card["id"]}'
    for word in words:
        if _has_word(card.get('title'), word):
            return f'product negative keyword: {word}'
    return None


def _name_problem(title, product_name, search_names):
    """_title_problem against the page name; a product's own search name is a second accepted name."""
    problem = _title_problem(title, product_name)
    if problem and any(_title_problem(title, other) is None for other in search_names):
        return None
    return problem


def check_card(card, product_name, msrp, negatives='', search_names=()):
    """Reason string when the card cannot be the price, else None. Shipping is not looked at here."""
    if card.get('price') is None:
        return 'no price'
    problem = negative_problem(card, negatives) or _name_problem(card['title'], product_name, search_names)
    if problem:
        return problem
    if msrp and card['price'] < FLOOR * msrp:
        return f'price {100 * card["price"] / msrp:.0f}% of MSRP (below the floor)'
    return None


def shortlist(cards, product_name, msrp, negatives='', search_names=()):
    """The cheapest cards (at most MAX_SHORTLIST) that pass every check that does not need shipping."""
    survivors = [card for card in cards if check_card(card, product_name, msrp, negatives, search_names) is None]
    if len(survivors) >= MIN_FOR_MEDIAN:
        median = statistics.median(card['price'] for card in survivors)
        survivors = [card for card in survivors if card['price'] >= MEDIAN_FLOOR * median]
    return sorted(survivors, key=lambda card: card['price'])[:MAX_SHORTLIST]


def check_shipping(card):
    """Reason string when the card's shipping cannot be used (unknown, or from abroad), else None."""
    if card.get('ship') is None:
        return 'no shipping figure'
    if card.get('ship_flag'):
        return f'ships from abroad ({card["ship_flag"]})'
    return None


def pick_winner(cards):
    """The card with the lowest item price + shipping among those whose shipping is usable, or None."""
    usable = [card for card in cards if check_shipping(card) is None]
    return min(usable, key=lambda card: card['price'] + card['ship']) if usable else None
