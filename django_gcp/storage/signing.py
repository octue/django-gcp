"""Signing of Cloud Storage URLs, either by the IAM Credentials API (keyless) or with a private key

A store signs in one of two modes, selected by its ``dangerous_sign_with_private_key`` option
alone and never by what its credentials happen to hold:

- In keyless mode (the default) every signature is made by the ``signBlob`` method of the IAM
  Service Account Credentials API, so the credentials need no private key. This is the mode
  that works on Cloud Run and under Workload Identity Federation.
- In private key mode every signature is made locally with the private key of service account
  key credentials, without any request.

Neither mode falls back to the other: a failure to sign raises ``SigningError``.
"""

import base64
import threading
import time

from google.auth import credentials as google_auth_credentials
from google.auth.transport.requests import Request
from google.oauth2 import service_account
import requests
from requests.adapters import HTTPAdapter

from django_gcp.exceptions import SigningError

from .settings import StorageSettings

IAM_SIGNING_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)

SIGN_BLOB_URL = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{signer_email}:signBlob"

DEFAULT_MAX_CONNECTIONS = 16

SIGN_BLOB_ATTEMPTS = 3
SIGN_BLOB_BACKOFF_SECONDS = 0.2
SIGN_BLOB_TIMEOUT_SECONDS = 30

URL_SIGNER_ATTRIBUTE = "_django_gcp_url_signer"
STORE_SETTINGS_ATTRIBUTE = "_django_gcp_store_settings"


def _is_transient(status_code):
    """Return True if a signBlob response with the given HTTP status is worth retrying"""
    return status_code == 429 or status_code >= 500


class IAMSigningCredentials(google_auth_credentials.Signing):
    """Credentials which sign by asking the IAM Credentials API to sign as their service account

    An instance is accepted wherever google-cloud-storage accepts signing credentials (for
    example as the ``credentials`` argument of ``Blob.generate_signed_url``). The source
    credentials need no private key, and a private key which they do hold is not used.

    One access token and one HTTP session are held for the lifetime of the instance, so that
    consecutive signatures reuse both the token and the connection to the API. Instances are
    safe to use from several threads at once.

    Constructing an instance makes no request. The first signature refreshes the token.

    :param google.auth.credentials.Credentials source_credentials: The credentials of the service account to sign as. Where they can be scoped, a copy scoped to ``IAM_SIGNING_SCOPES`` is used and the source credentials are left untouched
    :param int max_connections: The number of connections to the API which are kept alive for reuse, which is the number of signatures that can usefully be requested concurrently
    """

    def __init__(self, source_credentials, max_connections=DEFAULT_MAX_CONNECTIONS):
        # A storage client narrows its credentials to the Cloud Storage scopes, which the signBlob method rejects
        if isinstance(source_credentials, google_auth_credentials.Scoped):
            self._credentials = source_credentials.with_scopes(IAM_SIGNING_SCOPES)
        else:
            self._credentials = source_credentials

        self._refresh_lock = threading.Lock()
        self._session = requests.Session()
        self._session.mount("https://", HTTPAdapter(pool_connections=1, pool_maxsize=max_connections))

    def _get_token(self):
        """Return a valid access token, refreshing the credentials only if they hold none or it has expired"""
        with self._refresh_lock:
            if not self._credentials.valid:
                self._credentials.refresh(Request())
            return self._credentials.token

    @property
    def signer_email(self):
        """The email address of the service account in whose name messages are signed

        Compute engine credentials (as used on Cloud Run) learn the email of their service
        account only when they are refreshed, so the credentials are refreshed first if they
        are not valid.

        :raises django_gcp.exceptions.SigningError: If the credentials identify no service account
        """
        self._get_token()
        email = getattr(self._credentials, "service_account_email", None)
        if not isinstance(email, str) or "@" not in email:
            raise SigningError(
                f"Cannot sign a URL because the credentials ({type(self._credentials).__name__}) do not identify a "
                "service account, and URLs are signed in the name of a service account. If these are your own user "
                "credentials, impersonate a service account by running `gcloud auth application-default login "
                "--impersonate-service-account=<service account email>`."
            )
        return email

    @property
    def signer(self):
        """The object which signs messages, which is this object itself"""
        return self

    def sign_bytes(self, message):
        """Sign a message as the service account, using the signBlob method of the IAM Credentials API

        A request which is throttled (HTTP 429), fails on the server (HTTP 5xx) or cannot be
        completed is attempted up to three times in total. Any other failure is not retried.

        :param bytes message: The message to sign
        :raises django_gcp.exceptions.SigningError: If the credentials identify no service account or the API does not sign the message
        :return bytes: The signature of the message
        """
        url = SIGN_BLOB_URL.format(signer_email=self.signer_email)
        body = {"payload": base64.b64encode(message).decode("ascii")}

        failure = None
        for attempt in range(SIGN_BLOB_ATTEMPTS):
            if attempt > 0:
                time.sleep(SIGN_BLOB_BACKOFF_SECONDS * 2 ** (attempt - 1))

            try:
                response = self._session.post(
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {self._get_token()}"},
                    timeout=SIGN_BLOB_TIMEOUT_SECONDS,
                )
            except (requests.ConnectionError, requests.Timeout) as error:
                failure = SigningError(
                    "Cannot sign a URL because the request to the IAM Service Account Credentials API could not be "
                    f"completed: {error}"
                )
                failure.__cause__ = error
                continue

            if response.status_code == 200:
                return base64.b64decode(response.json()["signedBlob"])

            failure = SigningError(self._describe_failure(url, response))
            if not _is_transient(response.status_code):
                break

        raise failure

    @staticmethod
    def _describe_failure(url, response):
        """Build the message of the error raised for a signBlob response which carries no signature"""
        message = (
            f"Cannot sign a URL because the IAM Service Account Credentials API answered HTTP {response.status_code} "
            f"to {url}. The response was: {response.text}"
        )
        if response.status_code == 403:
            message += (
                "\nThe service account must be allowed to sign as itself: grant it the role "
                "roles/iam.serviceAccountTokenCreator on itself. Alternatively, to sign with the private key of a "
                "service account key file instead of this API, set the dangerous_sign_with_private_key option of "
                "the store to True."
            )
        elif response.status_code == 404:
            message += (
                "\nThe IAM Service Account Credentials API (iamcredentials.googleapis.com) may be disabled in the "
                "project, or the service account may not exist."
            )
        return message


class URLSigner:
    """Signs URLs to the blobs of one storage client, in the mode chosen when it is constructed

    Constructing a signer makes no request.

    :param google.cloud.storage.Client client: The client whose credentials identify the service account to sign as
    :param bool sign_with_private_key: If False (the default), sign through the IAM Credentials API (keyless mode). If True, sign locally with the private key held by the client's credentials (private key mode)
    """

    def __init__(self, client, sign_with_private_key=False):
        self._source_credentials = client._credentials  # pylint: disable=protected-access
        self._sign_with_private_key = sign_with_private_key
        self._iam_credentials = None
        self._iam_credentials_lock = threading.Lock()

    @property
    def sign_with_private_key(self):
        """True if this signer signs with a private key, False if it signs through the IAM Credentials API"""
        return self._sign_with_private_key

    def _get_iam_credentials(self):
        """Return the keyless signing credentials of this signer, creating them on first use"""
        with self._iam_credentials_lock:
            if self._iam_credentials is None:
                self._iam_credentials = IAMSigningCredentials(
                    self._source_credentials, max_connections=DEFAULT_MAX_CONNECTIONS
                )
            return self._iam_credentials

    def _check_private_key_credentials(self):
        """Raise SigningError unless the client's credentials are service account key credentials"""
        if not isinstance(self._source_credentials, service_account.Credentials):
            raise SigningError(
                "Cannot sign a URL with a private key because the credentials "
                f"({type(self._source_credentials).__name__}) are not service account key credentials. The "
                "dangerous_sign_with_private_key option of the store is True, which requires the credentials of a "
                "service account key file. Set the option to False to sign through the IAM Service Account "
                "Credentials API instead, which needs no private key."
            )

    def generate_signed_url(self, blob, **kwargs):
        """Generate a signed URL to a blob

        :param google.cloud.storage.Blob blob: The blob, which must belong to the client of this signer
        :param kwargs: Passed to ``Blob.generate_signed_url``. Where ``credentials`` or ``client`` is given here, the caller has chosen what signs the URL: the keyword arguments are passed on as they are, in either mode
        :raises django_gcp.exceptions.SigningError: If the URL cannot be signed in the mode of this signer
        :return str: The signed URL
        """
        if kwargs.get("credentials") is None and kwargs.get("client") is None:
            if self._sign_with_private_key:
                self._check_private_key_credentials()
            else:
                kwargs["credentials"] = self._get_iam_credentials()

        # The signing code of google-cloud-storage adds entries to the headers it is given. A copy keeps the
        # caller's dictionary as it was, and keeps concurrent signatures from sharing one dictionary.
        if kwargs.get("headers") is not None:
            kwargs["headers"] = dict(kwargs["headers"])

        return blob.generate_signed_url(**kwargs)


def attach_store_settings(client, settings):
    """Attach the settings of a store to its storage client, so that URLs to its blobs are signed in the store's mode

    :param google.cloud.storage.Client client: The client of the store
    :param django_gcp.storage.settings.StorageSettings settings: The settings of the store
    """
    setattr(client, STORE_SETTINGS_ATTRIBUTE, settings)


def _get_url_signer(client):
    """Return the URL signer of a storage client, in the signing mode which applies when this is called

    The mode is read from the settings attached to the client by its django-gcp store, so a
    change to the ``dangerous_sign_with_private_key`` option takes effect at the next
    signature. A client which carries no store settings (a client which no store uses, or a
    stand-in for a client in a test) has none to consult, so it signs in the default
    (keyless) mode.

    The signer stays attached to the client for as long as its mode is the mode which
    applies, so that consecutive signatures reuse its access token and connections.
    """
    # The types are checked because a mock standing in for a client answers any attribute with another mock
    settings = getattr(client, STORE_SETTINGS_ATTRIBUTE, None)
    sign_with_private_key = isinstance(settings, StorageSettings) and bool(settings.dangerous_sign_with_private_key)

    signer = getattr(client, URL_SIGNER_ATTRIBUTE, None)
    if not isinstance(signer, URLSigner) or signer.sign_with_private_key != sign_with_private_key:
        signer = URLSigner(client, sign_with_private_key=sign_with_private_key)
        setattr(client, URL_SIGNER_ATTRIBUTE, signer)
    return signer


def generate_signed_url(blob, **kwargs):
    """Generate a signed URL to a blob, in the signing mode of the store which owns the blob's client

    A blob whose client was not created by a django-gcp store is signed in keyless mode.

    :param google.cloud.storage.Blob blob: The blob to sign a URL for
    :param kwargs: Passed to ``Blob.generate_signed_url``
    :raises django_gcp.exceptions.SigningError: If the URL cannot be signed
    :return str: The signed URL
    """
    return _get_url_signer(blob.client).generate_signed_url(blob, **kwargs)
