# Disables for testing:
# pylint: disable=missing-docstring

from datetime import datetime, timedelta
from io import BytesIO, StringIO
import os
from unittest import mock
from zoneinfo import ZoneInfo

from django.apps import apps
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.test import TestCase, override_settings
from google.cloud.exceptions import NotFound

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

    def list_blobs(self, prefix="", delimiter=None, max_results=None):
        """List as Cloud Storage does

        Without a delimiter, every blob whose name begins with the prefix is listed. With one,
        only the blobs directly beneath the prefix are listed, and deeper ones appear as prefixes.
        """
        blobs = []
        prefixes = set()
        for name, blob in self.blobs.items():
            if not name.startswith(prefix):
                continue
            directory, separator, _ = name[len(prefix) :].partition(delimiter) if delimiter else ("", "", "")
            if separator:
                prefixes.add(prefix + directory + delimiter)
            else:
                blobs.append(blob)
        return FakeBlobIterator(blobs[:max_results], prefixes)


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

    def test_directory_exists_only_by_its_whole_name(self):
        """A directory exists by its whole name, not by a leading part of that name"""
        self._collectstatic()

        self.assertTrue(self.storage.exists("django_gcp"))
        self.assertFalse(self.storage.exists("django_gc"))

    def test_name_of_directory_is_unavailable_without_file_overwrite(self):
        """Where files must not overwrite each other, a file named as an existing directory is renamed"""
        self._collectstatic()
        storage = gcloud.GoogleCloudStorage(store_key="staticfiles", file_overwrite=False)
        storage._bucket = self.bucket  # pylint: disable=protected-access

        name = storage.save("django_gcp", BytesIO(b"contents"))

        self.assertNotEqual(name, "django_gcp")
        self.assertTrue(name.startswith("django_gcp_"))
        self.assertIn(name, self.bucket.blobs)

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
        collected, cleared = self._collectstatic_clear_with_orphan("orphan.css")

        self.assertEqual(cleared, collected)

    def test_collectstatic_clear_removes_orphaned_files_in_directories(self):
        """With ``--clear``, an orphaned blob beneath a directory is also deleted

        The command descends into a directory only if the store reports that the directory
        exists, so the store must report a name that has blobs beneath it as existing.
        """
        collected, cleared = self._collectstatic_clear_with_orphan("removed_app/nested/orphan.js")

        self.assertEqual(cleared, collected)
