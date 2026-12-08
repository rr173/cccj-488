"""
Batch section relocation: validation, preview, optimistic-concurrency
fingerprinting and atomic execution.

Public entry points:

* :func:`build_preview`            - read-only plan validation + preview
* :func:`create_preview_batch`     - persist a preview batch
* :func:`execute_batch`            - apply a previously confirmed batch
* :func:`get_batch_result`         - read back the outcome record
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field

from django.core.validators import slug_re
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from treebeard.mp_tree import MP_MoveHandler

from wagtail.log_actions import log
from wagtail.models import Page, Site

from .exceptions import (
    RelocationConflict,
    RelocationError,
    RelocationPermissionDenied,
    RelocationPreviewExpired,
    RelocationValidationError,
)
from .models import LegacyAddress, RelocationBatch, RelocationItem, RelocationStatus
from .routing import (
    join_public_path,
    manual_redirect_exists,
    page_route_paths,
    public_path_for,
    resolve_page_at_simulated,
    route_is_resolvable,
    sites_reachable_by,
)

# Disposition labels exposed in previews and results.
PAGE_STILL_SERVED = "page_still_served"
MANUAL_REDIRECT = "manual_redirect"
LEGACY_REDIRECT = "legacy_redirect"
LEGACY_REDIRECT_INACTIVE = "legacy_redirect_inactive"

LEGACY_DISPOSITIONS = {LEGACY_REDIRECT, LEGACY_REDIRECT_INACTIVE}


@dataclass
class RelocationSpec:
    """One requested section move."""

    page_id: int
    new_parent_id: int
    new_slug: str
    target_site_id: int


@dataclass
class SectionPlan:
    """A validated section together with everything the preview needs."""

    spec: RelocationSpec
    page: Page
    parent_before: Page
    parent_after: Page
    target_site: Site
    url_path_before: str
    url_path_after: str
    reachable_sites: list
    pre_relocation_revision_id: int | None
    # descendant Page id -> (url_path_before, url_path_after)
    descendant_paths: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)

    @property
    def section_specific(self):
        return self.page.specific


def _coerce_specs(raw_specs):
    specs = []
    if not isinstance(raw_specs, (list, tuple)) or not raw_specs:
        raise RelocationValidationError("At least one section must be provided.")
    seen_pages = set()
    for index, raw in enumerate(raw_specs):
        try:
            spec = RelocationSpec(
                page_id=int(raw["page_id"]),
                new_parent_id=int(raw["new_parent_id"]),
                new_slug=str(raw["new_slug"]).strip(),
                target_site_id=int(raw["target_site_id"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RelocationValidationError(
                f"Item #{index} is malformed: {exc}"
            ) from exc
        if spec.page_id in seen_pages:
            raise RelocationValidationError(
                f"Section page {spec.page_id} is listed more than once."
            )
        seen_pages.add(spec.page_id)
        specs.append(spec)
    return specs


def validate_plan(specs, user=None):
    """
    Validate the requested moves and return ``(plans, errors)``.

    ``plans`` is a list of :class:`SectionPlan` (one per spec, in order).
    ``errors`` is a list of ``(page_id, message)`` tuples; the plan is only
    usable when it is empty.
    """
    errors = []
    plans = []
    if user is not None and getattr(user, "pk", None):
        _clear_user_permission_cache(user)
    section_ids = {spec.page_id for spec in specs}
    pages = {page.pk: page for page in Page.objects.filter(pk__in=section_ids)}
    parent_ids = {spec.new_parent_id for spec in specs}
    parents = {page.pk: page for page in Page.objects.filter(pk__in=parent_ids)}
    site_ids = {spec.target_site_id for spec in specs}
    sites = {site.pk: site for site in Site.objects.filter(pk__in=site_ids)}

    # Whole-batch structural checks first.
    for spec in specs:
        page = pages.get(spec.page_id)
        if page is None:
            errors.append((spec.page_id, "Section page does not exist."))
            continue
        parent_after = parents.get(spec.new_parent_id)
        if parent_after is None:
            errors.append(
                (spec.page_id, f"New parent page {spec.new_parent_id} does not exist.")
            )
            continue
        target_site = sites.get(spec.target_site_id)
        if target_site is None:
            errors.append(
                (spec.page_id, f"Target Site {spec.target_site_id} does not exist.")
            )
            continue

        item_errors = []

        if spec.new_slug == "":
            item_errors.append("A new slug is required.")
        elif not slug_re.match(spec.new_slug):
            item_errors.append(f"'{spec.new_slug}' is not a valid slug.")

        if parent_after.pk in section_ids:
            item_errors.append(
                "New parent page is itself one of the sections being relocated."
            )
        if page.is_root() or page.depth <= 1:
            item_errors.append("The root page cannot be relocated.")
        if page.is_site_root():
            item_errors.append(
                "A Site root page cannot be relocated (sections must contain no Site root)."
            )
        nested = [
            other
            for other in section_ids
            if other != page.pk and Page.objects.filter(pk=other, path__startswith=page.path).exists()
        ]
        if nested:
            item_errors.append(
                "Sections must not be nested inside one another; "
                f"page(s) {sorted(nested)} are descendants of this section."
            )
        if parent_after.is_descendant_of(page) or parent_after.pk == page.pk:
            item_errors.append("The new parent page must not be inside the section.")
        if Site.objects.filter(root_page__in=page.get_descendants()).exists():
            item_errors.append("The section contains a Site root page.")

        # Wagtail page-type and tree movement rules (applies to superusers too).
        if not (page.is_child_of(parent_after) and page.slug == spec.new_slug):
            if not page.specific.can_move_to(parent_after):
                item_errors.append(
                    f"Page type {page.specific_class.__name__} cannot be moved under "
                    f"{parent_after.specific_class.__name__}."
                )

        if user is not None and not user.is_anonymous:
            if not page.permissions_for_user(user).can_move_to(parent_after):
                item_errors.append(
                    "You do not have permission to move this section to the new parent."
                )

        parent_before = page.get_parent()
        reachable = sites_reachable_by(page)
        if target_site not in reachable:
            # The designated target Site must be able to host this section: either
            # it already reaches it, or the new parent sits beneath one of its roots.
            target_roots = [
                root.root_path
                for root in Site.get_site_root_paths()
                if root.site_id == target_site.pk
            ]
            if not any(parent_after.url_path.startswith(rp) for rp in target_roots):
                item_errors.append(
                    "The designated target Site does not contain the new parent page."
                )

        url_path_after = parent_after.url_path + spec.new_slug + "/"
        pre_rev_id = (
            page.revisions.order_by("-id").values_list("id", flat=True).first()
        )
        plan = SectionPlan(
            spec=spec,
            page=page,
            parent_before=parent_before,
            parent_after=parent_after,
            target_site=target_site,
            url_path_before=page.url_path,
            url_path_after=url_path_after,
            reachable_sites=reachable,
            pre_relocation_revision_id=pre_rev_id,
            errors=item_errors,
        )

        # Descendant url_path mapping (internal paths; only live pages are public).
        for descendant in page.get_descendants().only("id", "url_path", "live"):
            suffix = descendant.url_path[len(page.url_path) :]
            plan.descendant_paths[descendant.pk] = (
                descendant.url_path,
                url_path_after + suffix,
            )

        for message in item_errors:
            errors.append((page.pk, message))
        plans.append(plan)

    # Final-layout slug uniqueness: after every move, siblings must not clash.
    # Group plans by their destination parent.
    by_destination = {}
    for plan in plans:
        by_destination.setdefault(plan.spec.new_parent_id, []).append(plan)
    for parent_id, group in by_destination.items():
        wanted_slugs = [plan.spec.new_slug for plan in group]
        if len(set(wanted_slugs)) != len(wanted_slugs):
            for plan in group:
                errors.append(
                    (
                        plan.page.pk,
                        "Two sections would share the same slug under the new parent page.",
                    )
                )
        parent = parents[parent_id]
        existing = set(
            parent.get_children()
            .exclude(pk__in=section_ids)
            .values_list("slug", flat=True)
        )
        for plan in group:
            if plan.spec.new_slug in existing:
                errors.append(
                    (
                        plan.page.pk,
                        f"Slug '{plan.spec.new_slug}' is already used by another child "
                        "of the new parent page.",
                    )
                )

    return plans, errors


def _new_url_path_for(plan, page_id, old_url_path):
    """Simulated internal url_path after the batch for any moved page."""
    if page_id == plan.page.pk:
        return plan.url_path_after
    if page_id in plan.descendant_paths:
        return plan.descendant_paths[page_id][1]
    return old_url_path


def _route_status(plan, page, route_path):
    """
    Whether the page's address on its designated target Site will be public
    after the batch: the page stays live, the simulated location lies under one
    of the target Site's root pages, and the fixed sub-route still resolves.
    """
    if not page.live:
        return False
    target_roots = [
        root.root_path
        for root in Site.get_site_root_paths()
        if root.site_id == plan.target_site.pk
    ]
    simulated = _new_url_path_for(plan, page.pk, page.url_path)
    if not any(simulated.startswith(root_path) for root_path in target_roots):
        return False
    if route_path:
        return route_is_resolvable(page, route_path)
    return True


def _resolvable_route_paths(page):
    """
    Fixed routes declared on the page that currently resolve. Declared routes
    which no longer resolve are not public addresses and so never appear in a
    preview, legacy record or redirect.
    """
    return {
        route_path
        for route_path in page_route_paths(page)
        if route_is_resolvable(page, route_path)
    }


def build_simulated_path_map(plans):
    """
    Build the hypothetical post-batch mapping of internal url_path -> Page.

    Every page inside a relocated section gets its simulated url_path; every
    other live page keeps its current one. This lets a preview decide whether
    an *old* address would still be served *after* the batch, purely in memory.
    """
    moved_paths = {}
    for plan in plans:
        moved_paths[plan.page.pk] = plan.url_path_after
        moved_paths.update(
            {page_id: new_path for page_id, (_old, new_path) in plan.descendant_paths.items()}
        )

    path_map = {}
    # All live pages outside the relocated subtrees keep their current paths.
    outside_q = Page.objects.live()
    for plan in plans:
        outside_q = outside_q.exclude(
            Q(pk=plan.page.pk) | Q(path__startswith=plan.page.path)
        )
    for page in outside_q:
        path_map[page.url_path] = page

    # Live pages inside the subtrees get their simulated paths.
    inside_ids = set(moved_paths)
    for page in Page.objects.live().filter(pk__in=inside_ids).specific():
        path_map[moved_paths[page.pk]] = page
    return path_map


def _disposition_for(plan, site, old_path, page, route_path, path_map):
    """
    Decide what happens to an old address *after* the batch, using the
    simulated post-batch tree:

    * a normal page still answers it      -> page_still_served
    * a manual redirect exists            -> manual_redirect
    * otherwise the legacy record forwards (or stays inactive if the target
      is not public / the sub-route is dead)
    """
    served = resolve_page_at_simulated(site, old_path, path_map)
    manual = manual_redirect_exists(site, old_path)
    if served is not None:
        return PAGE_STILL_SERVED, False, manual, served
    if manual is not None:
        return MANUAL_REDIRECT, True, manual, None
    active = _route_status(plan, page, route_path)
    return (
        (LEGACY_REDIRECT if active else LEGACY_REDIRECT_INACTIVE),
        active,
        None,
        None,
    )


def _build_section_preview(plan, path_map):
    """Preview payload for one validated section."""
    page = plan.page
    section_routes = _resolvable_route_paths(page.specific)

    # Current public addresses, one entry per (reachable Site, fixed route).
    old_addresses = []
    for site in plan.reachable_sites:
        section_public = public_path_for(page, site)
        if section_public is None:
            continue
        for route_path in sorted(section_routes):
            old_path = join_public_path(section_public, route_path)
            full_old = site.root_url + old_path
            disposition, will_forward, manual, served = _disposition_for(
                plan, site, old_path, page, route_path, path_map
            )
            old_addresses.append(
                {
                    "site_id": site.pk,
                    "site_hostname": site.hostname,
                    "old_path": old_path,
                    "old_url": full_old,
                    "route_path": route_path,
                    "disposition": disposition,
                    "will_forward": will_forward,
                    "manual_redirect_id": manual.pk if manual else None,
                    "served_by_page_id": served.pk if served else None,
                }
            )

    # Descendants' public addresses (including their own fixed routes) across
    # every Site that currently reaches the section.
    descendant_pages = (
        Page.objects.live()
        .filter(pk__in=list(plan.descendant_paths))
        .specific()
    )
    descendant_lookup = {dp.pk: dp for dp in descendant_pages}
    for site in plan.reachable_sites:
        section_public = public_path_for(page, site)
        if section_public is None:
            continue
        for page_id, (_old_internal, _new_internal) in sorted(
            plan.descendant_paths.items()
        ):
            descendant = descendant_lookup.get(page_id)
            if descendant is None:
                continue
            old_public = public_path_for(descendant, site)
            if old_public is None:
                continue
            for route_path in sorted(_resolvable_route_paths(descendant)):
                old_path = join_public_path(old_public, route_path)
                full_old = site.root_url + old_path
                disposition, will_forward, manual, served = _disposition_for(
                    plan, site, old_path, descendant, route_path, path_map
                )
                old_addresses.append(
                    {
                        "site_id": site.pk,
                        "site_hostname": site.hostname,
                        "old_path": old_path,
                        "old_url": full_old,
                        "route_path": route_path,
                        "disposition": disposition,
                        "will_forward": will_forward,
                        "manual_redirect_id": manual.pk if manual else None,
                        "served_by_page_id": served.pk if served else None,
                        "page_id": page_id,
                    }
                )

    # New addresses: the section's current public Sites plus the designated
    # target Site (which may be a new home for this section).
    new_sites = list(
        Site.objects.filter(
            pk__in={site.pk for site in plan.reachable_sites}
            | {plan.target_site.pk}
        ).order_by("pk")
    )
    new_addresses = []
    simulated_page = _SimulatedPage(page, plan.url_path_after)
    for site in new_sites:
        new_public = public_path_for(simulated_page, site)
        if new_public is None:
            continue
        for route_path in sorted(section_routes):
            new_path = join_public_path(new_public, route_path)
            new_addresses.append(
                {
                    "site_id": site.pk,
                    "site_hostname": site.hostname,
                    "new_path": new_path,
                    "new_url": site.root_url + new_path,
                    "route_path": route_path,
                    "active": _route_status(plan, page, route_path)
                    if site.pk == plan.target_site.pk
                    else route_is_resolvable(page, route_path),
                }
            )

    return {
        "page_id": page.pk,
        "title": page.title,
        "page_type": page.specific_class.__name__,
        "parent_before_id": plan.parent_before.pk,
        "parent_after_id": plan.parent_after.pk,
        "slug_before": page.slug,
        "slug_after": plan.spec.new_slug,
        "url_path_before": plan.url_path_before,
        "url_path_after": plan.url_path_after,
        "target_site_id": plan.target_site.pk,
        "target_site_hostname": plan.target_site.hostname,
        "reachable_site_ids": [site.pk for site in plan.reachable_sites],
        "old_addresses": old_addresses,
        "new_addresses": new_addresses,
    }


class _SimulatedPage:
    """Lightweight stand-in carrying only the post-batch internal url_path."""

    def __init__(self, page, url_path):
        self.url_path = url_path
        self.pk = page.pk


def compute_fingerprint(plans, specs, user=None):
    """
    Hash everything the plan depends on: the request itself and the current
    tree / Site / manual-redirect state, plus the operator's move permissions.
    Any change after preview invalidates execution.
    """
    payload = {
        "specs": [spec.__dict__ for spec in specs],
        "operator": user.pk if getattr(user, "pk", None) else None,
        "permissions": _permission_snapshot(plans, user),
        "pages": [],
        "sites": list(
            Site.objects.order_by("pk").values_list(
                "pk", "hostname", "port", "root_page_id", "is_default_site"
            )
        ),
        "manual_redirects": list(
            _all_manual_redirects().values_list("pk", "site_id", "old_path")
        ),
        "legacy_addresses": list(
            LegacyAddress.objects.order_by("pk").values_list(
                "source_site_id", "old_path", "original_page_id"
            )
        ),
    }
    # Include every page in the relocated subtrees so that edits/inserts/deletes
    # anywhere inside a section invalidate the preview.
    for plan in plans:
        subtree = list(
            Page.objects.filter(
                Q(pk=plan.page.pk) | Q(path__startswith=plan.page.path)
            ).values_list(
                "pk",
                "path",
                "depth",
                "slug",
                "url_path",
                "live",
                "content_type_id",
            )
        )
        payload["pages"].append(
            {
                "section_id": plan.page.pk,
                "parent_after": plan.parent_after.pk,
                "subtree": subtree,
                "pre_relocation_revision_id": plan.pre_relocation_revision_id,
            }
        )
    raw = json.dumps(payload, default=str, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _all_manual_redirects():
    from wagtail.contrib.redirects.models import Redirect

    return Redirect.objects.filter(automatically_created=False)


def _clear_user_permission_cache(user):
    """
    Drop any page-permission cache attached to the user instance so decisions
    reflect the current database (permissions may have changed since the
    preview was confirmed).
    """
    for attr in ("_page_permission_cache", "_explorable_root_page_cache"):
        if hasattr(user, attr):
            delattr(user, attr)


def _permission_snapshot(plans, user):
    """
    Capture the operator's effective move permission for every section and its
    destination parent, so losing (or gaining) permissions after the preview
    invalidates the batch.
    """
    if user is None or getattr(user, "pk", None) is None:
        return None
    _clear_user_permission_cache(user)
    snapshot = []
    for plan in plans:
        page = Page.objects.get(pk=plan.page.pk)
        parent = Page.objects.get(pk=plan.parent_after.pk)
        snapshot.append(
            {
                "page_id": page.pk,
                "can_move_to": page.permissions_for_user(user).can_move_to(parent),
            }
        )
    return snapshot


def build_preview(raw_specs, user=None):
    """
    Validate ``raw_specs`` and build a read-only preview.

    The preview never modifies pages, redirects or legacy records.
    """
    specs = _coerce_specs(raw_specs)
    plans, errors = validate_plan(specs, user=user)
    # The simulated tree is meaningful even when some items have errors; only
    # valid sections are acted upon, but the preview is still rendered.
    path_map = build_simulated_path_map(plans) if plans else {}
    sections = [_build_section_preview(plan, path_map) for plan in plans]
    fingerprint = (
        compute_fingerprint(plans, specs, user=user) if not errors else None
    )
    return {
        "valid": not errors,
        "errors": [
            {"page_id": page_id, "message": message}
            for page_id, message in errors
        ],
        "fingerprint": fingerprint,
        "sections": sections,
    }


def create_preview_batch(raw_specs, user):
    """Persist a validated preview so it can be confirmed later."""
    preview = build_preview(raw_specs, user=user)
    if not preview["valid"]:
        raise RelocationValidationError(
            [(item["page_id"], item["message"]) for item in preview["errors"]]
        )
    specs = _coerce_specs(raw_specs)
    plans, _errors = validate_plan(specs, user=user)
    batch = RelocationBatch.objects.create(
        status=RelocationStatus.PREVIEW,
        created_by=user if getattr(user, "pk", None) else None,
        state_fingerprint=preview["fingerprint"],
        plan={"specs": [spec.__dict__ for spec in specs]},
        preview=preview,
    )
    return batch, preview


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _temp_slug(plan):
    return f"__reloc-{plan.page.pk}-{uuid.uuid4().hex[:12]}"


def _apply_section_moves(plans):
    """
    Move every section under its new parent and assign final slugs.

    Two-phase slug assignment means sections may swap parents/slugs without any
    intermediate public state: temporary slugs exist only inside this
    transaction, are never logged, redirected from, or notified about.
    """
    # Re-load every tree node involved: the plan instances came from the
    # preview and treebeard needs current in-database path values.
    parent_cache = {}

    def fresh_parent(plan):
        parent_id = plan.parent_after.pk
        if parent_id not in parent_cache:
            parent_cache[parent_id] = Page.objects.get(pk=parent_id)
        return parent_cache[parent_id]

    # Phase 1: tree moves (keeping current slugs) + temporary slug assignment.
    for plan in plans:
        page = Page.objects.get(pk=plan.page.pk)
        MP_MoveHandler(page, fresh_parent(plan), "last-child").process()

    moved = []
    for plan in plans:
        page = Page.objects.get(pk=plan.page.pk)
        parent_after = fresh_parent(plan)
        temp = _temp_slug(plan)
        Page.objects.filter(pk=page.pk).update(slug=temp)
        page.slug = temp
        page.set_url_path(parent_after)
        Page.objects.filter(pk=page.pk).update(url_path=page.url_path)
        page._update_descendant_url_paths(plan.url_path_before, page.url_path)
        moved.append((plan, page, temp))

    # Phase 2: assign the final slugs and url_paths.
    for plan, page, temp in moved:
        parent_after = fresh_parent(plan)
        final_url_path = parent_after.url_path + plan.spec.new_slug + "/"
        Page.objects.filter(pk=page.pk).update(
            slug=plan.spec.new_slug, url_path=final_url_path
        )
        page.slug = plan.spec.new_slug
        page.url_path = final_url_path
        page._update_descendant_url_paths(
            plan.parent_after.url_path + temp + "/", final_url_path
        )


def _collect_legacy_records(batch, plans):
    """
    Build the legacy-address table from the stored preview: keep only addresses
    that are not still served by a normal page and not handled by a manual
    redirect. Newest batch wins when an address was relocated before.
    """
    for plan in plans:
        section_preview = next(
            item
            for item in batch.preview["sections"]
            if item["page_id"] == plan.page.pk
        )
        for entry in section_preview["old_addresses"]:
            if entry["disposition"] not in LEGACY_DISPOSITIONS:
                continue
            source_site = Site.objects.get(pk=entry["site_id"])
            old_path = entry["old_path"]
            original_page_id = entry.get("page_id") or plan.page.pk
            LegacyAddress.objects.update_or_create(
                source_site=source_site,
                old_path=old_path,
                defaults={
                    "original_page_id": original_page_id,
                    "target_site": plan.target_site,
                    "route_path": entry["route_path"],
                    "latest_batch": batch,
                },
            )


def _write_audit_logs(batch, plans, user):
    for plan in plans:
        page = Page.objects.get(pk=plan.page.pk)
        log(
            instance=page,
            action="wagtail.relocation.move",
            user=user,
            data={
                "batch_id": batch.pk,
                "source": {
                    "id": plan.parent_before.pk,
                    "slug": plan.page.slug,
                    "url_path": plan.url_path_before,
                },
                "destination": {
                    "id": plan.parent_after.pk,
                    "slug": plan.spec.new_slug,
                    "url_path": plan.url_path_after,
                },
                "target_site_id": plan.target_site.pk,
            },
        )


def _revalidate(specs, user):
    """Re-run validation + fingerprint against the current live state."""
    fresh_plans, errors = validate_plan(specs, user=user)
    if errors:
        if any("permission" in message.lower() for _id, message in errors):
            raise RelocationPermissionDenied(errors)
        raise RelocationPreviewExpired(errors)
    return fresh_plans


def execute_batch(batch_id, user, expected_fingerprint=None):
    """
    Apply a previously created preview batch.

    Raises:
        RelocationPreviewExpired: the tree/routing/redirect state changed.
        RelocationPermissionDenied: the operator can no longer move a section.
        RelocationConflict: another batch already took one of the positions.
    """
    from .models import RelocationLock

    # Serialise executions: the lock row is held until the apply transaction
    # finishes, so concurrent batches cannot claim the same position.
    with transaction.atomic():
        RelocationLock.acquire()
        batch = RelocationBatch.objects.filter(pk=batch_id).first()
        if batch is None:
            raise RelocationError(f"Relocation batch {batch_id} does not exist.")
        if batch.status != RelocationStatus.PREVIEW:
            raise RelocationConflict(
                f"Batch {batch_id} is already {batch.get_status_display()}."
            )

    specs = _coerce_specs(batch.plan["specs"])
    if expected_fingerprint and expected_fingerprint != batch.state_fingerprint:
        raise RelocationPreviewExpired(
            "The supplied fingerprint does not match the stored preview."
        )

    # Everything that changes the tree, legacy table or audit log lives in one
    # atomic block; a failure rolls all of it back so old addresses and the tree
    # keep their original state.
    try:
        with transaction.atomic():
            RelocationLock.acquire()  # blocks until any in-flight batch commits
            # Re-read the status after acquiring the lock.
            batch = RelocationBatch.objects.get(pk=batch_id)
            if batch.status != RelocationStatus.PREVIEW:
                raise RelocationConflict(
                    f"Batch {batch_id} is already {batch.get_status_display()}."
                )

            fresh_plans = _revalidate(specs, user)
            fresh_fingerprint = compute_fingerprint(fresh_plans, specs, user=user)
            if fresh_fingerprint != batch.state_fingerprint:
                raise RelocationPreviewExpired(
                    "The page tree, public routing or redirect rules changed "
                    "since the preview was generated."
                )

            # Final guard against another batch taking the same sibling position.
            _assert_positions_free(fresh_plans)

            # Silence Wagtail's automatic redirect creation and slug-change
            # signals: this workflow owns old-address forwarding itself.
            _disconnect_automatic_redirects()
            try:
                _apply_section_moves(fresh_plans)
                _collect_legacy_records(batch, fresh_plans)
                _write_audit_logs(batch, fresh_plans, user)
            finally:
                _reconnect_automatic_redirects()

            Site.clear_site_root_paths_cache()

            # Per-item records (written after the move so url_path is final).
            RelocationItem.objects.bulk_create(
                [
                    RelocationItem(
                        batch=batch,
                        page=plan.page,
                        target_site=plan.target_site,
                        parent_before_id=plan.parent_before.pk,
                        parent_after_id=plan.parent_after.pk,
                        slug_before=plan.page.slug,
                        slug_after=plan.spec.new_slug,
                        url_path_before=plan.url_path_before,
                        url_path_after=plan.url_path_after,
                        pre_relocation_revision_id=plan.pre_relocation_revision_id,
                    )
                    for plan in fresh_plans
                ]
            )

            batch.status = RelocationStatus.APPLIED
            batch.applied_by = user if getattr(user, "pk", None) else None
            batch.applied_at = timezone.now()
            batch.result = {
                "sections": [
                    {
                        "page_id": plan.page.pk,
                        "parent_before_id": plan.parent_before.pk,
                        "parent_after_id": plan.parent_after.pk,
                        "slug_before": plan.page.slug,
                        "slug_after": plan.spec.new_slug,
                        "url_path_before": plan.url_path_before,
                        "url_path_after": plan.url_path_after,
                        "target_site_id": plan.target_site.pk,
                        "legacy_addresses": [
                            entry
                            for section in batch.preview["sections"]
                            if section["page_id"] == plan.page.pk
                            for entry in section["old_addresses"]
                            if entry["disposition"] in LEGACY_DISPOSITIONS
                        ],
                    }
                    for plan in fresh_plans
                ],
            }
            batch.failure_reason = ""
            batch.save()
    except Exception as exc:
        # The apply transaction has rolled back; record the failure in its own
        # transaction so the marker survives.
        with transaction.atomic():
            RelocationBatch.objects.filter(pk=batch_id).update(
                status=RelocationStatus.FAILED, failure_reason=str(exc)
            )
        raise
    return get_batch_result(batch_id)


def _assert_positions_free(plans):
    section_ids = [plan.page.pk for plan in plans]
    for plan in plans:
        clash = (
            plan.parent_after.get_children()
            .exclude(pk__in=section_ids)
            .filter(slug=plan.spec.new_slug)
            .exists()
        )
        if clash:
            raise RelocationConflict(
                f"Slug '{plan.spec.new_slug}' under page {plan.parent_after.pk} was "
                "taken by another relocation in the meantime."
            )


def get_batch_result(batch_id):
    """Return the stored outcome of a batch."""
    batch = RelocationBatch.objects.get(pk=batch_id)
    return {
        "batch_id": batch.pk,
        "status": batch.status,
        "created_at": batch.created_at.isoformat(),
        "applied_at": batch.applied_at.isoformat() if batch.applied_at else None,
        "fingerprint": batch.state_fingerprint,
        "preview": batch.preview,
        "result": batch.result,
        "failure_reason": batch.failure_reason,
        "items": [
            {
                "page_id": item.page_id,
                "target_site_id": item.target_site_id,
                "parent_before_id": item.parent_before_id,
                "parent_after_id": item.parent_after_id,
                "slug_before": item.slug_before,
                "slug_after": item.slug_after,
                "url_path_before": item.url_path_before,
                "url_path_after": item.url_path_after,
                "pre_relocation_revision_id": item.pre_relocation_revision_id,
            }
            for item in batch.items.select_related("target_site").order_by("pk")
        ],
    }


# ---------------------------------------------------------------------------
# Signal toggling
# ---------------------------------------------------------------------------

_AUTO_REDIRECT_RECEIVERS = None


def _disconnect_automatic_redirects():
    global _AUTO_REDIRECT_RECEIVERS
    from wagtail.contrib.redirects.signal_handlers import (
        autocreate_redirects_on_page_move,
        autocreate_redirects_on_slug_change,
    )
    from wagtail.signals import page_slug_changed, post_page_move

    _AUTO_REDIRECT_RECEIVERS = [
        (post_page_move, autocreate_redirects_on_page_move),
        (page_slug_changed, autocreate_redirects_on_slug_change),
    ]
    for signal, receiver in _AUTO_REDIRECT_RECEIVERS:
        signal.disconnect(receiver)


def _reconnect_automatic_redirects():
    global _AUTO_REDIRECT_RECEIVERS
    if not _AUTO_REDIRECT_RECEIVERS:
        return
    for signal, receiver in _AUTO_REDIRECT_RECEIVERS:
        signal.connect(receiver)
    _AUTO_REDIRECT_RECEIVERS = None
