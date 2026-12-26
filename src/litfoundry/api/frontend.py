"""Frontend SPA shell serving.

This module serves the Vue 3 single-page application shell and handles:
- Static assets with appropriate caching headers
- SPA fallback for client-side routing
- CSP and security headers
"""

import logging
import mimetypes
from pathlib import Path

from flask import abort, jsonify, make_response, render_template_string, request

from litfoundry.constants import ProductConstants
from litfoundry.filesystem import validate_contained_path

logger = logging.getLogger(__name__)


def _get_frontend_root() -> Path:
    """Get the frontend root directory.

    The frontend directory is deployed alongside the package at:
    <package_parent>/frontend

    When running from the repository: <repo>/frontend
    When running as an installed package: <site-packages>/../../../frontend
    """
    # Start from the litfoundry package directory
    # __file__ = .../litfoundry/api/frontend.py
    # parent = .../litfoundry/api/
    # parent.parent = .../litfoundry/
    # parent.parent.parent = .../  (site-packages or repo root area)
    api_file = Path(__file__)
    litfoundry_dir = api_file.parent.parent  # litfoundry/

    # Look for frontend in sibling directories
    # Case 1: Running from repository (litfoundry/ and frontend/ are siblings)
    repo_root = litfoundry_dir.parent  # One level up from litfoundry/
    frontend_path = repo_root / "frontend"

    if frontend_path.exists() and frontend_path.is_dir():
        return frontend_path

    # Case 2: Running from installed package layout
    # This shouldn't happen in practice for this project, but keep as fallback
    package_root = litfoundry_dir.parent.parent
    fallback_path = package_root / "frontend"

    if fallback_path.exists() and fallback_path.is_dir():
        return fallback_path

    # If neither found, return the first attempt (repo case) so the error is clear
    return frontend_path


def setup_frontend_routes(app):
    """Set up frontend serving routes on the Flask app.

    This must be called during app creation to register routes for:
    - Vendor files (Vue, Axios, ECharts) with long cache headers
    - CSS with long cache headers
    - JS modules with short cache headers
    - SPA shell fallback for client-side routing

    Args:
        app: Flask application instance

    """
    frontend_root = _get_frontend_root()

    def asset_path(family: str, filename: str) -> Path:
        """Resolve a URL path only inside its designated static asset directory."""
        # URLs use forward slashes on every platform. Reject ambiguous Windows
        # separators, drive/stream names, and components Windows can normalize
        # differently (e.g. trailing dots or spaces).
        components = filename.split("/")
        if any(character in filename for character in ("\\", ":", "\x00")) or any(
            part in ("", ".", "..") or part.endswith((" ", ".")) for part in components
        ):
            abort(404)
        try:
            base = validate_contained_path(frontend_root, Path(family))
            path = validate_contained_path(base, Path(*components))
            if not path.is_file():
                abort(404)
        except (ValueError, OSError):
            abort(404)
        return path

    def render_shell(index_path: Path) -> str:
        """Populate escaped, public product metadata in the external-script-only shell."""
        return render_template_string(
            index_path.read_text(encoding="utf-8"),
            product_name=ProductConstants.NAME,
            product_tagline=ProductConstants.TAGLINE,
            product_description=ProductConstants.DESCRIPTION,
            product_version=app.config["LITFOUNDRY_VERSION"],
            product_license=ProductConstants.LICENSE,
            product_admin_disclosure=ProductConstants.ADMIN_DISCLOSURE,
        )

    @app.route("/frontend/vendor/<path:filename>", methods=["GET"])
    def serve_vendor(filename):
        """Serve vendored assets (Vue, Axios, ECharts) with long-cache headers.

        Vendor files are versioned globally, so they can be cached indefinitely.
        """
        vendor_path = asset_path("vendor", filename)

        try:
            content = vendor_path.read_bytes()
            response = make_response(content)
            mimetype = mimetypes.guess_type(str(vendor_path))[0] or "application/octet-stream"
            response.headers["Content-Type"] = mimetype
            # Cache for 1 year (versioned assets never change)
            response.cache_control.max_age = 31536000
            response.cache_control.public = True
            return response
        except Exception as e:
            logger.exception(f"Exception serving vendor file {filename}: {e}")
            return jsonify({"code": "INTERNAL_ERROR", "message": str(e)}), 500

    @app.route("/frontend/css/<path:filename>", methods=["GET"])
    def serve_css(filename):
        """Serve compiled CSS with long-cache headers.

        CSS is compiled from source and versioned, so it can be cached for a long time.
        """
        css_path = asset_path("css", filename)

        try:
            content = css_path.read_text(encoding="utf-8")
            response = make_response(content)
            response.headers["Content-Type"] = "text/css; charset=utf-8"
            # Cache for 1 year
            response.cache_control.max_age = 31536000
            response.cache_control.public = True
            return response
        except Exception as e:
            logger.exception(f"Exception serving CSS file {filename}: {e}")
            return jsonify({"code": "INTERNAL_ERROR", "message": str(e)}), 500

    @app.route("/frontend/js/<path:filename>", methods=["GET"])
    def serve_js(filename):
        """Serve frontend JavaScript modules.

        JS files change with the application, so use short cache times.
        """
        js_path = asset_path("js", filename)

        try:
            content = js_path.read_text(encoding="utf-8")
            response = make_response(content)
            response.headers["Content-Type"] = "text/javascript; charset=utf-8"
            # Cache for 1 hour (application code changes between releases)
            response.cache_control.max_age = 3600
            response.cache_control.public = True
            return response
        except Exception as e:
            logger.exception(f"Exception serving JS file {filename}: {e}")
            return jsonify({"code": "INTERNAL_ERROR", "message": str(e)}), 500

    @app.route("/frontend/", methods=["GET"])
    @app.route("/frontend", methods=["GET"])
    def serve_frontend_root():
        """Serve static files from the frontend root (fallback for directory requests)."""
        # This is not typically requested but ensures we don't 404 on /frontend/
        index_path = frontend_root / "index.html"
        if index_path.exists() and index_path.is_file():
            try:
                content = render_shell(index_path)
                response = make_response(content)
                response.headers["Content-Type"] = "text/html; charset=utf-8"
                # No cache for index.html (it may be updated)
                response.cache_control.max_age = 0
                response.cache_control.no_cache = True
                response.cache_control.no_store = True
                response.cache_control.must_revalidate = True
                return response
            except Exception as e:
                logger.exception(f"Exception serving /frontend: {e}")
                return jsonify({"code": "INTERNAL_ERROR", "message": str(e)}), 500
        return jsonify({"code": "NOT_FOUND", "message": "Resource not found"}), 404

    @app.route("/", methods=["GET"])
    @app.route("/<path:path>", methods=["GET"])
    def spa_shell(path=""):
        """SPA fallback: serve index.html for non-API GUI paths.

        This implements the SPA shell requirement from web-shell spec:
        "The server SHALL return the application shell for any non-API GUI path,
        so deep links and browser reloads work."

        - If the path is /api/*, let the API route handle it (this route won't match)
        - If the path is /frontend/*, let the static file route handle it
        - If the request accepts HTML (or no Accept header), return index.html
        - Otherwise, return 404

        This ensures:
        - Direct navigation to /home works (returns index.html)
        - Browser reloads on /projects/{id} work
        - Deep links are preserved by the client router
        """
        logger.info(f"spa_shell called with path={path}")

        # Ignore paths starting with __ (Flask internal routes like __debug__)
        if path.startswith("__"):
            return jsonify({"code": "NOT_FOUND", "message": "Resource not found"}), 404

        # Let /api/* routes through (they're handled by blueprints)
        if path == "api" or path.startswith("api/"):
            abort(404)

        # Missing/malformed static asset URLs are not client-side GUI paths.
        if path.startswith("frontend/"):
            abort(404)

        # Serve the SPA shell if:
        # 1. accept_mimetypes.accept_html is True (HTML explicitly accepted)
        # 2. accept_mimetypes is empty (no Accept header → default to HTML for browser)
        # Reject only if accept_mimetypes explicitly does not include HTML
        if request.accept_mimetypes:
            # Accept header was sent - check if it includes HTML
            if not request.accept_mimetypes.accept_html:
                # Accept header explicitly excludes HTML
                return jsonify({"code": "NOT_FOUND", "message": "Resource not found"}), 404
        # else: no Accept header sent, default to HTML

        # Serve the SPA shell
        index_path = frontend_root / "index.html"

        if not index_path.exists() or not index_path.is_file():
            return jsonify({"code": "NOT_FOUND", "message": "Resource not found"}), 404

        try:
            # Read file content directly and return (more compatible with Waitress)
            content = render_shell(index_path)
            response = make_response(content)
            response.headers["Content-Type"] = "text/html; charset=utf-8"
            # index.html should not be cached (it may be updated with new asset links)
            response.cache_control.max_age = 0
            response.cache_control.no_cache = True
            response.cache_control.no_store = True
            response.cache_control.must_revalidate = True
            return response
        except Exception as e:
            logger.exception(f"Exception in spa_shell: {type(e).__name__}: {e}")
            raise
