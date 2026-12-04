import logging

from django.contrib.admin.views.decorators import staff_member_required
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_safe

from .models import ScrapeJob
from .web_bot_auth import DIRECTORY_CONTENT_TYPE, DIRECTORY_LIFETIME, Signer

logger = logging.getLogger(__name__)


@staff_member_required
def scrape_dashboard(request):
    """Admin-only dashboard showing recent scrape jobs."""
    jobs = ScrapeJob.objects.select_related('retailer')[:50]
    return render(request, 'scrapers/dashboard.html', {'jobs': jobs})


@require_safe
def web_bot_auth_key_directory(request):
    """
    Our Web Bot Auth public key (JSON Web Key Set), signed so nobody can claim it.

    Stores fetch this to check our signed scraper requests. 404 until the
    WEB_BOT_AUTH_KEY environment variable is set (or while it is malformed, which
    is logged); the private part is never shown.
    """
    try:
        signer = Signer.from_settings()
    except ValueError as exc:
        logger.error('WEB_BOT_AUTH_KEY is unusable: %s', exc)
        signer = None
    if signer is None:
        raise Http404('no signing key configured')
    response = HttpResponse(signer.directory_body(), content_type=DIRECTORY_CONTENT_TYPE)
    response['Cache-Control'] = f'max-age={DIRECTORY_LIFETIME // 5}'
    for name, value in signer.directory_headers(request.get_host()).items():
        response[name] = value
    return response
