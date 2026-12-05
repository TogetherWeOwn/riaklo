"""Check the shell as served by the Worker, including its fallback error page."""

import json
import os
import re
import subprocess
import sys
import time
from decimal import Decimal
from email import message_from_bytes
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlencode


class Beacon(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tokens = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('src') == 'https://static.cloudflareinsights.com/beacon.min.js':
            self.tokens.append(json.loads(attrs.get('data-cf-beacon', '{}')).get('token'))


def check_page(url, status, *, fallback=False, title=None, fields=None):
    command = [
        'curl', '--silent', '--show-error', '--max-time', '5',
        '--include', '--suppress-connect-headers', '--header', 'Accept: text/html',
    ]
    if fallback:
        command += ['--header', 'x-sveltekit-error: true']
    if fields is not None:
        command += ['--header', f'Origin: {base}', '--data', urlencode(fields)]
    response = subprocess.run([*command, url], check=True, capture_output=True).stdout
    head, separator, body = response.partition(b'\r\n\r\n')
    assert separator, f'{url} did not return HTTP headers'
    status_line, _, fields = head.partition(b'\r\n')
    actual_status = int(status_line.split()[1])
    headers = message_from_bytes(fields)
    assert actual_status == status, f'{url} returned {actual_status}, expected {status}'
    assert headers.get('cf-mitigated') is None, f'{url} returned a Cloudflare challenge'
    content_type = headers.get_content_type()
    assert content_type == 'text/html', f'{url} returned {content_type}, expected HTML'
    assert headers.get('x-app-revision') == os.environ['GIT_SHA'], f'{url} served a different revision'
    request_id = headers.get('x-request-id', '')
    assert re.fullmatch(r'[0-9a-f-]{36}', request_id), f'{url} has no request ID'
    html = body.decode()
    beacon = Beacon()
    beacon.feed(html)
    assert beacon.tokens == [os.environ['CF_WEB_ANALYTICS_TOKEN']], f'{url} must have exactly one configured RUM beacon'
    if status >= 400:
        assert re.search(r'<code data-request-id(?:="")?>' + request_id + '</code>', html), f'{url} did not display its request ID'
    else:
        assert f'<title>{title}</title>' in unescape(html), f'{url} did not display {title}'
        assert 'href="/legal/privacy"' in html and 'href="/legal/terms"' in html, f'{url} omitted legal links'
        if '/legal/' in url:
            article = html.partition('<article')[2].partition('</article>')[0]
            assert f'<h1>{title}</h1>' in unescape(article), f'{url} omitted the legal document'
            assert not re.search(r'\{[^{}]+\}|%7b[^%]+%7d|\[\[', unescape(article), re.I), f'{url} rendered a placeholder'
    print(f'{url} returned {status} with the expected revision and RUM beacon')
    return html


def check_after_deploy(url, status, **options):
    if local_ready:
        return check_page(url, status, **options)
    for attempt in range(15):
        try:
            return check_page(url, status, **options)
        except (AssertionError, subprocess.CalledProcessError):
            if attempt == 14:
                raise
            time.sleep(2)


def check_pricing(home):
    catalog = json.loads(os.environ['BILLING_CATALOG'])
    assert 'href="/pricing"' in home, 'Home omitted the enabled pricing link'
    html = unescape(check_after_deploy(base + '/pricing', 200, title=f'Pricing · {app}'))
    assert 'All prices are placeholders in USD.' in html, 'Pricing preview omitted its placeholder label'
    assert f'href="{os.environ["ACCOUNT_SIGNUP_URL"]}"' in html, 'Pricing omitted the account sign-up link'
    table_rows = re.findall(r'<tr\b[^>]*>(.*?)</tr>', html, re.S)
    cells = [re.findall(r'<(?:th|td)\b[^>]*>(.*?)</(?:th|td)>', row, re.S) for row in table_rows]
    comparison = {name.strip(): (price.strip(), storage.strip()) for name, price, storage, _ in cells}
    offers = {'Suite bundle': catalog['bundle']['offer']}
    offers.update((f'{name.title()} standalone', offer) for name, offer in catalog['standalone'].items())
    for name, offer in offers.items():
        price = f'${Decimal(offer["monthly_cents"]) / 100:,.2f}'
        storage = f'{offer["storage_gb"]:,} GB'
        assert comparison.get(name) == (price, storage), f'{name} did not display its catalog price and allowance'
    rate = Decimal(catalog['payg_microusd_per_gb_month']) / 1_000_000
    dollars, fraction = f'{rate:,.6f}'.split('.')
    assert f'${dollars}.{fraction.rstrip("0").ljust(2, "0")}' in html, 'Missing catalog storage rate'
    assert 'Can I export my files after I cancel?' in html, 'Pricing omitted cancellation and export'


base = sys.argv[1].rstrip('/')
options = sys.argv[2:]
local_ready = '--local-ready' in options
app = os.environ['APP_NAME']
home = check_after_deploy(base + '/', 200, title=app)
if '--pricing' in options:
    check_pricing(home)
elif '--free-pricing' in options:
    assert 'href="/pricing"' in home, 'Home omitted the enabled pricing link'
    html = unescape(check_after_deploy(base + '/pricing', 200, title=f'Pricing · {app}'))
    assert re.search(r'<h2\b[^>]*\bid="free-beta"[^>]*>Free beta</h2>', html)
    assert re.search(r'<strong\b[^>]*>\$0</strong>', html), 'Free pricing omitted its zero price'
    if signup_url := os.environ.get('ACCOUNT_SIGNUP_URL'):
        assert f'href="{signup_url}"' in html, 'Pricing omitted the account sign-up link'
    else:
        assert 'Account sign-up opens when the beta launches.' in html, 'Pricing omitted sign-up availability'
        assert 'class="signup ' not in html, 'Pricing linked to an unavailable issuer'
    for paid_content in ('Suite bundle', 'standalone', 'Pay-as-you-go storage', 'GB-month', '$12.00'):
        assert paid_content not in html, f'Free pricing exposed {paid_content}'
else:
    assert 'href="/pricing"' not in home, 'Home linked to disabled pricing'
    check_after_deploy(base + '/pricing', 404)
privacy = check_after_deploy(base + '/legal/privacy', 200, title=f'{app} Privacy Policy')
draft = os.environ.get('LEGAL_DRAFT') == 'true'
if draft:
    assert 'Draft preview with synthetic configuration' in unescape(privacy), 'Draft legal page omitted its banner'
    assert '<meta name="robots" content="noindex"' in privacy, 'Draft legal page omitted noindex'
privacy_effective_date = os.environ.get('PRIVACY_EFFECTIVE_DATE', '').strip()
if privacy_effective_date and not draft:
    assert f'<p>— Effective {privacy_effective_date}</p>' in unescape(privacy), 'Privacy notice showed the wrong effective date'
check_after_deploy(base + '/legal/terms', 200, title=f'{app} Terms of Service')
signup = base + '/signup'
signup_title = f'Sign up · {app}'
html = check_after_deploy(signup, 200, title=signup_title)
if 'Synthetic sign-up preview' in html:
    version = re.search(r'name="termsVersion" value="([0-9a-f]{64})"', html)
    assert version, 'Sign-up preview omitted the current Terms version'
    check_page(signup, 400, fields={'termsVersion': version[1]})
    accepted = check_page(signup, 200, title=signup_title, fields={'termsVersion': version[1], 'acceptTerms': 'yes'})
    assert re.search(r'<time datetime="\d{4}-\d{2}-\d{2}T[\d:.]+Z">', accepted), 'Sign-up omitted the UTC acceptance timestamp'
check_after_deploy(base + '/shell-smoke-missing', 404)
check_after_deploy(base + '/shell-smoke-missing', 404, fallback=True)
check_after_deploy(base + '/account/sessions', 404)
check_after_deploy(base + '/account/apps', 404)
check_after_deploy(base + '/account/plan', 404)
check_after_deploy(base + '/support/report', 200, title='Report a problem')
check_after_deploy(base + '/support/report/received', 200, title='Report received')
