"""
fetcher.py — peticiones HTTP educadas.

Respeta robots.txt, se identifica con un User-Agent real y espacia las
peticiones. Esto no es opcional: un scraper agresivo puede bloquearte la IP
y debilita el argumento de interés legítimo.
"""
import time
import urllib.robotparser as robotparser
from urllib.parse import urlparse

import requests

from config import USER_AGENT, REQUEST_DELAY_SECONDS, REQUEST_TIMEOUT

_last_request = {}      # dominio -> timestamp
_robots_cache = {}      # dominio -> RobotFileParser | None


def _domain(url: str) -> str:
    return urlparse(url).netloc.lower()


def robots_allows(url: str) -> bool:
    """Comprueba robots.txt antes de pedir nada. Si no se puede leer, permitimos
    (muchos sitios no tienen robots.txt), pero cualquier Disallow se respeta."""
    dom = _domain(url)
    if dom not in _robots_cache:
        rp = robotparser.RobotFileParser()
        parsed = urlparse(url)
        rp.set_url(f"{parsed.scheme}://{dom}/robots.txt")
        try:
            rp.read()
            _robots_cache[dom] = rp
        except Exception:
            _robots_cache[dom] = None

    rp = _robots_cache[dom]
    if rp is None:
        return True
    try:
        return rp.can_fetch(USER_AGENT, url)
    except Exception:
        return True


def _throttle(domain: str):
    last = _last_request.get(domain, 0)
    wait = REQUEST_DELAY_SECONDS - (time.time() - last)
    if wait > 0:
        time.sleep(wait)
    _last_request[domain] = time.time()


def get(url: str, allow_redirects=True) -> requests.Response | None:
    """GET educado. Devuelve None si robots.txt lo prohíbe o hay error."""
    if not robots_allows(url):
        print(f"  [robots.txt] bloqueado, se omite: {url}")
        return None

    _throttle(_domain(url))
    try:
        r = requests.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
            },
            timeout=REQUEST_TIMEOUT,
            allow_redirects=allow_redirects,
        )
        if r.status_code == 200:
            return r
        print(f"  [HTTP {r.status_code}] {url}")
        return None
    except requests.RequestException as e:
        print(f"  [error] {url}: {e}")
        return None
