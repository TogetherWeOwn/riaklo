"""Check the shell as served by the Worker, including its fallback error page."""

import json
import os
import re
import subprocess
import sys
import time
from email import message_from_bytes
from html import unescape
from html.parser import HTMLParser


class Beacon(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tokens = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('src') == 'https://static.cloudflareinsights.com/beacon.min.js':
            self.tokens.append(json.loads(attrs.get('data-cf-beacon', '{}')).get('token'))


def check_page(url, status, *, fallback=False):
    command = [
        'curl', '--silent', '--show-error', '--max-time', '5',
        '--include', '--suppress-connect-headers', '--header', 'Accept: text/html',
    ]
    if fallback:
        command += ['--header', 'x-sveltekit-error: true']
    response = subprocess.run([*command, url], check=True, capture_output=True).stdout
    head, separator, body = response.partition(b'\r\n\r\n')
    assert separator, f'{url} did not return HTTP headers'
    status_line, _, fields = head.partition(b'\r\n')
    actual_status = int(status_line.split()[1])
    headers = message_from_bytes(fields)
    assert actual_status == status, f'{url} returned {actual_status}, expected {status}'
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
        assert f'<title>{os.environ["APP_NAME"]}</title>' in unescape(html), f'{url} did not display APP_NAME'
    print(f'{url} returned {status} with the expected revision and RUM beacon')


def check_after_deploy(url, status, *, fallback=False):
    for attempt in range(15):
        try:
            check_page(url, status, fallback=fallback)
            return
        except (AssertionError, subprocess.CalledProcessError):
            if attempt == 14:
                raise
            time.sleep(2)


base = sys.argv[1].rstrip('/')
check_after_deploy(base + '/', 200)
check_after_deploy(base + '/shell-smoke-missing', 404)
check_after_deploy(base + '/shell-smoke-missing', 404, fallback=True)
