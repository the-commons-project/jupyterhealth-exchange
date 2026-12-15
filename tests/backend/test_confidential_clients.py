"""Confidential EHR clients in the pull: JHE signs its token requests with the EHRs admin page's
keys, asks for offline access, keeps the refresh token as a connection, and ends the connection
when the patient's consent goes."""

import json
from urllib.parse import parse_qs

import jwt
import pytest
import responses
from django.test import override_settings

from core.models import EhrClientKey, StudyPatientScopeConsent
from core.patient_access import client_keys
from core.patient_access.directory import JheOrmDirectory
from core.patient_access.signing_keys import EhrClientSigningKeys
from patient_access.core.credentials import PUBLIC, AuthMethodName, CredentialError
from patient_access.core.models import ConnectionStatus, Endpoint
from patient_access.django_app.models import ConnectionRecord, JobRecord
from patient_access.django_app.wiring import get_module

from . import test_uscdi_patient_access as upa
from .test_uscdi_patient_access import CALLBACK, ISS, TEST_KEY, TOKEN, authorize_url, launch, patient_browser, state_of

# The pull tests' fixtures, shared (assigned rather than imported, so a test's parameter of the same
# name is not a redefinition).
ehr = upa.ehr
world = upa.world
fresh_settings_cache = upa.fresh_settings_cache


@pytest.fixture
def module_on(tmp_path):
    config = {
        "ENCRYPTION_KEYS": [TEST_KEY],
        "SPOOL_DIR": str(tmp_path / "spool"),
        "DISPATCHER": "none",
        "LAUNCH_ATTRS": "core.patient_access.identity.LaunchAttrs",
        "JOB_ATTRS": "core.patient_access.identity.JheAttrs",
        "DIRECTORY": "core.patient_access.directory.JheOrmDirectory",
        "SETTINGS_PROVIDER": "core.patient_access.settings.read_patient_access_settings",
        "DELIVERY_GUARD": "core.patient_access.consent.require_consent",
        "SIGNING_KEYS": "core.patient_access.signing_keys.signing_keys",
    }
    with override_settings(PATIENT_ACCESS=config):
        yield get_module()


def held_key(kid="k1", **owner):
    public_jwk, pem = client_keys.generate("RS384")
    public_jwk["kid"] = kid
    EhrClientKey.objects.create(
        kid=kid,
        alg="RS384",
        public_jwk=public_jwk,
        private_key_encrypted=client_keys.encrypt_private_key(pem),
        **owner,
    )
    return public_jwk


def confidential(world):
    vendor = world["location"].brand.vendor
    vendor.client_type = "confidential"
    vendor.save()
    return held_key(vendor=vendor)


def endpoint(world):
    brand = world["location"].brand
    return Endpoint(id=str(brand.id), iss=ISS, vendor=brand.vendor.name)


# --- signing and the directory ---------------------------------------------------------------


def test_a_held_key_signs_an_assertion_its_public_half_verifies(world, module_on):
    public_jwk = confidential(world)
    keys = EhrClientSigningKeys()
    assert keys.kids() == {"k1"}
    token = keys.sign("k1", {"iss": "c", "sub": "c", "aud": TOKEN}, "RS384")
    assert jwt.get_unverified_header(token)["kid"] == "k1"
    verifier = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(public_jwk))
    assert jwt.decode(token, verifier, algorithms=["RS384"], audience=TOKEN)["iss"] == "c"
    with pytest.raises(CredentialError):
        keys.sign("nope", {}, "RS384")


def test_one_kid_on_two_different_keys_is_refused_not_guessed(world, module_on):
    confidential(world)
    held_key(brand=world["location"].brand)  # same kid "k1", another key
    with pytest.raises(CredentialError, match="different keys"):
        EhrClientSigningKeys().sign("k1", {"aud": TOKEN}, "RS384")


def test_a_public_vendor_signs_nothing_and_asks_for_no_refresh_token(world, module_on):
    settings = JheOrmDirectory().settings_for(endpoint(world))
    assert settings.registration.methods == (PUBLIC,)
    assert "offline_access" not in settings.registration.base_scopes


def test_a_confidential_vendor_signs_with_its_newest_held_key_and_asks_for_offline_access(world, module_on):
    vendor = world["location"].brand.vendor
    confidential(world)
    held_key("k2", vendor=vendor)
    EhrClientKey.objects.create(vendor=vendor, kid="public-only", alg="RS384", public_jwk={"kty": "RSA"})
    registration = JheOrmDirectory().settings_for(endpoint(world)).registration
    assert [(m.method, m.kid) for m in registration.methods] == [
        (AuthMethodName.PRIVATE_KEY_JWT, "k2"),
        (AuthMethodName.PRIVATE_KEY_JWT, "k1"),
    ]
    assert "offline_access" in registration.base_scopes


def test_a_brand_override_uses_the_brands_own_keys_only(world, module_on):
    brand = world["location"].brand
    confidential(world)
    brand.client_type_override = "confidential"
    brand.save()
    assert JheOrmDirectory().settings_for(endpoint(world)).registration.methods == ()  # none of its own
    held_key("brand-k", brand=brand)
    methods = JheOrmDirectory().settings_for(endpoint(world)).registration.methods
    assert [m.kid for m in methods] == ["brand-k"]
    brand.client_type_override = "public"
    brand.save()
    assert JheOrmDirectory().settings_for(endpoint(world)).registration.methods == (PUBLIC,)


def test_a_confidential_client_without_a_held_key_cannot_launch(world, module_on, ehr):
    vendor = world["location"].brand.vendor
    vendor.client_type = "confidential"
    vendor.save()
    r = launch(patient_browser(world), world)
    assert r.status_code == 400


# --- the pull --------------------------------------------------------------------------------


def connected(world, ehr):
    public_jwk = confidential(world)
    browser = patient_browser(world)
    url = authorize_url(launch(browser, world))
    assert "offline_access" in parse_qs(url.split("?", 1)[1])["scope"][0].split()
    ehr.add(
        responses.POST,
        TOKEN,
        json={
            "access_token": "ehr-token",
            "token_type": "Bearer",
            "patient": "ehr-p1",
            "scope": "openid offline_access patient/Observation.read",
            "refresh_token": "ehr-refresh",
            "expires_in": 570,
        },
    )
    r = browser.get(CALLBACK, {"state": state_of(url), "code": "c1"})
    assert r.status_code == 302 and "route=status" in r["Location"]
    return public_jwk


def test_the_callback_authenticates_with_the_key_and_keeps_the_refresh_token(world, module_on, ehr):
    public_jwk = connected(world, ehr)
    body = parse_qs(ehr.calls[-1].request.body)
    assert "client_id" not in body
    verifier = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(public_jwk))
    claims = jwt.decode(body["client_assertion"][0], verifier, algorithms=["RS384"], audience=TOKEN)
    assert claims["iss"] == claims["sub"] == "client-1"
    row = ConnectionRecord.objects.get()
    assert "ehr-refresh" not in row.refresh_token_enc and row.status == ConnectionStatus.ACTIVE.value
    assert JobRecord.objects.get().body["connection_id"] == row.id
    assert row.participant_ref == str(world["patient"].id)


def test_withdrawing_consent_ends_the_connection_at_once(world, module_on, ehr, django_capture_on_commit_callbacks):
    connected(world, ehr)
    with django_capture_on_commit_callbacks(execute=True):
        StudyPatientScopeConsent.objects.filter(study_patient__patient=world["patient"]).delete()
    row = ConnectionRecord.objects.get()
    assert row.status == ConnectionStatus.ENDING.value and row.revoke  # the sweep revokes it


def test_a_consent_change_that_leaves_a_study_consented_keeps_the_connection(
    world, module_on, ehr, django_capture_on_commit_callbacks
):
    connected(world, ehr)
    consent = StudyPatientScopeConsent.objects.filter(study_patient__patient=world["patient"]).first()
    with django_capture_on_commit_callbacks(execute=True):
        consent.save()
    assert ConnectionRecord.objects.get().status == ConnectionStatus.ACTIVE.value


def test_deleting_the_patient_ends_the_connection(world, module_on, ehr, django_capture_on_commit_callbacks):
    connected(world, ehr)
    with django_capture_on_commit_callbacks(execute=True):
        world["patient"].delete()
    assert ConnectionRecord.objects.get().status == ConnectionStatus.ENDING.value
