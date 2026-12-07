"""Sending a merchant a transactional email, in their own language.

Three places have to mail a new merchant something they cannot work without:
the Shopify install, the WooCommerce pairing and self-signup. Only the first
one ever did. Four merchants signed up in two weeks and the entire product
said nothing to any of them, which is most of why one of them has 25 orders
queued and a picker who has never opened the app.

The machinery lives here so those three paths cannot drift on the sender
address, on the language the body renders in, or on what happens when the mail
server is down. A caller supplies a template and a context, nothing else.
"""
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import translation

logger = logging.getLogger(__name__)


def resolve_language(language):
    """A language code we have a catalog for, or the project default.

    Falls back rather than trusting the thread's active language: a worker
    process, a webhook and a management command have no user language at all,
    and inheriting whatever the last request happened to set would mail a
    merchant in a stranger's language.
    """
    if not language:
        return settings.LANGUAGE_CODE
    supported = {code for code, _label in settings.LANGUAGES}
    if language in supported:
        return language
    # 'de-at' is served by the 'de' catalog; anything else we cannot render.
    base = language.split('-')[0]
    return base if base in supported else settings.LANGUAGE_CODE


def send_templated_mail(to, subject, template, context, language=None,
                        reply_to=None, subject_params=None):
    """Render `template` and mail it to `to`. True when it went out.

    `subject` must be a lazy translatable string, and anything it interpolates
    goes in `subject_params` rather than being substituted by the caller:
    `gettext_lazy(...) % {...}` evaluates the lazy string there and then, so a
    caller that interpolates its own subject gets the language active at the
    call site. That is invisible from a request, where it happens to be the
    right one, and wrong everywhere else — a worker or a management command
    has no language at all, and would mail a Dutch body under an English
    subject.

    Replies go to `reply_to`, defaulting to settings.SUPPORT_EMAIL: these mails
    are sent from a noreply address, and one of them asks the merchant to reply
    to it. Without the header that invitation is a dead end.

    Never raises, rendering included. Every caller is in the middle of
    something the merchant cares about far more than this email — creating
    their account, pairing their shop, loading the console — and neither an
    SMTP timeout nor a typo in a template may cost them that. Failures are
    logged with a traceback; a send that reached the server and failed there is
    additionally recorded in EmailLog by LoggingSMTPBackend.
    """
    recipients = [to] if isinstance(to, str) else list(to or [])
    recipients = [address for address in recipients if address]
    if not recipients:
        return False

    try:
        with translation.override(resolve_language(language)):
            rendered_subject = str(subject)
            if subject_params:
                rendered_subject = rendered_subject % subject_params
            body = render_to_string(template, context)

        answerable_at = reply_to or getattr(settings, 'SUPPORT_EMAIL', '')
        message = EmailMultiAlternatives(
            subject=rendered_subject,
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=recipients,
            reply_to=[answerable_at] if answerable_at else None,
        )
        message.send(fail_silently=False)
    except Exception:
        logger.exception("Email %s to %s failed", template, recipients)
        return False

    logger.info("Email %s sent to %s", template, recipients)
    return True
