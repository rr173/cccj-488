# Page relocation (batch section moves)

`wagtail.contrib.page_relocation` lets an operator move a batch of *section
root pages* in one atomic operation, giving each section a new parent and a new
slug, and designating the target `Site` that should host it afterwards. It
keeps page identity, content and live state, supports two sections swapping
parents and slugs, and manages what happens to the old public addresses.

## Installation

Add the app and its middleware. The middleware must run **after**
`wagtail.contrib.redirects.middleware.RedirectMiddleware`, because manual
redirects take precedence over relocation-managed legacy addresses:

```python
INSTALLED_APPS = [
    # ...
    "wagtail.contrib.redirects.apps.WagtailRedirectsAppConfig",
    "wagtail.contrib.page_relocation.apps.PageRelocationAppConfig",
    # ...
]

MIDDLEWARE = [
    # ...
    "wagtail.contrib.redirects.middleware.RedirectMiddleware",
    "wagtail.contrib.page_relocation.middleware.LegacyAddressMiddleware",
]
```

Then run migrations.

## Concepts

A **spec** describes one section move:

```python
{
    "page_id": 10,         # the section root page to move
    "new_parent_id": 5,    # its new parent (must be outside every section)
    "new_slug": "music",   # its slug under the new parent
    "target_site_id": 2,   # the Site that should host it afterwards
}
```

Constraints enforced on every batch:

* sections are never nested inside one another, and the new parent is never
  inside a section;
* no section contains a `Site` root page;
* slugs are unique among the final siblings under each parent (so two sections
  may swap parents and slugs);
* Wagtail's usual page-type rules (`subpage_types` / `parent_page_types`) and
  the operator's move permissions apply exactly as they do for a normal move.

The scope is single-language sites, ordinary page URLs, and the fixed
sub-routes a page declares through Wagtail routing (`RoutablePageMixin`).

## Python API

All entry points are importable from `wagtail.contrib.page_relocation.api`.

### Preview (read-only)

`build_preview(specs, user=None)` never touches the database. It returns the
affected Sites, every current public address, the corresponding new address,
and what will happen to each old address:

```python
from wagtail.contrib.page_relocation.api import build_preview

preview = build_preview(specs, user=operator)
# {
#   "valid": True,
#   "errors": [],
#   "fingerprint": "9f2c...",
#   "sections": [
#     {
#       "page_id": 10,
#       "old_addresses": [
#         {"site_id": 2, "old_path": "/arts", "old_url": "http://.../arts",
#          "route_path": "", "disposition": "legacy_redirect",
#          "will_forward": True, ...},
#         {"site_id": 2, "old_path": "/arts/render-method-test", ...},
#       ],
#       "new_addresses": [
#         {"site_id": 2, "new_path": "/hub/music",
#          "new_url": "http://.../hub/music", "route_path": "",
#          "active": True},
#       ],
#     }
#   ],
# }
```

The per-address `disposition` is one of:

* `page_still_served` - a normal page still answers the old address after the
  batch (typical when two sections swap), so nothing forwards;
* `manual_redirect` - a manually maintained Wagtail redirect already covers the
  address, so that existing rule is kept and used;
* `legacy_redirect` - no page and no manual redirect: the old address will
  forward to the original page's current public address on its target Site;
* `legacy_redirect_inactive` - a legacy record is kept, but it does not respond
  yet because the target is no longer public, the page left the Site, or a
  fixed sub-route stopped resolving. It starts responding again automatically
  once the target becomes reachable.

### Persisting and confirming a batch

```python
from wagtail.contrib.page_relocation.api import (
    create_preview_batch, execute_batch, get_batch_result,
)

batch, preview = create_preview_batch(specs, operator)
# The operator reviews `preview` (the exact snapshot they are confirming).

result = execute_batch(batch.id, operator)
```

`execute_batch` recomputes the plan and a fingerprint of everything the plan
depends on (the tree, Sites, manual redirects, existing legacy addresses, and
the operator's move permissions). If anything changed since the preview - a
page moved, routing or a redirect changed, or the operator lost permission -
the whole batch is rejected with `RelocationPreviewExpired` /
`RelocationPermissionDenied`, **nothing is changed**, and the batch is marked
`failed`.

Executions are serialised through a lock row, so two concurrent batches can
never take the same parent/slug position.

### Querying the outcome

```python
result = get_batch_result(batch.id)
# Final layout, the legacy addresses that took effect, and the per-item
# before/after parent, slug and url_path are all recorded.
```

## Management command

The same workflow is available locally through `manage.py`:

```bash
# Read-only preview (changes nothing)
python manage.py relocate_pages preview --specs specs.json --user-id 1

# Persist the preview and print its id and fingerprint
python manage.py relocate_pages preview --specs specs.json --user-id 1 --persist

# Apply the confirmed batch (re-validated against current state)
python manage.py relocate_pages execute --batch-id 7 --user-id 1

# Inspect the recorded result
python manage.py relocate_pages result --batch-id 7
```

`specs.json` is a JSON list of the spec objects shown above.

## Old-address forwarding rules

For an address that was genuinely public before the batch and is no longer
served by its original page afterwards, the relationship between the old
address (keyed by source `Site`) and the original page is remembered:

1. if a normal page still responds at the old address, that page wins;
2. otherwise, if a usable **manual** redirect exists, the existing rule is used
   unchanged;
3. otherwise the address forwards (301) to the original page's current public
   address on its designated target `Site`, including fixed sub-routes;
4. if the target is not public, the page moved out of that Site, or the
   sub-route died, the record stays but temporarily does not respond.

When the same address is part of several relocations, the most recent batch
that moved a public page away from that address wins. Ordinary single-page
moves and manual redirects continue to use their existing Wagtail entry points
and are untouched.

Temporary slugs used internally while applying a batch never appear in
redirects, notifications or the audit log; only the final layout is recorded.

## Pre-relocation revisions (including scheduled ones)

Editors can still publish content revisions saved before a section was
relocated, including revisions scheduled for a future date. Publishing such a
revision:

* publishes the old content verbatim (the revision itself is preserved);
* keeps the relocated section root at its current parent with its current slug;
* never moves descendant pages back to the old location.

Revisions saved after a relocation follow the normal rules and may change the
slug as usual.
