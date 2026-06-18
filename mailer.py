"""
StockScope — transactional email (Resend).

The single chokepoint for every outbound email, the way `ai.claude_call` wraps
Anthropic and `fmp._fmp_get` wraps FMP. Account mail (welcome, email
verification, password reset) goes through `send_email`; nothing else builds a
mail client or talks to a provider. If you swap email providers, this is the one
file to edit.

Resend is reached with a plain HTTPS API call via the shared `config.HTTP`
session (exactly how `ai.claude_call` talks to Anthropic), so it needs no extra
dependency — there's no SDK to install. Configured by RESEND_API_KEY + MAIL_FROM.

Degrades gracefully: when RESEND_API_KEY / MAIL_FROM are unset, `_ENABLED` is
False and `send_email` no-ops — logs and returns False. Email must NEVER be
load-bearing for correctness: a welcome message that fails to go out can't block
account creation. Callers send best-effort and ignore the result.

Depends only on `config` (the RESEND_API_KEY / MAIL_FROM / APP_BASE_URL vars it
already parsed, plus the shared HTTP session), so it sits just above config in
the import graph, next to db.py — and, like every other module, never touches
os.environ itself.
"""
import config

_RESEND_URL = 'https://api.resend.com/emails'
# Resolved once at import: email is on only when both the key and a From address
# are present. Mirrors config.REDIS — unconfigured degrades to a silent no-op.
_ENABLED = bool(config.RESEND_API_KEY and config.MAIL_FROM)
print('  [mailer] Resend ready — transactional email enabled' if _ENABLED
      else '  [mailer] Resend not configured (RESEND_API_KEY/MAIL_FROM unset) — email disabled')


def send_email(to, subject, html_body, text_body=None):
    """Send one email through Resend's HTTP API on the shared session (mirrors
    how ai.claude_call calls Anthropic — no provider SDK needed). Returns True
    on success, False otherwise.

    Best-effort and never raises: a False return means "not sent" (Resend
    unconfigured, recipient empty, API error) and callers carry on regardless.
    A plain-text alternative part is included when supplied (better
    deliverability + a fallback for text-only clients).
    """
    if not _ENABLED or not to:
        return False
    payload = {'from': config.MAIL_FROM, 'to': [to],
               'subject': subject, 'html': html_body}
    if text_body:
        payload['text'] = text_body
    try:
        r = config.HTTP.post(
            _RESEND_URL,
            headers={'Authorization': f'Bearer {config.RESEND_API_KEY}'},
            json=payload, timeout=10,
        )
        if r.status_code // 100 == 2:
            return True
        print(f'  [mailer] Resend send to {to} failed: {r.status_code} {r.text[:200]}')
        return False
    except Exception as e:
        print(f'  [mailer] Resend send to {to} failed: {e}')
        return False


# ── Feature emails ────────────────────────────────────────────
# Each feature builds its subject + body here and calls send_email. Bodies use
# inline styles only — email clients strip <style> blocks and don't honour
# external CSS — and mirror the dark auth-page palette from config._AUTH_PAGE.
_WELCOME_HTML = """\
<div style="background:#0d1117;padding:32px 0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <div style="max-width:480px;margin:0 auto;background:#161b22;border:1px solid #30363d;border-radius:12px;padding:36px;">
    <h1 style="margin:0 0 8px;color:#e6edf3;font-size:22px;">Welcome to StockScope</h1>
    <p style="margin:0 0 20px;color:#8b949e;font-size:14px;line-height:1.6;">
      Your account is ready. Search any stock, ETF, fund, or 13F institution,
      track your trades, and run the analytics — your data is private to your
      account and follows you across devices.
    </p>
    {cta}
    <p style="margin:24px 0 0;color:#6e7681;font-size:12px;line-height:1.6;">
      You're receiving this because an account was created with this email
      address. If that wasn't you, you can ignore this message.
    </p>
  </div>
</div>"""

_WELCOME_CTA = (
    '<a href="{url}" style="display:inline-block;padding:10px 20px;background:#238636;'
    'color:#fff;font-size:14px;font-weight:600;text-decoration:none;border-radius:6px;">'
    'Open StockScope</a>'
)


_RESET_HTML = """\
<div style="background:#0d1117;padding:32px 0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <div style="max-width:480px;margin:0 auto;background:#161b22;border:1px solid #30363d;border-radius:12px;padding:36px;">
    <h1 style="margin:0 0 8px;color:#e6edf3;font-size:22px;">Reset your password</h1>
    <p style="margin:0 0 20px;color:#8b949e;font-size:14px;line-height:1.6;">
      Someone (hopefully you) asked to reset the password for the StockScope
      account using this email address. Click the button below to choose a new
      one.
    </p>
    <a href="{url}" style="display:inline-block;padding:10px 20px;background:#238636;color:#fff;font-size:14px;font-weight:600;text-decoration:none;border-radius:6px;">Reset password</a>
    <p style="margin:24px 0 0;color:#6e7681;font-size:12px;line-height:1.6;">
      This link expires in 1 hour and can be used once. If you didn't request
      a reset, you can ignore this email — your password is unchanged.
    </p>
  </div>
</div>"""


def send_password_reset(to, reset_url):
    """Password-reset link email. The link carries the single-use token; it
    expires after db.RESET_TOKEN_TTL_MINUTES (the '1 hour' in the copy)."""
    text_body = (
        'Reset your StockScope password:\n\n'
        f'{reset_url}\n\n'
        'This link expires in 1 hour and can be used once. If you didn\'t '
        'request a reset, you can ignore this email - your password is unchanged.'
    )
    return send_email(to, 'Reset your StockScope password',
                      _RESET_HTML.format(url=reset_url), text_body)


_VERIFY_HTML = """\
<div style="background:#0d1117;padding:32px 0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <div style="max-width:480px;margin:0 auto;background:#161b22;border:1px solid #30363d;border-radius:12px;padding:36px;">
    <h1 style="margin:0 0 8px;color:#e6edf3;font-size:22px;">Confirm your email</h1>
    <p style="margin:0 0 20px;color:#8b949e;font-size:14px;line-height:1.6;">
      Thanks for signing up for StockScope. Click the button below to confirm
      this email address and activate your account.
    </p>
    <a href="{url}" style="display:inline-block;padding:10px 20px;background:#238636;color:#fff;font-size:14px;font-weight:600;text-decoration:none;border-radius:6px;">Confirm email</a>
    <p style="margin:24px 0 0;color:#6e7681;font-size:12px;line-height:1.6;">
      This link expires in 24 hours. If you didn't create a StockScope account,
      you can ignore this email.
    </p>
  </div>
</div>"""


def send_verification(to, verify_url):
    """Email-confirmation link sent at registration. The account stays inactive
    (can't log in) until this link is clicked. The link carries the single-use
    token; it expires after db.VERIFICATION_TOKEN_TTL_HOURS (the '24 hours' in
    the copy)."""
    text_body = (
        'Confirm your email to activate your StockScope account:\n\n'
        f'{verify_url}\n\n'
        'This link expires in 24 hours. If you didn\'t create a StockScope '
        'account, you can ignore this email.'
    )
    return send_email(to, 'Confirm your StockScope email',
                      _VERIFY_HTML.format(url=verify_url), text_body)


def send_welcome(to):
    """Welcome email sent best-effort right after a new account is created."""
    url = config.APP_BASE_URL
    cta = _WELCOME_CTA.format(url=url) if url else ''
    html_body = _WELCOME_HTML.format(cta=cta)
    text_body = (
        'Welcome to StockScope!\n\n'
        'Your account is ready. Search any stock, ETF, fund, or 13F '
        'institution, track your trades, and run the analytics.\n'
        + (f'\nOpen StockScope: {url}\n' if url else '')
        + '\nIf this wasn\'t you, you can ignore this message.'
    )
    return send_email(to, 'Welcome to StockScope', html_body, text_body)
