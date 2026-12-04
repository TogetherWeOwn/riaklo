"""Check the shell as served by the Worker, including its fallback error page."""

import json
import os
import re
import sys
import time
from html import unescape
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class Beacon(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tokens = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('src') == 'https://static.cloudflareinsights.com/beacon.min.js':
            self.tokens.append(json.loads(attrs.get('data-cf-beacon', '{}')).get('token'))


def check_page(url, status, *, fallback=False):
    headers = {'Accept': 'text/html', 'Cache-Control': 'no-cache'}
    if fallback:
        headers['x-sveltekit-error'] = 'true'
    request = Request(url, headers=headers)
    try:
        response = urlopen(request, timeout=5)
    except HTTPError as error:
        response = error
    with response:
        assert response.status == status, f'{url} returned {response.status}, expected {status}'
        assert response.headers.get_content_type() == 'text/html', f'{url} did not return HTML'
        assert response.headers.get('x-app-revision') == os.environ['GIT_SHA'], f'{url} served a different revision'
        request_id = response.headers.get('x-request-id', '')
        assert re.fullmatch(r'[0-9a-f-]{36}', request_id), f'{url} has no request ID'
        html = response.read().decode()
    beacon = Beacon()
    beacon.feed(html)
    assert beacon.tokens == [os.environ['CF_WEB_ANALYTICS_TOKEN']], f'{url} must have exactly one configured RUM beacon'
    if status >= 400:
        assert re.search(r'<code data-request-id(?:="")?>' + request_id + '</code>', html), f'{url} did not display its request ID'
    else:
        assert f'<title>{os.environ["APP_NAME"]}</title>' in unescape(html), f'{url} did not display APP_NAME'
    print(f'{url} returned {status} with the expected revision and RUM beacon')


base = sys.argv[1].rstrip('/')
for attempt in range(15):
    try:
        check_page(base + '/', 200)
        break
    except (AssertionError, URLError):
        if attempt == 14:
            raise
        time.sleep(2)

check_page(base + '/shell-smoke-missing', 404)
check_page(base + '/shell-smoke-missing', 404, fallback=True)
