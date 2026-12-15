"""The library's Directory over JHE's EhrVendor / EhrBrand / EhrBrandLocation rows.

JHE's schema has three levels (vendor, brand with its base URL, location), so the library's
endpoint is the brand and there is no customer level (Simon Q12). Selection ids are location pks,
what the picker already sends. Everything that differs between vendors is set on the vendor row,
so an operator changes it on the EHRs admin page without a release: its `ehr_client_id` (the same
registration the EHR Patient Portal uses; for a confidential client, the confidential app's id,
which the browser-side portal cannot use), its client type and signing keys, the scopes its sign-in needs beyond the standard, its
SMART scope version, whether the vendor's own screen asks the patient which record types to share,
and replacement searches for rows of the query table. The query table itself is the library's.
This is the only module that reads those tables for the library, so a schema change touches it and
nothing else.
"""

from __future__ import annotations

from core.models import EhrBrand, EhrBrandLocation, EhrVendor
from core.models.ehr_brand import CLIENT_TYPE_CONFIDENTIAL
from core.patient_access.signing_keys import owner_methods_query
from core.patient_access.vendor_rows import scope_version_of
from patient_access.core.credentials import PUBLIC, AuthMethod, AuthMethodName
from patient_access.core.models import Brand, Endpoint, Facility, Selection
from patient_access.core.source_settings import SourceSettings
from patient_access.core.vendors import vendor_settings
from patient_access.core.vocab import TypeChoice


def selection_for(loc: EhrBrandLocation) -> Selection:
    brand = loc.brand
    endpoint = Endpoint(
        id=str(brand.id), iss=brand.fhir_base_url, vendor=brand.vendor.name, fhir_version=brand.fhir_version
    )
    return Selection(
        id=str(loc.id),
        brand=Brand(id=str(brand.id), name=brand.name, endpoint=endpoint, npi=brand.npi_type_2 or None),
        facility=Facility(
            id=str(loc.id),
            name=loc.name,
            address=loc.address_text,
            city=loc.city,
            state=loc.state,
            postal_code=loc.postal_code,
        ),
    )


OFFLINE_ACCESS = "offline_access"


def _methods(vendor: EhrVendor, endpoint: Endpoint) -> tuple[AuthMethod, ...]:
    """How JHE authenticates at this endpoint's token endpoint. A confidential client signs with
    the keys whose private half JHE holds, newest first: the brand's own when the brand overrides
    the vendor with a confidential client, otherwise the vendor's. A confidential client with no
    such key has no method, so the launch says the organization is not set up yet."""
    brand = (
        EhrBrand.objects.select_related("vendor").filter(id=int(endpoint.id), vendor=vendor).first()
        if endpoint.id.isdigit()
        else None
    )
    client_type = brand.effective_client_type if brand is not None else vendor.client_type
    if client_type != CLIENT_TYPE_CONFIDENTIAL:
        return (PUBLIC,)
    owner = {"brand": brand} if brand is not None and brand.client_type_override else {"vendor": vendor}
    return tuple(
        AuthMethod(method=AuthMethodName.PRIVATE_KEY_JWT, kid=k.kid, alg=k.alg) for k in owner_methods_query(**owner)
    )


def _type_choice(row: EhrVendor | None) -> TypeChoice:
    return TypeChoice.EHR if row is not None and row.skip_type_checklist else TypeChoice.HOST


class JheOrmDirectory:
    def selection(self, selection_id: str) -> Selection:
        if not selection_id.isdigit():
            raise KeyError(selection_id)
        loc = EhrBrandLocation.objects.select_related("brand__vendor").filter(id=int(selection_id)).first()
        if loc is None:
            raise KeyError(selection_id)
        return selection_for(loc)

    def settings_for(self, endpoint: Endpoint) -> SourceSettings:
        row = EhrVendor.objects.filter(name=endpoint.vendor).first()
        if row is None or not row.ehr_client_id:
            raise KeyError(endpoint.vendor)
        methods = _methods(row, endpoint)
        # A confidential client asks for a refresh token: it renews a long pull's access token and
        # lets a failed pull run again (patient_access/core/connections.py).
        offline = (OFFLINE_ACCESS,) if methods != (PUBLIC,) else ()
        return vendor_settings(
            vendor_name=endpoint.vendor,
            client_id=row.ehr_client_id,
            extra_scopes=(*row.extra_scopes.split(), *offline),
            methods=methods,
            type_choice=_type_choice(row),
            scope_version=scope_version_of(endpoint.vendor, row.scope_version),
            query_overrides=row.query_override_map(),
        )

    @staticmethod
    def type_choice(vendor_name: str) -> TypeChoice:
        """Where the patient picks record types for this vendor (the host's checklist unless the
        row says the vendor's own screen asks)."""
        return _type_choice(EhrVendor.objects.filter(name=vendor_name).first())

    @staticmethod
    def type_choices() -> dict[str, TypeChoice]:
        """Every vendor row name, to where its patients pick types."""
        return {
            name: TypeChoice.EHR if skip else TypeChoice.HOST
            for name, skip in EhrVendor.objects.values_list("name", "skip_type_checklist")
        }

    @staticmethod
    def offered_scopes(selection: Selection) -> tuple[str, ...]:
        """The checklist the vendor row offers: what the patient could have chosen."""
        row = EhrVendor.objects.filter(name=selection.endpoint.vendor).first()
        return tuple((row.supported_scopes or "").split()) if row else ()
