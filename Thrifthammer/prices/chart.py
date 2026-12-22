"""
Price history chart for a product page.

Turns the PriceHistory rows of one product (one region) into a day-by-day chart
and the "lowest price in 30 / 90 / 180 / 365 days / ever" figures. Nothing is ever
deleted or changed here: PriceHistory keeps growing, and a reading that looks
wrong is only left out of the calculation, every time the chart is built.

How a chart is worked out:
  * PriceHistory is written only when a price or stock status changes, so each
    retailer is a step line: its last reading stays true until its next one.
    A retailer counts on a day only when its last reading was in stock.
  * A retailer that no longer has a live price on the product page stops counting
    the day after its last reading (a blanked row writes no history of its own).
  * A reading is left out (a bad scrape) when it is under 10% or over 200% of the
    product's reference price: the live Games Workshop price, else the stored
    MSRP. With neither, the median of all in-stock readings is the reference.
  * Per day: Best price (cheapest retailer), Typical price (median of the
    retailers) and Average price (mean). The Average leaves out Games Workshop's own
    price and is only shown when at least two other retailers are in stock.
  * The lows (30 / 90 / 180 / 365 days, all time) only count retailers we have tracked for
    at least 14 days. A shop's first prices are not a record, because we cannot say
    what it charged before we started watching. The Best price line itself still
    includes every shop, so it matches the price table on the page.
  * A low is "fresh" when its price was reached in the last 7 days, and it is dated
    from the day the price was first reached, not the latest day it was still there.
  * A low needs the price to have been at least 3% higher somewhere in the same
    window, so a price that never moved is not called a record.
  * Out-of-print products that already show an Average Market Price, and books
    (priced per format, no history), get no chart.
"""

import json
import statistics
from collections import defaultdict, namedtuple
from datetime import timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.core.cache import cache
from django.utils import timezone

from .models import PriceHistory

OUTLIER_LOW = Decimal('0.10')        # under 10% of the reference price: a bad scrape
OUTLIER_HIGH = Decimal('2.00')       # over 200% of the reference price: a bad scrape
GW_SLUGS = frozenset({'games-workshop', 'games-workshop-uk'})   # Games Workshop's own store rows
WINDOWS = (30, 90, 180, 365)         # days
ALL_TIME_MIN_DAYS = 30               # tracked days needed before "all-time low" means anything
MIN_SPREAD = Decimal('1.03')         # a low is only notable if the window was once 3% higher
MIN_DAYS_FOR_CHART = 7               # tracked days needed before a chart is shown
NEW_RETAILER_DAYS = 14               # a retailer's prices count towards the lows after this many tracked days
FRESH_DAYS = 7                       # a low reached within this many days is a fresh drop
MIN_AVERAGE_RETAILERS = 2            # retailers (Games Workshop excluded) needed for an Average price
CACHE_SECONDS = 3600
CACHE_VERSION = 4

LOW_PHRASES = {
    30: "the lowest price in 30 days",
    90: "the lowest price in 90 days",
    180: "the lowest price in 180 days",
    365: "the lowest price in a year",
    None: "the lowest price we've tracked",
}
TITLES = {30: 'Lowest 30 Days', 90: 'Lowest 90 Days', 180: 'Lowest 180 Days', 365: 'Lowest Annual',
          None: 'Lowest All Time'}

Event = namedtuple('Event', 'retailer_id name slug price in_stock day')
Offer = namedtuple('Offer', 'retailer_id name slug price')


def get_price_chart(product, region, current_prices, reference_price):
    """
    The chart for one product page, cached for an hour (None when it gets no chart).

    ``current_prices`` is the page's own CurrentPrice list for the region and
    ``reference_price`` the page's Games Workshop price (or stored MSRP).
    """
    if product.uses_market_price or product.author:
        return None
    key = f'price_chart|v{CACHE_VERSION}|{product.pk}|{region}'
    cached = cache.get(key)
    if cached is None:
        cached = {'chart': build_price_chart(product, region, current_prices, reference_price)}
        cache.set(key, cached, timeout=CACHE_SECONDS)
    return cached['chart']


def build_price_chart(product, region, current_prices, reference_price, today=None, events=None):
    """
    The chart numbers and JSON for one product and region, or None when there is too little history.

    Pass ``events`` (from load_events_for) when building many products, to read history once.
    """
    if events is None:
        events = _load_events(product, region == 'uk')
    if not events:
        return None
    today = today or timezone.now().astimezone(dt_timezone.utc).date()
    reference = Decimal(reference_price) if reference_price else _median_reference(events)
    live_ids = {cp.retailer_id for cp in current_prices if cp.price and cp.in_stock and not cp.not_available}
    start = events[0].day
    offers, ignored = _daily_offers(events, reference, live_ids, start, today)
    days = [_day_stats(day_offers) for day_offers in offers]
    if sum(1 for day in days if day) < MIN_DAYS_FOR_CHART:
        return None
    first_days = _first_days(events)
    established = {rid for rid, first in first_days.items() if (today - first).days >= NEW_RETAILER_DAYS}
    record_days = [_day_stats([offer for offer in day_offers if offer.retailer_id in established])
                   for day_offers in offers]
    lows = _lows(record_days, start)
    chart = {
        'currency': 'GBP' if region == 'uk' else 'USD',
        'symbol': '£' if region == 'uk' else '$',
        'tracked_since': start,
        'days': len(days),
        'reference': reference_price,
        'ignored_readings': ignored,
        'lows': lows,
        'headline': next((low for low in reversed(lows) if low['is_now']), None),
        'now': _now_summary(days, offers),
    }
    chart['verdict'] = _verdict(chart, today)
    chart['json'] = _chart_json(chart, days, start, reference_price)
    return chart


def _load_events(product, is_uk):
    """Every history reading of this product at this region's retailers, oldest first."""
    return load_events_for([product.pk], is_uk).get(product.pk, [])


def load_events_for(product_ids, is_uk):
    """{product id: its history readings at this region's retailers, oldest first}, in one query."""
    rows = (
        PriceHistory.objects
        .filter(product_id__in=product_ids, retailer__is_uk=is_uk)
        .order_by('recorded_at', 'id')
        .values_list('product_id', 'retailer_id', 'retailer__name', 'retailer__slug', 'price', 'in_stock', 'recorded_at')
    )
    events = defaultdict(list)
    for product_id, rid, name, slug, price, in_stock, at in rows.iterator():
        events[product_id].append(Event(rid, name, slug, price, in_stock, at.astimezone(dt_timezone.utc).date()))
    return dict(events)


def _median_reference(events):
    """Reference price for a product with no Games Workshop price or MSRP: the median in-stock reading."""
    prices = [event.price for event in events if event.in_stock]
    return statistics.median(prices) if prices else None


def _within_bounds(price, reference):
    """True when the reading is believable next to the reference (no reference: believe it)."""
    return reference is None or OUTLIER_LOW * reference <= price <= OUTLIER_HIGH * reference


def _daily_offers(events, reference, live_ids, start, today):
    """
    One list of Offers per day from ``start`` to ``today``, plus how many readings were left out.

    A retailer's offer carries forward until its next reading. An out-of-stock reading
    switches it off. A bad scrape is skipped as if it had never been recorded, so the
    retailer's previous price simply carries on.
    """
    by_day = defaultdict(list)
    last_day = {}
    for event in events:
        by_day[event.day].append(event)
        last_day[event.retailer_id] = event.day
    state, ignored, per_day = {}, 0, []
    for step in range((today - start).days + 1):
        day = start + timedelta(days=step)
        for event in by_day.get(day, ()):
            if event.in_stock and not _within_bounds(event.price, reference):
                ignored += 1
                continue
            state[event.retailer_id] = (
                Offer(event.retailer_id, event.name, event.slug, event.price) if event.in_stock else None)
        for retailer_id, final_day in last_day.items():
            if retailer_id not in live_ids and final_day < day:
                state[retailer_id] = None           # no longer listed: stops the day after its last reading
        per_day.append([offer for offer in state.values() if offer])
    return per_day, ignored


def _first_days(events):
    """The day each retailer's first reading for this product was recorded."""
    first = {}
    for event in events:
        first.setdefault(event.retailer_id, event.day)
    return first


def _day_stats(offers):
    """
    (best price, its retailer, typical price, average price) for one day, or None with no offers.

    The average is None unless at least two retailers other than Games Workshop are in
    stock: with one, it would only repeat the Best price.
    """
    if not offers:
        return None
    best = min(offers, key=lambda offer: offer.price)
    others = [offer.price for offer in offers if offer.slug not in GW_SLUGS]
    average = sum(others) / len(others) if len(others) >= MIN_AVERAGE_RETAILERS else None
    return best.price, best.name, statistics.median(offer.price for offer in offers), average


def _lows(days, start):
    """The lowest Best price over 30, 90 and 365 days and all time, each flagged when today is at it."""
    lows = []
    for window in WINDOWS:
        if len(days) > window:                      # history must cover the whole window
            lows.append(_window_low(days, start, len(days) - window, f'{window}-day low', window))
    if len(days) >= ALL_TIME_MIN_DAYS:
        lows.append(_window_low(days, start, 0, 'All-time low', None))
    return [low for low in lows if low]


def _run_start(days, index):
    """The first day of the unbroken run, ending at ``index``, on which the Best price did not change."""
    price = days[index][0]
    while index > 0 and days[index - 1] and days[index - 1][0] == price:
        index -= 1
    return index


def _window_low(days, start, first_index, label, window):
    """
    The low of the Best price from ``first_index`` to today; None when no day in it had a price.

    ``since`` is the day the price was first reached (the start of its latest run at that
    price), ``was`` the Best price the day before, and ``fresh`` is True for a drop that is
    still new. A price that has sat at the low for weeks is a low, but not a fresh one.
    """
    seen = [(day[0], index) for index, day in enumerate(days) if index >= first_index and day]
    if not seen:
        return None
    low = min(price for price, _ in seen)
    high = max(price for price, _ in seen)
    when = max(index for price, index in seen if price == low)     # most recent day it was that low
    since = _run_start(days, when)
    today_best = days[-1][0] if days[-1] else None
    is_now = today_best is not None and today_best <= low and high >= low * MIN_SPREAD
    return {
        'label': label,
        'title': TITLES[window],
        'days': window,
        'price': low,
        'since': start + timedelta(days=since),
        'was': days[since - 1][0] if since > 0 and days[since - 1] else None,
        'retailer': days[when][1],
        'is_now': is_now,
        'held': when == len(days) - 1,      # the price is still at this low today
        'fresh': is_now and (len(days) - 1 - since) <= FRESH_DAYS,
    }


def _fmt_money(symbol, value):
    """A price as text, for example $1,234.50."""
    return f'{symbol}{value:,.2f}'


def _fmt_day(day, today):
    """A date as text, for example 7 Dec (the year is added for a date outside this year)."""
    text = f"{day.day} {day.strftime('%b')}"
    return text if day.year == today.year else f'{text} {day.year}'


def _lowest_ever_sentence(chart, today):
    """
    One sentence about the lowest price we've tracked ('' when there is nothing to add).

    Left empty when no low can be called yet, and when today's price equals the lowest
    (a price that has barely moved has no record worth announcing). Today's price can only
    be below the lowest when a newly tracked retailer undercuts it, and the sentence says so.
    """
    low = chart['lows'][-1] if chart['lows'] else None
    if not low or low['days'] is not None:
        return ''
    now = chart['now']
    if now and now['best'] == low['price']:
        return ''
    kind = "The lowest from retailers we've tracked longer" if now and now['best'] < low['price'] \
        else "The lowest we've tracked"
    price = _fmt_money(chart['symbol'], low['price'])
    return f"{kind} is {price} at {low['retailer']} on {_fmt_day(low['since'], today)}."


def _verdict(chart, today):
    """
    The one-sentence summary above the chart, in plain words.

    A low that is still on says where and when it was reached; otherwise the sentence
    gives today's best price and the lowest price on record.
    """
    symbol, low, now = chart['symbol'], chart['headline'], chart['now']
    if low:
        where = f"{_fmt_money(symbol, low['price'])} at {low['retailer']}"
        text = f"{where} is {LOW_PHRASES[low['days']]}."
        if low['fresh']:
            was = f" from {_fmt_money(symbol, low['was'])}" if low['was'] else ''
            return f"{text} It dropped on {_fmt_day(low['since'], today)}{was}."
        return f"{text} It has held since {_fmt_day(low['since'], today)}."
    lowest = _lowest_ever_sentence(chart, today)
    if now:
        lead = f"Best price today is {_fmt_money(symbol, now['best'])} at {now['retailer']}."
    else:
        lead = 'Nothing is in stock today.'
    if lowest:
        return f'{lead} {lowest}'
    since = _fmt_day(chart['tracked_since'], today)
    if chart['lows']:
        return f'{lead} The price has barely moved since we started tracking it on {since}.'
    return f"{lead} We've tracked this since {since}. That is not enough history to call a low yet."


def _now_summary(days, offers):
    """Today's Best, Typical and Average price and how many retailers are in stock (None when nothing is)."""
    if not days[-1]:
        return None
    best, retailer, typical, average = days[-1]
    return {'best': best, 'retailer': retailer, 'typical': typical, 'average': average,
            'retailers': len(offers[-1])}


def _money(value):
    """A Decimal as a two-decimal float for the JSON (None stays None)."""
    return None if value is None else round(float(value), 2)


def _chart_json(chart, days, start, reference_price):
    """The data the chart script draws: one entry per day from ``start``, null on a day with no price."""
    names = sorted({day[1] for day in days if day})
    index = {name: number for number, name in enumerate(names)}
    payload = {
        'start': start.isoformat(),
        'currency': chart['currency'],
        'symbol': chart['symbol'],
        'msrp': _money(reference_price),
        'retailers': names,
        'best': [_money(day[0]) if day else None for day in days],
        'bestAt': [index[day[1]] if day else None for day in days],
        'typical': [_money(day[2]) if day else None for day in days],
        'average': [_money(day[3]) if day else None for day in days],
        'lows': [{'label': low['label'], 'days': low['days'], 'price': _money(low['price']),
                  'since': low['since'].isoformat(), 'retailer': low['retailer'], 'isNow': low['is_now']}
                 for low in chart['lows']],
    }
    text = json.dumps(payload, separators=(',', ':'), ensure_ascii=False)
    # Safe inside a <script type="application/json"> block: no "</script>" or "<!--" can be formed.
    return text.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
