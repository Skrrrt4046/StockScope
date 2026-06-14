"""
StockScope — transactional email (Amazon SES).

The single chokepoint for every outbound email, the way `ai.claude_call` wraps
Anthropic and `fmp._fmp_get` wraps FMP. Account mail (welcome now; password
reset next) goes through `send_email`; nothing else builds an SES client or
talks to boto3. If you ever swap email providers, this is the one file to edit.

Degrades gracefully: when the AWS_* / MAIL_FROM vars are unset (or boto3 isn't
installed), `_SES` stays None and `send_email` no-ops — logs and returns False.
Email must NEVER be load-bearing for correctness: a welcome message that fails
to go out can't block account creation. Callers send best-effort and ignore the
result.

Depends only on `config` (the AWS_* / MAIL_FROM / APP_BASE_URL vars it already
parsed from the environment), so it sits just above config in the import graph,
next to db.py — and, like every other module, never touches os.environ itself.
"""
import config

# ── SES client (built once, guarded) ──────────────────────────
# Mirrors config.REDIS: any failure to construct the client degrades to None so
# the app runs identically with email unconfigured. Built at import, reused by
# every send (boto3 clients are thread-safe for separate calls).
_SES = None
if (config.AWS_ACCESS_KEY_ID and config.AWS_SECRET_ACCESS_KEY
        and config.AWS_REGION and config.MAIL_FROM):
    try:
        import boto3
        _SES = boto3.client(
            'ses',
            region_name=config.AWS_REGION,
            aws_access_key_id=config.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=config.AWS_SECRET_ACCESS_KEY,
        )
        print('  [mailer] SES client ready — transactional email enabled')
    except Exception as e:
        print(f'  [mailer] SES unavailable ({e}) — email disabled')
        _SES = None
else:
    print('  [mailer] SES not configured (AWS_*/MAIL_FROM unset) — email disabled')


def send_email(to, subject, html_body, text_body=None):
    """Send one email through SES. Returns True on success, False otherwise.

    Best-effort and never raises: a False return means "not sent" (creds
    missing, recipient empty, SES error) and callers carry on regardless. A
    plain-text alternative part is included when supplied (better deliverability
    + a fallback for text-only clients).
    """
    if _SES is None or not to:
        return False
    body = {'Html': {'Data': html_body, 'Charset': 'UTF-8'}}
    if text_body:
        body['Text'] = {'Data': text_body, 'Charset': 'UTF-8'}
    try:
        _SES.send_email(
            Source=config.MAIL_FROM,
            Destination={'ToAddresses': [to]},
            Message={'Subject': {'Data': subject, 'Charset': 'UTF-8'},
                     'Body': body},
        )
        return True
    except Exception as e:
        print(f'  [mailer] send to {to} failed: {e}')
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
