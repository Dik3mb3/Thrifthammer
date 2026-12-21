"""
Set-number rule for Gundam Assemble listings, shared by the US and UK eBay clients.

The clients' keyword match ignores words under three characters, so a search for
"Expansion Pack 10" accepted a listing for Expansion Pack 01. A Gundam Assemble
set is told apart only by its type and number, so both are checked here.
"""

import re

ASSEMBLE_CATEGORY = 'gundam-assemble'
_ASSEMBLE_SKU = re.compile(r'^GA-(ST|DX|EX|SC|TE)(\d{2})$')
_SET_TYPES = {'ST': 'starter', 'DX': 'deluxe', 'EX': 'expansion', 'SC': 'scenario', 'TE': 'terrain'}


def is_other_assemble_set(title, product):
    """
    Return True when a listing is not clearly for this Gundam Assemble set.

    A title must carry the set code (EX10, EX-10 or EX 10) or both the set type
    ("Expansion") and its two-digit number. Products outside the Gundam Assemble
    category are never affected.

    Args:
        title:   The eBay listing title.
        product: Product model instance with .category and .gw_sku fields.
    """
    category = getattr(getattr(product, 'category', None), 'slug', None)
    sku = _ASSEMBLE_SKU.match(getattr(product, 'gw_sku', '') or '')
    if category != ASSEMBLE_CATEGORY or not sku:
        return False

    letters, number = sku.groups()
    if re.search(rf'(?<![a-z0-9]){letters}[\s-]?{number}(?!\d)', title, re.IGNORECASE):
        return False
    has_type = re.search(rf'\b{_SET_TYPES[letters]}\b', title, re.IGNORECASE)
    has_number = re.search(rf'(?<!\d){number}(?!\d)', title)
    return not (has_type and has_number)
