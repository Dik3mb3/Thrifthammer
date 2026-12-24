"""
Barcode matching on eBay for rulebooks (Codexes and Battletomes).

Old and new editions of a rulebook share a title, but a book's barcode is its
ISBN and every edition gets a new one. A rulebook with Product.isbn set is
searched by that ISBN, and a listing counts only when its own barcode is the
same ISBN and its title names the faction. When nothing passes there is no
eBay price: the matcher never falls back to a title search.

Shared by the US client (ebay_api_client.py) and the UK client
(ebay_api_client_uk.py).
"""

import logging
import re
import shlex
from decimal import Decimal, InvalidOperation

import requests

logger = logging.getLogger(__name__)

RULEBOOK_NAME_RE = re.compile(r'\b(codex|battletome)\b', re.IGNORECASE)
MAX_RESULTS = 20
MAX_SHIPPING = Decimal('30.00')
MIN_SHARE_OF_MSRP = Decimal('0.50')

# Used copies listed as new, bundles, card decks and damaged stock.
REJECTED_TITLE_RE = re.compile(
    r'\b(pre[\s-]?loved|bundle|lot|cards?|datacards?|damaged?|broken|incomplete|partial|loose)\b',
    re.IGNORECASE,
)
# Collector's editions carry their own cover and price.
COLLECTOR_RE = re.compile(r'\bcollector', re.IGNORECASE)
# Parts of a product name that are not the faction.
NOT_FACTION_RE = re.compile(
    r"\([^)]*\)|\b\d+(?:st|nd|rd|th) edition\b|\s[-–]\s.*$", re.IGNORECASE,
)


def isbn_codes(isbn):
    """
    Return the ISBN-10 and ISBN-13 of a book, as a set.

    Accepts either form. An empty or mistyped value (wrong check digit) gives
    an empty set.
    """
    code = re.sub(r'[\s-]', '', isbn or '').upper()
    if re.fullmatch(r'\d{9}[\dX]', code):
        ten, thirteen = code, _isbn13(code[:9])
    elif re.fullmatch(r'978\d{10}', code):
        ten, thirteen = _isbn10(code[3:12]), code
    else:
        return set()
    if code not in (_isbn10(ten[:9]), _isbn13(ten[:9])):
        return set()
    return {ten, thirteen}


def _isbn10(core):
    """Build an ISBN-10 from its first nine digits."""
    total = sum((10 - index) * int(digit) for index, digit in enumerate(core))
    check = (11 - total % 11) % 11
    return core + ('X' if check == 10 else str(check))


def _isbn13(core):
    """Build a 978 ISBN-13 from the nine digits it shares with the ISBN-10."""
    digits = '978' + core
    total = sum(int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(digits))
    return digits + str((10 - total % 10) % 10)


def uses_barcode_matching(product):
    """True for a Codex or Battletome whose current ISBN is known."""
    if not RULEBOOK_NAME_RE.search(product.name):
        return False
    return bool(isbn_codes(getattr(product, 'isbn', '')))


def _squash(text):
    """Lowercase and drop everything but letters and digits."""
    return re.sub(r'[^a-z0-9]', '', text.lower())


def faction_words(product_name):
    """
    Return the words a listing title must contain to name the faction.

    "Order Battletome: Lumineth Realm-lords" gives ['lumineth', 'realmlord'].
    Short joining words and a trailing "s" are dropped, so "Ork Codex" names
    "Codex: Orks".
    """
    faction = NOT_FACTION_RE.sub(' ', product_name.split(':')[-1])
    words = []
    for word in map(_squash, faction.split()):
        if len(word) < 3 or word == 'the':
            continue
        words.append(word[:-1] if len(word) > 3 and word.endswith('s') else word)
    return words


def title_is_acceptable(title, product):
    """The title names the faction and is not a used, collector's or bundle listing."""
    if REJECTED_TITLE_RE.search(title) or ' & ' in title:
        return False
    if COLLECTOR_RE.search(title) and not COLLECTOR_RE.search(product.name):
        return False
    squashed = _squash(title)
    return all(word in squashed for word in faction_words(product.name))


def is_blocked(api, item, product):
    """Apply the product's blocked item IDs and words, and the blocked sellers."""
    item_id = item.get('item_id', '')
    legacy_id = item_id.split('|')[1] if item_id.count('|') == 2 else item_id
    title = item['title'].lower()
    description = item.get('short_description', '').lower()

    for keyword in shlex.split((product.ebay_negative_keywords or '').lower()):
        if keyword.isdigit() and keyword == legacy_id:
            return True
        pattern = r'\b' + re.escape(keyword) + r'\b'
        if re.search(pattern, description):
            return True
        if not keyword.isdigit() and re.search(pattern, title):
            return True

    category = getattr(getattr(product, 'category', None), 'slug', None)
    by_category = getattr(api, '_CATEGORY_BLOCKED_SELLERS', {}).get(category, ())
    seller = item.get('seller_username', '').lower()
    return seller in api._GLOBAL_BLOCKED_SELLERS or seller in by_category


def fetch_detail(api, item_id):
    """
    Return the item detail of a listing, or None if eBay will not serve it.

    Raises:
        RuntimeError: On a network error, rate limit, server error or when the
            daily call limit is reached, so the caller retries and does not
            clear a good price.
    """
    if api.api_calls_made >= api.call_limit:
        raise RuntimeError('Approaching the eBay daily call limit. Stopping.')
    headers = {
        'Authorization': f'Bearer {api._get_access_token()}',
        'X-EBAY-C-MARKETPLACE-ID': api.marketplace_id,
        # Without a buyer location eBay leaves out the shipping cost.
        'X-EBAY-C-ENDUSERCTX': api._BUYER_CONTEXT,
    }
    try:
        response = api.session.get(f'{api.item_endpoint}{item_id}', headers=headers, timeout=10)
    except requests.RequestException as exc:
        raise RuntimeError(f'eBay item detail failed for {item_id}: {exc}') from exc
    finally:
        api.api_calls_made += 1

    if response.status_code == 429 or response.status_code >= 500:
        raise RuntimeError(f'eBay item detail HTTP {response.status_code} for {item_id}')
    if not response.ok:
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError(f'eBay item detail sent invalid JSON for {item_id}') from exc


def barcode_matches(detail, codes):
    """True when the listing's own GTIN, ISBN or EAN is this book, in English."""
    aspects = {
        str(aspect.get('name', '')).lower(): str(aspect.get('value', ''))
        for aspect in detail.get('localizedAspects', [])
    }
    language = aspects.get('language', '').lower()
    if language and 'english' not in language:
        return False
    found = (detail.get('gtin'), aspects.get('isbn'), aspects.get('ean'))
    return any(re.sub(r'[\s-]', '', str(value or '')).upper() in codes for value in found)


def shipping_cost(api, detail):
    """Return the shipping cost from item detail, or None when it cannot be known."""
    options = detail.get('shippingOptions', [])
    if not options:
        return Decimal('0')
    if options[0].get('type') == 'LOCAL_PICKUP':
        return None
    cost = options[0].get('shippingCost', {})
    if cost.get('currency') != api.currency:
        return None
    try:
        return Decimal(str(cost['value']))
    except (KeyError, InvalidOperation):
        return None


def _confirm(api, item, product, codes):
    """Return the listing with its real shipping, if barcode and price hold up."""
    detail = fetch_detail(api, item['item_id'])
    if not detail or not barcode_matches(detail, codes):
        return None
    shipping = shipping_cost(api, detail)
    if shipping is None or shipping > MAX_SHIPPING:
        return None
    total = item['price'] + shipping
    msrp = getattr(product, api.msrp_field, None)
    if msrp and total < msrp * MIN_SHARE_OF_MSRP:
        return None
    return {**item, 'shipping': shipping, 'total_cost': total}


def find_rulebook_listing(api, product):
    """
    Return the cheapest delivered listing of this exact edition, or None.

    Args:
        api: EbayBrowseAPI (US) or EbayBrowseAPIUK.
        product: A product that passes uses_barcode_matching().

    Returns:
        The same dict shape as find_best_match_for_product(), or None.
    """
    codes = isbn_codes(product.isbn)
    search_code = next(code for code in codes if len(code) == 13)
    candidates = [
        item for item in api.search_items(search_code, max_results=MAX_RESULTS)
        if title_is_acceptable(item['title'], product) and not is_blocked(api, item, product)
    ]

    best = None
    for item in sorted(candidates, key=lambda candidate: candidate['price']):
        # Shipping only adds to the price, so nothing dearer can win.
        if best and item['price'] >= best['total_cost']:
            break
        confirmed = _confirm(api, item, product, codes)
        if confirmed and (best is None or confirmed['total_cost'] < best['total_cost']):
            best = confirmed

    if best is None:
        logger.debug('[ebay] No listing with the barcode of "%s"', product.name)
    return best
