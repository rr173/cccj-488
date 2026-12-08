"""
Pure routing helpers used both by the preview builder and the runtime
middleware. Nothing here writes to the database.
"""

from urllib.parse import urlparse

from django.http import Http404
from django.urls import Resolver404

from wagtail.contrib.redirects.models import Redirect
from wagtail.models import Page, Site


def normalise_path(path):
    """Match the path normalisation used by wagtail.contrib.redirects."""
    return Redirect.normalise_path(path)


def site_root_paths_for(site):
    """All cached SiteRootPath entries belonging to ``site``."""
    return [
        root for root in Site.get_site_root_paths() if root.site_id == site.pk
    ]


def sites_reachable_by(page):
    """
    Return the distinct Sites under whose root pages ``page`` currently sits.
    A single page may be reachable through more than one Site when several
    Sites share (or nest) root pages.
    """
    site_ids = {root.site_id for root in page._get_relevant_site_root_paths()}
    return list(Site.objects.filter(pk__in=site_ids).order_by("pk"))


def public_path_for(page, site):
    """
    Site-relative public path of ``page`` as served by ``site``, or ``None``
    if the page is not routable through that Site.
    """
    matching = [
        root
        for root in Site.get_site_root_paths()
        if root.site_id == site.pk and page.url_path.startswith(root.root_path)
    ]
    if not matching:
        return None
    # Most specific (longest) root path wins.
    root = max(matching, key=lambda item: len(item.root_path))
    suffix = page.url_path[len(root.root_path) :]
    return "/" + suffix


def manual_redirect_exists(site, old_path):
    """
    Return the manually maintained Redirect (if any) that the standard redirect
    middleware would use for this address. Auto-created redirects count as
    system records, not manual handling.
    """
    return (
        Redirect.get_for_site(site)
        .filter(old_path=old_path, automatically_created=False)
        .first()
    )


def route_is_resolvable(page, route_path):
    """Whether a fixed sub-route declared on the page still resolves."""
    if not route_path:
        return True
    specific = page.specific_deferred
    resolver = getattr(specific, "resolve_subpage", None)
    if resolver is None:
        return False
    try:
        resolver(route_path)
    except Exception:  # noqa: BLE001 - any resolver failure means the route is dead
        return False
    return True


def resolve_page_at(site, old_path):
    """
    Resolve the live Page (if any) that Wagtail would serve for a request to
    ``old_path`` on ``site``. Fixed sub-routes resolve to the RoutablePage that
    owns them. Returns ``None`` for ordinary 404s.
    """
    request_path = urlparse(old_path).path
    roots = sorted(
        site_root_paths_for(site),
        key=lambda root: len(root.root_path),
        reverse=True,
    )
    if not roots:
        return None

    # Translate the public, site-relative path into internal url_path values.
    internal_candidates = []
    for root in roots:
        if request_path == "/":
            internal = root.root_path
        else:
            internal = root.root_path.rstrip("/") + request_path + "/"
        internal_candidates.append(internal)

    page = Page.objects.live().filter(url_path__in=internal_candidates).first()
    if page is not None:
        return page

    # Fixed sub-route: walk the tree segment by segment (mirroring Page.route),
    # then ask the final routable page to resolve the remaining components.
    components = [segment for segment in request_path.split("/") if segment]
    for root in roots:
        current = Page.objects.filter(url_path=root.root_path).first()
        if current is None:
            continue
        consumed = 0
        for component in components:
            child = current.get_children().live().filter(slug=component).first()
            if child is None:
                break
            current = child
            consumed += 1
        if consumed and consumed == len(components):
            return current
        if consumed and hasattr(current.specific, "resolve_subpage"):
            remaining = "/" + "/".join(components[consumed:]) + "/"
            try:
                current.specific.resolve_subpage(remaining)
            except (Resolver404, Http404):
                continue
            return current
    return None


def resolve_page_at_simulated(site, old_path, internal_path_map):
    """
    Like :func:`resolve_page_at`, but works against a hypothetical post-batch
    tree described by ``internal_path_map``: a mapping of simulated internal
    ``url_path`` -> live Page object. Used by previews without touching the
    database layout.
    """
    request_path = urlparse(old_path).path
    roots = sorted(
        site_root_paths_for(site),
        key=lambda root: len(root.root_path),
        reverse=True,
    )
    if not roots:
        return None

    for root in roots:
        internal = (
            root.root_path
            if request_path == "/"
            else root.root_path.rstrip("/") + request_path + "/"
        )
        exact = internal_path_map.get(internal)
        if exact is not None and exact.live:
            return exact

        # Fixed sub-route: find the deepest simulated ancestor that is a
        # routable page and let it resolve the remainder.
        best_page = None
        best_path = None
        for simulated_path, candidate in internal_path_map.items():
            if (
                internal.startswith(simulated_path)
                and candidate.live
                and hasattr(candidate.specific, "resolve_subpage")
            ):
                if best_path is None or len(simulated_path) > len(best_path):
                    best_page = candidate
                    best_path = simulated_path
        if best_page is not None:
            remainder = internal[len(best_path) :]
            try:
                best_page.specific.resolve_subpage("/" + remainder)
            except (Resolver404, Http404):
                continue
            except Exception:  # noqa: BLE001 - treat any resolver failure as 404
                continue
            return best_page
    return None


def page_route_paths(page):
    """
    Fixed sub-routes declared by the page (via Wagtail routing). Each is kept in
    its resolver form (leading slash, trailing slash kept where declared),
    because regex routes such as ``^archive/$`` require it. The page's own
    index route is represented by "" (normalised from "/" or an empty value).
    """
    paths = set()
    for raw in page.get_route_paths():
        stripped = (raw or "").strip()
        if stripped in ("", "/"):
            paths.add("")
        else:
            if not stripped.startswith("/"):
                stripped = "/" + stripped
            paths.add(stripped)
    return paths


def route_suffix_for(route_path):
    """How a fixed route is appended to a page's public path."""
    if not route_path:
        return "/"
    return route_path


def join_public_path(page_public_path, route_path):
    base = page_public_path.rstrip("/")
    return normalise_path(base + route_suffix_for(route_path))
