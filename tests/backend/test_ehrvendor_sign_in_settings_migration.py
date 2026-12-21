"""0053: the Epic rows get Epic's sign-in settings; Oracle Health rows get patient/Binary.read in their extra scopes."""

from importlib import import_module

from django.apps import apps

from core.models import EhrVendor

migration = import_module("core.migrations.0053_ehrvendor_sign_in_settings")


def test_known_vendor_rows_get_their_settings_and_keep_what_an_operator_set(db):
    EhrVendor.objects.create(name="Epic Production")
    EhrVendor.objects.create(name="Oracle Health Sandbox")
    EhrVendor.objects.create(name="Oracle Health Production", extra_scopes="profile")
    EhrVendor.objects.create(name="Some Other EHR")

    migration.set_sign_in_defaults(apps, None)
    migration.set_sign_in_defaults(apps, None)  # running twice adds Binary.read once

    rows = {
        name: (skip, scopes)
        for name, skip, scopes in EhrVendor.objects.values_list("name", "skip_type_checklist", "extra_scopes")
    }
    assert rows == {
        "Epic Production": (True, "profile"),
        "Oracle Health Sandbox": (False, "patient/Binary.read"),
        "Oracle Health Production": (False, "profile patient/Binary.read"),
        "Some Other EHR": (False, ""),
    }
