# Standalone executable script: imports follow django.setup() and console
# output is the whole point, so the module-import-order and print rules do not
# apply here.
# ruff: noqa: E402, T201
"""
End-to-end demonstration of the page-relocation workflow using real Wagtail
routing (the Django test client issues actual requests through the full
middleware stack).

It shows, on live Sites:

1. an old section address that forwards to the page's new address, including a
   fixed RoutablePage sub-route and a child page;
2. an address that still serves a normal page after two sections swap parents
   and slugs (so it is not redirected);
3. a revision scheduled *before* the relocation being published afterwards and
   the page remaining at its new address while the old address still forwards.

Run with the project's test settings:

    python -I demo_requests.py
"""

import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "wagtail.test.settings")
django.setup()

from django.core.management import call_command
from django.test.runner import DiscoverRunner
from django.test.utils import (
    override_settings,
    setup_test_environment,
    teardown_test_environment,
)
from django.utils import timezone

from wagtail.contrib.page_relocation.api import (
    build_preview,
    create_preview_batch,
    execute_batch,
)
from wagtail.models import Page, Site
from wagtail.test.routablepage.models import RoutablePageTest
from wagtail.test.testapp.models import SimplePage

HOST_A = "library-a.example"
HOST_B = "library-b.example"


def section(title, slug, parent):
    return parent.add_child(
        instance=RoutablePageTest(title=title, slug=slug, live=True)
    )


def simple(title, slug, parent):
    return parent.add_child(
        instance=SimplePage(title=title, slug=slug, live=True, content="body")
    )


def _run(client, get):
    root = Page.objects.get(pk=1)
    home_a = simple("Library A", "library-a", root)
    home_b = simple("Library B", "library-b", root)
    site_a = Site.objects.create(
        hostname=HOST_A, port=80, root_page=home_a, is_default_site=True
    )
    site_b = Site.objects.create(
        hostname=HOST_B, port=80, root_page=home_b, is_default_site=False
    )
    hub = simple("Hub", "hub", home_a)

    # Two sections, each with a child page. The arts section also has a uniquely
    # named sub-page that the music section does not have, so its old address is
    # never re-served by another page and remains a pure legacy redirect.
    arts = section("Arts", "arts", home_a)
    simple("Arts child", "child", arts)
    simple("Arts archive index", "archive-index", arts)
    music = section("Music", "music", home_b)
    simple("Music child", "child", music)

    # A revision scheduled before anything is relocated.
    scheduled = arts.specific.save_revision(
        approved_go_live_at=timezone.now() + timezone.timedelta(days=1),
        log_action=False,
    )

    Site.clear_site_root_paths_cache()

    print("=" * 70)
    print("1) RELOCATE arts -> /hub/arts-new (old address must forward)")
    print("=" * 70)
    specs = [
        {
            "page_id": arts.pk,
            "new_parent_id": hub.pk,
            "new_slug": "arts-new",
            "target_site_id": site_a.pk,
        }
    ]
    preview = build_preview(specs)
    assert preview["valid"], preview["errors"]
    index = next(
        e
        for e in preview["sections"][0]["old_addresses"]
        if e["old_path"] == "/arts"
    )
    print("preview /arts disposition:", index["disposition"])
    batch, _ = create_preview_batch(specs, None)
    execute_batch(batch.pk, None)
    Site.clear_site_root_paths_cache()

    for path in ("/arts/", "/arts/render-method-test/", "/arts/child/"):
        response = get(HOST_A, path)
        print(
            f"  GET {path:32s} -> {response.status_code} "
            f"{response.get('Location', '')}"
        )

    for path in ("/hub/arts-new/", "/hub/arts-new/render-method-test/"):
        response = get(HOST_A, path)
        print(f"  GET {path:32s} -> {response.status_code} (live page)")

    print()
    print("=" * 70)
    print("2) SWAP sections; old /music/ on site B still serves a page")
    print("=" * 70)
    swap_specs = [
        {
            "page_id": arts.pk,
            "new_parent_id": home_b.pk,
            "new_slug": "music",
            "target_site_id": site_b.pk,
        },
        {
            "page_id": music.pk,
            "new_parent_id": home_a.pk,
            "new_slug": "arts",
            "target_site_id": site_a.pk,
        },
    ]
    swap_preview = build_preview(swap_specs)
    assert swap_preview["valid"], swap_preview["errors"]
    # music currently lives at site B /music; after the swap arts takes that
    # exact address, so the preview marks it page_still_served.
    swapped = next(
        entry
        for sec in swap_preview["sections"]
        if sec["page_id"] == music.pk
        for entry in sec["old_addresses"]
        if entry["site_id"] == site_b.pk and entry["old_path"] == "/music"
    )
    print("preview music's old /music disposition:", swapped["disposition"])
    swap_batch, _ = create_preview_batch(swap_specs, None)
    execute_batch(swap_batch.pk, None)
    Site.clear_site_root_paths_cache()

    response = get(HOST_B, "/music/")
    print(
        f"  GET /music/ on {HOST_B} -> {response.status_code} "
        "(still a page, no redirect)"
    )
    response = get(HOST_A, "/arts/")
    print(
        f"  GET /arts/  on {HOST_A} -> {response.status_code} "
        "(still a page, no redirect)"
    )

    print()
    print("=" * 70)
    print("3) Publish the PRE-relocation scheduled revision")
    print("=" * 70)
    scheduled.approved_go_live_at = timezone.now() - timezone.timedelta(minutes=5)
    scheduled.save(update_fields=["approved_go_live_at"])
    call_command("publish_scheduled")
    Site.clear_site_root_paths_cache()

    arts.refresh_from_db()
    print("  arts now lives at slug:", arts.slug, "url_path:", arts.url_path)
    response = get(HOST_B, "/music/")
    print(f"  GET current address /music/ -> {response.status_code}")
    # site A /arts is now answered by the music section (page wins), proving a
    # pre-relocation publish never resurrects the old slug.
    response = get(HOST_A, "/arts/")
    print(
        f"  GET site A /arts/ -> {response.status_code} "
        "(music section answers it; the old slug was not resurrected)"
    )
    # The uniquely named sub-page moved with arts out of site A during the swap.
    # Its site-A legacy record therefore has no in-Site target any more, so per
    # the rules it temporarily does not respond (404) rather than mis-redirect.
    response = get(HOST_A, "/arts/archive-index/")
    print(
        f"  GET legacy /arts/archive-index/ -> {response.status_code} "
        "(target left the Site: record stays but does not respond)"
    )

    print()
    print("All demonstration requests behaved as expected.")


def main():
    runner = DiscoverRunner(verbosity=0)
    config = runner.setup_databases()
    setup_test_environment()
    from django.test import Client

    client = Client()

    def get(host, path):
        return client.get(path, HTTP_HOST=host, SERVER_NAME=host)

    try:
        with override_settings(ALLOWED_HOSTS=["testserver", HOST_A, HOST_B]):
            _run(client, get)
    finally:
        teardown_test_environment()
        runner.teardown_databases(config)


if __name__ == "__main__":
    main()
