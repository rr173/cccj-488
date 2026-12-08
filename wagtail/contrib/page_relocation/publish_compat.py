"""
Compatibility between section relocation and pre-relocation page revisions.

Editors must still be able to publish content revisions that were saved before
a section was relocated - including scheduled revisions. Such revisions
serialise the *old* slug, and a naive publish would either fail the
same-parent slug uniqueness check or resurrect the old location.

The rules implemented here:

* publishing a pre-relocation revision of a relocated section root keeps the
  page at its current parent with its current (post-relocation) slug; the old
  revision content still publishes verbatim and is preserved unchanged;
* descendant pages never move back: their ``url_path`` is rebuilt from the
  current tree even when a revision carries an old slug;
* revisions saved *after* the relocation follow the normal slug rules.
"""

import contextvars

from django.dispatch import receiver

from wagtail.models import Page
from wagtail.signals import page_published

# Holds, for the duration of a Page.publish() call, the page's location
# (slug / url_path) as it was in the database *before* the revision was applied.
# A plain dict keyed by Page id is safe here because the captured state is
# reset in the finally block of the publish wrapper.
_pre_publish_locations = contextvars.ContextVar(
    "page_relocation_pre_publish_locations", default=None
)
_publishing_revision = contextvars.ContextVar(
    "page_relocation_publishing_revision", default=None
)

_original_page_publish = Page.publish


def _publish_with_revision_context(
    self, revision, user=None, changed=True, log_action=True,
    previous_revision=None, skip_permission_checks=False,
):
    # Capture the live row's tree location, plus every descendant's url_path,
    # before the revision overwrites any of them. Descendants never move back
    # when a pre-relocation revision is published.
    current = (
        Page.objects.filter(pk=self.pk)
        .values("slug", "url_path", "path", "depth", "numchild")
        .first()
    )
    locations = dict(_pre_publish_locations.get() or {})
    if current is not None:
        current["descendant_url_paths"] = dict(
            self.get_descendants().values_list("pk", "url_path")
        )
        locations[self.pk] = current
    token_loc = _pre_publish_locations.set(locations)
    token_rev = _publishing_revision.set(revision.pk)
    try:
        return _original_page_publish(
            self,
            revision,
            user=user,
            changed=changed,
            log_action=log_action,
            previous_revision=previous_revision,
            skip_permission_checks=skip_permission_checks,
        )
    finally:
        _pre_publish_locations.reset(token_loc)
        _publishing_revision.reset(token_rev)


Page.publish = _publish_with_revision_context


def _latest_applied_item(page_id):
    from .models import RelocationItem

    return (
        RelocationItem.objects.filter(page_id=page_id)
        .select_related("batch")
        .filter(batch__status="applied")
        .order_by("-batch__applied_at", "-id")
        .first()
    )


def _pre_relocation_section_publish(page):
    """
    True when ``page`` is a relocated section root currently publishing a
    revision that predates its most recent relocation.
    """
    revision_id = _publishing_revision.get()
    if revision_id is None:
        return False

    latest = _latest_applied_item(page.pk)
    if latest is None or latest.pre_relocation_revision_id is None:
        return False
    return revision_id <= latest.pre_relocation_revision_id


_original_check_slug_is_unique = Page._check_slug_is_unique


def _patched_check_slug_is_unique(self):
    if _pre_relocation_section_publish(self):
        # The post-publish handler restores the current slug, so checking the
        # old (possibly conflicting) slug for uniqueness is meaningless.
        return
    return _original_check_slug_is_unique(self)


Page._check_slug_is_unique = _patched_check_slug_is_unique


@receiver(page_published)
def _keep_relocated_location(sender, instance, revision, **kwargs):
    page = instance
    if not _pre_relocation_section_publish(page):
        return

    locations = _pre_publish_locations.get() or {}
    current = locations.get(page.pk)
    if current is None:
        return

    # Pre-relocation revision: keep the current parent, slug and tree position.
    page.slug = current["slug"]
    page.url_path = current["url_path"]
    page.path = current["path"]
    page.depth = current["depth"]
    page.numchild = current["numchild"]
    Page.objects.filter(pk=page.pk).update(
        slug=page.slug,
        url_path=page.url_path,
        path=page.path,
        depth=page.depth,
        numchild=page.numchild,
    )
    # Descendants never move back: restore each one's pre-publish url_path.
    for child_id, child_url_path in current["descendant_url_paths"].items():
        Page.objects.filter(pk=child_id).update(url_path=child_url_path)
