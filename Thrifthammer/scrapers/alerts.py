"""Email the site owner about a store price refresh that needs attention."""

from django.conf import settings
from django.core.mail import send_mail

ADVICE = (
    'If it says blocked: the shop may be throttling us. Read more slowly by setting '
    'FIRESTORM_PAGE_DELAY (seconds between pages) on the firestorm-prices Railway service.'
)


def email_price_problem(slug, problems):
    """Send one email to ISSUE_REPORT_EMAIL listing what went wrong with this store's refresh."""
    send_mail(
        subject=f'ThriftHammer: {slug} price update needs attention',
        message='\n'.join(problems) + f'\n\n{ADVICE}\n',
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[settings.ISSUE_REPORT_EMAIL],
        fail_silently=False,
    )
