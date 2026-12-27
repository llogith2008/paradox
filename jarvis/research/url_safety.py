"""URL SSRF safety validation shared across web and research modules."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


def is_safe_public_url(url: str) -> tuple[bool, str]:
    """Allow only http/https URLs and block localhost/private-network SSRF targets."""
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False, "Invalid URL format."
    if parsed.scheme not in {"http", "https"}:
        return False, "Only http:// and https:// URLs are allowed."
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL is missing a hostname."
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith(".local"):
        return False, f"Blocked local/internal host: {host}"
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            return False, f"Blocked private/internal IP: {host}"
    except ValueError:
        try:
            resolved_ip = socket.gethostbyname(host)
            ip_obj = ipaddress.ip_address(resolved_ip)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local:
                return False, f"Blocked internal resolved IP: {resolved_ip}"
        except OSError:
            pass
    return True, ""
