"""
Views for Warhammer faction landing pages.

Each faction page surfaces the best current deals for that faction,
a quick-stats snapshot, an SEO synopsis, and related blog posts.
"""

from urllib.parse import quote as urlquote

from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone
from django.views.generic import DetailView, TemplateView

from blog.models import Post
from prices.models import CurrentPrice
from products.models import Category, Faction, Product

# Grand alliance groupings for the Warhammer 40K factions index page.
# Factions not listed here appear under whichever group matches their name,
# or are omitted if the category is not 40K.
_IMPERIUM = {
    'Adeptus Mechanicus', 'Astra Militarum', 'Black Templars', 'Blood Angels',
    'Custodes', 'Dark Angels', 'Deathwatch', 'Grey Knights', 'Imperial Knights',
    'Sisters of Battle', 'Space Marines', 'Space Wolves', 'Ultramarines',
}
_CHAOS = {
    "Chaos Space Marines", 'Chaos Knights', 'Death Guard', 'Thousand Sons',
    'World Eaters', 'Chaos Daemons', "Emperor's Children",
}
_XENOS = {
    'Aeldari', 'Drukhari', 'Genestealer Cults', 'Leagues of Votann',
    'Necrons', 'Orks', "T'au Empire", 'Tyranids',
}


class FactionIndexView(TemplateView):
    """
    Warhammer 40K faction directory.

    Groups all 40K factions under Imperium, Chaos, and Xenos headings.
    Live factions (synopsis set) link to their landing page; others
    display a 'Coming Soon' state.
    """

    template_name = 'factions/faction_index.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        category_40k = Category.objects.filter(name='Warhammer 40,000').first()
        all_factions = list(
            Faction.objects
            .filter(category=category_40k)
            .order_by('name')
        )

        imperium, chaos, xenos, other = [], [], [], []
        for f in all_factions:
            if f.name in _IMPERIUM:
                imperium.append(f)
            elif f.name in _CHAOS:
                chaos.append(f)
            elif f.name in _XENOS:
                xenos.append(f)
            else:
                other.append(f)

        context['groups'] = [
            {'title': 'Imperium', 'factions': imperium},
            {'title': 'Chaos',    'factions': chaos},
            {'title': 'Xenos',    'factions': xenos},
        ]
        if other:
            context['groups'].append({'title': 'Other', 'factions': other})

        return context


class FactionDetailView(DetailView):
    """
    Faction landing page.

    Sections rendered:
    - Hero (name, tagline, optional image)
    - Quick Stats bar (model count, difficulty, painting, playstyle, price range)
    - SEO synopsis block
    - Top Deals (up to 10 products sorted by biggest % discount vs MSRP)
    - Related Blog Posts (via faction's linked blog tag)

    Only factions with a synopsis are considered 'live' — the product
    detail badge only links to the faction page when synopsis is set.
    """

    model = Faction
    template_name = 'factions/faction_detail.html'
    context_object_name = 'faction'
    slug_field = 'slug'
    slug_url_kwarg = 'slug'

    def get_queryset(self):
        """Load the faction together with the category and blog tag the page reads."""
        return super().get_queryset().select_related('category', 'blog_tag')

    def get_context_data(self, **kwargs):
        """Build deals list and related posts for the faction page."""
        context = super().get_context_data(**kwargs)
        context['deals'] = self._top_deals(self._priced_products(self.object))
        context['related_posts'] = self._related_posts(self.object)
        return context

    def _priced_products(self, faction):
        """Return the faction's active products that have an MSRP to compare against."""
        # Include products from the faction itself plus any parent faction
        # (e.g. Emperor's Children page also shows shared CSM kits),
        # and any products whose secondary_factions include this faction
        # (e.g. cross-faction Chaos Daemons units that dual-tag onto a mono-god
        # faction page and vice versa).
        # We use pk__in with a subquery rather than Q(secondary_factions=faction)
        # directly, to avoid an M2M JOIN listing a product twice.
        secondary_pks = Product.objects.filter(secondary_factions=faction).values('pk')
        faction_filter = Q(faction=faction) | Q(pk__in=secondary_pks)
        if faction.parent_faction_id:
            faction_filter |= Q(faction=faction.parent_faction_id)

        return list(
            Product.objects
            .filter(faction_filter, is_active=True, msrp__isnull=False, msrp__gt=0)
        )

    def _best_price_rows(self, products):
        """
        Map each product pk to the cheapest listing a US visitor can buy now.

        The same rule as the browse and product pages: a US shop, in stock and
        not marked "not available". The card's price, shop and link all come
        from this one row, so a pound price can never be shown as dollars.
        One query for the whole page.
        """
        cheapest_row = (
            CurrentPrice.objects
            .filter(product=OuterRef('pk'), in_stock=True, not_available=False, price__gt=0)
            .exclude(retailer__is_uk=True)
            .exclude(url='')
            .order_by('price', 'pk')
            .values('pk')[:1]
        )
        row_pks = (
            Product.objects
            .filter(pk__in=[product.pk for product in products])
            .annotate(row_pk=Subquery(cheapest_row))
            .values('row_pk')
        )
        rows = CurrentPrice.objects.filter(pk__in=row_pks).select_related('retailer').order_by()
        return {row.product_id: row for row in rows}

    def _top_deals(self, products):
        """Return up to 10 deals, biggest % discount vs MSRP first."""
        best_rows = self._best_price_rows(products)
        deals = []
        for product in products:
            row = best_rows.get(product.pk)
            if row:
                discount_pct = float((1 - row.price / product.msrp) * 100)
                deals.append({
                    'product': product,
                    'price': row.price,
                    'discount_pct': round(discount_pct, 1),
                    'retailer': row.retailer,
                    'buy_url': urlquote(row.url, safe=':/?=#&%+'),
                    'in_stock': row.in_stock,
                })

        deals.sort(key=lambda x: x['discount_pct'], reverse=True)
        return deals[:10]

    def _related_posts(self, faction):
        """Return the three newest published posts carrying the faction's blog tag."""
        if not faction.blog_tag:
            return []
        return list(
            Post.objects
            .filter(
                status='published',
                tags=faction.blog_tag,
                published_at__lte=timezone.now(),
            )
            .order_by('-published_at')[:3]
        )
