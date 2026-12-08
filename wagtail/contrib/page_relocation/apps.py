from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class PageRelocationAppConfig(AppConfig):
    name = "wagtail.contrib.page_relocation"
    label = "wagtailpagerelocation"
    verbose_name = _("Wagtail page relocation")
    default_auto_field = "django.db.models.AutoField"

    def ready(self):
        from . import publish_compat  # noqa: F401
