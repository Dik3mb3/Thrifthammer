"""
Product catalog models for Thrifthammer.

Includes Category, Faction, Retailer, and Product models.
Prices are stored in the separate `prices` app (CurrentPrice, PriceHistory).
"""

import uuid

from django.core.cache import cache
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

# Sentinel object used by get_cheapest_price() to distinguish a cached None
# (product has no prices) from a cache miss. Using `is not None` would cause
# products with no prices to skip the cache and re-query on every request.
_CACHE_MISS = object()

# A manual link is hidden from the product page once the link checker has
# found it broken on this many runs in a row (a working check resets the count).
MANUAL_FAIL_LIMIT = 2

# Retailers that charge postage on every order (no free-shipping threshold), so the
# price they list is not what the buyer pays in total. Their price rows carry SHIPPING_NOTE.
SHIPPING_EXTRA_RETAILER_SLUGS = frozenset({'gaming-frome'})
SHIPPING_NOTE = '(*excludes shipping)'

# Where a manual link came from. Stored so a review can tell an official Games
# Workshop PDF from a fan library or a forum thread.
MANUAL_SOURCE_CHOICES = [
    ('official', 'Games Workshop (official PDF)'),
    ('buildinstructions', 'Build Instructions (fan library)'),
    ('aggregator', 'Manual aggregator site'),
    ('community', 'Community thread or archive'),
]


class Category(models.Model):
    """
    Warhammer product category (e.g. 40K, Age of Sigmar, Paints, etc.).

    Categories are top-level groupings. Factions belong to categories.
    """

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True, db_index=True)
    description = models.TextField(blank=True)
    sort_order = models.IntegerField(
        default=50,
        help_text='Lower numbers sort first. Use to pin categories above alphabetical order.',
    )
    parent_category = models.ForeignKey(
        'self',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='subcategories',
        help_text=(
            'Parent category for nested groupings (e.g. "Warhammer" under '
            '"Books and Novels"). Blank for top-level categories.'
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'categories'
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """Auto-generate slug from name if not set. Never allow user-controlled slugs."""
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class Faction(models.Model):
    """
    Warhammer faction within a category (e.g. Space Marines within 40K).

    Factions help users filter products by army/faction.
    """

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True, db_index=True)
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, related_name='factions',
    )
    description = models.TextField(blank=True)
    parent_faction = models.ForeignKey(
        'self',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='sub_factions',
        help_text='Parent faction whose units this faction can also field (e.g. Space Marines for Ultramarines).',
    )

    # ── Faction page content ────────────────────────────────────────────────
    display_name = models.CharField(
        max_length=100, blank=True, default='',
        help_text='Override the display name shown on the faction page (e.g. "Adeptus Custodes"). '
                  'Defaults to the faction name if blank.',
    )
    hero_tagline = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Short hero strapline shown on the faction page (e.g. "The Emperor\'s Elite").',
    )
    hero_image_url = models.URLField(
        blank=True, default='',
        help_text='URL to faction hero banner image.',
    )
    synopsis = models.TextField(
        blank=True, default='',
        help_text='SEO-optimised faction description (~150-200 words) shown on the faction page.',
    )
    difficulty = models.CharField(
        max_length=50, blank=True, default='',
        help_text='Difficulty rating shown in the Quick Stats bar (e.g. "Beginner Friendly").',
    )
    model_count_rating = models.CharField(
        max_length=50, blank=True, default='',
        help_text='Model count shown in the Quick Stats bar (e.g. "Low (20-40 models)").',
    )
    painting_complexity = models.CharField(
        max_length=50, blank=True, default='',
        help_text='Painting complexity shown in the Quick Stats bar (e.g. "Easy-Medium").',
    )
    playstyle = models.CharField(
        max_length=100, blank=True, default='',
        help_text='Playstyle summary shown in the Quick Stats bar (e.g. "Melee Elite").',
    )
    price_range_display = models.CharField(
        max_length=50, blank=True, default='',
        help_text='Price range shown in the Quick Stats bar (e.g. "£-££").',
    )
    blog_tag = models.ForeignKey(
        'blog.Tag',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='factions',
        help_text='Blog tag whose posts appear in the Related Posts section of the faction page.',
    )

    updated_at = models.DateTimeField(
        auto_now=True,
        help_text='Timestamp of the last field change — used by the sitemap for crawl prioritisation.',
    )

    class Meta:
        ordering = ['category', 'name']

    def __str__(self):
        return f"{self.name} ({self.category})"

    def save(self, *args, **kwargs):
        """Auto-generate slug from name if not set."""
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class Retailer(models.Model):
    """
    A store that sells Warhammer products.

    Retailers are linked to CurrentPrice records. Only active retailers
    are shown in price comparisons.
    """

    name = models.CharField(max_length=200, unique=True)
    slug = models.SlugField(max_length=200, unique=True, db_index=True)
    website = models.URLField()
    logo_url = models.URLField(
        blank=True,
        help_text='URL to retailer logo image',
    )
    affiliate_id = models.CharField(
        max_length=200, blank=True,
        help_text='Affiliate/partner ID for building tracked links',
    )
    country = models.CharField(
        max_length=10, blank=True, default='UK',
        help_text='Primary country this retailer serves (e.g. UK, US)',
    )
    is_active = models.BooleanField(default=True)
    is_uk = models.BooleanField(
        default=False,
        help_text='True for UK-only retailers (GBP prices). Used to isolate UK prices from US pages.',
    )

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def shipping_note(self):
        """
        Short note to print next to this retailer's prices, or '' when none applies.

        Gaming Frome has no free shipping, so its listed price leaves out postage.
        """
        return SHIPPING_NOTE if self.slug in SHIPPING_EXTRA_RETAILER_SLUGS else ''

    def save(self, *args, **kwargs):
        """Auto-generate slug from name if not set."""
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class Product(models.Model):
    """
    A Warhammer kit or product listed in the catalog.

    Products have a canonical GW retail price (msrp) and are linked to
    CurrentPrice records from various retailers for price comparison.

    Performance notes:
    - slug and gw_sku are indexed for fast lookups
    - Use select_related('category', 'faction') when fetching product lists
    - Use prefetch_related('current_prices__retailer') for price comparison pages

    IMPORTANT — cache invalidation:
    products/signals.py registers a post_save handler that clears the product
    detail cache and increments the list-page generation counter whenever a
    record is saved via .save() or update_or_create().

    DO NOT use QuerySet.update() to modify Product records in bulk.
    QuerySet.update() bypasses Django signals, which means caches will NOT be
    invalidated and the site will serve stale data.  Use .save() or
    update_or_create() instead.
    """

    name = models.CharField(max_length=300)
    author = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Book author, displayed under the title as "by: Author Name". Blank for non-book products.',
    )
    slug = models.SlugField(max_length=300, unique=True, db_index=True)
    gw_sku = models.CharField(
        max_length=50, blank=True, db_index=True,
        help_text='Games Workshop SKU / product code',
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='products',
        db_index=True,
    )
    faction = models.ForeignKey(
        Faction,
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='products',
        db_index=True,
    )
    secondary_factions = models.ManyToManyField(
        Faction,
        blank=True,
        related_name='secondary_products',
        help_text=(
            'Additional factions this product should appear under on the site. '
            'The primary faction FK above is unchanged. '
            'Use this to surface cross-faction units (e.g. Chaos Daemons units '
            'that also belong to a mono-god faction).'
        ),
    )
    description = models.TextField(blank=True)
    gw_url = models.URLField(blank=True, help_text='Official GW product page')
    image_url = models.URLField(blank=True)
    manual_url = models.URLField(
        max_length=500, blank=True, default='',
        help_text=(
            'Link to an instruction manual hosted elsewhere. Link only: never copy or '
            're-host the file. The Instruction Manual button on the product page shows '
            'only while this is filled in and the link checker has not found it broken.'
        ),
    )
    manual_source = models.CharField(
        max_length=20, blank=True, default='', choices=MANUAL_SOURCE_CHOICES,
        help_text='Where the manual link came from.',
    )
    manual_checked_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When the check_manual_links command last got a definite answer for this link.',
    )
    manual_fail_count = models.PositiveSmallIntegerField(
        default=0,
        help_text=(
            'Broken-link checks in a row. At 2 the button is hidden; a working check resets it to 0. '
            'Set it back to 0 by hand to show the button again.'
        ),
    )
    msrp = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text='Games Workshop recommended retail price',
    )
    msrp_gbp = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text='GW UK retail price in GBP. Populated by the GW UK MSRP scraper.',
    )
    market_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text=(
            'Average Market Price: the median of the prices tracked at US retailers, '
            'for out-of-print products that have no MSRP. Written by the '
            'refresh_market_prices command, not by hand.'
        ),
    )
    uses_market_price = models.BooleanField(
        default=False,
        help_text=(
            'Tick for out-of-print products with no MSRP. Pages then show the Average '
            'Market Price in place of an MSRP, and refresh_market_prices keeps it '
            'up to date. Leave unticked for anything with a real MSRP.'
        ),
    )
    gw_search_name = models.CharField(
        max_length=300, blank=True, default='',
        help_text=(
            'Override name used when matching against the Games Workshop spreadsheet. '
            'Set this to the EXACT GW product title when the automatic matching picks '
            'the wrong product (e.g. "Khorne Berzerkers" for World Eaters Berzerkers, '
            '"Infiltrator Squad" for Space Marine Infiltrators). '
            'Leave blank to use the standard fuzzy-matching algorithm.'
        ),
    )
    ebay_search_name = models.CharField(
        max_length=200, blank=True, default='',
        help_text=(
            'Override name used when building eBay search queries. '
            'Leave blank to use the product name. '
            'Use this when eBay sellers list a product under a different name '
            'than its display name — e.g. Deathwatch units sold as Space Marine kits.'
        ),
    )
    ebay_search_name_uk = models.CharField(
        max_length=200, blank=True, default='',
        help_text=(
            'UK-only override for the eBay search query name (EBAY_GB). '
            'Leave blank to fall back to ebay_search_name, then product name. '
            'Use when UK eBay listings use different terminology than US listings.'
        ),
    )
    ebay_allow_no_box = models.BooleanField(
        default=False,
        help_text=(
            'When True, eBay listings with "no box" in the title are not filtered '
            'out for this product. Use for kits commonly sold as loose sprues without '
            'retail packaging (e.g. Bloodletters, small infantry sets).'
        ),
    )
    ebay_allow_forge_world = models.BooleanField(
        default=False,
        help_text=(
            'When True, eBay listings with "forge world" in the title are not filtered '
            'out for this product. Use only when Forge World IS the official manufacturer '
            'of this exact catalog SKU (e.g. Blood Bowl Star Players) rather than a '
            'different, untracked resin product sharing the same unit name.'
        ),
    )
    ebay_allow_3d = models.BooleanField(
        default=False,
        help_text=(
            'When True, the default -"3D" search exclusion (meant to block 3D-printed '
            'proxy/knockoff listings) is skipped for this product. Use ONLY when the '
            'official product name itself contains "3D" (e.g. "Deluxe Buildable 3D '
            'Terrain Set"), making that exclusion self-defeating since genuine listings '
            'also say "3D". Set explicitly per SKU — never auto-detected from the name, '
            'to avoid accidentally exposing other products to real 3D-printed knockoffs.'
        ),
    )
    ebay_negative_keywords = models.CharField(
        max_length=400, blank=True, default='',
        help_text=(
            'Space-separated words to exclude from eBay searches (eBay -word syntax). '
            'Use when eBay returns a similar but wrong product. '
            'e.g. "plastic" for Super Glue excludes "Citadel Plastic Glue" listings; '
            '"mk2" for Painting Handle XL excludes standard Mk2 handle listings.'
        ),
    )
    miniswap_negative_keywords = models.CharField(
        max_length=400, blank=True, default='',
        help_text=(
            'Space-separated words that rule out a Miniswap listing for THIS product only '
            '(a separate list from the eBay one; matched as whole words, any case, against '
            'the listing title). Put a phrase in double quotes. A listing id such as '
            'item_AbC123 blocks that one listing. e.g. "5" drops "5 Orlock Gang On Sprue" '
            'when the real kit has ten models.'
        ),
    )
    miniswap_search_name = models.CharField(
        max_length=200, blank=True, default='',
        help_text=(
            'A second name Miniswap sellers use for this product, e.g. "Ambot Automata" for the '
            'Luther Pattern Excavation Automata. A listing may match this name OR the Miniswap '
            'page name (it does not replace it). Quantity, negative keyword and price rules still apply.'
        ),
    )
    ebay_trust_best_match = models.BooleanField(
        default=False,
        help_text=(
            'Books only (update_ebay_book_prices). When True, skips the cheaper-'
            'alternative comparison and always uses eBay Best Match #1, exactly '
            'like every book was matched before that comparison existed. Use '
            'for a title whose search query is too short/generic (a single bare '
            'word, no ISBN anchor) to safely rank by price -- confirmed on '
            '"Fulgrim", where the query kept surfacing new unrelated cheap '
            'items (bits, a t-shirt, a paint pot) no matter what negative '
            'keywords were added, while Best Match #1 was reliably correct.'
        ),
    )
    ebay_allowed_title_words = models.CharField(
        max_length=200, blank=True, default='',
        help_text=(
            'Space-separated words/digits that are normally blocked by the validator '
            'but should be allowed for this product. '
            'e.g. "nos 6" for Bloodcrushers allows "NOS" (New Old Stock) listings '
            'and titles that include the model count "6".'
        ),
    )
    isbn = models.CharField(
        max_length=20, blank=True, default='',
        help_text=(
            'ISBN-10 of the current print edition, used as a precise eBay search '
            'anchor for rules books that get reprinted at each new game edition '
            '(Codexes, Battletomes) -- same principle as BookFormatPrice.isbn for '
            'novels. Leave blank for non-rulebook products.'
        ),
    )
    current_edition = models.CharField(
        max_length=20, blank=True, default='',
        help_text=(
            'Current edition ordinal (e.g. "10th", "4th", "11th"), used as a '
            'required eBay search keyword when the ISBN search returns no '
            'results, so the match still prefers a listing that states the '
            'current edition over an unlabelled or old one. Leave blank for '
            'non-rulebook products.'
        ),
    )
    batch_tag = models.CharField(
        max_length=50, blank=True, default='', db_index=True,
        help_text=(
            'Internal label used to group products by the batch they were added in '
            '(e.g. "phase-2", "phase-3"). Never shown on the site. '
            'Use list_batch_skus to export a SKU list for any tag.'
        ),
    )
    release_date = models.DateField(
        null=True, blank=True, db_index=True,
        help_text=(
            'Date the product goes on sale. Log it when a pre-order SKU is added: '
            'on that date send_release_alerts emails the site owner that it has '
            'officially released. Leave blank when no real date is known.'
        ),
    )
    release_alert_sent_on = models.DateField(
        null=True, blank=True,
        help_text=(
            'Set by send_release_alerts once the release email has gone out, so '
            'each product is announced once. Set it by hand for products that '
            'were already on sale when their release date was logged.'
        ),
    )
    # Allows soft-deletion: inactive products are hidden from catalog
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        indexes = [
            # Composite index for common filter: active products in a category
            models.Index(fields=['is_active', 'category']),
            # Composite index for active products in a faction
            models.Index(fields=['is_active', 'faction']),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """
        Auto-generate slug from name if not set.
        Invalidate cached price data when product is saved.
        """
        if not self.slug:
            self.slug = slugify(self.name).replace('warhammer-40000', 'warhammer-40k')
        super().save(*args, **kwargs)
        # Bust any cached price data for this product
        cache.delete(f'cheapest_price_{self.pk}')

    @property
    def show_manual_button(self):
        """True when the page should offer the Instruction Manual button."""
        return bool(self.manual_url) and self.manual_fail_count < MANUAL_FAIL_LIMIT

    @property
    def best_price(self):
        """
        Return the lowest CurrentPrice object across all retailers.

        Kept as a property alias for backwards compatibility with templates.
        """
        return self.get_cheapest_price()

    def get_cheapest_price(self):
        """
        Return the cheapest in-stock CurrentPrice, cached for 1 hour.

        Falls back to cheapest out-of-stock price if nothing is in stock.
        Results are cached to avoid repeated DB hits on detail pages.

        Cache sentinel: we use a dedicated _MISSING sentinel object rather
        than checking `if cached is not None`, because a product with no
        prices would cache None and then always re-query on every request.
        """
        cache_key = f'cheapest_price_us_{self.pk}'
        cached = cache.get(cache_key, _CACHE_MISS)
        if cached is not _CACHE_MISS:
            return cached

        # Prefer in-stock, fall back to cheapest overall. UK retailers are
        # excluded so GBP prices (stored as raw numbers) never win a USD
        # cheapest-price comparison for US users.
        from prices.models import CurrentPrice  # avoid circular import at module level
        # Rows with no price (no listing, blanked, MAP-hidden) can never be the
        # cheapest; without this exclusion one of them could win and crash callers
        # that do arithmetic on .price (product detail page returned HTTP 500).
        result = (
            CurrentPrice.objects
            .filter(product=self, in_stock=True)
            .exclude(retailer__is_uk=True)
            .exclude(price__isnull=True)
            .select_related('retailer')
            .order_by('price')
            .first()
        ) or (
            CurrentPrice.objects
            .filter(product=self)
            .exclude(retailer__is_uk=True)
            .exclude(price__isnull=True)
            .select_related('retailer')
            .order_by('price')
            .first()
        )

        # Cache for 1 hour — None is a valid result (no prices yet)
        cache.set(cache_key, result, timeout=3600)
        return result

    def get_gw_us_price_value(self):
        """
        Return the GW US retail price as a Decimal, using prefetched current_prices
        if available (army calculator prefetches product__current_prices__retailer).
        Falls back to msrp if no GW US price record exists.
        """
        for cp in self.current_prices.all():
            if not cp.retailer.is_uk and 'games workshop' in cp.retailer.name.lower():
                return cp.price
        return self.msrp

    def get_best_deal(self):
        """
        Return the Retailer offering the lowest current price.

        Returns None if no prices are available.
        """
        cheapest = self.get_cheapest_price()
        return cheapest.retailer if cheapest else None

    def get_savings_vs_retail(self):
        """
        Calculate the monetary saving vs GW retail price (msrp).

        Returns a dict with 'amount' and 'percent', or None if msrp/price
        data is not available.
        """
        if not self.msrp:
            return None
        cheapest = self.get_cheapest_price()
        if not cheapest or cheapest.price is None:
            return None

        amount = self.msrp - cheapest.price
        percent = round((amount / self.msrp) * 100, 1)
        return {
            'amount': amount,
            'percent': percent,
            'retailer': cheapest.retailer,
        }


# Category slugs considered part of the "Warhammer" universe. Shared constant
# used by: send_friday_deals ("Rest of Warhammer" digest scope), accounts.views
# (default de-selection for the Monday Customized Game System digest). Defined
# once here so the two never drift apart as new categories are added.
WARHAMMER_CATEGORY_SLUGS = frozenset({
    'warhammer-40000', 'age-of-sigmar', 'horus-heresy', 'the-old-world',
    'kill-team', 'necromunda', 'warcry', 'blood-bowl', 'books-and-novels',
})

# Category slugs that aren't really a "game system" (pricing mechanics /
# hobby supplies / mixed-line bundles, not a line someone collects). Also
# excluded from the Monday Customized Game System digest's default
# selection -- still manually selectable, just not pre-checked.
NON_GAME_SYSTEM_CATEGORY_SLUGS = frozenset({
    'discount-box-splits', 'paint-supplies', 'miniature-board-games',
})


class NewsletterSignup(models.Model):
    """
    Email address submitted via the homepage deal-alert opt-in or profile page.

    Preference fields control which newsletters the subscriber receives.
    New homepage signups start unconfirmed (is_confirmed=False) and receive a
    confirmation email. Existing subscribers and profile-page toggles are
    confirmed immediately.
    """

    email = models.EmailField(
        unique=True,
        help_text='Email address for weekly deal alert emails.',
    )
    token = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        help_text='Unique token used to generate one-click confirm and unsubscribe links.',
    )
    is_confirmed = models.BooleanField(
        default=True,
        help_text=(
            'Email address confirmed via opt-in link. '
            'Existing subscribers are True by default. '
            'New homepage signups start False until confirmation link is clicked.'
        ),
    )

    # ── Newsletter preferences ────────────────────────────────────────────────
    REGION_US = 'us'
    REGION_UK = 'uk'
    REGION_CHOICES = [
        (REGION_US, 'US'),
        (REGION_UK, 'UK'),
    ]
    region = models.CharField(
        max_length=2,
        choices=REGION_CHOICES,
        default=REGION_US,
        help_text=(
            'Which region this subscriber gets ALL of their digests in -- '
            'one field controls currency/retailer scope for every digest '
            'below (Wednesday/Friday/Sunday/Thursday), not a per-digest choice. '
            'US sends use USD prices from US retailers; UK sends use GBP '
            'prices from UK retailers (games-workshop-uk, ebay-uk, etc). '
            'Set explicitly at signup, not inferred silently from browsing.'
        ),
    )
    monday_40k = models.BooleanField(
        default=True,
        help_text='Receive the Wednesday Warhammer 40K deal digest.',
    )
    friday_other = models.BooleanField(
        default=True,
        help_text='Receive the Friday Age of Sigmar & Other deal digest.',
    )
    sunday_faction = models.BooleanField(
        default=False,
        help_text=(
            'Receive a Sunday personalised faction deal digest. '
            'Subscriber must also select at least one faction.'
        ),
    )
    factions = models.ManyToManyField(
        'Faction',
        blank=True,
        related_name='newsletter_subscribers',
        help_text='Factions to include in the Sunday personalised email.',
    )
    monday_custom = models.BooleanField(
        default=False,
        help_text=(
            'Receive the Thursday Customized Game System deal digest. '
            'Off by default -- subscriber must opt in manually and select '
            'at least one category below.'
        ),
    )
    custom_categories = models.ManyToManyField(
        'Category',
        blank=True,
        related_name='newsletter_subscribers',
        help_text='Categories to include in the Thursday Customized Game System email.',
    )
    user = models.OneToOneField(
        'auth.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='newsletter_signup',
        help_text='Linked user account, if the subscriber has created one.',
    )

    created_at = models.DateTimeField(auto_now_add=True)

    # ── Send-failure tracking ───────────────────────────────────────────────
    # Populated by the send_* newsletter commands so a bad address is
    # diagnosable after the fact -- the console output from a real send run
    # isn't reliably kept around. consecutive_send_failures resets to 0 on
    # the next successful send, so a one-off transient SMTP hiccup never
    # looks the same as an address that fails every single time. This is
    # tracking only -- nothing here deactivates or removes a subscriber
    # automatically; that stays a manual, explicitly-approved decision.
    last_send_error = models.TextField(
        blank=True, default='',
        help_text='Error message from the most recent failed send attempt.',
    )
    last_send_failed_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When the most recent failed send attempt happened.',
    )
    consecutive_send_failures = models.PositiveIntegerField(
        default=0,
        help_text='Consecutive failed sends since the last successful one. Reset to 0 on success.',
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Newsletter Signup'
        verbose_name_plural = 'Newsletter Signups'

    def __str__(self):
        return self.email

    def get_unsubscribe_url(self):
        """Return the absolute unsubscribe URL for this subscriber."""
        return f'https://thrifthammer.com/products/newsletter/unsubscribe/{self.token}/'

    def get_confirmation_url(self):
        """Return the absolute confirmation URL for new (unconfirmed) subscribers."""
        return f'https://thrifthammer.com/products/newsletter/confirm/{self.token}/'

    def record_send_success(self):
        """Clear any failure streak after a successful send. No-op if already clean."""
        if self.consecutive_send_failures or self.last_send_error:
            self.consecutive_send_failures = 0
            self.last_send_error = ''
            self.last_send_failed_at = None
            self.save(update_fields=['consecutive_send_failures', 'last_send_error', 'last_send_failed_at'])

    def record_send_failure(self, error):
        """Log a failed send attempt and bump the consecutive-failure streak."""
        self.consecutive_send_failures += 1
        self.last_send_error = str(error)[:2000]
        self.last_send_failed_at = timezone.now()
        self.save(update_fields=['consecutive_send_failures', 'last_send_error', 'last_send_failed_at'])


class CuratedDealList(models.Model):
    """
    The hand-picked "Curated Picks" tab for one weekly digest and region.

    There is one list per (digest, region): Wednesday and Friday, US and UK.
    Each week the admin replaces the products in the list; prices are looked
    up live when the email is built, so only the picks are stored here.
    ``updated_at`` is bumped whenever the list or its items are saved in the
    admin, and a list not touched for more than 6 days is treated as stale
    and left out of the email, so last week's picks are never re-sent.
    """

    DIGEST_WEDNESDAY = 'wednesday'
    DIGEST_FRIDAY = 'friday'
    DIGEST_CHOICES = [
        (DIGEST_WEDNESDAY, 'Wednesday (40K)'),
        (DIGEST_FRIDAY, 'Friday (AoS & more)'),
    ]

    digest = models.CharField(max_length=10, choices=DIGEST_CHOICES)
    region = models.CharField(max_length=2, choices=NewsletterSignup.REGION_CHOICES)
    title = models.CharField(
        max_length=24,
        blank=True,
        default='',
        help_text=(
            'Optional name for this week\'s picks, shown as the tab title in the email '
            '(for example "Elves & Orcs"). Leave blank to show "Curated Picks".'
        ),
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text='Last time this list was edited. A list not edited for more than 6 days is skipped.',
    )

    class Meta:
        ordering = ['digest', 'region']
        constraints = [
            models.UniqueConstraint(fields=['digest', 'region'], name='unique_curated_list_per_digest_region'),
        ]
        verbose_name = 'Curated deal list'
        verbose_name_plural = 'Curated deal lists'

    def __str__(self):
        return f'{self.get_digest_display()} - {self.get_region_display()}'


class CuratedDealItem(models.Model):
    """One product in a CuratedDealList, shown at ``position`` (1 = first)."""

    deal_list = models.ForeignKey(CuratedDealList, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('Product', on_delete=models.CASCADE, related_name='curated_deal_items')
    position = models.PositiveSmallIntegerField(default=1, help_text='1 is shown first.')

    class Meta:
        ordering = ['position', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['deal_list', 'product'], name='unique_product_per_curated_list'),
        ]

    def __str__(self):
        return f'{self.deal_list}: #{self.position} {self.product}'


class IssueReport(models.Model):
    """A data-quality report submitted by a visitor on a product page."""

    product = models.ForeignKey(
        'Product',
        on_delete=models.CASCADE,
        related_name='issue_reports',
    )
    issue_type = models.CharField(max_length=60)
    description = models.TextField()
    contact_email = models.EmailField(blank=True, default='')
    emailed_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When this report was included in the daily digest email.',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Issue Report'
        verbose_name_plural = 'Issue Reports'

    def __str__(self):
        return f'{self.issue_type}: {self.product.name} ({self.created_at:%Y-%m-%d})'
