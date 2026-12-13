# Disables for testing:
# pylint: disable=missing-docstring
# pylint: disable=protected-access
# pylint: disable=too-many-public-methods

"""Tests of URL signing in keyless mode (IAM Credentials signBlob API) and private key mode

These tests run the real google-auth credential classes and the real google-cloud-storage
V4 signing code. Only the two outermost boundaries are replaced, by the FakeGoogle class:
the refresh of an access token, and the HTTP request to the signBlob API. Assertions are
made on what crosses those boundaries and on the signed URL itself, so the tests hold
whatever the internal structure of django_gcp.storage.signing.

FakeGoogle is active for the whole of every test in this module, and any other HTTP request
fails the test which made it, so no test here can reach a real service.

See https://github.com/octue/django-gcp/issues/10
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import datetime
import html
import itertools
from itertools import batched
import json
import re
import threading
from unittest import mock
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from django.forms import modelform_factory
from django.test import SimpleTestCase, override_settings
import google.auth.compute_engine
import google.auth.credentials
from google.cloud import storage
import google.oauth2.credentials
import google.oauth2.service_account
import requests

from django_gcp.exceptions import SigningError
from django_gcp.storage import GoogleCloudStorage, blob_utils, signing
from django_gcp.storage.operations import get_signed_upload_url
from django_gcp.storage.widgets import CloudObjectWidget
from tests._utils import (
    SERVICE_ACCOUNT_EMAIL,
    generate_private_key,
    make_service_account_credentials,
    signed_url_account,
    signed_url_query,
    verify_signed_url,
)
from tests.server.example.models import ExampleBlankBlobFieldModel

BUCKET_NAME = "example-bucket"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
SIGN_BLOB_URL = f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{SERVICE_ACCOUNT_EMAIL}:signBlob"
ONE_HOUR = datetime.timedelta(hours=1)
UPLOAD_HEADERS = {"content-type": "application/octet-stream"}


def _utcnow():
    """The current time as the naive UTC datetime which google-auth compares token expiry against"""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


@dataclass
class SignBlobRequest:
    """A request received by the fake signBlob API"""

    session: requests.Session
    url: str
    token: str
    payload: bytes
    status: int


class FakeGoogle:
    """Stand in for the Google services reached during URL signing, at the outermost boundaries

    Used as a context manager. While active:

    - Refreshing compute engine, service account or user credentials issues a fake access
      token instead of calling the metadata server or the OAuth token endpoint. As the
      metadata server does, a refresh of compute engine credentials also resolves the email
      of the attached service account (unless ``metadata_email`` is set to None).
    - ``requests.Session.post`` is answered by a fake of the IAM Credentials signBlob API,
      which behaves as the real one does in the respects that matter to signing: it rejects
      a token it did not issue (401), rejects a token whose scopes do not include
      cloud-platform (403), and otherwise signs the payload with the Google-managed key of
      the service account, which is a different key from any private key held by test
      credentials.
    - Every other HTTP request made through ``requests`` is recorded and raises.
    - ``time.sleep`` returns immediately, so that any back-off between retries costs nothing.

    Tests change the behaviour of the fake by setting these attributes:

    :ivar Union[str, None] metadata_email: Email that the metadata server reports for compute engine credentials
    :ivar list fail_with: HTTP statuses to answer the next signBlob requests with, one request each
    :ivar Union[int, None] always_fail_with: HTTP status to answer every signBlob request with
    :ivar float refresh_duration: Seconds that a token refresh takes, to widen the window for concurrent refreshes
    :ivar float sign_duration: Seconds that a signBlob request takes, so that concurrent requests overlap
    """

    def __init__(self):
        self.metadata_email = SERVICE_ACCOUNT_EMAIL
        self.fail_with = []
        self.always_fail_with = None
        self.refresh_duration = 0
        self.sign_duration = 0

        self.managed_key = generate_private_key("google-managed")
        self.public_key = self.managed_key.public_key()
        self.refreshed = []
        self.sign_requests = []
        self.other_requests = []
        self.peak_concurrent_sign_requests = 0
        self._sign_requests_in_flight = 0
        self._credentials_by_token = {}
        self._token_numbers = itertools.count(1)
        self._lock = threading.Lock()
        self._patchers = []

    def __enter__(self):
        credential_classes = (
            google.auth.compute_engine.Credentials,
            google.oauth2.service_account.Credentials,
            google.oauth2.credentials.Credentials,
        )
        self._patchers = [
            mock.patch.object(credential_class, "refresh", autospec=True, side_effect=self._refresh)
            for credential_class in credential_classes
        ]
        self._patchers.append(mock.patch.object(requests.Session, "post", autospec=True, side_effect=self._post))
        self._patchers.append(
            mock.patch.object(requests.adapters.HTTPAdapter, "send", autospec=True, side_effect=self._send)
        )
        self._patchers.append(mock.patch("time.sleep"))
        for patcher in self._patchers:
            patcher.start()
        return self

    def __exit__(self, *args):
        for patcher in reversed(self._patchers):
            patcher.stop()

    @property
    def refresh_count(self):
        """The number of access tokens issued"""
        return len(self.refreshed)

    @property
    def sign_count(self):
        """The number of requests received by the signBlob API, whatever their outcome"""
        return len(self.sign_requests)

    def scopes_of(self, token):
        """The scopes of the credentials to which the given access token was issued"""
        return set(self._credentials_by_token[token].scopes or ())

    def expire_tokens(self):
        """Move the expiry of every token issued so far into the past"""
        for credentials in self.refreshed:
            credentials.expiry = _utcnow() - ONE_HOUR

    def verify_signature(self, signature, message):
        """Raise InvalidSignature unless the signature is the Google-managed key's signature of the message"""
        self.public_key.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())

    def _refresh(self, credentials, request):  # pylint: disable=unused-argument
        if self.refresh_duration:
            threading.Event().wait(self.refresh_duration)
        token = f"fake-access-token-{next(self._token_numbers)}"
        credentials.token = token
        credentials.expiry = _utcnow() + ONE_HOUR
        if self.metadata_email is not None and isinstance(credentials, google.auth.compute_engine.Credentials):
            credentials._service_account_email = self.metadata_email
        with self._lock:
            self._credentials_by_token[token] = credentials
            self.refreshed.append(credentials)

    def _post(self, session, url, data=None, **kwargs):
        headers = {**session.headers, **(kwargs.get("headers") or {})}
        scheme, _, token = headers.get("Authorization", "").partition(" ")
        body = kwargs["json"] if kwargs.get("json") is not None else json.loads(data)
        payload = base64.b64decode(body["payload"])

        with self._lock:
            if self.always_fail_with is not None:
                status = self.always_fail_with
            elif self.fail_with:
                status = self.fail_with.pop(0)
            elif scheme != "Bearer" or token not in self._credentials_by_token:
                status = 401
            elif CLOUD_PLATFORM_SCOPE not in self.scopes_of(token):
                status = 403
            else:
                status = 200
            self.sign_requests.append(SignBlobRequest(session, url, token, payload, status))
            self._sign_requests_in_flight += 1
            self.peak_concurrent_sign_requests = max(self.peak_concurrent_sign_requests, self._sign_requests_in_flight)

        if self.sign_duration:
            threading.Event().wait(self.sign_duration)
        with self._lock:
            self._sign_requests_in_flight -= 1

        if status != 200:
            return self._response(status, {"error": {"code": status, "message": "The fake refused the request"}})
        signature = self.managed_key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
        return self._response(
            200, {"keyId": "fake-google-managed-key", "signedBlob": base64.b64encode(signature).decode()}
        )

    @staticmethod
    def _response(status, body):
        response = requests.Response()
        response.status_code = status
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(body).encode()
        return response

    def _send(self, adapter, request, **kwargs):  # pylint: disable=unused-argument
        self.other_requests.append(f"{request.method} {request.url}")
        raise AssertionError(f"Unexpected HTTP request during a signing test: {request.method} {request.url}")


def cloud_run_credentials():
    """Build the keyless credentials that Application Default Credentials yield on Cloud Run

    As on Cloud Run, the email is "default" until the first refresh asks the metadata server
    which service account is attached. The universe domain is given so that constructing a
    storage client does not ask the metadata server for it.
    """
    return google.auth.compute_engine.Credentials(universe_domain="googleapis.com")


def user_credentials():
    """Build the credentials of a person logged in with `gcloud auth application-default login`"""
    return google.oauth2.credentials.Credentials(token="user-access-token")


def make_client(credentials):
    """Build a real storage client around the given credentials, as GoogleCloudStorage does"""
    return storage.Client(project="example-project", credentials=credentials)


def make_blob(credentials, name="path/to/file.txt"):
    """Build a blob (without any request to Cloud Storage) on a client using the given credentials"""
    return make_client(credentials).bucket(BUCKET_NAME).blob(name)


def make_store(credentials, **options):
    """Build a GoogleCloudStorage store with the given credentials and options, instead of the environment's"""
    return GoogleCloudStorage(store_key="default", project_id="example-project", credentials=credentials, **options)


def storages_setting(**default_options):
    """Build a STORAGES setting whose default store has exactly the given options, plus a bucket name"""
    return {
        "default": {
            "BACKEND": "django_gcp.storage.GoogleCloudMediaStorage",
            "OPTIONS": {"bucket_name": BUCKET_NAME, **default_options},
        },
        "staticfiles": {
            "BACKEND": "django_gcp.storage.GoogleCloudStaticStorage",
            "OPTIONS": {"bucket_name": "example-static-assets"},
        },
    }


def paths_of(urls):
    """Reduce a list of URLs (or None) to their paths (or None)"""
    return [None if url is None else urlsplit(url).path for url in urls]


class SigningTestMixin:
    """Run every test against FakeGoogle and against settings which name no signing mode

    The STORAGES setting in tests/server/settings.py selects the signing mode from the
    environment. It is replaced here so that each test states the mode it exercises.
    """

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(STORAGES=storages_setting()))
        self.google = self.enterContext(FakeGoogle())
        self.addCleanup(self.assert_no_requests_except_signing)

    def assert_no_requests_except_signing(self):
        """Assert that the test made no HTTP request other than to the fake signBlob API"""
        self.assertEqual(self.google.other_requests, [])

    def assert_no_requests(self):
        """Assert that neither a token refresh nor any HTTP request was made"""
        self.assertEqual(self.google.refresh_count, 0)
        self.assertEqual(self.google.sign_count, 0)
        self.assertEqual(self.google.other_requests, [])

    def assert_signed_by(self, url, public_key, method="GET", headers=None):
        """Assert that Cloud Storage would accept the URL as signed by the holder of the given key"""
        try:
            verify_signed_url(url, public_key, method=method, headers=headers)
        except InvalidSignature:
            self.fail(f"The signature of the URL does not verify against the expected key: {url}")

    def assert_signed_by_google(self, url, **kwargs):
        """Assert that the URL carries the signature made by the fake signBlob API"""
        self.assert_signed_by(url, self.google.public_key, **kwargs)

    def assert_not_signed_by(self, url, public_key):
        """Assert that the URL was signed with some key other than the given one"""
        with self.assertRaises(InvalidSignature):
            verify_signed_url(url, public_key)

    def use_field_store(self, credentials, **options):
        """Give the example model's BlobField a store with the given credentials for the rest of the test

        The field's own store uses the credentials of the environment and a real bucket. The
        replacement is a real GoogleCloudStorage built around fake credentials, so every code
        path under test is the production one while no real service can be reached.
        """
        store = make_store(credentials, **options)
        self.enterContext(mock.patch.object(ExampleBlankBlobFieldModel._meta.get_field("blob"), "storage", store))
        return store


class IAMSigningCredentialsTests(SigningTestMixin, SimpleTestCase):
    """The credentials object which google-cloud-storage is handed in keyless mode"""

    def test_sign_bytes_asks_sign_blob_to_sign_the_message_as_the_service_account(self):
        """The whole point of keyless mode is that Google signs on behalf of the service account.

        The request must therefore be addressed to the service account that the credentials
        identify, must be authorised by the credentials' own access token, and must carry
        exactly the message to be signed; the bytes returned must be exactly the signature
        that the API produced. A mistake in any of these yields URLs that Cloud Storage
        rejects only when a user finally opens one.
        """
        credentials, _ = make_service_account_credentials()
        message = b"a message to be signed"

        signature = signing.IAMSigningCredentials(credentials).sign_bytes(message)

        (request,) = self.google.sign_requests
        self.assertEqual(request.url, SIGN_BLOB_URL)
        self.assertEqual(request.payload, message)
        self.assertEqual(request.status, 200)
        self.assertIsInstance(signature, bytes)
        self.google.verify_signature(signature, message)

    def test_construction_makes_no_request(self):
        """A store builds its signer when its client is created, which happens in processes
        that never sign a URL (migrations, collectstatic, workers). Those processes must not
        pay for, or fail on, a token refresh they do not need.
        """
        signing.IAMSigningCredentials(cloud_run_credentials())
        signing.URLSigner(make_client(cloud_run_credentials()))
        make_store(cloud_run_credentials(), bucket_name=BUCKET_NAME).bucket  # pylint: disable=expression-not-assigned

        self.assert_no_requests()

    def test_signer_email_is_resolved_from_the_metadata_server(self):
        """On Cloud Run the credentials name their service account only as "default" until
        a refresh asks the metadata server. The signBlob URL and the signed URL both need the
        real email, so it must be read after refreshing, not before.
        """
        credentials = cloud_run_credentials()
        self.assertEqual(credentials.service_account_email, "default")

        self.assertEqual(signing.IAMSigningCredentials(credentials).signer_email, SERVICE_ACCOUNT_EMAIL)
        self.assertEqual(self.google.refresh_count, 1)

    def test_credentials_which_identify_no_service_account_are_refused(self):
        """A developer logged in with their own Google account has no service account for
        Google to sign as, and if the metadata server never yields an email the credentials
        still call their service account "default". Either must fail with an instruction to
        impersonate a service account, before any request to signBlob, instead of failing
        obscurely inside the signing library or as a confusing 404.
        """
        self.google.metadata_email = None

        for name, credentials in (("user", user_credentials()), ("unresolved default", cloud_run_credentials())):
            with self.subTest(credentials=name):
                with self.assertRaises(SigningError) as context:
                    signing.IAMSigningCredentials(credentials).sign_bytes(b"message")

                self.assertIn("--impersonate-service-account", str(context.exception))
                self.assertEqual(self.google.sign_count, 0)

    def test_token_carries_iam_scopes_instead_of_storage_scopes(self):
        """A storage client narrows its credentials to the devstorage scopes, and the signBlob
        API rejects a token with only those scopes. Signing must therefore use credentials
        derived with the IAM signing scopes, and must leave the client's own credentials as
        they were so that storage operations are unaffected.
        """
        client_credentials = make_client(cloud_run_credentials())._credentials
        client_scopes = set(client_credentials.scopes)
        self.assertNotIn(CLOUD_PLATFORM_SCOPE, client_scopes)

        signing.IAMSigningCredentials(client_credentials).sign_bytes(b"message")

        self.assertEqual(signing.IAM_SIGNING_SCOPES, (CLOUD_PLATFORM_SCOPE,))
        (request,) = self.google.sign_requests
        self.assertEqual(request.status, 200)
        self.assertEqual(self.google.scopes_of(request.token), {CLOUD_PLATFORM_SCOPE})
        # The client's credentials were neither refreshed nor rescoped
        self.assertIsNone(client_credentials.token)
        self.assertEqual(set(client_credentials.scopes), client_scopes)

    def test_expired_token_is_refreshed_once(self):
        """A long-running server outlives its first token. Signing after expiry must fetch
        one new token (not fail with a stale one, and not fetch a token per signature).
        """
        signing_credentials = signing.IAMSigningCredentials(cloud_run_credentials())
        signing_credentials.sign_bytes(b"before expiry")
        self.google.expire_tokens()
        signing_credentials.sign_bytes(b"after expiry")
        signing_credentials.sign_bytes(b"after expiry again")

        self.assertEqual(self.google.refresh_count, 2)
        first, second, third = self.google.sign_requests
        self.assertNotEqual(first.token, second.token)
        self.assertEqual(second.token, third.token)

    def test_concurrent_signatures_share_one_refresh(self):
        """Batches are signed from a pool of threads which all find the token missing at the
        same moment. Without a lock each thread would refresh, multiplying requests to the
        metadata server by the size of the pool.
        """
        self.google.refresh_duration = 0.05
        signing_credentials = signing.IAMSigningCredentials(cloud_run_credentials())
        messages = [f"message {index}".encode() for index in range(8)]

        with ThreadPoolExecutor(max_workers=8) as executor:
            signatures = list(executor.map(signing_credentials.sign_bytes, messages))

        self.assertEqual(self.google.refresh_count, 1)
        for message, signature in zip(messages, signatures):
            self.google.verify_signature(signature, message)

    def test_all_signatures_use_one_http_session(self):
        """Reusing one session keeps the connection to the API alive, which the benchmark in
        the issue showed to more than halve the time per signature. A session per signature
        would silently forfeit that.
        """
        credentials, _ = make_service_account_credentials()
        signing_credentials = signing.IAMSigningCredentials(credentials)
        for index in range(3):
            signing_credentials.sign_bytes(f"message {index}".encode())

        first, second, third = (request.session for request in self.google.sign_requests)
        self.assertIs(first, second)
        self.assertIs(second, third)

    def test_permission_denied_explains_how_to_fix_it(self):
        """A 403 is what every user meets on first deployment, because a service account
        cannot sign as itself until it is granted the Token Creator role on itself. The error
        must name that role and the option which selects the alternative mode, otherwise
        the user is left with an opaque HTTP status.
        """
        credentials, _ = make_service_account_credentials()
        self.google.always_fail_with = 403

        with self.assertRaises(SigningError) as context:
            signing.IAMSigningCredentials(credentials).sign_bytes(b"message")

        message = str(context.exception)
        self.assertIn("403", message)
        self.assertIn("roles/iam.serviceAccountTokenCreator", message)
        self.assertIn("dangerous_sign_with_private_key", message)
        # A refusal is not transient, so it is not retried
        self.assertEqual(self.google.sign_count, 1)

    def test_transient_failures_are_retried(self):
        """The signBlob API is rate limited and occasionally unavailable. One throttled
        or failed request must not break a page which needs a signed URL.
        """
        credentials, _ = make_service_account_credentials()

        for failures in ([429], [503], [500, 429]):
            with self.subTest(failures=failures):
                self.google.sign_requests.clear()
                self.google.fail_with = list(failures)

                signature = signing.IAMSigningCredentials(credentials).sign_bytes(b"message")

                self.assertEqual([request.status for request in self.google.sign_requests], [*failures, 200])
                self.google.verify_signature(signature, b"message")

    def test_persistent_failure_raises_after_three_attempts(self):
        """Retrying without limit would hang the request of the user waiting for the URL.
        After three attempts the failure must surface as a SigningError carrying the status.
        """
        credentials, _ = make_service_account_credentials()
        self.google.always_fail_with = 503

        with self.assertRaises(SigningError) as context:
            signing.IAMSigningCredentials(credentials).sign_bytes(b"message")

        self.assertEqual(self.google.sign_count, 3)
        self.assertIn("503", str(context.exception))


class URLSignerTests(SigningTestMixin, SimpleTestCase):
    """Signing of URLs in each of the two modes"""

    def test_keyless_mode_signs_with_one_sign_blob_request(self):
        """This is the Cloud Run case from the issue: credentials with no private key must
        still produce a URL that Cloud Storage accepts. The URL must name the service account
        which the metadata server reports and carry the signature which Google made for the
        URL's own string-to-sign, at a cost of one request.
        """
        blob = make_blob(cloud_run_credentials())

        url = signing.URLSigner(blob.client).generate_signed_url(blob, expiration=ONE_HOUR, version="v4")

        (request,) = self.google.sign_requests
        self.assertEqual(request.url, SIGN_BLOB_URL)
        self.assertEqual(request.status, 200)
        self.assertTrue(url.startswith(f"https://storage.googleapis.com/{BUCKET_NAME}/path/to/file.txt?"))
        self.assertEqual(signed_url_account(url), SERVICE_ACCOUNT_EMAIL)
        self.assertEqual(signed_url_query(url)["X-Goog-Expires"], "3600")
        self.assert_signed_by_google(url)

    def test_keyless_mode_ignores_a_private_key(self):
        """The modes are selected by the option alone, never by what the credentials happen
        to hold. If a key file silently switched a store to local signing, a deployment would
        behave differently from the development machine that tested it, and the option's
        "dangerous" opt-in would mean nothing.
        """
        credentials, key_file_public_key = make_service_account_credentials()
        blob = make_blob(credentials)

        url = signing.URLSigner(blob.client).generate_signed_url(blob, expiration=ONE_HOUR, version="v4")

        self.assertEqual(self.google.sign_count, 1)
        self.assert_signed_by_google(url)
        self.assert_not_signed_by(url, key_file_public_key)

    def test_permission_denied_does_not_fall_back_to_the_private_key(self):
        """A 403 from signBlob must surface as an error even when the credentials hold a key
        that could have signed. Falling back would mask the missing IAM grant on every machine
        with a key file, and the grant would then be discovered missing only in production.
        """
        credentials, _ = make_service_account_credentials()
        blob = make_blob(credentials)
        self.google.always_fail_with = 403

        with self.assertRaises(SigningError):
            signing.URLSigner(blob.client).generate_signed_url(blob, expiration=ONE_HOUR, version="v4")

    def test_private_key_mode_signs_locally(self):
        """Private key mode exists for those who accept holding a key in exchange for signing
        with no network dependency. It must make no request at all, and the URL must verify
        against the key held by the credentials.
        """
        credentials, public_key = make_service_account_credentials()
        blob = make_blob(credentials)

        url = signing.URLSigner(blob.client, sign_with_private_key=True).generate_signed_url(
            blob, expiration=ONE_HOUR, version="v4"
        )

        self.assert_no_requests()
        self.assertEqual(signed_url_account(url), SERVICE_ACCOUNT_EMAIL)
        self.assert_signed_by(url, public_key)

    def test_private_key_mode_refuses_credentials_without_a_key(self):
        """Selecting private key mode states that signing must not depend on the IAM API.
        With keyless credentials the only honest outcome is an error: falling back to
        signBlob would hide the misconfiguration until the IAM permission or quota is missing.
        """
        for name, credentials in (("compute engine", cloud_run_credentials()), ("user", user_credentials())):
            with self.subTest(credentials=name):
                blob = make_blob(credentials)
                signer = signing.URLSigner(blob.client, sign_with_private_key=True)

                with self.assertRaises(SigningError):
                    signer.generate_signed_url(blob, expiration=ONE_HOUR, version="v4")

                self.assert_no_requests()

    def test_credentials_given_by_the_caller_take_precedence(self):
        """``Blob.generate_signed_url`` accepts ``credentials`` to sign as another account, and
        keyword arguments are documented to pass through to it. Keyless mode supplies that
        argument itself, so it must yield to a caller who supplies their own.
        """
        other_email = "other@example-project.iam.gserviceaccount.com"
        other_credentials, other_public_key = make_service_account_credentials(email=other_email, key_name="other")
        blob = make_blob(cloud_run_credentials())

        url = signing.URLSigner(blob.client).generate_signed_url(
            blob, expiration=ONE_HOUR, version="v4", credentials=other_credentials
        )

        self.assertEqual(self.google.sign_count, 0)
        self.assertEqual(signed_url_account(url), other_email)
        self.assert_signed_by(url, other_public_key)

    def test_keyword_arguments_reach_the_signed_url(self):
        """Callers control the URL (method, headers, response disposition) through keyword
        arguments. Both modes must sign exactly what was asked for, because a URL signed for
        different parameters than the request carries is rejected by Cloud Storage.
        """
        credentials, key_file_public_key = make_service_account_credentials()
        headers = {"X-Goog-Content-Length-Range": "0,1024"}

        for sign_with_private_key in (False, True):
            with self.subTest(sign_with_private_key=sign_with_private_key):
                blob = make_blob(credentials)

                url = signing.URLSigner(blob.client, sign_with_private_key=sign_with_private_key).generate_signed_url(
                    blob,
                    expiration=ONE_HOUR,
                    version="v4",
                    method="PUT",
                    headers=dict(headers),
                    response_disposition="attachment",
                )

                self.assertEqual(signed_url_query(url)["response-content-disposition"], "attachment")
                public_key = key_file_public_key if sign_with_private_key else self.google.public_key
                self.assert_signed_by(url, public_key, method="PUT", headers=headers)


class ModuleFunctionTests(SigningTestMixin, SimpleTestCase):
    """The module-level functions, which find the signer from the blob's client"""

    def test_uses_the_mode_of_the_store_which_owns_the_client(self):
        """Helpers such as ``get_signed_upload_url`` receive only a bucket or blob, not a
        store. The settings attached to the client are how the store's signing mode reaches
        them; if they were ignored, a private key store would sign through IAM from helpers.
        """
        credentials, public_key = make_service_account_credentials()
        store = make_store(credentials, dangerous_sign_with_private_key=True)

        url = signing.generate_signed_url(store.bucket.blob("a.txt"), expiration=ONE_HOUR, version="v4")

        self.assert_no_requests()
        self.assert_signed_by(url, public_key)

    def test_defaults_to_keyless_for_a_client_without_a_signer(self):
        """Users pass buckets from their own ``storage.Client()`` to the helpers. Such a client
        has no store to consult, so it must get the safe default mode (keyless), even when
        its credentials hold a private key.
        """
        credentials, key_file_public_key = make_service_account_credentials()

        url = signing.generate_signed_url(make_blob(credentials), expiration=ONE_HOUR, version="v4")

        self.assertEqual(self.google.sign_count, 1)
        self.assert_signed_by_google(url)
        self.assert_not_signed_by(url, key_file_public_key)

    def test_signer_created_for_a_client_is_kept_for_later_calls(self):
        """The token and the HTTP session live on the signer. Creating a signer per call for
        a plain client would refresh the token and open a connection for every single URL.
        """
        bucket = make_client(cloud_run_credentials()).bucket(BUCKET_NAME)

        signing.generate_signed_url(bucket.blob("a.txt"), expiration=ONE_HOUR, version="v4")
        signing.generate_signed_url(bucket.blob("b.txt"), expiration=ONE_HOUR, version="v4")

        self.assertEqual(self.google.sign_count, 2)
        self.assertEqual(self.google.refresh_count, 1)
        self.assertEqual(len({id(request.session) for request in self.google.sign_requests}), 1)


class GoogleCloudStorageSigningTests(SigningTestMixin, SimpleTestCase):
    """The store's ``url`` method in each mode"""

    def test_store_is_keyless_unless_the_option_says_otherwise(self):
        """Keyless is the default so that a store works on Cloud Run with no configuration
        and no key. A store whose options do not mention signing must sign through IAM even
        when its credentials hold a key.
        """
        credentials, key_file_public_key = make_service_account_credentials()
        store = make_store(credentials)

        self.assertIs(store.settings.dangerous_sign_with_private_key, False)
        url = store.url("path/to/file.txt")

        self.assertEqual(self.google.sign_count, 1)
        self.assertTrue(url.startswith(f"https://storage.googleapis.com/{BUCKET_NAME}/path/to/file.txt?"))
        self.assertEqual(signed_url_query(url)["X-Goog-Expires"], "86400")
        self.assert_signed_by_google(url)
        self.assert_not_signed_by(url, key_file_public_key)

    def test_store_option_selects_private_key_mode(self):
        """``STORAGES[alias]["OPTIONS"]`` is where users configure a store, and a store built
        in code takes the same options as keyword arguments. From either place the option
        must reach every signature the store makes. An option that is accepted but ignored
        would leave the user in keyless mode while believing otherwise.
        """
        credentials, public_key = make_service_account_credentials()
        from_settings = override_settings(STORAGES=storages_setting(dangerous_sign_with_private_key=True))

        for source in ("settings", "keyword argument"):
            with self.subTest(option_from=source):
                if source == "settings":
                    with from_settings:
                        store = make_store(credentials)
                        signed = [store.url("a.txt"), store.url("b.txt")]
                else:
                    store = make_store(credentials, dangerous_sign_with_private_key=True)
                    signed = [store.url("a.txt"), store.url("b.txt")]

                self.assert_no_requests()
                self.assertEqual(paths_of(signed), [f"/{BUCKET_NAME}/{name}" for name in ("a.txt", "b.txt")])
                for url in signed:
                    self.assert_signed_by(url, public_key)

    def test_store_in_private_key_mode_refuses_keyless_credentials(self):
        """The no-fallback rule must hold through the store as well as through the signer,
        because the store is where users actually meet it.
        """
        store = make_store(cloud_run_credentials(), dangerous_sign_with_private_key=True)

        with self.assertRaises(SigningError):
            store.url("path/to/file.txt")

        self.assert_no_requests()

    def test_change_of_the_option_takes_effect_on_an_existing_store(self):
        """A store, its client and its bucket are created once and live as long as the
        process, while Django settings can change beneath them (``override_settings`` in a
        test suite is the common case). The mode must be read when a URL is signed: a store
        which kept the mode it was created with would go on signing in the mode which the
        settings no longer name, which is exactly the ambiguity the option exists to remove.
        """
        credentials, public_key = make_service_account_credentials()
        store = make_store(credentials)
        bucket = store.bucket

        keyless = [
            store.url("a.txt"),
            get_signed_upload_url(bucket, "_tmp/a", content_type="application/octet-stream", version="v4"),
        ]
        self.assertEqual(self.google.sign_count, 2)

        with override_settings(STORAGES=storages_setting(dangerous_sign_with_private_key=True)):
            with_key = [
                store.url("b.txt"),
                get_signed_upload_url(bucket, "_tmp/b", content_type="application/octet-stream", version="v4"),
            ]
            self.assertEqual(self.google.sign_count, 2)

        keyless_again = store.url("c.txt")
        self.assertEqual(self.google.sign_count, 3)

        self.assert_signed_by_google(keyless[0])
        self.assert_signed_by_google(keyless[1], method="PUT", headers=UPLOAD_HEADERS)
        self.assert_signed_by(with_key[0], public_key)
        self.assert_signed_by(with_key[1], public_key, method="PUT", headers=UPLOAD_HEADERS)
        self.assert_signed_by_google(keyless_again)

    def test_url_can_be_called_from_a_pool_of_threads(self):
        """The documentation tells users who must sign a page of URLs to call ``url`` from a
        pool of threads, because requests in flight together cost about 2 ms each instead of
        about 10 ms. That advice holds only if one store can sign from several threads at
        once: each URL must be the URL of its own name, the requests must overlap, and the
        threads must share one access token and one HTTP session instead of each making its own.
        """
        store = make_store(cloud_run_credentials())
        names = [f"file-{index}.txt" for index in range(12)]
        self.google.sign_duration = 0.05

        with ThreadPoolExecutor(max_workers=4) as executor:
            urls = list(executor.map(store.url, names))

        self.assertEqual(paths_of(urls), [f"/{BUCKET_NAME}/{name}" for name in names])
        for url in urls:
            self.assert_signed_by_google(url)
        self.assertEqual(self.google.sign_count, 12)
        self.assertGreater(self.google.peak_concurrent_sign_requests, 1)
        self.assertLessEqual(self.google.peak_concurrent_sign_requests, 4)
        self.assertEqual(len({id(request.session) for request in self.google.sign_requests}), 1)

    def test_option_reaches_a_client_which_the_store_did_not_create(self):
        """Users give a store their own client, by assigning it or by overriding ``client``
        in a subclass. The option of the store must govern signing all the same: if only
        clients made by the store carried it, such a store would sign through IAM while its
        settings say private key, which is the ambiguity the option exists to remove.
        """
        credentials, public_key = make_service_account_credentials()
        own_client = make_client(credentials)

        class StoreWithOwnClient(GoogleCloudStorage):
            @property
            def client(self):
                return own_client

        assigned = make_store(cloud_run_credentials(), dangerous_sign_with_private_key=True)
        assigned._client = make_client(credentials)  # pylint: disable=protected-access
        overridden = StoreWithOwnClient(store_key="default", dangerous_sign_with_private_key=True)

        for case, store in (("assigned", assigned), ("overridden", overridden)):
            with self.subTest(client=case):
                url = store.url("a.txt")

                self.assert_no_requests()
                self.assert_signed_by(url, public_key)

    def test_credentials_or_client_given_by_the_caller_sign_the_url(self):
        """``url`` passes its keyword arguments to ``Blob.generate_signed_url``, and code
        written against earlier versions passes ``credentials`` or ``client`` there to sign
        with a key other than the store's. That explicit choice must still be honoured in
        both modes: the mode decides how the store signs when the caller has not said.
        """
        credentials, public_key = make_service_account_credentials()
        cases = {"credentials": {"credentials": credentials}, "client": {"client": make_client(credentials)}}

        for sign_with_private_key in (False, True):
            for case, kwargs in cases.items():
                with self.subTest(sign_with_private_key=sign_with_private_key, given=case):
                    store = make_store(cloud_run_credentials(), dangerous_sign_with_private_key=sign_with_private_key)

                    url = store.url("a.txt", **kwargs)

                    self.assert_no_requests()
                    self.assert_signed_by(url, public_key)

    def test_store_with_a_mocked_bucket_returns_the_stubbed_url(self):
        """Test suites of projects which use django-gcp replace the bucket of a store with a
        mock and stub ``generate_signed_url``. A mock answers every attribute with another
        mock, which must not be mistaken for store settings or for a signer: the stubbed
        URL must come back, in either mode, without any request.
        """
        for sign_with_private_key in (False, True):
            with self.subTest(sign_with_private_key=sign_with_private_key):
                store = make_store(cloud_run_credentials(), dangerous_sign_with_private_key=sign_with_private_key)
                store._bucket = mock.MagicMock()  # pylint: disable=protected-access
                store._bucket.blob.return_value.generate_signed_url.return_value = "http://signed"

                self.assertEqual(store.url("a.txt"), "http://signed")
                self.assertEqual(get_signed_upload_url(store.bucket, "_tmp/a"), "http://signed")
                self.assert_no_requests()

    def test_public_stores_make_no_signing_request(self):
        """A public store (static files, typically) serves plain URLs on every page render.
        It must never touch IAM: doing so would add latency to every static URL and would
        break stores whose service account lacks the signing permission it never needed.
        """
        public = f"https://storage.googleapis.com/{BUCKET_NAME}"
        cases = {
            "public ACL": ({"default_acl": "publicRead"}, public),
            "querystring auth disabled": ({"querystring_auth": False}, public),
            "public ACL with custom endpoint": (
                {"default_acl": "publicRead", "custom_endpoint": "https://cdn.example.com"},
                "https://cdn.example.com",
            ),
        }
        names = ["a.txt", "nested/b c.txt"]

        for case, (options, base_url) in cases.items():
            with self.subTest(case=case):
                store = make_store(cloud_run_credentials(), **options)

                self.assertEqual(
                    [store.url(name) for name in names], [f"{base_url}/a.txt", f"{base_url}/nested/b%20c.txt"]
                )
                self.assert_no_requests()


class SignedUploadUrlTests(SigningTestMixin, SimpleTestCase):
    """``get_signed_upload_url``, and the BlobField widget which hands its result to the browser"""

    model = ExampleBlankBlobFieldModel

    def test_upload_url_follows_the_mode_of_the_store(self):
        """Direct uploads are the main feature of BlobField, and they start with this signed
        URL. On Cloud Run it must be signed through IAM, and in a private key store it must
        be signed locally; either way it must be a PUT URL bound to the size limit header.
        """
        credentials, key_file_public_key = make_service_account_credentials()
        headers = {"X-Goog-Content-Length-Range": "0,1024", **UPLOAD_HEADERS}

        for sign_with_private_key in (False, True):
            with self.subTest(sign_with_private_key=sign_with_private_key):
                self.google.sign_requests.clear()
                self.google.refreshed.clear()
                store = make_store(credentials, dangerous_sign_with_private_key=sign_with_private_key)

                url = get_signed_upload_url(
                    store.bucket,
                    "_tmp/upload",
                    max_size_bytes=1024,
                    content_type="application/octet-stream",
                    version="v4",
                )

                self.assertEqual(urlsplit(url).path, f"/{BUCKET_NAME}/_tmp/upload")
                # The expiry is an instant one hour ahead, so the duration left when signing rounds to either value
                self.assertIn(signed_url_query(url)["X-Goog-Expires"], ("3599", "3600"))
                if sign_with_private_key:
                    self.assert_no_requests()
                    self.assert_signed_by(url, key_file_public_key, method="PUT", headers=headers)
                else:
                    self.assertEqual(self.google.sign_count, 1)
                    self.assert_signed_by_google(url, method="PUT", headers=headers)

    def test_form_field_is_built_without_signing(self):
        """Django builds the form fields of a ModelForm when the class is defined, which is
        when the module is imported. Signing there would make every process (migrations,
        workers, the server itself) call signBlob at start, and fail to start wherever
        signing fails. Neither the form field nor a form class may sign anything.
        """
        self.use_field_store(cloud_run_credentials())

        self.model._meta.get_field("blob").formfield()
        modelform_factory(self.model, fields=["blob"])

        self.assert_no_requests()

    def test_widget_signs_the_upload_url_when_it_is_read(self):
        """The widget must still give the browser a URL to upload to. Reading the attribute
        is what existing code and templates do, so that is when the URL is signed: a PUT URL
        to the ingress path which the widget also reports. Each read signs anew, so that a
        widget which outlives the hour for which a URL is valid never hands out a stale one.
        """
        self.use_field_store(cloud_run_credentials())
        widget = self.model._meta.get_field("blob").formfield().widget

        url = widget.signed_ingress_url

        self.assertEqual(self.google.sign_count, 1)
        self.assertTrue(widget.ingress_path.startswith("_tmp/"))
        self.assertEqual(urlsplit(url).path, f"/{BUCKET_NAME}/{widget.ingress_path}")
        self.assert_signed_by_google(url, method="PUT", headers=UPLOAD_HEADERS)

        self.assert_signed_by_google(widget.signed_ingress_url, method="PUT", headers=UPLOAD_HEADERS)
        self.assertEqual(self.google.sign_count, 2)

    def test_rendering_a_form_signs_a_fresh_upload_url(self):
        """A form class lives as long as the process, while an upload URL expires after an
        hour. The URL must therefore be signed each time the widget is rendered, and the
        rendered page must carry it; a URL signed once and kept would upload successfully in
        the first hour after a deployment and fail from then on.
        """
        self.use_field_store(cloud_run_credentials())
        form_class = modelform_factory(self.model, fields=["blob"])

        for render_number in (1, 2):
            rendered = form_class().as_p()

            self.assertEqual(self.google.sign_count, render_number)
            url = html.unescape(re.search(r'data-signed-ingress-url="([^"]*)"', rendered).group(1))
            self.assertTrue(urlsplit(url).path.startswith(f"/{BUCKET_NAME}/_tmp/"))
            self.assert_signed_by_google(url, method="PUT", headers=UPLOAD_HEADERS)

    def test_widget_returns_a_given_url_unchanged(self):
        """The widget is public, and code written before ``get_signed_ingress_url`` existed
        builds it with a URL it signed itself, or with none, or assigns the URL afterwards.
        That code must keep working: the value given is the value read and rendered.
        """
        given = "https://storage.example.com/upload?signature=abc"
        assigned = CloudObjectWidget()
        self.assertIsNone(assigned.signed_ingress_url)
        self.assertIsNone(assigned.get_context("blob", "null", {})["signed_ingress_url"])
        assigned.signed_ingress_url = given

        for widget in (CloudObjectWidget(signed_ingress_url=given), assigned):
            self.assertEqual(widget.signed_ingress_url, given)
            self.assertEqual(widget.get_context("blob", "null", {})["signed_ingress_url"], given)

        self.assert_no_requests()

    def test_widget_refuses_both_a_url_and_a_signing_callable(self):
        """A widget given both would have to pick one silently, and whichever it picked, the
        other would be ignored without the caller knowing. It must refuse instead.
        """
        with self.assertRaises(ValueError):
            CloudObjectWidget(signed_ingress_url="https://storage.example.com/upload", get_signed_ingress_url=str)

    def test_widget_calls_the_signing_callable_on_every_read(self):
        """The widget takes the callable which signs, not a URL, so that nothing is signed
        until the URL is needed and each read gets a URL with its full validity ahead of it.
        """
        urls = iter(
            ["https://storage.example.com/upload?signature=1", "https://storage.example.com/upload?signature=2"]
        )
        widget = CloudObjectWidget(get_signed_ingress_url=lambda: next(urls))

        self.assertEqual(widget.signed_ingress_url, "https://storage.example.com/upload?signature=1")
        self.assertEqual(
            widget.get_context("blob", "null", {})["signed_ingress_url"],
            "https://storage.example.com/upload?signature=2",
        )


class BlobUtilsSignedUrlTests(SigningTestMixin, SimpleTestCase):
    """``get_signed_url`` and ``get_signed_download_url`` for one model instance

    These helpers reload the blob from Cloud Storage before signing. That request is not
    part of signing, so ``Blob.reload`` is replaced for these tests.
    """

    model = ExampleBlankBlobFieldModel

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(storage.Blob, "reload", autospec=True))

    def test_get_signed_url_follows_the_mode_of_the_field_store(self):
        """Admin download links and API responses are built with this helper. It must sign
        through IAM for a keyless store and locally for a private key store, so that the one
        store option governs every signed URL an application produces.
        """
        credentials, key_file_public_key = make_service_account_credentials()
        instance = self.model(blob={"path": "category/report.pdf"})

        for sign_with_private_key in (False, True):
            with self.subTest(sign_with_private_key=sign_with_private_key):
                self.google.sign_requests.clear()
                self.google.refreshed.clear()
                self.use_field_store(credentials, dangerous_sign_with_private_key=sign_with_private_key)

                url = blob_utils.get_signed_url(
                    instance, "blob", expiration=datetime.timedelta(minutes=5), version="v4"
                )

                self.assertEqual(urlsplit(url).path, f"/{BUCKET_NAME}/category/report.pdf")
                self.assertEqual(signed_url_query(url)["X-Goog-Expires"], "300")
                if sign_with_private_key:
                    self.assert_no_requests()
                    self.assert_signed_by(url, key_file_public_key)
                else:
                    self.assertEqual(self.google.sign_count, 1)
                    self.assert_signed_by_google(url)

    def test_get_signed_download_url_is_signed_through_the_same_mode(self):
        """The download variant is the one used by the admin. It must reach the same signer,
        carrying its attachment disposition into the signed URL.
        """
        self.use_field_store(cloud_run_credentials())
        instance = self.model(blob={"path": "category/report.pdf"})

        url = blob_utils.get_signed_download_url(instance, "blob", version="v4")

        self.assertEqual(self.google.sign_count, 1)
        self.assertEqual(signed_url_query(url)["response-content-disposition"], "attachment; filename=report.pdf")
        self.assert_signed_by_google(url)


class DocumentedPoolSigningTests(SigningTestMixin, SimpleTestCase):
    """The pattern which the documentation gives for signing the URLs of many model instances

    ``Blob.reload`` is deliberately not replaced here: any request to Cloud Storage reaches
    the FakeGoogle guard and fails the test.
    """

    model = ExampleBlankBlobFieldModel

    def test_batches_of_instances_are_signed_lazily_and_in_order(self):
        """django-gcp provides no batch helper. The documentation instead shows a generator
        which signs one batch of rows at a time from a pool of threads, with
        ``get_blob(reload=False)`` and ``signing.generate_signed_url``. That pattern must do
        what the documentation says of it: pair each instance with the URL of its own blob
        (None for an empty field), make no request other than one signBlob call per blob,
        and consume the rows one batch at a time, never the whole queryset.
        """
        self.use_field_store(cloud_run_credentials())
        paths = ["a/one.txt", None, "b/two.txt", "c/three.txt", None, "d/four.txt", "e/five.txt"]
        consumed = []

        def rows():
            for path in paths:
                consumed.append(path)
                yield self.model(blob={"path": path} if path else None)

        def sign(instance):
            blob = blob_utils.get_blob(instance, "blob", reload=False)
            if blob is not None:
                return signing.generate_signed_url(blob, expiration=ONE_HOUR, version="v4")

        def iterate_with_signed_urls(instances, batch_size):
            with ThreadPoolExecutor(max_workers=16) as executor:
                for batch in batched(instances, batch_size):
                    yield from zip(batch, executor.map(sign, batch))

        pairs = iterate_with_signed_urls(rows(), batch_size=3)

        first_instance, first_url = next(pairs)
        self.assertEqual(consumed, paths[:3])
        self.assertEqual(blob_utils.get_path(first_instance, "blob"), "a/one.txt")
        self.assertEqual(urlsplit(first_url).path, f"/{BUCKET_NAME}/a/one.txt")

        remaining = list(pairs)
        signed_paths = [blob_utils.get_path(instance, "blob") for instance, _ in remaining]
        self.assertEqual(signed_paths, paths[1:])
        self.assertEqual(
            paths_of([url for _, url in remaining]),
            [None if path is None else f"/{BUCKET_NAME}/{path}" for path in paths[1:]],
        )
        for _, url in remaining:
            if url is not None:
                self.assert_signed_by_google(url)
        self.assertEqual(self.google.sign_count, 5)
        self.assertEqual(self.google.refresh_count, 1)
