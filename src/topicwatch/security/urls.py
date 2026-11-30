"""URL identity and public-target policy. DNS is enforced by the transport."""

import ipaddress
import re
from urllib.parse import unquote, urlsplit, urlunsplit


class UnsafeURL(ValueError):
    """A target violates the network policy; messages never echo the URL."""


def normalize_host(host: str) -> str:
    host = host.rstrip('.').lower()
    if not host or '%' in host:
        raise UnsafeURL('Invalid hostname')
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        try:
            host = host.encode('idna').decode('ascii')
        except UnicodeError:
            raise UnsafeURL('Invalid hostname') from None
        if len(host) > 253 or any(
            not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
            for label in host.split('.')
        ):
            raise UnsafeURL('Invalid hostname')
        return host


def require_public_ip(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise UnsafeURL('Invalid resolved address') from None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
            or ip.is_link_local or ip.is_unspecified or getattr(ip, 'is_site_local', False)
            or str(ip) == '168.63.129.16'):  # Azure platform virtual IP / WireServer.
        raise UnsafeURL('Non-public address blocked')
    # Translation/transition ranges can embed private IPv4 destinations.
    if ip.version == 6 and any(ip in net for net in (
        ipaddress.ip_network('64:ff9b::/96'), ipaddress.ip_network('64:ff9b:1::/48'),
        ipaddress.ip_network('2002::/16'), ipaddress.ip_network('2001::/32'),
    )):
        raise UnsafeURL('Transition address blocked')
    return str(ip)


def canonicalize_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 8192 or re.search(r'[\x00-\x20\x7f\\]', url):
        raise UnsafeURL('Invalid URL')
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise UnsafeURL('Invalid URL') from None
    if parts.scheme.lower() not in ('http', 'https') or not host:
        raise UnsafeURL('Only HTTP and HTTPS URLs are supported')
    if parts.username is not None or parts.password is not None:
        raise UnsafeURL('URL credentials are forbidden')
    host = normalize_host(host)
    authority = f'[{host}]' if ':' in host else host
    if port == 0:
        raise UnsafeURL('Invalid port')
    if port and (parts.scheme.lower(), port) not in (('https', 443), ('http', 80)):
        authority += f':{port}'
    # Do not parse/re-encode business values: encoding, order and blank flags matter.
    query = '&'.join(part for part in parts.query.split('&') if not (
        unquote(part.split('=', 1)[0]).lower().startswith('utm_')
        or unquote(part.split('=', 1)[0]).lower() in {'fbclid', 'gclid', 'msclkid'}
    ))
    return urlunsplit((parts.scheme.lower(), authority, parts.path or '/', query, ''))


def validate_public_url(url: str, allowed_domains: list[str] | None = None) -> str:
    canonical = canonicalize_url(url)
    host = urlsplit(canonical).hostname
    assert host is not None  # canonicalize_url requires a host.
    if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')):
        raise UnsafeURL('Local hostname blocked')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass  # All DNS answers are checked again at actual connection time.
    else:
        require_public_ip(host)
    if allowed_domains and host not in {normalize_host(domain) for domain in allowed_domains}:
        raise UnsafeURL('Domain is outside the allowed scope')
    return canonical
