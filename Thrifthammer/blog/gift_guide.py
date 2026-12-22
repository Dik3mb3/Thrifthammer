"""
Live rows for gift guide posts.

A post body lists each gift as a short <li> marker. This module fills in the picture, the
current price, the store and the saving, and adds the data attributes the page filters read.

    <li data-gg-product="necron-combat-patrol">Note about the gift.</li>
    <li data-gg-book="horus-rising">Note.</li>
    <li data-gg-asin="B09DGPJQLY" data-gg-img="https://..."><strong>Name</strong> Note.</li>
    <li data-gg-steam="2183900" data-gg-img="https://..."><strong>Name</strong> Note.</li>

A shop we do not price gets <li data-gg-link="https://..." data-gg-store="Shop Name">, and
data-gg-pin="1" on any marker keeps that row first.

A <strong> inside the marker replaces the product's own name. Kits, paints and books are priced
from the database on every view. Amazon and Steam prices come from blog.gift_prices.
data-gg-msrp on an Amazon marker is that item's list price, for the "% off / $ saved" line.
"""
import re
from decimal import Decimal, InvalidOperation
from html import unescape
from urllib.parse import quote

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils.html import escape

from prices.chart import TITLES, build_price_chart, load_events_for
from prices.models import BookFormatPrice, CurrentPrice
from products.models import Product

from .gift_prices import current_price, load_prices
from .templatetags.blog_extras import _SPONSORED_RETAILERS, _format_price

ROW_RE = re.compile(r'<li\b([^>]*\bdata-gg-(product|book|asin|steam|link)="([^"]+)"[^>]*)>(.*?)</li>', re.S)
_STRONG_RE = re.compile(r'<strong>(.*?)</strong>', re.S)
LIST_RE = re.compile(r'(<ul\b[^>]*\bgg-list\b[^>]*>)(.*?)(</ul>)', re.S)
DASH_RE = re.compile(r'\s+[-\u2013\u2014]\s+')
# A link that carries one of our affiliate codes, whichever shop it goes to.
AFFILIATE_RE = re.compile(r'[?&](?:ref=thrifthammer|aff=|tag=|campid=)')
_SORT_RE = re.compile(r' data-gg-(pin|price|saved|off)="([\d.]+)"')
_TOC_RE = re.compile(r'(<a href="#([\w-]+)">[^<]*</a>)(?=</li>)')
_SECTION_RE = re.compile(r'<div\b(?=[^>]*\bclass="gg-section")(?=[^>]*\bid="([\w-]+)")[^>]*>')
# A shop asking this much more than list price is not offering a deal.
OVER_LIST = Decimal('1.2')

# Category slug -> (filter key, label shown in the Game filter)
GAMES = {
    'warhammer-40000': ('40k', 'Warhammer 40,000'),
    'discount-box-splits': ('40k', 'Warhammer 40,000'),
    'age-of-sigmar': ('aos', 'Age of Sigmar'),
    'the-old-world': ('tow', 'The Old World'),
    'horus-heresy': ('hh', 'Horus Heresy'),
    'kill-team': ('kt', 'Kill Team'),
    'middle-earth-mesbg': ('me', 'Middle-earth'),
    'necromunda': ('necro', 'Necromunda'),
    'blood-bowl': ('bb', 'Blood Bowl'),
    'paint-supplies': ('hobby', 'Paints and Hobby Gear'),
    'books-and-novels': ('books', 'Books'),
    'terrain': ('terrain', 'Terrain'),
}
# Labels for rows that name their game in the body (Amazon and Steam rows).
GAME_LABELS = {key: label for key, label in GAMES.values()}
GAME_LABELS.update({'printing': '3D Printing', 'video': 'Video Games', 'cases': 'Cases'})
# A terrain piece belongs to the game named at the start of its faction slug.
TERRAIN_GAMES = {
    'warhammer-40000-terrain': 'warhammer-40000',
    'age-of-sigmar-terrain': 'age-of-sigmar',
    'the-old-world-terrain': 'the-old-world',
}
# Categories whose faction is an army the Army filter can offer.
ARMY_CATEGORIES = {
    'warhammer-40000', 'age-of-sigmar', 'the-old-world', 'horus-heresy', 'middle-earth-mesbg', 'necromunda',
}

LOWS_CACHE_KEY = 'gg_lows_v1'
LOWS_CACHE_SECONDS = 3600
ALL_TIME_TAG = "Lowest We've Tracked"


def render_gift_guide(body):
    """Return the post body with every gift marker filled in (unchanged when it has none)."""
    rows = list(ROW_RE.finditer(body))
    if not rows:
        return body
    context = _load_context(rows)

    def _swap(match):
        attrs, kind, key, inner = match.groups()
        return _RENDERERS[kind](attrs, key, inner, context)

    body = LIST_RE.sub(lambda found: _sorted_list(found, _swap), body)
    return _count_contents(ROW_RE.sub(_swap, body))     # also fills any row outside a list


def _count_contents(body):
    """Put each section's number of gifts beside its line in the table of contents."""
    parts = _SECTION_RE.split(body)          # [before, id, html, id, html, ...]
    counts = {name: html.count('<li class="gg-row') for name, html in zip(parts[1::2], parts[2::2])}

    def _add(match):
        number = counts.get(match.group(2))
        return f'{match.group(1)} <span class="gg-toc-count">{number}</span>' if number else match.group(1)

    return _TOC_RE.sub(_add, body)


def _sort_key(row):
    """Pinned rows, then rows with a price, then the biggest dollar saving and percent."""
    found = dict(_SORT_RE.findall(row.split('>', 1)[0]))
    return 'pin' in found, 'price' in found, float(found.get('saved', 0)), float(found.get('off', 0))


def _sorted_list(match, swap):
    """
    One section's rows, biggest dollar saving first. A section with a "Show All" cut still opens
    with as many rows as its markers asked for.
    """
    opening, inner, closing = match.groups()
    markers = list(ROW_RE.finditer(inner))
    shown = sum('gg-more' not in marker.group(1) for marker in markers)
    rows = sorted(filter(None, map(swap, markers)), key=_sort_key, reverse=True)
    rows = [row.replace(' gg-more"', '"', 1) for row in rows]
    if shown < len(markers):
        rows[shown:] = [row.replace('class="gg-row"', 'class="gg-row gg-more"', 1) for row in rows[shown:]]
    return '\n'.join([opening, *rows, closing])


def _load_context(rows):
    """Fetch every product and price the rows need in as few queries as possible."""
    slugs = {m.group(3) for m in rows if m.group(2) in ('product', 'book')}
    products = {
        p.slug: p for p in
        Product.objects.filter(slug__in=slugs, is_active=True).select_related('category', 'faction')
    }
    offers = {}
    for price in (CurrentPrice.objects.filter(product__in=products.values())
                  .exclude(retailer__is_uk=True).select_related('retailer')):
        offers.setdefault(price.product_id, []).append(price)
    books = {}
    for price in (BookFormatPrice.objects.filter(product__in=products.values(), currency='USD')
                  .select_related('retailer').order_by('price')):
        books.setdefault(price.product_id, []).append(price)
    kits = [products[m.group(3)] for m in rows if m.group(2) == 'product' and m.group(3) in products]
    entries, list_prices = load_prices()
    return {'products': products, 'offers': offers, 'books': books, 'lows': _price_lows(kits, offers),
            'entries': entries, 'list_prices': list_prices}


def _msrp(product):
    """The product's MSRP, or None when it is missing or only an estimate."""
    if (product.description or '').startswith('*Estimate'):
        return None
    return product.msrp or None


def _best_offer(product, offers):
    """The cheapest in-stock US offer at or below MSRP, or None."""
    msrp = _msrp(product)
    usable = [
        o for o in offers
        if o.price and o.in_stock and not o.not_available and (msrp is None or o.price <= msrp)
    ]
    return min(usable, key=lambda o: o.price, default=None)


def _current_low(product, rows, events):
    """(price, days) of the low the product page's chart is headlining today, or None."""
    if product.uses_market_price or product.author:          # these get no chart
        return None
    gw = next((o for o in rows if o.retailer.slug == 'games-workshop' and o.price and not o.not_available), None)
    chart = build_price_chart(product, 'us', rows, gw.price if gw else product.msrp, events=events)
    low = chart['headline'] if chart else None
    return (low['price'], low['days']) if low else None


def _price_lows(products, offers):
    """{product id: current low} for the kits on the page, read in one query and cached for an hour."""
    cached = cache.get(LOWS_CACHE_KEY) or {}
    missing = [p for p in products if p.pk not in cached]
    if not missing:
        return cached
    events = load_events_for([p.pk for p in missing], is_uk=False)
    for product in missing:
        cached[product.pk] = _current_low(product, offers.get(product.pk, []), events.get(product.pk, []))
    cache.set(LOWS_CACHE_KEY, cached, LOWS_CACHE_SECONDS)
    return cached


def _low_tag(product, offer, lows):
    """'Lowest We've Tracked' and the like, only when the row's price is the chart's current low."""
    low = lows.get(product.pk)
    if not low or offer is None or offer.price != low[0]:
        return ''
    days = low[1]
    return ALL_TIME_TAG if days is None else TITLES[days]


def _picture(src, alt):
    """A small square picture with a WebP copy from the image resizer, or nothing without a source."""
    if not src:
        return ''
    img = f'<img src="{escape(src)}" alt="{escape(alt)}" width="72" height="72" loading="lazy">'
    if 'iwata-airbrush.com' in src:          # this host blocks the resizer
        return img
    webp = f'https://wsrv.nl/?url={quote(src, safe="")}&amp;output=webp&amp;w=144&amp;h=144&amp;fit=contain&amp;cbg=white'
    return f'<picture><source srcset="{webp}" type="image/webp">{img}</picture>'


def _link(url, text, retailer_slug=''):
    """An outbound link, marked sponsored for stores that pay us a commission."""
    paid = retailer_slug in _SPONSORED_RETAILERS or AFFILIATE_RE.search(url)
    rel = 'noopener noreferrer sponsored' if paid else 'noopener noreferrer'
    return f'<a href="{escape(url)}" target="_blank" rel="{rel}">{escape(text)}</a>'


def _store(offer):
    """The shop's name, linked, saying so when the listing is loose parts still on the sprue."""
    name = offer.retailer.name
    link = _link(offer.url, name, offer.retailer.slug) if offer.url else escape(name)
    if 'on sprue' in (getattr(offer, 'listing_title', '') or '').lower():
        link += ' <span class="gg-label">(on sprue)</span>'
    return link


def _cell(label, value, css=''):
    """One 'label: value' line of the price column."""
    css_class = f' class="{css}"' if css else ''
    name = f'<span class="gg-label">{label}</span>' if label else ''
    return f'<span class="gg-cell">{name}<span{css_class}>{value}</span></span>'


def _offer_html(price, store_link, saving, price_label='Cheapest'):
    """The price column: price, store and (only when there is one) the saving."""
    cells = [_cell(price_label, escape(_format_price(price)), 'gg-price'), _cell('Shop', store_link)]
    if saving:
        cells.append(_cell('', escape(saving), 'gg-save'))
    return f'<span class="gg-offer">{"".join(cells)}</span>'


def _no_offer_html(message):
    """The price column when there is no price to show."""
    return f'<span class="gg-offer gg-offer-none">{message}</span>'


def _saving(price, msrp):
    """(percent, dollars) saved against MSRP, or (0, None) when there is no real discount."""
    if not msrp or price >= msrp:
        return 0, None
    percent = round((msrp - price) / msrp * 100)
    return (percent, msrp - price) if percent >= 1 else (0, None)


def _saving_text(percent, saved):
    """'18% off / $4.50 saved', or whichever half is known."""
    parts = [f'{percent}% off' if percent else '', f'{_format_price(saved)} saved' if saved else '']
    return ' / '.join(part for part in parts if part)


def _price_data(price, percent, saved):
    """The values the filters and the sort read."""
    return {'price': str(price), 'off': str(percent), 'saved': str(saved) if saved else ''}


def _plain_name(name):
    """A product name with its long dash written as a colon or brackets (blog copy has no dashes)."""
    parts = DASH_RE.split(name, maxsplit=1)
    if len(parts) == 1:
        return name
    head, tail = parts[0], DASH_RE.sub(' ', parts[1])
    return f'{head} ({tail})' if ':' in head else f'{head}: {tail}'


def _row(attrs, data, media, name_link, note, offer, tag=''):
    """Assemble one gift row, keeping the marker's own class and data attributes for the filters."""
    extra = ' gg-more' if 'gg-more' in attrs else ''
    if _marker_attr(attrs, 'pin'):
        data = {**data, 'pin': '1'}          # stays above the savings order
    filters = ''.join(f' data-gg-{key}="{escape(value)}"' for key, value in data.items() if value not in (None, ''))
    badge = f'<span class="gg-tag">{escape(tag)}</span>' if tag else ''
    note_html = f'<span class="gg-note">{note}</span>' if note else ''
    return (f'<li class="gg-row{extra}"{filters}><span class="gg-media">{media}</span>'
            f'<span class="gg-body">{name_link}{badge}{note_html}</span>{offer}</li>')


def _name_and_note(inner, default_name):
    """Split a marker's content into (name, note); a <strong> overrides the default name."""
    match = _STRONG_RE.search(inner)
    if not match:
        return escape(_plain_name(default_name)), inner.strip()
    return match.group(1).strip(), _STRONG_RE.sub('', inner, count=1).strip()


def _product_filters(product):
    """The Game and Army filter values of a database product."""
    category = product.category.slug if product.category else ''
    faction = product.faction
    if category == 'terrain' and faction:
        category = TERRAIN_GAMES.get(faction.slug, category)
    game, label = GAMES.get(category, ('hobby', GAME_LABELS['hobby']))
    data = {'game': game, 'game-label': label}
    if product.category and product.category.slug in ARMY_CATEGORIES and faction:
        data.update({'army': faction.slug, 'army-label': faction.name})
    return data


def _product_url(product):
    """The product page, where every store is compared."""
    return reverse('products:detail', args=[product.slug])


def _product_link(product, name):
    """The row's name, linked to the product page."""
    return f'<a class="gg-name" href="{_product_url(product)}">{name}</a>'


def _render_product(attrs, slug, inner, context):
    """A kit, paint set, tool or terrain piece we track."""
    product = context['products'].get(slug)
    if product is None:
        return ''
    name, note = _name_and_note(inner, product.name)
    data = _product_filters(product)
    offer = _best_offer(product, context['offers'].get(product.pk, []))
    link = _product_link(product, name)
    if offer is None:
        column = _no_offer_html(f'No deal in stock right now. <a href="{_product_url(product)}">All stores</a>')
        return _row(attrs, data, _picture(product.image_url, product.name), link, note, column)
    percent, saved = _saving(offer.price, _msrp(product))
    data.update(_price_data(offer.price, percent, saved))
    column = _offer_html(offer.price, _store(offer), _saving_text(percent, saved))
    return _row(attrs, data, _picture(product.image_url, product.name), link, note, column,
                _low_tag(product, offer, context['lows']))


def _best_book_offer(prices):
    """(offer, MSRP row price) for the cheapest paperback in stock, else the cheapest hardback."""
    for book_format in (BookFormatPrice.FORMAT_SOFTBACK, BookFormatPrice.FORMAT_HARDBACK):
        rows = [p for p in prices if p.format == book_format]
        msrp = next((p.price for p in rows if p.is_msrp_source and p.price), None)
        usable = [p for p in rows if p.price and p.in_stock and not p.not_available
                  and (msrp is None or p.price <= msrp)]
        if usable:
            return min(usable, key=lambda p: p.price), msrp
    return None, None


def _render_book(attrs, slug, inner, context):
    """A novel or art book, priced by its cheapest printed format."""
    product = context['products'].get(slug)
    if product is None:
        return ''
    name, note = _name_and_note(inner, product.name)
    data = {'game': 'books', 'game-label': GAME_LABELS['books']}
    note = note or escape(product.author or '')
    offer, msrp = _best_book_offer(context['books'].get(product.pk, []))
    media = _picture(product.image_url, product.name)
    link = _product_link(product, name)
    if offer is None:
        column = _no_offer_html(f'<a href="{_product_url(product)}">See all formats</a>')
        return _row(attrs, data, media, link, note, column)
    percent, saved = _saving(offer.price, msrp)
    data.update(_price_data(offer.price, percent, saved))
    column = _offer_html(offer.price, _store(offer), _saving_text(percent, saved),
                         price_label=offer.get_format_display())
    return _row(attrs, data, media, link, note, column)


def _marker_attr(attrs, name, default=''):
    """The value of one data-gg-* attribute on a marker."""
    match = re.search(rf'\bdata-gg-{name}="([^"]*)"', attrs)
    return match.group(1) if match else default


def _list_price(attrs, key, context):
    """A gift's MSRP: the one written on its marker, else the last one Amazon reported."""
    for value in (_marker_attr(attrs, 'msrp'), context['list_prices'].get(key)):
        try:
            if value and Decimal(value) > 0:
                return Decimal(value)
        except InvalidOperation:
            continue
    return None


def _external_offer(attrs, key, found, link_html, context):
    """
    The price column of a gift from outside our database. Amazon's own saving wins when it sends
    one; otherwise the saving is measured against the gift's MSRP.
    """
    price, percent, saved = found
    msrp = _list_price(attrs, key, context)
    if msrp and price > msrp * OVER_LIST:
        return {}, _no_offer_html(f'Over list price right now at {link_html(None)}.')
    if not saved and msrp:
        percent, saved = _saving(price, msrp)
    column = _offer_html(price, link_html(None), _saving_text(percent, saved), price_label='Price')
    return _price_data(price, percent, saved), column


def _outbound_name(url, name, paid):
    """A row's name linked straight to a shop, marked sponsored when the shop pays us."""
    rel = 'noopener noreferrer sponsored' if paid else 'noopener noreferrer'
    return f'<a class="gg-name" href="{escape(url)}" target="_blank" rel="{rel}">{name}</a>'


def _render_external(attrs, inner, url, store, kind, key, context):
    """A gift sold outside our database (Amazon or Steam), priced from the refreshed cache."""
    name, note = _name_and_note(inner, store)
    game = _marker_attr(attrs, 'game', 'video' if kind == 'steam' else 'hobby')
    data = {'game': game, 'game-label': GAME_LABELS.get(game, game)}
    slug = 'amazon' if kind == 'asin' else 'steam'
    media = _picture(unescape(_marker_attr(attrs, 'img')), unescape(re.sub(r'<[^>]+>', '', name)))
    link = _outbound_name(url, name, slug == 'amazon')
    found = current_price(kind, key, context['entries'])
    if found is None:
        return _row(attrs, data, media, link, note, _no_offer_html(_link(url, f'Check price on {store}', slug)))
    prices, column = _external_offer(
        attrs, key, found, lambda text: _link(url, text or store, slug), context)
    data.update(prices)
    return _row(attrs, data, media, link, note, column)


def _render_amazon(attrs, asin, inner, context):
    """An Amazon gift, linked with our affiliate tag."""
    url = f'https://www.amazon.com/dp/{asin}?tag={settings.AMAZON_ASSOCIATE_TAG}'
    return _render_external(attrs, inner, url, 'Amazon', 'asin', asin, context)


def _render_steam(attrs, app_id, inner, context):
    """A video game on Steam."""
    url = f'https://store.steampowered.com/app/{app_id}/'
    return _render_external(attrs, inner, url, 'Steam', 'steam', app_id, context)


def _render_link(attrs, url, inner, context):
    """A gift from a shop we have no prices for: linked, with no price shown."""
    store = _marker_attr(attrs, 'store', 'the shop')
    name, note = _name_and_note(inner, store)
    url = unescape(url)
    game = _marker_attr(attrs, 'game', 'hobby')
    data = {'game': game, 'game-label': GAME_LABELS.get(game, game)}
    media = _picture(unescape(_marker_attr(attrs, 'img')), unescape(re.sub(r'<[^>]+>', '', name)))
    link = _outbound_name(url, name, bool(AFFILIATE_RE.search(url)))
    return _row(attrs, data, media, link, note, _no_offer_html(_link(url, f'See price at {store}')))


_RENDERERS = {
    'link': _render_link,
    'product': _render_product,
    'book': _render_book,
    'asin': _render_amazon,
    'steam': _render_steam,
}
