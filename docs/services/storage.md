# Storage

This module provides helpers for working with
[Google Cloud Storage](https://cloud.google.com/storage/) (GCS), including:

1. A Django `Storage` class allowing Django's `FileField` to use GCS as a storage backend.
   This incorporates the GCS-specific parts of
   [django-storages](https://django-storages.readthedocs.io/en/latest/).
2. A `BlobField` with an associated widget to facilitate direct uploads and provide more
   powerful ways of working with GCS features, including metadata and revisions.

![Direct upload widget](../images/direct-upload-widget.png)

_The widget provides a better user experience for blankable and overwriting options._

## Installation and authentication

First, follow the instructions to [install](../getting-started.md),
[authenticate](../authentication/index.md), and (if necessary)
[set your project](../getting-started.md#gcp_project_id).

## Create bucket(s)

This library does not create buckets for you: infrastructure operations should be kept
separate and dealt with using tools built for the purpose, like Terraform.

If you are setting up for the first time and do not want to get into
infrastructure-as-code, manually create two buckets in your project:

- One with **object-level** permissions for **media** files.
- One with **uniform, public** permissions for **static** files.

!!! tip

    Having two buckets like this makes it easier to configure which files are public and which
    are not. Plus, you can serve your static files much more efficiently —
    [publicly shared files are cached in Google's cloud CDN](https://cloud.google.com/appengine/docs/standard/go/serving-static-files#serving_files_from),
    so they are lightning quick for users to download, and egress costs you almost nothing.

!!! tip

    To make setup easy and consistent (and to remember which bucket is which!), we always use
    kebab-case bucket names in the form:

    ```
    <app>-<purpose>-<environment>-<media-or-static>
    ```

    The buckets for a staging environment in one of our apps look like this:

    ![Buckets configuration](../images/buckets.png)

## Set up media and static storage

The most common types of storage are for media and static files, using the storage backend.
We provide a custom storage class for each, plumbed in via Django's `STORAGES` setting.

In your `settings.py` file, do:

```python
STORAGES = {
    "default": {
        "BACKEND": "django_gcp.storage.GoogleCloudMediaStorage",
        "OPTIONS": {
            "bucket_name": "app-assets-environment-media",  # Or whatever name you chose
        },
    },
    "staticfiles": {
        "BACKEND": "django_gcp.storage.GoogleCloudStaticStorage",
        "OPTIONS": {
            "bucket_name": "app-assets-environment-static",  # Or whatever name you chose
        },
    },
}

# Point the urls to the store locations
#   You could customise the base URLs later with your own cdn, eg https://static.you.com
#   But that's only if you feel like being ultra fancy
MEDIA_URL = f"https://storage.googleapis.com/{STORAGES['default']['OPTIONS']['bucket_name']}/"
MEDIA_ROOT = "/media/"
STATIC_URL = f"https://storage.googleapis.com/{STORAGES['staticfiles']['OPTIONS']['bucket_name']}/"
STATIC_ROOT = "/static/"
```

!!! note

    The `"default"` alias is what Django reads for `FileField` storage, and `"staticfiles"` is
    what `manage.py collectstatic` reads for static uploads. These alias names are fixed by
    Django convention; extra stores can use any name you like.

### Collecting static files

With the `"staticfiles"` alias in place, Django's own command uploads your static files to
the static bucket:

```bash
python manage.py collectstatic
```

On each run, the command uploads the files that are new and the files whose source is more
recent than the object in the bucket. It leaves all other objects untouched, including
objects that correspond to static files which you have since removed from your project.

!!! warning

    `collectstatic --clear` does not fully clear a bucket. It deletes only the objects at the
    root of the bucket, and leaves every object beneath a directory in place, so static files
    that you have removed from your project remain in the bucket.

    This happens because the command descends into a directory only if the store reports
    that the directory exists, and Cloud Storage has no directories: given an object named
    `css/site.css`, no object named `css` exists. The store reports this faithfully, rather
    than imitating a filesystem.

    When the command leaves objects behind in this way, the store issues an
    `IncompleteClearWarning` (from `django_gcp.exceptions`) that gives the full path of each
    directory concerned.

To remove static files that are no longer collected, delete the objects from the bucket
directly, then collect again. For example, to delete one directory or every object:

```bash
gcloud storage rm --recursive gs://app-assets-environment-static/removed_app/
gcloud storage rm "gs://app-assets-environment-static/**"
```

If the store has a [`location`](#location), its static files lie beneath that path, so
include it in these commands: the second command would otherwise delete objects outside the
location too.

Deleting every object leaves a site without static files until the next collection
completes. A command that collects more quickly and clears at every depth is planned in
[issue 127](https://github.com/octue/django-gcp/issues/127).

## Default and extra stores

Any number of extra stores can be added, each corresponding to a different bucket in GCS. Just
add additional entries to the `STORAGES` dict — each top-level alias becomes a `store_key` you
can use on a `BlobField` or pass to `GoogleCloudStorage`:

```python
STORAGES = {
    "default": {
        "BACKEND": "django_gcp.storage.GoogleCloudMediaStorage",
        "OPTIONS": {"bucket_name": "app-assets-environment-media"},
    },
    "staticfiles": {
        "BACKEND": "django_gcp.storage.GoogleCloudStaticStorage",
        "OPTIONS": {"bucket_name": "app-assets-environment-static"},
    },
    "my-fun-store": {
        "BACKEND": "django_gcp.storage.GoogleCloudStorage",
        "OPTIONS": {"bucket_name": "all-the-fun-datafiles"},
    },
    "my-sad-store": {
        "BACKEND": "django_gcp.storage.GoogleCloudStorage",
        "OPTIONS": {"bucket_name": "all-the-sad-datafiles"},
    },
}
```

Then reference an extra store from a `BlobField` via its alias:

```python
blob = BlobField(store_key="my-fun-store", get_destination_path=...)
```

With the `STORAGES` setting in place, `default_storage` is your Google Cloud media storage:

```python
>>> from django.core.files.storage import default_storage
>>> print(default_storage.__class__)
<class 'django_gcp.storage.GoogleCloudMediaStorage'>
```

This way, if you define a new `FileField`, it will use that storage bucket:

```python
>>> from django.db import models
>>> class MyModel(models.Model):
...     my_file_field = models.FileField(upload_to="pdfs")
...     my_image_field = models.ImageField(upload_to="photos")
```

## BlobField storage

The benefit of a `BlobField` is that you can upload objects directly to the cloud. This allows
you to accept uploads of files larger than 32 MB while on request-size-limited services like
Cloud Run.

To enable this and other advanced features (like caching of metadata and blob version
tracking), `BlobField`s intentionally do not maintain the `FileField` API. Under the hood, a
`BlobField` is actually a `JSONField`, allowing properties other than just the blob name to be
stored in the database.

We will flesh out these instructions later (pull requests accepted!), but in the meantime, see
the [example implementation](https://github.com/octue/django-gcp/blob/main/tests/server/example/models.py).
You will need to:

1. Add a `django_gcp.storage.fields.BlobField` field to a model.
2. Define a `get_destination_path` callback to generate the eventual name of the blob in the
   store.

!!! tip

    On upload, blobs are always ingressed to a temporary location, then moved to their eventual
    destination on save of the model. Two steps (ingress then rename) may seem unnecessary, but
    this allows the eventual destination to use the other model fields. It also avoids problems
    where you require deterministic object names: where object versioning or retention is
    enabled on your bucket, an unrelated failure in the model `save()` process would otherwise
    prevent future uploads to the same pathname.

To accept direct uploads of files that no model registers, see
[Direct uploads without a BlobField](#direct-uploads-without-a-blobfield).

!!! warning

    Migrating from an existing `FileField` to a `BlobField` is possible but a bit tricky. We
    provide an example of how to do that migration in the
    [example server model](https://github.com/octue/django-gcp/blob/main/tests/server/example/models.py)
    (see the instructions in the model and the corresponding migration files).

### Getting BlobField files on the server

Because a `BlobField` uploads directly to the cloud, its file never passes through your
server. When you do need the contents server-side — most commonly to validate an uploaded
file before saving the model — use the `blob_to_temporary_file` context manager, which
downloads the blob to a temporary file (preserving the file extension) and removes that
file on exit:

```python
from django_gcp.storage.blob_utils import blob_to_temporary_file

with blob_to_temporary_file(instance, "my_blob_field") as f:
    if f is not None:  # None when the field is blank
        validate_contents(f)
```

Before the model instance is saved, the field value refers to the temporary ingress
location, and the contents are downloaded from there; after save, they are downloaded from
the blob's destination path. To work with the blob object itself rather than a local copy
(for example to stream it, inspect its metadata, or generate signed URLs), use the other
helpers in `django_gcp.storage.blob_utils`: `get_blob`, `get_blob_name`, `get_path`,
`get_signed_url`, `get_signed_download_url` and `get_console_url`. All of these are also
available as methods on models via `django_gcp.storage.blob_utils.BlobFieldMixin`. To sign
URLs for many instances, see [Signing many URLs](#signing-many-urls).

!!! warning

    Downloading blob contents on the server reintroduces the memory, disk and time costs
    that direct-to-cloud upload avoids. Keep server-side processing to small files, or
    dispatch processing of large files to a [task](tasks/index.md).

## Direct uploads without a BlobField

A `BlobField` is the recommended way to accept direct uploads, because it records each blob
in the database and moves it out of the ingress location on save. Some clients cannot use
it: for example, a separate service that uploads files which no model in your project
registers. For these cases, write a view in your own project that returns a signed upload
URL, using the same `get_signed_upload_url` operation that `BlobField` uses.

The URL is signed in the store's [signing mode](#signing-urls), so under the default mode the
view makes one request to the IAM `signBlob` API for each URL it returns.

This library deliberately provides no such endpoint. The decision of who may upload, to
which location and within what limits belongs to your project, which already has an
authentication and permissions system to express it.

```python
import datetime
import uuid

from django.contrib.auth.decorators import login_required
from django.core.files.storage import storages
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from django_gcp.storage.operations import get_signed_upload_url

MAX_SIZE_BYTES = 50 * 1024 * 1024
CONTENT_TYPE = "application/octet-stream"


@login_required
@require_POST
def get_direct_upload_url(request):
    """Respond with a signed URL allowing the authenticated user to upload one object"""
    blob_name = f"direct-uploads/{request.user.pk}/{uuid.uuid4()}"

    url = get_signed_upload_url(
        storages["default"].bucket,
        blob_name,
        timedelta=datetime.timedelta(minutes=5),
        max_size_bytes=MAX_SIZE_BYTES,
        content_type=CONTENT_TYPE,
        headers={"x-goog-if-generation-match": "0"},
    )

    return JsonResponse(
        {
            "url": url,
            "path": blob_name,
            "headers": {
                "Content-Type": CONTENT_TYPE,
                "X-Goog-Content-Length-Range": f"0,{MAX_SIZE_BYTES}",
                "x-goog-if-generation-match": "0",
            },
        }
    )
```

The client uploads the file with a `PUT` request to `url`, sending exactly the returned
`headers`. All three headers are part of the signature, so Cloud Storage rejects a request
that omits or alters any of them.

Each choice in this view closes a specific weakness, so keep all of them when adapting it:

- **The view authenticates the caller.** Replace `login_required` with whatever
  authentication and permission checks your project applies to the uploading client. An
  unauthenticated signing endpoint allows anyone to write to your bucket.
- **The server chooses the object name.** A name supplied by the client can contain path
  separators, `..` segments or control characters, which endanger any consumer that maps
  object names onto a filesystem. If you need the original filename, accept it as a separate
  value, validate it, and store it in your database.
- **The content type is fixed.** A client that chooses the content type can upload HTML or
  SVG, which executes scripts in the browser of anyone to whom the object is later served.
  If you need other content types, select from an allow-list on the server.
- **The size is limited.** Without `max_size_bytes`, a caller can fill your bucket at your
  expense.
- **The object can be written only once.** The `x-goog-if-generation-match: 0` header makes
  Cloud Storage refuse the upload if the object already exists. Without it, the client can
  replace the object, after you have validated it, at any time until the URL expires.
- **The URL expires quickly.** The client should request the URL immediately before
  uploading, so a few minutes suffice.

Uploads made in this way are not tracked by the database, and
[`cleanup_tmp_files`](#cleaning-up-temporary-uploads) does not remove them. Record the
returned `path` when the client reports a successful upload, and set an
[object lifecycle rule](https://cloud.google.com/storage/docs/lifecycle) on the prefix if
abandoned uploads must be deleted.

If a browser on another origin calls the view or uploads to the bucket, you must also
configure [cross-origin resource sharing](https://cloud.google.com/storage/docs/cross-origin)
on the bucket, and cross-origin access to the view itself.

## FileField storage

The storage classes work as a standard drop-in storage backend. Standard file access options
are available and work as expected:

```python
>>> default_storage.exists("storage_test")
False
>>> file = default_storage.open("storage_test", "w")
>>> file.write("storage contents")
>>> file.close()

>>> default_storage.exists("storage_test")
True
>>> file = default_storage.open("storage_test", "r")
>>> file.read()
'storage contents'
>>> file.close()

>>> default_storage.delete("storage_test")
>>> default_storage.exists("storage_test")
False
```

The same applies to models. An object without a file has limited functionality:

```python
>>> obj1 = MyModel()
>>> obj1.my_file_field
<FieldFile: None>
>>> obj1.my_file_field.size
Traceback (most recent call last):
...
ValueError: The 'my_file_field' attribute has no file associated with it.
```

Saving a file enables full functionality:

```python
>>> obj1.my_file_field.save("django_test.txt", ContentFile("content"))
>>> obj1.my_file_field
<FieldFile: tests/django_test.txt>
>>> obj1.my_file_field.size
7
>>> obj1.my_file_field.read()
'content'
```

Files can be read a little at a time, if necessary:

```python
>>> obj1.my_file_field.open()
>>> obj1.my_file_field.read(3)
'con'
>>> obj1.my_file_field.read()
'tent'
>>> "-".join(obj1.my_file_field.chunks(chunk_size=2))
'co-nt-en-t'
```

Saving another file with the same name appends extra characters (see the `file_overwrite`
option below):

```python
>>> obj2 = MyModel()
>>> obj2.my_file_field.save("django_test.txt", ContentFile("more content"))
>>> obj2.my_file_field
<FieldFile: tests/django_test_.txt>
>>> obj2.my_file_field.size
12
```

### Controlling generated URLs

Keyword arguments passed to `url()` are forwarded to the underlying
[`Blob.generate_signed_url`](https://cloud.google.com/python/docs/reference/storage/latest/google.cloud.storage.blob.Blob#google_cloud_storage_blob_Blob_generate_signed_url)
call, giving control over the signed URL. For example, pass
`response_disposition="attachment"` to make the browser download the file instead of
displaying it inline:

```python
>>> default_storage.url("storage_test", response_disposition="attachment")
'https://storage.googleapis.com/test-media/storage_test?...&response-content-disposition=attachment'
```

The store settings supply defaults for `expiration`, `version` and (where a custom endpoint
is configured) `bucket_bound_hostname`; passing any of those keywords explicitly overrides
the store default for that call. These keyword arguments only apply to signed URLs; they
are ignored for stores that return public (unsigned) URLs (see the `default_acl` and
`querystring_auth` options below).

For models using a `BlobField`, the helper functions in `django_gcp.storage.blob_utils`
(for example `get_signed_download_url`) provide the same capability from a model instance.

How a URL is signed, and what each signature costs, is described in
[Signing URLs](#signing-urls).

## Signing URLs

A signed URL grants temporary access to a private object. `django-gcp` signs a URL whenever a
store returns one for a private object: from `url()` on a storage, from
`get_signed_url` and `get_signed_download_url` on a `BlobField`, and from
`get_signed_upload_url` (which the `BlobField` widget uses for direct uploads). Stores that
return public URLs (see [`default_acl`](#default_acl) and
[`querystring_auth`](#querystring_auth)) never sign.

A URL is signed at the moment it is requested, never when the server starts: the upload URL
of a `BlobField` widget, for example, is signed each time the widget is rendered. A store that
cannot sign therefore raises its error when the first URL is requested, not at start-up.

Each store signs in exactly one of two modes, selected by the
[`dangerous_sign_with_private_key`](#dangerous_sign_with_private_key) option. A store never
falls back from one mode to the other: if the selected mode cannot sign, a
`django_gcp.exceptions.SigningError` is raised.

### Keyless signing (default)

By default, every signature is made by the
[IAM `signBlob` API](https://cloud.google.com/iam/docs/reference/credentials/rest/v1/projects.serviceAccounts/signBlob),
using the access token of the credentials the server is
[authenticated](../authentication/server.md) with. No private key is needed, so this mode
works with Application Default Credentials on Cloud Run, GKE and Compute Engine, with Workload
Identity Federation (for example in GitHub Actions), and with service account impersonation
on a developer's machine. If the credentials do hold a private key, the key is not used.

Keyless signing has two requirements:

- The credentials must identify a service account. Credentials for a human user (from
  `gcloud auth application-default login` without impersonation) cannot sign.
- The service account must be allowed to sign as itself: grant it the
  `roles/iam.serviceAccountTokenCreator` role **on itself**, and enable the IAM Service
  Account Credentials API (`iamcredentials.googleapis.com`) in the project. In terraform:

```terraform
resource "google_service_account_iam_member" "server_sign_blob" {
  service_account_id = google_service_account.server.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.server.email}"
}
```

Each signature is one HTTPS request to Google, so keyless signing is much slower than signing
with a private key (see [Signing performance](#signing-performance)). `django-gcp` reuses one
access token and one persistent connection per store to keep that request as short as possible.
The API is also subject to a
[quota](https://cloud.google.com/iam/quotas) (60,000 signatures per project per minute by
default).

!!! warning

    Under keyless signing, a page that reads `.url` for every row of a queryset makes one
    request to Google per row, one after another. Sign the rows concurrently instead, as
    described in [Signing many URLs](#signing-many-urls).

!!! warning

    A static files store whose bucket is publicly readable must not sign its URLs, or every
    `{% static %}` tag costs a request. Set [`querystring_auth`](#querystring_auth) to `False`
    (or [`default_acl`](#default_acl) to `publicRead`) on that store.

### Signing many URLs

Under keyless signing, signing one URL after another costs about 10 ms per URL. Signing
several URLs concurrently reduces that to about 2 ms per URL, because the requests to Google
are in flight together. `django-gcp` does not provide a helper for this, because the right way
to iterate depends on the view: sign from a pool of threads, one bounded batch of rows at a
time. A store is safe to sign from several threads at once, and keeps up to 16 connections to
the signing API open, so a pool of more than 16 threads gains nothing.

The function that runs in the pool must not query the database, because each thread would
open its own database connection, which Django does not close. Load the rows in the calling
thread and give the pool only the signing.

For a paginated view, the batch is the page:

```python
from concurrent.futures import ThreadPoolExecutor
import datetime

from django.core.paginator import Paginator
from django.http import JsonResponse

from django_gcp.storage import get_blob
from django_gcp.storage.signing import generate_signed_url


def sign(document):
    # No request is made to Cloud Storage: the blob is not reloaded, and its existence is not checked
    blob = get_blob(document, "blob", reload=False)
    if blob is not None:
        return generate_signed_url(blob, expiration=datetime.timedelta(minutes=10), version="v4")


def list_documents(request):
    queryset = Document.objects.filter(owner=request.user).order_by("pk")
    documents = list(Paginator(queryset, 50).get_page(request.GET.get("page")))

    with ThreadPoolExecutor(max_workers=16) as executor:
        urls = executor.map(sign, documents)

    return JsonResponse({"documents": [{"id": document.pk, "url": url} for document, url in zip(documents, urls)]})
```

`generate_signed_url` signs a URL to a blob in the signing mode of the blob's store, and
forwards its keyword arguments to `Blob.generate_signed_url`. For a `FileField`, sign with
`document.file.url` (or [`url()`](#controlling-generated-urls) on the storage) in place of the
`sign` function above.

To work through a queryset that is too large to hold in memory, read it with `iterator()` and
sign one batch at a time, so that neither the rows nor the URLs are all held at once:

```python
from itertools import batched


def iterate_with_signed_urls(queryset, batch_size=100):
    """Yield each document of the queryset with a signed URL to its blob"""
    with ThreadPoolExecutor(max_workers=16) as executor:
        for documents in batched(queryset.iterator(chunk_size=batch_size), batch_size):
            yield from zip(documents, executor.map(sign, documents))
```

`executor.map` submits every item that it is given at once, which is why it is given one batch
and never the queryset itself.

In a template, attach each URL to its instance in the view (for example
`document.signed_url = url`) and render that attribute in place of `document.file.url`.

Under [private key signing](#private-key-signing) a pool of threads is unnecessary, because
signing with a key makes no request.

### Private key signing

Setting [`dangerous_sign_with_private_key`](#dangerous_sign_with_private_key) to `True` makes
the store sign with the private key of its credentials, on the server and without any request.
The credentials must then be a service account key (for example a JSON key file named by
`GOOGLE_APPLICATION_CREDENTIALS`); any other credentials raise a `SigningError`.

```python
STORAGES = {
    "default": {
        "BACKEND": "django_gcp.storage.GoogleCloudMediaStorage",
        "OPTIONS": {
            "bucket_name": "app-assets-environment-media",
            "dangerous_sign_with_private_key": True,
        },
    },
}
```

!!! danger

    Google advises against service account keys. Its
    [best practices for managing service account keys](https://cloud.google.com/iam/docs/best-practices-for-managing-service-account-keys)
    state that keys are a security risk if they are not managed correctly, and that a more
    secure alternative should be chosen whenever possible. A key is a long-lived credential:
    anyone who obtains the file can act as the service account until the key is revoked.

    Use this mode only where the cost of keyless signing is unacceptable (for example a view
    that must sign thousands of URLs for each request), and then store the key in a secret
    manager, restrict the service account to the buckets it serves, and rotate the key.

### Signing performance

The following figures were measured on a Cloud Run job in `europe-west1` (1 vCPU,
`google-cloud-storage` 3.18), signing 200 V4 URLs with each method:

| Method                                                             | Time per URL (median)  | 50 URLs | 500 URLs |
| ------------------------------------------------------------------ | ---------------------- | ------- | -------- |
| Private key                                                        | 0.8 ms                 | 0.04 s  | 0.4 s    |
| Keyless, one URL at a time (`url()`, `get_signed_url`)             | 10 ms to 11 ms         | 0.55 s  | 5.5 s    |
| Keyless, 16 URLs at a time from a pool of threads                  | about 2 ms (effective) | 0.1 s   | 1 s      |
| Keyless, Google's library unaided (a new connection per signature) | 26 ms to 28 ms         | 1.6 s   | 16 s     |

The last row is shown for comparison only: it is the cost of passing an access token to
`Blob.generate_signed_url` directly, which `django-gcp` avoids by keeping a connection open.

Neither Cloud Run nor Google's client libraries currently provide a way to sign without a key
and without a request for each URL. The design is to be revisited if that changes
([issue 128](https://github.com/octue/django-gcp/issues/128)).

## Storage settings options

Each store can be set up with different options, passed via the `OPTIONS` dict for that alias
in the `STORAGES` setting. For example, to set the media storage up so that files go to a
location other than the root of the bucket:

```python
STORAGES = {
    "default": {
        "BACKEND": "django_gcp.storage.GoogleCloudMediaStorage",
        "OPTIONS": {
            "bucket_name": "app-assets-environment-media",
            "location": "not/the/bucket/root/",
            # ... and whatever other options you want
        },
    },
    # ... other aliases ...
}
```

The full range of options (and their defaults) is as follows. These per-store options, and
the library's other settings, are indexed in the [settings reference](../settings/django-settings.md).

### `project_id`

Type: `string` or `None`

Default: `None`

The project this store's bucket belongs to, overriding the root-level
[`GCP_PROJECT_ID`](../getting-started.md#gcp_project_id) setting for this store. If neither is set,
the project is inferred from the credentials.

### `credentials`

Type: a `google.auth` credentials object, or `None`

Default: `None`

An explicit credentials object for this store, overriding the root-level
[`GCP_CREDENTIALS`](../getting-started.md#gcp_credentials) setting. Usually left unset in favour of
environment-based authentication (see
[Authenticating the server](../authentication/server.md)).

### `dangerous_sign_with_private_key`

Type: `boolean`

Default: `False`

Selects how this store signs URLs. When `False`, every URL is signed through the IAM
`signBlob` API, which needs no private key and costs one request for each URL. When `True`,
every URL is signed with the private key held by the store's credentials, which costs no
request but requires a service account key. The store uses only the selected mode; it raises
a `SigningError` instead of falling back to the other. The option is read each time a URL is
signed. See [Signing URLs](#signing-urls) for the requirements, the costs
and the risks of each mode.

### `gzip`

Type: `boolean`

Default: `False`

Whether to enable gzipping of the content types specified by `gzip_content_types`.

### `gzip_content_types`

Type: `tuple`

Default: `("text/css", "text/javascript", "application/javascript", "application/x-javascript", "image/svg+xml")`

Content types which will be gzipped when `gzip` is `True`.

### `default_acl`

Type: `string` or `None`

Default: `None`

ACL used when creating a new blob, from the
[list of predefined ACLs](https://cloud.google.com/storage/docs/access-control/lists#predefined-acl).
(A "JSON API" ACL is preferred, but an "XML API/gsutil" ACL will be translated.)

For most cases, the blob needs the `publicRead` ACL for the file to be viewable. If
`default_acl` is not set, the blob has the default permissions set by the bucket.

`publicRead` files return a public, non-expiring URL. All other files return a signed
(expiring) URL. ACL options are: `projectPrivate`, `bucketOwnerRead`,
`bucketOwnerFullControl`, `private`, `authenticatedRead`, `publicRead`, `publicReadWrite`.

!!! note

    `default_acl` must be set to `publicRead` to return a public URL, even if you set the
    bucket to public or set the file permissions directly in GCS to public.

!!! note

    When using this setting, make sure you have **fine-grained** access control enabled on
    your bucket (as opposed to **uniform** access control), or file uploads will return HTTP
    400. If you already have a bucket with uniform access control set to public read, keep
    `default_acl` as `None` and set `querystring_auth` to `False`.

### `querystring_auth`

Type: `boolean`

Default: `True`

If set to `False`, forces URLs not to be signed (see [Signing URLs](#signing-urls)). This setting is useful if your bucket is
configured with uniform access control and public read: in that case, set
`querystring_auth = False` and `default_acl = None`.

### `file_overwrite`

Type: `boolean`

Default: `True`

By default, files with the same name overwrite each other. Set this to `False` to have extra
characters appended to new files with duplicate names.

### `max_memory_size`

Type: `integer`

Default: `0` (do not roll over)

The maximum amount of memory a returned file can take up (in bytes) before being rolled over
into a temporary file on disk.

### `blob_chunk_size`

Type: `integer` or `None`

Default: `None`

The size of blob chunks that are sent via resumable upload. If this is not set, the generated
request must fit in memory. Recommended if you are going to be uploading large files.

!!! note

    This must be a multiple of 256 KB (1024 × 256 bytes).

### `object_parameters`

Type: `dict`

Default: `{}`

Dictionary of key-value pairs mapping from blob property name to value. Use this to set
parameters on **all** objects. To set them on a per-object basis, subclass the backend and
override `GoogleCloudStorage.get_object_parameters`.

The valid property names are: `acl`, `cache_control`, `content_disposition`,
`content_encoding`, `content_language`, `content_type`, `metadata`, `storage_class`.

If not set, the `content_type` property will be guessed. If set, `acl` overrides
`default_acl`.

!!! warning

    Do not set `name`. It is set automatically based on the filename.

### `custom_endpoint`

Type: `string` or `None`

Default: `None`

Sets a [custom endpoint](https://cloud.google.com/storage/docs/request-endpoints) used instead
of `https://storage.googleapis.com` when generating URLs for files.

### `location`

Type: `string`

Default: `""`

Subdirectory in which the files will be stored. Defaults to the root of the bucket.

### `expiration`

Type: `datetime.timedelta`, `datetime.datetime`, or `integer` (seconds since epoch)

Default: `timedelta(seconds=86400)`

The time a generated URL is valid before expiration; the default is one day. Public files
return a URL that does not expire. URLs are signed as described in
[Signing URLs](#signing-urls).

The value is handled by the underlying
[Google library](https://googlecloudplatform.github.io/google-cloud-python/latest/storage/blobs.html#google.cloud.storage.blob.Blob.generate_signed_url),
which supports `timedelta`, `datetime`, or integer seconds since epoch.

## BlobField settings

Unlike the per-store options above, the following are root-level Django settings governing
`BlobField` behaviour across all stores.

### `GCP_STORAGE_OVERRIDE_BLOBFIELD_VALUE`

Type: `boolean`

Default: `False`

When `True`, values assigned to a `BlobField` are stored directly, bypassing the ingress
(upload-then-move) process. This is intended for migrations and programmatic operations
where the blob is already in its destination location — for example, the operations in
`django_gcp.storage.operations` toggle it with `override_settings` while uploading blobs
directly. Leave it `False` in normal operation.

### `GCP_STORAGE_BLOBFIELD_MAX_SIZE_BYTES`

Type: `integer`

Default: unlimited

The maximum size, in bytes, of a file accepted by a `BlobField` direct upload.

### Test-only callback overrides

`GCP_STORAGE_OVERRIDE_GET_DESTINATION_PATH_CALLBACK` and
`GCP_STORAGE_OVERRIDE_UPDATE_ATTRIBUTES_CALLBACK` (both default `None`) replace every
`BlobField`'s `get_destination_path` and `update_attributes` callbacks respectively. They
exist because patching a field's callback in a test framework is a struggle; do not use
them outside tests.

## Cleaning up temporary uploads

When direct uploads are ingressed to a temporary location but the corresponding model save
fails, an orphaned upload is left behind. The `cleanup_tmp_files` management command lists
temporary blobs older than 24 hours in a given store, and deletes them if passed the
`--delete` flag:

```bash
python manage.py cleanup_tmp_files default --delete
```

## Configuration in 0.24 and below

Prior to `django-gcp` 0.25, storage was configured via Django's deprecated
`DEFAULT_FILE_STORAGE` and `STATICFILES_STORAGE` settings, with options held in three separate
dicts: `GCP_STORAGE_MEDIA`, `GCP_STORAGE_STATIC`, and `GCP_STORAGE_EXTRA_STORES`. `BlobField`
used `store_key="media"` and `store_key="static"` instead of `"default"`/`"staticfiles"`.

That configuration looked like this:

```python
# Set the default storage (for media files)
DEFAULT_FILE_STORAGE = "django_gcp.storage.GoogleCloudMediaStorage"
GCP_STORAGE_MEDIA = {
    "bucket_name": "app-assets-environment-media"  # Or whatever name you chose
}

# Set the static file storage
#   This allows `manage.py collectstatic` to automatically upload your static files
STATICFILES_STORAGE = "django_gcp.storage.GoogleCloudStaticStorage"
GCP_STORAGE_STATIC = {
    "bucket_name": "app-assets-environment-static"  # Or whatever name you chose
}

GCP_STORAGE_EXTRA_STORES = {
    "my_fun_store_key": {"bucket_name": "all-the-fun-datafiles"},
    "my_sad_store_key": {"bucket_name": "all-the-sad-datafiles"},
}

MEDIA_URL = f"https://storage.googleapis.com/{GCP_STORAGE_MEDIA['bucket_name']}/"
MEDIA_ROOT = "/media/"
STATIC_URL = f"https://storage.googleapis.com/{GCP_STORAGE_STATIC['bucket_name']}/"
STATIC_ROOT = "/static/"
```

To migrate to 0.25+:

1. Replace the legacy settings above with a single `STORAGES` dict (see
   [Set up media and static storage](#set-up-media-and-static-storage)). Each former
   extra-stores entry becomes a top-level alias under `STORAGES` — there is no separate
   "extra" wrapper anymore.
2. In every model, rename `BlobField(store_key="media")` to `BlobField(store_key="default")`
   and `store_key="static"` to `store_key="staticfiles"`. Any custom store keys keep their
   names.
3. Run `python manage.py makemigrations` to capture the `store_key` change as an `AlterField`
   migration for each affected `BlobField`.
4. If you use the `manage.py cleanup_tmp_files` management command, update the positional
   `store_key` argument to the new alias name.
