"""
Settings for running the test suite safely.

Run with:
    python manage.py test products --settings=thrifthammer.test_settings

Starts from the normal settings, then:
- uses a throwaway in-memory SQLite database, so a test run can never touch the
  production database that .env points at;
- skips migrations and builds the tables straight from the models. The data
  migration products/0023_votann_chaos_knights_pages assumes the production
  'Warhammer 40,000' category already exists, so it fails on an empty database;
- gives SQLite the WORD_SIMILARITY function the product search uses (a Postgres
  pg_trgm function), so search tests run the real search code.
"""

import re

from django.db.backends.signals import connection_created

from .settings import *  # noqa: F401,F403

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
    }
}


class _DisableMigrations:
    """MIGRATION_MODULES stand-in that tells Django no app has migrations."""

    def __contains__(self, item):
        """Every app is treated as having a migrations override."""
        return True

    def __getitem__(self, item):
        """A None module means "do not run this app's migrations"."""
        return None


MIGRATION_MODULES = _DisableMigrations()


def _trigrams(text):
    """Postgres pg_trgm trigrams of text, in order: each lower-cased word padded with two spaces before, one after."""
    grams = []
    for word in re.findall(r'[^\W_]+', (text or '').lower()):
        padded = f'  {word} '
        grams.extend(padded[i:i + 3] for i in range(len(padded) - 2))
    return grams


def _word_similarity(needle, haystack):
    """
    SQLite stand-in for Postgres word_similarity(needle, haystack).

    The best similarity (shared trigrams / all trigrams) between the needle and
    any unbroken run of the haystack's trigrams. Matches the Postgres docs
    example: word_similarity('word', 'two words') = 0.8.
    """
    wanted = set(_trigrams(needle))
    grams = _trigrams(haystack)
    best = 0.0
    if not wanted:
        return best
    for start in range(len(grams)):
        run = set()
        for gram in grams[start:]:
            run.add(gram)
            best = max(best, len(wanted & run) / len(wanted | run))
    return best


def _add_word_similarity(sender, connection, **kwargs):
    """Give every SQLite test connection the WORD_SIMILARITY function the product search calls."""
    if connection.vendor == 'sqlite':
        connection.connection.create_function('WORD_SIMILARITY', 2, _word_similarity, deterministic=True)


connection_created.connect(_add_word_similarity)
