"""Counts kept by contact and visitor's address together, so a stranger who knows a member's email
can only use up what their own address may ask. All are counted before anything is looked up, the
same for a known and an unknown contact."""
import hashlib
import ipaddress

from apps.common import throttle

# Codes sent for one contact from one address: (name, how many, window in seconds)
CODE_WINDOWS = (("10m", 3, 10 * 60), ("24h", 4, 24 * 3600))
CODE_SCOPE = "fraternity-code-address"


def address(ip):
    """What one visitor's address counts as. An IPv6 connection owns at least a /64 (many get more),
    so that is the address. No address received: they all share one bucket."""
    if ":" not in (ip or ""):
        return ip or ""
    parsed = ipaddress.ip_address(ip)
    if parsed.ipv4_mapped:  # one /64 holds every IPv4 address written this way
        return str(parsed.ipv4_mapped)
    return f"{ipaddress.IPv6Address(int(parsed) >> 64 << 64)}/64"


def contact_key(site, contact):
    return f"{site.pk}:{hashlib.sha256(contact.encode('utf-8', 'replace')).hexdigest()}"


def code_key(site, purpose, contact, ip, window):
    """The cache key of one of the CODE_WINDOWS counts."""
    scope, key = _code_count(site, purpose, contact, ip, window)
    return f"throttle:{scope}:{key}"


def _code_count(site, purpose, contact, ip, window):
    """The throttle scope and key of one of the CODE_WINDOWS counts."""
    return f"{CODE_SCOPE}-{window}", f"{purpose}:{contact_key(site, contact)}:{address(ip)}"


def check_code_send(site, purpose, contact, ip):
    """ApiError 429 when a count is already full. Counts nothing."""
    for name, limit, _ in CODE_WINDOWS:
        throttle.check(*_code_count(site, purpose, contact, ip, name), limit=limit)


def count_code_send(site, purpose, contact, ip):
    """One call for a code, or ApiError 429. The answer is the same for every contact."""
    for name, limit, window in CODE_WINDOWS:
        throttle.hit(*_code_count(site, purpose, contact, ip, name), limit=limit, window=window)
