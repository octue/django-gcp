# Disables for testing:
# pylint: disable=missing-docstring
# pylint: disable=protected-access
# pylint: disable=too-many-public-methods


import base64
import binascii
from contextlib import ExitStack, contextmanager
from functools import lru_cache, wraps
import hashlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.urls import reverse
from google.oauth2.service_account import Credentials

SERVICE_ACCOUNT_EMAIL = "signer@example-project.iam.gserviceaccount.com"


@lru_cache(maxsize=None)
def generate_private_key(name="service-account"):
    """Generate an RSA 2048 private key, once per name for the whole test run

    Generating a key takes a noticeable fraction of a second, so tests share keys by name.
    Use a different name wherever a test must tell two key holders apart.
    """
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_service_account_credentials(email=SERVICE_ACCOUNT_EMAIL, key_name="service-account"):
    """Build real service account key credentials around a private key generated for the tests

    The credentials are indistinguishable from those loaded from a downloaded key file,
    so they sign locally exactly as production credentials do, yet they belong to no real
    service account and can authenticate no request.

    Returns the credentials and the public key against which their signatures verify.
    """
    private_key = generate_private_key(key_name)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    credentials = Credentials.from_service_account_info(
        {
            "type": "service_account",
            "project_id": "example-project",
            "private_key_id": "0123456789abcdef",
            "private_key": pem,
            "client_email": email,
            "client_id": "123456789",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )
    return credentials, private_key.public_key()


def signed_url_query(url):
    """Return the query parameters of a signed URL as a dict of single values"""
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def signed_url_account(url):
    """Return the email of the service account in whose name a V4 signed URL was signed"""
    return signed_url_query(url)["X-Goog-Credential"].split("/", 1)[0]


def verify_v4_signed_url(url, public_key, method="GET", headers=None):
    """Verify the signature of a V4 signed URL as Cloud Storage does

    The string that Cloud Storage expects to have been signed is rebuilt from the URL, the
    HTTP method and the headers that the request must carry, then the signature in the URL
    is checked against it. Raises cryptography.exceptions.InvalidSignature if the URL was
    signed by the holder of any other key, or if any signed part of the URL was altered.

    :param str url: The signed URL
    :param public_key: The RSA public key of the expected signer
    :param str method: The HTTP method for which the URL was signed
    :param Union[dict, None] headers: The headers (other than host) for which the URL was signed
    """
    parts = urlsplit(url)
    canonical_query, _, signature = parts.query.rpartition("&X-Goog-Signature=")
    query = signed_url_query(url)

    signed_headers = {"host": parts.netloc, **{key.lower(): value for key, value in (headers or {}).items()}}
    signed_header_names = ";".join(sorted(signed_headers))
    if query["X-Goog-SignedHeaders"] != signed_header_names:
        raise AssertionError(
            f"URL was signed for headers '{query['X-Goog-SignedHeaders']}', expected '{signed_header_names}'"
        )

    canonical_request = "\n".join(
        [
            method,
            parts.path,
            canonical_query,
            "".join(f"{name}:{signed_headers[name]}\n" for name in sorted(signed_headers)),
            signed_header_names,
            "UNSIGNED-PAYLOAD",
        ]
    )
    string_to_sign = "\n".join(
        [
            query["X-Goog-Algorithm"],
            query["X-Goog-Date"],
            query["X-Goog-Credential"].split("/", 1)[1],
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    public_key.verify(binascii.unhexlify(signature), string_to_sign.encode(), padding.PKCS1v15(), hashes.SHA256())


def verify_v2_signed_url(url, public_key, method="GET", headers=None):
    """Verify the signature of a V2 signed URL as Cloud Storage does

    V2 is the version which google-cloud-storage signs when the caller names none, as
    ``BlobField`` does for its upload URL. The string to sign holds the method, the content
    type, the expiry, any ``x-goog-`` headers and the path. Raises
    cryptography.exceptions.InvalidSignature as ``verify_v4_signed_url`` does.

    :param str url: The signed URL
    :param public_key: The RSA public key of the expected signer
    :param str method: The HTTP method for which the URL was signed
    :param Union[dict, None] headers: The headers for which the URL was signed
    """
    query = signed_url_query(url)
    headers = {key.lower(): value for key, value in (headers or {}).items()}
    string_to_sign = "\n".join(
        [
            method,
            "",
            headers.get("content-type", ""),
            query["Expires"],
            *(f"{name}:{value}" for name, value in sorted(headers.items()) if name.startswith("x-goog-")),
            urlsplit(url).path,
        ]
    )
    public_key.verify(
        base64.b64decode(query["Signature"]), string_to_sign.encode(), padding.PKCS1v15(), hashes.SHA256()
    )


def verify_signed_url(url, public_key, method="GET", headers=None):
    """Verify the signature of a signed URL of either version, for tests of code which does not fix the version"""
    verify = verify_v4_signed_url if "X-Goog-Signature=" in url else verify_v2_signed_url
    verify(url, public_key, method=method, headers=headers)


def get_admin_add_view_url(cls):
    """Get a url for model class instance add view in the admin
    Provide a Model subclass.
    """
    obj = cls()
    return reverse(f"admin:{obj._meta.app_label}_{type(obj).__name__.lower()}_add")


def get_admin_change_view_url(obj):
    """Get a url for an object's change view in the admin"""
    return reverse(f"admin:{obj._meta.app_label}_{type(obj).__name__.lower()}_change", args=(obj.pk,))


@contextmanager
def authenticated_oidc_caller(email="invoker@example.iam.gserviceaccount.com"):
    """Simulate an authenticated OIDC caller for view tests

    Patches django_gcp.auth.oidc.verify_oidc_token to succeed with verified claims
    for the given service account email, so view tests can exercise behaviour behind
    authentication without any token plumbing. Yields the claims dictionary.
    """
    claims = {"email": email, "email_verified": True}
    with patch("django_gcp.auth.oidc.verify_oidc_token", return_value=(claims, None)):
        yield claims


class patch_auth:  # pylint: disable=invalid-name
    def __init__(self, project_id: str = "potato-dev", location: str = "moon-dark1", email: str = "chuck@norris.com"):
        # Realistic: actual class to be accepted by clients during validation
        # But fake: with as few attributes as possible, any API call using the credential should fail
        credentials = Credentials(
            service_account_email=email,
            signer=None,
            token_uri="",
            project_id=project_id,
        )
        managers = [
            patch("google.auth.default", return_value=(credentials, project_id)),
            patch("django_gcp.tasks.clients.base.GoogleCloudClient._set_location", return_value=location),
        ]
        self.stack = ExitStack()
        for mgr in managers:
            self.stack.enter_context(mgr)

    def __enter__(self):
        return self.stack.__enter__()

    def start(self):
        return self.__enter__()

    def __exit__(self, typ, val, traceback):
        return self.stack.__exit__(typ, val, traceback)

    def stop(self):
        self.__exit__(None, None, None)

    def __call__(self, func):
        @wraps(func)
        def wrapper(*args, **kw):
            with self:
                return func(*args, **kw)

        return wrapper
