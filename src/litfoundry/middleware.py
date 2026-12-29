"""Middleware and request hooks."""

import json
import logging
import re
import uuid
from ipaddress import IPv6Address
from urllib.parse import urlsplit

from flask import abort, current_app, request
from werkzeug.wrappers import Response

from litfoundry.api.errors import ApiError
from litfoundry.config import Config

logger = logging.getLogger(__name__)


def _host_name(authority: str) -> str | None:
    """Return a normalized hostname from a valid HTTP Host authority."""
    if not re.fullmatch(
        r"(?:[a-z0-9.-]+|\[[a-f0-9:.]+\])(?::[0-9]+)?",
        authority,
        flags=re.ASCII | re.IGNORECASE,
    ):
        return None
    try:
        parsed = urlsplit(f"//{authority}")
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            return None
        hostname = parsed.hostname
        if hostname is not None and ":" in hostname:
            return str(IPv6Address(hostname))
        return hostname
    except ValueError:
        return None


def _configured_host_name(host: str) -> str:
    """Normalize either a hostname or bracketed/unbracketed IPv6 literal."""
    if not host.startswith("[") and host.count(":") > 1:
        host = f"[{host}]"
    name = _host_name(host)
    if name is None:
        raise ValueError("Invalid host in LITFOUNDRY_ALLOWED_HOSTS")
    return name


def setup_middleware(app, trusted_proxies=None, host_allowlist=None, cors_origins=None):
    """Set up Flask middleware for security and proxy handling.

    Args:
        app: Flask application instance
        trusted_proxies: List of trusted proxy IP addresses. ProxyFix only
                        trusts X-Forwarded-* headers from these IPs. If None
                        or empty, forwarded headers are ignored.
        host_allowlist: List of allowed hostnames/IPs (if None or empty,
                       only default loopback hosts are allowed)
        cors_origins: List of allowed CORS origins (if None or empty,
                     CORS is disabled)

    Note:
        For production deployments, ALWAYS configure trusted_proxies with
        the IP addresses of your reverse proxy(ies). This ensures ProxyFix only
        trusts forwarded headers from known sources, preventing header spoofing
        from untrusted peers.

    """
    from werkzeug.middleware.proxy_fix import ProxyFix

    # Store trusted proxies for IP validation
    # Must be stored BEFORE wrapping with middleware
    if trusted_proxies:
        app.config["TRUSTED_PROXIES"] = set(trusted_proxies)
    else:
        app.config["TRUSTED_PROXIES"] = None

    # Empty allowlists fall back to loopback; never trust arbitrary hosts.
    hosts = host_allowlist or Config.LITFOUNDRY_ALLOWED_HOSTS.split(",")
    app.config["HOST_ALLOWLIST"] = {_configured_host_name(host) for host in hosts}

    # Apply middleware in this order (innermost to outermost in WSGI chain):
    # 1. _CaptureRemoteAddrMiddleware - captures original REMOTE_ADDR FIRST
    # 2. ProxyFix - modifies REMOTE_ADDR based on X-Forwarded-* headers
    # So execution order (request comes in → execution):
    # ProxyFix → _CaptureRemoteAddrMiddleware → Flask app
    # But _CaptureRemoteAddrMiddleware runs first to capture original REMOTE_ADDR

    if trusted_proxies:
        # First wrap with ProxyFix (will be outermost in WSGI chain)
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=1,  # Trust X-Forwarded-For from one proxy
            x_proto=1,  # Trust X-Forwarded-Proto from one proxy
            x_host=1,  # Trust X-Forwarded-Host from one proxy
            x_port=1,  # Trust X-Forwarded-Port from one proxy
            x_prefix=1,  # Trust X-Forwarded-Prefix from one proxy
        )

        # Then wrap with _CaptureRemoteAddrMiddleware (will be innermost in WSGI chain)
        # This runs BEFORE ProxyFix and captures the original REMOTE_ADDR
        app.wsgi_app = _CaptureRemoteAddrMiddleware(app.wsgi_app, app.config)

    # Setup CORS with same-origin default (no wildcard, credentials allowed)
    if cors_origins:
        from flask_cors import CORS

        CORS(
            app,
            origins=cors_origins,
            supports_credentials=True,
            allow_headers=["Content-Type", "Authorization", "X-CSRF-TOKEN"],
            methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        )
    else:
        # No CORS config means cross-origin requests are refused
        app.config["CORS_ENABLED"] = False

    # Register before_request handler
    app.before_request(before_request_handler)


class _CaptureRemoteAddrMiddleware:
    """WSGI middleware that captures the original REMOTE_ADDR before ProxyFix runs.

    This middleware saves the actual peer IP address to a custom environ variable
    before ProxyFix has a chance to modify REMOTE_ADDR based on X-Forwarded-* headers.
    We then validate this original peer address against the trusted proxy list.
    """

    def __init__(self, app, app_config):
        """Initialize the middleware.

        Args:
            app: The WSGI application to wrap
            app_config: Flask app.config dict (to access TRUSTED_PROXIES)

        """
        self.app = app
        self.app_config = app_config

    def __call__(self, environ, start_response):
        """Capture original REMOTE_ADDR and validate against trusted proxies.

        Args:
            environ: WSGI environment dict
            start_response: WSGI start_response callable

        Raises:
            403 Forbidden if REMOTE_ADDR is not in trusted proxies list

        """
        # Save original REMOTE_ADDR before ProxyFix modifies it
        # Use a custom environ key to preserve the original peer IP
        original_remote_addr = environ.get("REMOTE_ADDR", "unknown")
        environ["litfoundry.original_remote_addr"] = original_remote_addr

        # Validate original peer against trusted proxies
        trusted_proxies = self.app_config.get("TRUSTED_PROXIES")
        if trusted_proxies is not None:
            if original_remote_addr not in trusted_proxies:
                # Flask request hooks have not run yet. Build the same API
                # error envelope and correlate the rejection with the log.
                request_id = str(uuid.uuid4())
                logger.warning("Untrusted proxy rejected", extra={"request_id": request_id})
                path = environ.get("PATH_INFO", "")
                if path == "/api" or path.startswith("/api/"):
                    error = ApiError("FORBIDDEN", 403, "Access forbidden")
                    response = Response(
                        json.dumps(error.to_dict(request_id)),
                        status=403,
                        content_type="application/json",
                    )
                else:
                    response = Response(
                        "<html><body><h1>403 Forbidden</h1></body></html>",
                        status=403,
                        content_type="text/html; charset=utf-8",
                    )
                response.headers["X-Request-ID"] = request_id
                response.headers["X-Content-Type-Options"] = "nosniff"
                response.headers["Cache-Control"] = "no-store"
                return response(environ, start_response)

        # Peer is trusted (or no proxy trust configured) - proceed
        return self.app(environ, start_response)


def before_request_handler() -> None:
    """Handle before-request hooks: trusted proxy validation and host allowlist.

    Validates:
    1. If trusted_proxies configured, connection was from a trusted IP
       (validated in _CaptureRemoteAddrMiddleware WSGI layer)
    2. If host_allowlist configured, verify Host header is in allowlist
    """
    # Proxy validation is done at WSGI layer (_CaptureRemoteAddrMiddleware),
    # so if we reach here, the connection is either from a trusted proxy or
    # no proxy trust is configured.

    # Match normalized hostnames exactly, ignoring the request port.
    host_allowlist = current_app.config["HOST_ALLOWLIST"]
    if _host_name(request.host) not in host_allowlist:
        abort(400, "Invalid Host header")
