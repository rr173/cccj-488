import json

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import Resolver404

from wagtail.contrib.page_relocation.api import (
    LegacyAddress,
    RelocationBatch,
    RelocationPreviewExpired,
    RelocationValidationError,
    build_preview,
    create_preview_batch,
    execute_batch,
    get_batch_result,
)
from wagtail.contrib.page_relocation.exceptions import RelocationPermissionDenied
from wagtail.contrib.redirects.models import Redirect
from wagtail.models import GroupPagePermission, Page, PageLogEntry, Site
from wagtail.test.routablepage.models import RoutablePageTest
from wagtail.test.testapp.models import SimplePage

User = get_user_model()


@override_settings(
    ALLOWED_HOSTS=[
        "testserver",
        "library-a.example",
        "library-b.example",
        "central.example",
    ]
)
class RelocationTestCase(TestCase):
    def setUp(self):
        self.root = Page.objects.get(pk=1)

        # Two top-level library homes, each a Site root.
        self.home_a = self.root.add_child(
            instance=SimplePage(title="Library A", slug="library-a", live=True, content="body")
        )
        self.home_b = self.root.add_child(
            instance=SimplePage(title="Library B", slug="library-b", live=True, content="body")
        )
        # A neutral container inside library A's Site but outside the sections.
        self.hub = self.home_a.add_child(
            instance=SimplePage(title="Hub", slug="hub", live=True, content="body")
        )

        self.site_a = Site.objects.create(
            hostname="library-a.example",
            port=80,
            root_page=self.home_a,
            is_default_site=True,
        )
        self.site_b = Site.objects.create(
            hostname="library-b.example",
            port=80,
            root_page=self.home_b,
            is_default_site=False,
        )

        # Section pages (the things being re-homed), with children.
        self.arts = self.home_a.add_child(
            instance=RoutablePageTest(title="Arts", slug="arts", live=True)
        )
        self.arts_child = self.arts.add_child(
            instance=SimplePage(title="Arts child", slug="child", live=True, content="body")
        )
        self.music = self.home_b.add_child(
            instance=RoutablePageTest(title="Music", slug="music", live=True)
        )
        self.music_child = self.music.add_child(
            instance=SimplePage(title="Music child", slug="child", live=True, content="body")
        )

        self.admin = User.objects.create_superuser(
            "admin", "admin@example.com", "password"
        )

        Site.clear_site_root_paths_cache()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def spec(self, page, parent, slug, site):
        return {
            "page_id": page.pk,
            "new_parent_id": parent.pk,
            "new_slug": slug,
            "target_site_id": site.pk,
        }

    def get(self, hostname, path):
        return self.client.get(
            path, HTTP_HOST=hostname, SERVER_NAME=hostname
        )

    def make_editor(self):
        """
        A non-superuser allowed to move the live arts section under the hub:
        edit permission on the source (move == delete-level) and publish
        permission at the destination.
        """
        user = User.objects.create_user("editor", "editor@example.com", "password")
        from django.contrib.auth.models import Group

        group, _ = Group.objects.get_or_create(name="Relocation editors")
        user.groups.add(group)
        # Source: change + publish lets the editor move the live section.
        GroupPagePermission.objects.create(
            group=group, page=self.arts, permission_type="change"
        )
        GroupPagePermission.objects.create(
            group=group, page=self.arts, permission_type="publish"
        )
        # Destination: add is required to move in, publish because the moved
        # section is live.
        GroupPagePermission.objects.create(
            group=group, page=self.hub, permission_type="add"
        )
        GroupPagePermission.objects.create(
            group=group, page=self.hub, permission_type="publish"
        )
        return user

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------
    def test_preview_is_read_only_and_lists_addresses(self):
        specs = [self.spec(self.arts, self.hub, "arts-new", self.site_a)]
        before = Page.objects.get(pk=self.arts.pk)
        preview = build_preview(specs, user=self.admin)

        self.assertTrue(preview["valid"], preview["errors"])
        self.assertEqual(Page.objects.get(pk=self.arts.pk).slug, before.slug)
        self.assertEqual(
            Page.objects.get(pk=self.arts.pk).url_path, before.url_path
        )
        self.assertEqual(LegacyAddress.objects.count(), 0)
        self.assertEqual(Redirect.objects.count(), 0)

        section = preview["sections"][0]
        # RoutablePageTest declares "/", "/render-method-test/" and an invalid
        # route; every reachable Site appears in the old address list. Paths are
        # stored normalised (no trailing slash except the site root).
        old_paths = {entry["old_path"] for entry in section["old_addresses"]}
        self.assertIn("/arts", old_paths)
        self.assertIn("/arts/render-method-test", old_paths)
        # The invalid declared route never appears because it cannot resolve.
        self.assertNotIn("/arts/not-a-valid-route", old_paths)
        new_paths = {entry["new_path"] for entry in section["new_addresses"]}
        self.assertIn("/hub/arts-new", new_paths)

    def test_preview_flags_still_served_address_after_swap(self):
        # Swap arts and music (parents + slugs). Arts's old /arts/ will, after
        # the swap, be served by the Music section: the preview must say so.
        specs = [
            self.spec(self.arts, self.home_b, "music", self.site_b),
            self.spec(self.music, self.home_a, "arts", self.site_a),
        ]
        preview = build_preview(specs, user=self.admin)
        self.assertTrue(preview["valid"], preview["errors"])

        arts_preview = next(
            s for s in preview["sections"] if s["page_id"] == self.arts.pk
        )
        index = next(
            e
            for e in arts_preview["old_addresses"]
            if e["old_path"] == "/arts" and e["site_id"] == self.site_a.pk
        )
        self.assertEqual(index["disposition"], "page_still_served")
        self.assertFalse(index["will_forward"])

    def test_preview_reports_manual_redirect_precedence(self):
        Redirect.add_redirect(
            "/arts/", redirect_to="https://elsewhere.example/", site=self.site_a
        )
        preview = build_preview(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)],
            user=self.admin,
        )
        entry = next(
            e
            for e in preview["sections"][0]["old_addresses"]
            if e["old_path"] == "/arts"
        )
        self.assertEqual(entry["disposition"], "manual_redirect")
        self.assertTrue(entry["will_forward"])

    def test_preview_rejects_invalid_inputs(self):
        # Bad slug, unknown parent, sections nested, page type rules.
        preview = build_preview(
            [
                {
                    "page_id": self.arts.pk,
                    "new_parent_id": self.arts_child.pk,  # inside the section
                    "new_slug": "arts",
                    "target_site_id": self.site_a.pk,
                }
            ],
            user=self.admin,
        )
        self.assertFalse(preview["valid"])
        self.assertTrue(preview["errors"])

        preview = build_preview(
            [self.spec(self.arts, self.hub, "not a slug!", self.site_a)],
            user=self.admin,
        )
        self.assertFalse(preview["valid"])
        self.assertIn("slug", preview["errors"][0]["message"])

        # Duplicate destination slug within the same batch.
        preview = build_preview(
            [
                self.spec(self.arts, self.hub, "same", self.site_a),
                self.spec(self.music, self.hub, "same", self.site_b),
            ],
            user=self.admin,
        )
        self.assertFalse(preview["valid"])

        # Target Site does not contain the destination parent.
        preview = build_preview(
            [self.spec(self.arts, self.hub, "arts-x", self.site_b)],
            user=self.admin,
        )
        # hub is under root, not site_b's root -> invalid.
        self.assertFalse(preview["valid"])
        self.assertTrue(
            any("target Site" in e["message"] for e in preview["errors"])
        )

    # ------------------------------------------------------------------
    # Execution: moves, identity, status
    # ------------------------------------------------------------------
    def test_execute_moves_section_and_preserves_identity(self):
        specs = [self.spec(self.arts, self.hub, "arts-new", self.site_a)]
        batch, preview = create_preview_batch(specs, self.admin)
        result = execute_batch(batch.pk, self.admin)

        self.assertEqual(result["status"], "applied")
        arts = Page.objects.get(pk=self.arts.pk)
        self.assertEqual(arts.slug, "arts-new")
        self.assertEqual(arts.get_parent().pk, self.hub.pk)
        self.assertEqual(arts.url_path, "/library-a/hub/arts-new/")
        # identity, content and live status preserved
        self.assertTrue(arts.live)
        specific = arts.specific
        self.assertIsInstance(specific, RoutablePageTest)
        # child moved along with it, identity intact
        child = Page.objects.get(pk=self.arts_child.pk)
        self.assertEqual(child.url_path, "/library-a/hub/arts-new/child/")
        self.assertTrue(child.live)

        # audit log recorded, no temporary slug anywhere
        entries = PageLogEntry.objects.filter(
            page=self.arts, action="wagtail.relocation.move"
        )
        self.assertEqual(entries.count(), 1)
        self.assertNotIn("__reloc-", json.dumps(list(entries.values("data"))))

    def test_swap_parents_and_slugs(self):
        specs = [
            self.spec(self.arts, self.home_b, "music", self.site_b),
            self.spec(self.music, self.home_a, "arts", self.site_a),
        ]
        batch, _preview = create_preview_batch(specs, self.admin)
        execute_batch(batch.pk, self.admin)

        arts = Page.objects.get(pk=self.arts.pk)
        music = Page.objects.get(pk=self.music.pk)
        self.assertEqual(arts.slug, "music")
        self.assertEqual(arts.get_parent().pk, self.home_b.pk)
        self.assertEqual(arts.url_path, "/library-b/music/")
        self.assertEqual(music.slug, "arts")
        self.assertEqual(music.get_parent().pk, self.home_a.pk)
        self.assertEqual(music.url_path, "/library-a/arts/")
        # children kept their relative positions
        self.assertEqual(
            Page.objects.get(pk=self.arts_child.pk).url_path,
            "/library-b/music/child/",
        )
        self.assertEqual(
            Page.objects.get(pk=self.music_child.pk).url_path,
            "/library-a/arts/child/",
        )

    # ------------------------------------------------------------------
    # Runtime old-address behaviour
    # ------------------------------------------------------------------
    def test_old_address_forwards_to_target_site(self):
        specs = [self.spec(self.arts, self.hub, "arts-new", self.site_a)]
        batch, _ = create_preview_batch(specs, self.admin)
        execute_batch(batch.pk, self.admin)

        # /arts/ no longer exists on site A -> 301 to the page's current address
        response = self.get("library-a.example", "/arts/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "http://library-a.example/hub/arts-new/")

        # fixed sub-route forwards too
        response = self.get("library-a.example", "/arts/render-method-test/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response["Location"],
            "http://library-a.example/hub/arts-new/render-method-test/",
        )

        # child address forwards to the child's new address
        response = self.get("library-a.example", "/arts/child/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response["Location"],
            "http://library-a.example/hub/arts-new/child/",
        )

        # the new address serves the real page (200)
        response = self.get("library-a.example", "/hub/arts-new/")
        self.assertEqual(response.status_code, 200)
        response = self.get("library-a.example", "/hub/arts-new/render-method-test/")
        self.assertEqual(response.status_code, 200)

    def test_swapped_address_still_serves_a_page(self):
        specs = [
            self.spec(self.arts, self.home_b, "music", self.site_b),
            self.spec(self.music, self.home_a, "arts", self.site_a),
        ]
        batch, _ = create_preview_batch(specs, self.admin)
        execute_batch(batch.pk, self.admin)

        # The old /arts/ URL on site A is now answered by the Music section.
        response = self.get("library-a.example", "/arts/")
        self.assertEqual(response.status_code, 200)
        # No legacy record was created for an address that still has a page.
        self.assertFalse(
            LegacyAddress.objects.filter(
                source_site=self.site_a, old_path="/arts"
            ).exists()
        )

    def test_manual_redirect_takes_precedence_at_runtime(self):
        Redirect.add_redirect(
            "/arts/",
            redirect_to="https://manual.example/destination",
            site=self.site_a,
        )
        specs = [self.spec(self.arts, self.hub, "arts-new", self.site_a)]
        batch, _ = create_preview_batch(specs, self.admin)
        execute_batch(batch.pk, self.admin)

        response = self.get("library-a.example", "/arts/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "https://manual.example/destination")
        self.assertFalse(
            LegacyAddress.objects.filter(old_path="/arts").exists()
        )

    def test_inactive_legacy_record_does_not_respond_until_target_returns(self):
        # The section is unpublished at batch time, so its target address is not
        # public and the legacy record stays dormant until it is re-published.
        self.arts.specific.save_revision()
        self.arts.unpublish()
        Site.clear_site_root_paths_cache()
        specs = [self.spec(self.arts, self.hub, "arts-new", self.site_a)]
        batch, preview = create_preview_batch(specs, self.admin)
        execute_batch(batch.pk, self.admin)

        # Preview marked this as inactive because the section is not live.
        entry = next(
            e
            for e in preview["sections"][0]["old_addresses"]
            if e["old_path"] == "/arts"
        )
        self.assertEqual(entry["disposition"], "legacy_redirect_inactive")

        response = self.get("library-a.example", "/arts/")
        self.assertEqual(response.status_code, 404)

        # Re-publish: the same record starts responding again.
        self.arts.get_latest_revision().publish(skip_permission_checks=True)
        Site.clear_site_root_paths_cache()
        response = self.get("library-a.example", "/arts/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "http://library-a.example/hub/arts-new/")

    def test_newest_batch_wins_for_same_old_address(self):
        # First relocation: arts -> hub/arts-new
        first, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], self.admin
        )
        execute_batch(first.pk, self.admin)
        first_record = LegacyAddress.objects.get(old_path="/arts")
        self.assertEqual(first_record.latest_batch_id, first.pk)

        # Second relocation moves the same page again, reclaiming /arts old path
        # semantics via another vacated address: use /arts-new as the old address.
        second, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-newer", self.site_a)], self.admin
        )
        execute_batch(second.pk, self.admin)
        # /hub/arts-new is now vacated and must point at the newest location.
        record = LegacyAddress.objects.get(old_path="/hub/arts-new")
        self.assertEqual(record.latest_batch_id, second.pk)
        response = self.get("library-a.example", "/hub/arts-new/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response["Location"], "http://library-a.example/hub/arts-newer/"
        )
        # Still exactly one record per (site, old path).
        self.assertEqual(
            LegacyAddress.objects.filter(old_path="/arts").count(), 1
        )

    # ------------------------------------------------------------------
    # Concurrency / preview staleness / permissions
    # ------------------------------------------------------------------
    def test_stale_preview_is_rejected_and_tree_unchanged(self):
        batch, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], self.admin
        )
        # Something changes in the section after the preview was confirmed.
        self.arts.add_child(
            instance=SimplePage(title="Late addition", slug="late", live=True, content="body")
        )
        with self.assertRaises(RelocationPreviewExpired):
            execute_batch(batch.pk, self.admin)

        arts = Page.objects.get(pk=self.arts.pk)
        self.assertEqual(arts.slug, "arts")
        self.assertEqual(arts.get_parent().pk, self.home_a.pk)
        self.assertEqual(RelocationBatch.objects.get(pk=batch.pk).status, "failed")

    def test_permission_loss_rejects_the_batch(self):
        editor = self.make_editor()
        # Editor may add under hub; arts can move to hub, so preview passes.
        batch, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], editor
        )
        GroupPagePermission.objects.filter(group__user=editor).delete()
        with self.assertRaises(RelocationPermissionDenied):
            execute_batch(batch.pk, editor)
        self.assertEqual(
            RelocationBatch.objects.get(pk=batch.pk).status, "failed"
        )
        self.assertEqual(Page.objects.get(pk=self.arts.pk).slug, "arts")

    def test_two_batches_cannot_take_the_same_position(self):
        # Both batches want slug "contested" under the hub.
        b1, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "contested", self.site_a)], self.admin
        )
        b2, _ = create_preview_batch(
            [self.spec(self.music, self.hub, "contested", self.site_b)], self.admin
        )
        execute_batch(b1.pk, self.admin)
        # b2's preview is now stale (hub gained a new child since its snapshot).
        from wagtail.contrib.page_relocation.exceptions import RelocationError

        with self.assertRaises(RelocationError):
            execute_batch(b2.pk, self.admin)
        self.assertEqual(
            RelocationBatch.objects.get(pk=b2.pk).status, "failed"
        )

    def test_failure_rolls_back_tree_and_redirects(self):
        batch, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], self.admin
        )
        original_url_path = self.arts.url_path

        # Force a failure mid-execution by sabotaging the legacy collection step.
        from wagtail.contrib.page_relocation import services

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        self.addCleanup(
            setattr, services, "_collect_legacy_records", services._collect_legacy_records
        )
        services._collect_legacy_records = boom
        with self.assertRaises(RuntimeError):
            execute_batch(batch.pk, self.admin)

        arts = Page.objects.get(pk=self.arts.pk)
        self.assertEqual(arts.slug, "arts")
        self.assertEqual(arts.url_path, original_url_path)
        self.assertEqual(arts.get_parent().pk, self.home_a.pk)
        self.assertEqual(LegacyAddress.objects.count(), 0)
        self.assertEqual(
            RelocationBatch.objects.get(pk=batch.pk).status, "failed"
        )

    # ------------------------------------------------------------------
    # Pre-relocation revisions (incl. scheduled)
    # ------------------------------------------------------------------
    def test_publishing_pre_relocation_revision_keeps_new_location(self):
        # Revision 1: old content saved while still at /arts/.
        old_revision = self.arts.specific.save_revision()
        # Relocate to /library-a/hub/arts-new/ (public: /hub/arts-new/).
        batch, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], self.admin
        )
        execute_batch(batch.pk, self.admin)

        # Publish the pre-relocation revision.
        old_revision.publish(skip_permission_checks=True)
        arts = Page.objects.get(pk=self.arts.pk)
        self.assertEqual(arts.slug, "arts-new")
        self.assertEqual(arts.url_path, "/library-a/hub/arts-new/")
        self.assertEqual(arts.get_parent().pk, self.hub.pk)
        # Descendants did not move back.
        child = Page.objects.get(pk=self.arts_child.pk)
        self.assertEqual(child.url_path, "/library-a/hub/arts-new/child/")
        # The old revision content is retained verbatim.
        self.arts.refresh_from_db()
        reloaded = old_revision.as_object()
        self.assertEqual(reloaded.pk, self.arts.pk)

    def test_scheduled_pre_relocation_revision_publishes_at_new_address(self):
        from django.utils import timezone

        self.arts.specific.save_revision()
        go_live = timezone.now() + timezone.timedelta(days=1)
        # Mimic scheduling: revision approved for a future go-live.
        scheduled = self.arts.save_revision(
            approved_go_live_at=go_live, log_action=False
        )
        batch, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], self.admin
        )
        execute_batch(batch.pk, self.admin)

        # Run the scheduler with the go-live time in the past.
        scheduled.approved_go_live_at = timezone.now() - timezone.timedelta(minutes=5)
        scheduled.save(update_fields=["approved_go_live_at"])
        from django.core.management import call_command

        call_command("publish_scheduled")

        arts = Page.objects.get(pk=self.arts.pk)
        self.assertEqual(arts.slug, "arts-new")
        self.assertEqual(arts.url_path, "/library-a/hub/arts-new/")
        # Live at the new address.
        response = self.get("library-a.example", "/hub/arts-new/")
        self.assertEqual(response.status_code, 200)
        # Old address still forwards rather than resurrecting.
        response = self.get("library-a.example", "/arts/")
        self.assertEqual(response.status_code, 301)

    def test_post_relocation_revision_can_change_slug_normally(self):
        batch, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], self.admin
        )
        execute_batch(batch.pk, self.admin)

        arts = Page.objects.get(pk=self.arts.pk).specific
        arts.slug = "edited-slug"
        new_revision = arts.save_revision()
        new_revision.publish(skip_permission_checks=True)
        arts.refresh_from_db()
        self.assertEqual(arts.slug, "edited-slug")
        self.assertEqual(arts.url_path, "/library-a/hub/edited-slug/")

    # ------------------------------------------------------------------
    # Results & query entry points
    # ------------------------------------------------------------------
    def test_get_batch_result_records_layout_and_legacy(self):
        batch, _ = create_preview_batch(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)], self.admin
        )
        execute_batch(batch.pk, self.admin)
        result = get_batch_result(batch.pk)
        self.assertEqual(result["status"], "applied")
        item = result["items"][0]
        self.assertEqual(item["slug_before"], "arts")
        self.assertEqual(item["slug_after"], "arts-new")
        self.assertEqual(item["url_path_before"], "/library-a/arts/")
        self.assertEqual(item["url_path_after"], "/library-a/hub/arts-new/")
        self.assertTrue(result["result"]["sections"])

    def test_invalid_preview_raises_validation_error_on_persist(self):
        with self.assertRaises(RelocationValidationError):
            create_preview_batch(
                [
                    {
                        "page_id": self.arts.pk,
                        "new_parent_id": self.arts_child.pk,
                        "new_slug": "x",
                        "target_site_id": self.site_a.pk,
                    }
                ],
                self.admin,
            )

    # ------------------------------------------------------------------
    # Same page reachable through several Sites
    # ------------------------------------------------------------------
    def test_preview_covers_page_reachable_via_multiple_sites(self):
        # A second Site rooted at the same home page.
        extra = Site.objects.create(
            hostname="central.example",
            port=80,
            root_page=self.home_a,
            is_default_site=False,
        )
        Site.clear_site_root_paths_cache()
        preview = build_preview(
            [self.spec(self.arts, self.hub, "arts-new", self.site_a)],
            user=self.admin,
        )
        site_ids = {
            entry["site_id"]
            for entry in preview["sections"][0]["old_addresses"]
        }
        self.assertIn(self.site_a.pk, site_ids)
        self.assertIn(extra.pk, site_ids)

    def test_dead_declared_routes_are_excluded_from_preview(self):
        # Make the fixed sub-route unresolvable at runtime: it must not appear as
        # a public address in the preview at all.
        original = RoutablePageTest.resolve_subpage

        def fake(self, path):
            if path == "/render-method-test/":
                raise Resolver404()
            return original(self, path)

        RoutablePageTest.resolve_subpage = fake
        try:
            preview = build_preview(
                [self.spec(self.arts, self.hub, "arts-new", self.site_a)],
                user=self.admin,
            )
        finally:
            RoutablePageTest.resolve_subpage = original
        route_paths = {
            entry["route_path"]
            for entry in preview["sections"][0]["old_addresses"]
        }
        self.assertNotIn("/render-method-test/", route_paths)
        self.assertIn("", route_paths)  # the index route still resolves
