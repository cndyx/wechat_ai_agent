"""Bridge service and management panel."""
import os


def normalize_no_proxy():
    # HTTPX brackets IPv6 hosts itself. A pre-bracketed loopback raises InvalidURL.
    if value := os.environ.get('NO_PROXY'):
        os.environ['NO_PROXY'] = ','.join(dict.fromkeys(value.replace('[::1]', '::1').split(',')))
