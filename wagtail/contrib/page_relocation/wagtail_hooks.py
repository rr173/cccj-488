from django.utils.translation import gettext_lazy as _

from wagtail import hooks


@hooks.register("register_log_actions")
def register_relocation_log_actions(actions):
    actions.register_action(
        "wagtail.relocation.move",
        _("Relocation move"),
        _("Moved as part of a section relocation batch"),
    )
