"""
Runtime middleware for old (legacy) section addresses.

Resolution order on a 404, mirroring the way the standard redirects app works:

1. A normal page still answers the address -> the page wins.
2. A manually maintained Wagtail redirect exists -> that rule wins.
3. Otherwise, if the address is a recorded legacy address, forward it to the
   original page's current public address (including fixed sub-routes) on the
   designated target Site. If that target is no longer public, was moved out
   of the Site, or the sub-route died, the record stays but does not respond.
"""

import logging
from urllib.parse import urlparse

from django import http

from wagtail.models import Site

from .routing import (
    manual_redirect_exists,
    normalise_path,
    public_path_for,
    resolve_page_at,
    route_is_resolvable,
)

logger = logging.getLogger("wagtail.page_relocation")


class LegacyAddressMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code != 404:
            return response

        site = Site.find_for_request(request)
        if site is None:
            return response

        path = normalise_path(request.get_full_path())
        redirect = self._resolve(site, path)
        if redirect is None:
            # Retry without query string / params, like RedirectMiddleware.
            path_without_query = urlparse(path).path
            if path_without_query != path:
                redirect = self._resolve(site, path_without_query)
        if redirect is None:
            return response
        return http.HttpResponsePermanentRedirect(redirect)

    def _resolve(self, site, path):
        from .models import LegacyAddress

        try:
            legacy = LegacyAddress.objects.select_related(
                "source_site", "target_site", "original_page"
            ).get(source_site=site, old_path=path)
        except LegacyAddress.DoesNotExist:
            return None

        # 1. A normal page now answers the old address again -> keep serving it.
        if resolve_page_at(site, path) is not None:
            return None

        # 2. A manual redirect supersedes the legacy record.
        if manual_redirect_exists(site, path) is not None:
            return None

        # 3. Forward to the original page's current address on the target Site.
        page = legacy.original_page
        if page is None:
            return None
        page = page.specific_deferred
        if not page.live:
            return None
        page_public = public_path_for(page, legacy.target_site)
        if page_public is None:
            # The page is no longer part of the target Site.
            return None
        if not route_is_resolvable(page, legacy.route_path):
            return None
        if legacy.route_path:
            # Fixed sub-route: keep the resolver form (trailing slash included).
            target_path = page_public.rstrip("/") + legacy.route_path
        else:
            # Index route: public_path_for already ends with a slash.
            target_path = page_public
        return legacy.target_site.root_url + target_path
