"""
StockScope — Stripe billing (Pro subscription).

The single chokepoint for everything Stripe, the way mailer.py wraps Resend and
ai.py wraps Anthropic — nothing else imports `stripe`. Powers the $9.99 CAD/mo
Pro plan via Stripe Checkout (hosted payment page) + the Customer Portal (hosted
manage/cancel page) + a webhook that flips users.plan. No trial, no tax.

Degrades to off: when STRIPE_SECRET_KEY / STRIPE_PRICE_ID are unset, `enabled()`
is False and the checkout/portal helpers return None — the routes then answer
with a clear error and the SPA keeps the freemium gates (it just can't sell).
The webhook verifies signatures with STRIPE_WEBHOOK_SECRET and is the ONLY thing
that grants/revokes Pro, so a forged request can't upgrade an account.

Depends on `config` (the STRIPE_* + APP_BASE_URL vars) and `db` (set_user_plan /
set_stripe_customer_id / get_user_by_stripe_customer_id). Account resolution
mirrors the Google flow: webhooks carry our user_id in metadata / client
reference, with the stored stripe_customer_id as the fallback link.
"""
import config
import db

_stripe = None
if config.STRIPE_SECRET_KEY and config.STRIPE_PRICE_ID:
    try:
        import stripe as _stripe_mod
        _stripe_mod.api_key = config.STRIPE_SECRET_KEY
        _stripe = _stripe_mod
        print('  [billing] Stripe configured — Pro checkout enabled')
    except Exception as e:
        print(f'  [billing] Stripe unavailable ({e}) — billing disabled')
        _stripe = None
else:
    print('  [billing] Stripe not configured (STRIPE_* unset) — billing disabled')


def enabled():
    return _stripe is not None


def create_checkout_session(user, base_url):
    """Start a subscription checkout for `user`. Returns the hosted Checkout URL
    (the SPA redirects to it), or None if billing is off / Stripe errors.

    Reuses the user's stored Stripe Customer when present (so resubscribing
    doesn't create a duplicate); otherwise lets Checkout create one from the
    email and we capture it on the completed webhook. user_id rides along as
    client_reference_id AND subscription metadata so every later event maps back
    to the account."""
    if not enabled():
        return None
    uid = str(user['id'])
    kwargs = dict(
        mode='subscription',
        line_items=[{'price': config.STRIPE_PRICE_ID, 'quantity': 1}],
        client_reference_id=uid,
        subscription_data={'metadata': {'user_id': uid}},
        success_url=f'{base_url}/?billing=success',
        cancel_url=f'{base_url}/?billing=cancel',
        allow_promotion_codes=True,
    )
    if user.get('stripe_customer_id'):
        kwargs['customer'] = user['stripe_customer_id']
    else:
        kwargs['customer_email'] = user.get('email')
    try:
        return _stripe.checkout.Session.create(**kwargs).url
    except Exception as e:
        print(f'  [billing] checkout create failed for user {uid}: {e}')
        return None


def create_portal_session(user, base_url):
    """Open the Customer Portal for a subscriber (manage card / cancel). Returns
    the portal URL, or None if the user has no Stripe customer yet / billing off."""
    if not enabled() or not user.get('stripe_customer_id'):
        return None
    try:
        return _stripe.billing_portal.Session.create(
            customer=user['stripe_customer_id'],
            return_url=f'{base_url}/',
        ).url
    except Exception as e:
        print(f'  [billing] portal create failed for user {user.get("id")}: {e}')
        return None


# Subscription states that count as "paying" (keep Pro). past_due is included as
# a grace window — Stripe retries, and emits subscription.deleted if it ever
# gives up, which downgrades. The rest are dead subscriptions → free.
_ACTIVE_STATES = {'active', 'trialing', 'past_due'}
_DEAD_STATES   = {'canceled', 'unpaid', 'incomplete_expired'}


def _resolve_user_id(obj):
    """Find our user_id for a subscription/session object: metadata or
    client_reference_id first, else the stored stripe_customer_id link."""
    meta = (obj.get('metadata') or {}).get('user_id') or obj.get('client_reference_id')
    if meta:
        try:
            return int(meta)
        except (TypeError, ValueError):
            pass
    u = db.get_user_by_stripe_customer_id(obj.get('customer'))
    return u['id'] if u else None


def handle_webhook(payload, sig_header):
    """Verify a Stripe webhook and apply it. Returns (status_code, message).
    Signature verification is mandatory — only Stripe can change a plan here.
    Always 200s on a handled (or ignored) event so Stripe stops retrying; 400
    only on a bad/forged signature."""
    if not enabled() or not config.STRIPE_WEBHOOK_SECRET:
        return 503, 'billing disabled'
    try:
        event = _stripe.Webhook.construct_event(
            payload, sig_header, config.STRIPE_WEBHOOK_SECRET)
    except Exception as e:
        print(f'  [billing] webhook signature check failed: {e}')
        return 400, 'bad signature'

    etype = event['type']
    obj   = event['data']['object']
    try:
        if etype == 'checkout.session.completed':
            uid = _resolve_user_id(obj)
            if uid is not None:
                db.set_user_plan(uid, 'pro')
                if obj.get('customer'):
                    db.set_stripe_customer_id(uid, obj['customer'])
                print(f'  [billing] user {uid} -> pro (checkout completed)')
        elif etype in ('customer.subscription.updated', 'customer.subscription.deleted'):
            uid = _resolve_user_id(obj)
            if uid is not None:
                status = obj.get('status')
                if etype.endswith('deleted') or status in _DEAD_STATES:
                    db.set_user_plan(uid, 'free')
                    print(f'  [billing] user {uid} -> free ({etype}/{status})')
                elif status in _ACTIVE_STATES:
                    db.set_user_plan(uid, 'pro')
    except Exception as e:
        # Don't ask Stripe to retry on our own bug — log and ack.
        print(f'  [billing] error handling {etype}: {e}')
    return 200, 'ok'
