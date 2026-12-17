# Disables for testing:
# pylint: disable=missing-docstring

from datetime import datetime, timedelta
from io import BytesIO, StringIO
import os
from unittest import mock
import warnings
from zoneinfo import ZoneInfo

from django.apps import apps
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.test import TestCase, override_settings
from google.cloud.exceptions import NotFound

from django_gcp.exceptions import IncompleteClearWarning
from django_gcp.storage import gcloud

UTC = ZoneInfo("UTC")

# A static file that django-gcp itself ships, so it is always found by the app directories finder
WIDGET_SCRIPT = "django_gcp/cloud_object_widget.js"


class FakeBlobIterator(list):
    """The blobs directly beneath a prefix, with the "directories" beneath it as ``prefixes``"""

    def __init__(self, blobs, prefixes):
        super().__init__(blobs)
        self.prefixes = prefixes


class FakeClient:
    """A stand-in for a client, which confirms that any bucket exists"""

    def get_bucket(self, bucket):
        return bucket


class FakeBucket:
    """An in-memory stand-in for a bucket, holding the blobs that have been uploaded to it"""

    name = "example-static-assets"

    def __init__(self):
        self.blobs = {}

    def get_blob(self, name):
        return self.blobs.get(name)

    def delete_blob(self, name):
        if name not in self.blobs:
            raise NotFound(f"No such object: {name}")
        del self.blobs[name]

    def list_blobs(self, prefix="", delimiter="/"):
        """List as Cloud Storage does: blobs directly beneath the prefix, and deeper ones as prefixes"""
        blobs = []
        prefixes = set()
        for name, blob in self.blobs.items():
            if not name.startswith(prefix):
                continue
            directory, separator, _ = name[len(prefix) :].partition(delimiter)
            if separator:
                prefixes.add(prefix + directory + delimiter)
            else:
                blobs.append(blob)
        return FakeBlobIterator(blobs, prefixes)


class FakeBlob:
    """An in-memory stand-in for a blob, which appears in its bucket once it is uploaded"""

    def __init__(self, name, bucket, chunk_size=None):  # pylint: disable=unused-argument
        self.name = name
        self.bucket = bucket
        self.contents = None
        self.updated = None

    def upload_from_file(self, file_obj, rewind=False, size=None, content_type=None, predefined_acl=None):
        """Accept only the keyword arguments that the real method accepts, and record the upload"""
        # pylint: disable=unused-argument
        if rewind:
            file_obj.seek(0)
        self.contents = file_obj.read()
        self.updated = datetime.now(tz=UTC)  # Cloud Storage always reports a timezone-aware time
        self.bucket.blobs[self.name] = self


class CollectStaticTests(TestCase):
    """Run the collectstatic management command against the static store

    The command decides how to treat a store by calling the store's ``path`` method: a store
    whose ``path`` does not raise ``NotImplementedError`` is treated as a local filesystem.
    Release 0.7.3 fixed a defect in which ``path`` was overridden to return ``None``, so the
    command attempted filesystem operations on ``None`` and failed. These tests run the whole
    command, so that any future change with the same effect is caught.
    """

    def setUp(self):
        self.bucket = FakeBucket()
        self.storage = gcloud.GoogleCloudStaticStorage()
        self.storage._bucket = self.bucket  # pylint: disable=protected-access
        self.storage._client = FakeClient()  # pylint: disable=protected-access

        for target, replacement in (
            ("django.contrib.staticfiles.management.commands.collectstatic.staticfiles_storage", self.storage),
            ("django_gcp.storage.gcloud.Blob", FakeBlob),
        ):
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _collectstatic(self, **options):
        """Run the command, returning the summary line that it prints"""
        stdout = StringIO()
        call_command("collectstatic", interactive=False, verbosity=1, stdout=stdout, **options)
        return stdout.getvalue().strip()

    @staticmethod
    def storage_source_modified_time(path):
        """Return the modification time of the source file from which a static file is collected"""
        return datetime.fromtimestamp(os.path.getmtime(finders.find(path)), tz=UTC)

    def test_storage_is_not_treated_as_local(self):
        """The store must leave ``path`` unimplemented, which is how the command recognises a remote store"""
        with self.assertRaises(NotImplementedError):
            self.storage.path("")

    def test_collectstatic_uploads_static_files(self):
        """Every static file found by the finders is uploaded to the bucket with its contents intact"""
        summary = self._collectstatic()

        ignore_patterns = apps.get_app_config("staticfiles").ignore_patterns
        found = {path for finder in finders.get_finders() for path, _ in finder.list(ignore_patterns)}
        self.assertIn(WIDGET_SCRIPT, found)
        self.assertEqual(set(self.bucket.blobs), found)
        self.assertIn(f"{len(found)} static files copied", summary)

        with open(finders.find(WIDGET_SCRIPT), "rb") as source:
            self.assertEqual(self.bucket.blobs[WIDGET_SCRIPT].contents, source.read())

    def test_collectstatic_skips_unmodified_files(self):
        """A second run uploads nothing, because the blobs are at least as recent as their sources"""
        self._collectstatic()
        uploaded = dict(self.bucket.blobs)

        summary = self._collectstatic()

        self.assertIn("0 static files copied", summary)
        self.assertIn(f"{len(uploaded)} unmodified", summary)
        self.assertEqual(self.bucket.blobs, uploaded)

    def test_collectstatic_replaces_stale_files(self):
        """A blob older than its source file is replaced, and all other blobs are left alone"""
        self._collectstatic()
        stale = self.bucket.blobs[WIDGET_SCRIPT]
        stale.updated = self.storage_source_modified_time(WIDGET_SCRIPT) - timedelta(days=1)
        stale.contents = b"stale"

        summary = self._collectstatic()

        self.assertIn("1 static file copied", summary)
        with open(finders.find(WIDGET_SCRIPT), "rb") as source:
            self.assertEqual(self.bucket.blobs[WIDGET_SCRIPT].contents, source.read())

    @override_settings(USE_TZ=False)
    def test_collectstatic_skips_unmodified_files_without_timezone_support(self):
        """The comparison of modification times also holds where the project uses naive datetimes"""
        self._collectstatic()

        self.assertIn("0 static files copied", self._collectstatic())

    def test_collectstatic_uploads_a_file_named_as_an_existing_directory(self):
        """A static file is uploaded where blobs already lie beneath its name as a directory

        Cloud Storage allows a blob named ``a`` beside a blob named ``a/b``. The command asks the
        store whether the file exists before asking for its modification time, so the store must
        report that the file does not exist, as Cloud Storage itself does.
        """
        beneath = f"{WIDGET_SCRIPT}/beneath.txt"
        FakeBlob(beneath, self.bucket).upload_from_file(BytesIO(b"beneath"))
        self.assertFalse(self.storage.exists(WIDGET_SCRIPT))

        self._collectstatic()

        with open(finders.find(WIDGET_SCRIPT), "rb") as source:
            self.assertEqual(self.bucket.blobs[WIDGET_SCRIPT].contents, source.read())
        self.assertEqual(self.bucket.blobs[beneath].contents, b"beneath")

    def _collectstatic_clear_with_orphan(self, orphan):
        """Collect, add a blob that corresponds to no static file, then collect again with ``--clear``

        Returns the names of the blobs after the first and second collections respectively.
        """
        self._collectstatic()
        collected = set(self.bucket.blobs)
        FakeBlob(orphan, self.bucket).upload_from_file(BytesIO(b"orphan"))

        self._collectstatic(clear=True)

        return collected, set(self.bucket.blobs)

    def test_collectstatic_clear_removes_orphaned_files(self):
        """With ``--clear``, a blob that no longer corresponds to a static file is deleted before the upload"""
        with self.assertWarns(IncompleteClearWarning):
            collected, cleared = self._collectstatic_clear_with_orphan("orphan.css")

        self.assertEqual(cleared, collected)

    def test_collectstatic_clear_warns_that_files_in_directories_remain(self):
        """With ``--clear``, an orphaned blob beneath a directory remains, and a warning names the directory

        Cloud Storage has no directories, so the store reports that a directory does not exist,
        and the command does not descend into it. This limitation is accepted in order to keep
        ``exists`` consistent with Cloud Storage, so the person running the command must be told.
        """
        with self.assertWarns(IncompleteClearWarning) as warned:
            collected, cleared = self._collectstatic_clear_with_orphan("removed_app/nested/orphan.js")

        self.assertEqual(cleared, collected | {"removed_app/nested/orphan.js"})
        message = str(warned.warning)
        self.assertIn("--clear", message)
        self.assertIn(f"gs://{self.bucket.name}/removed_app/", message)

    def test_collectstatic_clear_does_not_warn_where_clearing_is_complete(self):
        """With ``--clear``, no warning is given for a bucket in which no blob lies beneath a directory"""
        FakeBlob("orphan.css", self.bucket).upload_from_file(BytesIO(b"orphan"))

        with warnings.catch_warnings():
            warnings.simplefilter("error", IncompleteClearWarning)
            self._collectstatic(clear=True)

        self.assertNotIn("orphan.css", self.bucket.blobs)

    def test_collectstatic_clear_warning_names_directories_within_location(self):
        """The warning gives the full path of each directory, so that it can be deleted from the bucket directly"""
        self.storage.settings.location = "static"
        FakeBlob("static/removed_app/orphan.js", self.bucket).upload_from_file(BytesIO(b"orphan"))

        with self.assertWarns(IncompleteClearWarning) as warned:
            self._collectstatic(clear=True)

        message = str(warned.warning)
        self.assertIn(f"directly beneath gs://{self.bucket.name}/static/.", message)
        self.assertIn(f"gs://{self.bucket.name}/static/removed_app/", message)

    def test_collectstatic_clear_warns_in_a_dry_run(self):
        """A dry run with ``--clear`` gives the same warning as a real run, and changes nothing"""
        self._collectstatic()
        FakeBlob("removed_app/orphan.js", self.bucket).upload_from_file(BytesIO(b"orphan"))
        before = dict(self.bucket.blobs)

        with self.assertWarns(IncompleteClearWarning):
            self._collectstatic(clear=True, dry_run=True)

        self.assertEqual(self.bucket.blobs, before)

    def test_listing_directories_does_not_warn_outside_collectstatic(self):
        """Listing the store is an ordinary operation, which warns only while the command is clearing"""
        self._collectstatic()

        with warnings.catch_warnings():
            warnings.simplefilter("error", IncompleteClearWarning)
            directories, _ = self.storage.listdir("")

        self.assertIn("django_gcp", directories)
