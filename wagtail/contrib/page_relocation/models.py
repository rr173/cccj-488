from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from wagtail.models import Page, Site


class RelocationStatus(models.TextChoices):
    PREVIEW = "preview", _("Preview")
    APPLIED = "applied", _("Applied")
    FAILED = "failed", _("Failed")


class RelocationBatch(models.Model):
    """
    A single, atomically applied batch of section relocations.

    The batch is created in the ``preview`` state from a validated plan.  The
    ``state_fingerprint`` captures everything the plan was computed from; an
    execution only proceeds if a freshly computed fingerprint still matches.
    """

    status = models.CharField(
        max_length=20, choices=RelocationStatus.choices, default=RelocationStatus.PREVIEW
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    applied_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    # Hash of the full validated plan and the state it was computed from.
    state_fingerprint = models.CharField(max_length=64)
    # The validated, JSON-serialisable plan itself (sections, parents, slugs, sites).
    plan = models.JSONField(default=dict)
    # Preview payload (URLs / dispositions) rendered for the operator.
    preview = models.JSONField(default=dict)
    # Human-readable outcome written at execution time.
    result = models.JSONField(default=dict)
    failure_reason = models.TextField(blank=True, default="")

    class Meta:
        verbose_name = _("relocation batch")
        verbose_name_plural = _("relocation batches")

    def __str__(self):
        return f"Relocation batch #{self.pk} ({self.get_status_display()})"

    @property
    def is_applied(self):
        return self.status == RelocationStatus.APPLIED


class RelocationItem(models.Model):
    """
    One section within a batch: where it was, where it went, and which Site the
    operator designated as its target Site for the purpose of old-address
    forwarding.
    """

    batch = models.ForeignKey(
        RelocationBatch, on_delete=models.CASCADE, related_name="items"
    )
    page = models.ForeignKey(
        Page, on_delete=models.CASCADE, related_name="relocation_items"
    )
    target_site = models.ForeignKey(
        Site, on_delete=models.PROTECT, related_name="relocation_targets"
    )

    parent_before_id = models.BigIntegerField()
    parent_after_id = models.BigIntegerField()
    slug_before = models.CharField(max_length=255)
    slug_after = models.CharField(max_length=255)
    url_path_before = models.TextField()
    url_path_after = models.TextField()

    # Highest revision id that existed on the section root at batch time.
    # Revisions with id <= this are "pre-relocation" revisions.
    pre_relocation_revision_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = _("relocation item")
        verbose_name_plural = _("relocation items")
        unique_together = [("batch", "page")]

    def __str__(self):
        return f"{self.page_id}: {self.slug_before} -> {self.slug_after}"


class LegacyAddress(models.Model):
    """
    Remembers that a publicly served address used to belong to a page, so that
    the old address can keep forwarding to wherever that page currently lives
    in the designated target Site.

    Only addresses that, at batch time, were *not* still served by a normal
    page and *not* covered by an existing manual redirect are recorded here.
    Manual handling always takes precedence over these records (see the
    middleware).
    """

    source_site = models.ForeignKey(
        Site, on_delete=models.CASCADE, related_name="legacy_addresses"
    )
    # Normalised request path, in the same shape used by wagtail.contrib.redirects
    # (leading slash, no trailing slash unless the path is "/").
    old_path = models.CharField(max_length=255)

    original_page = models.ForeignKey(
        Page, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    target_site = models.ForeignKey(
        Site, on_delete=models.PROTECT, related_name="legacy_targets"
    )
    # Fixed sub-route declared via the page's Wagtail routing ("" for the page itself).
    route_path = models.CharField(max_length=255, blank=True, default="")

    latest_batch = models.ForeignKey(
        RelocationBatch, on_delete=models.PROTECT, related_name="legacy_addresses"
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("legacy address")
        verbose_name_plural = _("legacy addresses")
        constraints = [
            # One current record per (source site, old address); re-relocating the
            # same address updates this row rather than creating a second one.
            models.UniqueConstraint(
                fields=["source_site", "old_path"],
                name="unique_legacy_address_per_site",
            )
        ]
        indexes = [
            models.Index(fields=["source_site", "old_path"]),
        ]

    def __str__(self):
        return f"{self.source_site_id}:{self.old_path} -> page {self.original_page_id}"


class RelocationLock(models.Model):
    """
    Singleton row used to serialise relocation batch executions across all
    supported databases (including SQLite, which has no advisory locks).
    Taking the row with ``select_for_update`` guarantees that two batches can
    never apply at the same time, so they can never claim the same position.
    """

    SINGLETON_ID = 1

    locked_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("relocation lock")
        verbose_name_plural = _("relocation locks")

    @classmethod
    def acquire(cls):
        cls.objects.get_or_create(pk=cls.SINGLETON_ID)
        return cls.objects.select_for_update().get(pk=cls.SINGLETON_ID)
