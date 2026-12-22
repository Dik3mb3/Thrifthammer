"""Fetch the Amazon and Steam prices the gift guide shows (the Amazon price run also does this)."""
from django.core.management.base import BaseCommand

from blog.gift_prices import refresh_gift_prices


class Command(BaseCommand):
    """Refresh gift guide prices by hand, for example right after publishing."""

    help = 'Refresh the Amazon and Steam prices shown in gift guide posts.'

    def handle(self, *args, **options):
        """Entry point."""
        self.stdout.write(self.style.SUCCESS(f'Gift guide prices cached: {refresh_gift_prices()}'))
