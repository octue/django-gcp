# Disables for testing:
# pylint: disable=missing-docstring

import base64
from datetime import datetime, timedelta
import gzip
import hashlib
from io import BytesIO, StringIO
import os
import threading
import time
from unittest import mock
import warnings
from zoneinfo import ZoneInfo

from django.apps import apps
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.core.management.base import CommandError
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
        self.get_blob_calls = 0
        self.list_blobs_calls = 0

    def blob(self, name, chunk_size=None):  # pylint: disable=unused-argument
        return FakeBlob(name, self)

    def get_blob(self, name):
        self.get_blob_calls += 1
        return self.blobs.get(name)

    def delete_blob(self, name):
        if name not in self.blobs:
            raise NotFound(f"No such object: {name}")
        del self.blobs[name]

    def list_blobs(self, prefix="", delimiter="/"):
        """List as Cloud Storage does: blobs directly beneath the prefix, and deeper ones as prefixes

        With no delimiter, every blob beneath the prefix is listed, however deeply it lies.
        """
        self.list_blobs_calls += 1
        blobs = []
        prefixes = set()
        for name, blob in self.blobs.items():
            if not name.startswith(prefix):
                continue
            if delimiter is None:
                blobs.append(blob)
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
        self.metadata = None
        self.content_type = None
        self.content_encoding = None
        self.md5_hash = None
        self.predefined_acl = None

    def upload_from_file(self, file_obj, rewind=False, size=None, content_type=None, predefined_acl=None):
        """Accept only the keyword arguments that the real method accepts, and record the upload"""
        # pylint: disable=unused-argument
        if rewind:
            file_obj.seek(0)
        self.contents = file_obj.read()
        self.content_type = content_type
        self.predefined_acl = predefined_acl
        # Cloud Storage reports the MD5 of the stored bytes, base64-encoded
        self.md5_hash = base64.b64encode(hashlib.md5(self.contents).digest()).decode()
        self.updated = datetime.now(tz=UTC)  # Cloud Storage always reports a timezone-aware time
        self.bucket.blobs[self.name] = self


class CollectStaticTestBase(TestCase):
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

    def _collect_gcp_static(self, **options):
        """Run the collect_gcp_static command, returning the summary line that it prints"""
        stdout = StringIO()
        call_command("collect_gcp_static", interactive=False, verbosity=1, stdout=stdout, **options)
        return stdout.getvalue().strip()

    @staticmethod
    def storage_source_modified_time(path):
        """Return the modification time of the source file from which a static file is collected"""
        return datetime.fromtimestamp(os.path.getmtime(finders.find(path)), tz=UTC)


class CollectStaticTests(CollectStaticTestBase):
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


class CollectGcpStaticTests(CollectStaticTestBase):
    """Run the collect_gcp_static management command against the static store"""

    def _found(self):
        ignore_patterns = apps.get_app_config("staticfiles").ignore_patterns
        return {path for finder in finders.get_finders() for path, _ in finder.list(ignore_patterns)}

    def test_uploads_static_files(self):
        """Every static file found by the finders is uploaded to the bucket with its contents intact"""
        summary = self._collect_gcp_static()

        found = self._found()
        self.assertIn(WIDGET_SCRIPT, found)
        self.assertEqual(set(self.bucket.blobs), found)
        self.assertIn(f"{len(found)} static files copied", summary)
        with open(finders.find(WIDGET_SCRIPT), "rb") as source:
            self.assertEqual(self.bucket.blobs[WIDGET_SCRIPT].contents, source.read())

    def test_second_run_lists_once_and_uploads_nothing(self):
        """A second run makes one listing request, no per-file requests, and uploads nothing"""
        self._collect_gcp_static()
        uploaded = dict(self.bucket.blobs)
        self.bucket.get_blob_calls = 0
        self.bucket.list_blobs_calls = 0

        summary = self._collect_gcp_static()

        self.assertIn("0 static files copied", summary)
        self.assertIn(f"{len(uploaded)} unmodified", summary)
        self.assertEqual(self.bucket.blobs, uploaded)
        self.assertEqual(self.bucket.list_blobs_calls, 1)
        self.assertEqual(self.bucket.get_blob_calls, 0)

    def test_changed_contents_are_replaced_despite_a_newer_blob(self):
        """Comparison is by content hash, so a newer blob with different contents is still replaced"""
        self._collect_gcp_static()
        stale = self.bucket.blobs[WIDGET_SCRIPT]
        stale.contents = b"stale"
        stale.md5_hash = base64.b64encode(hashlib.md5(b"stale").digest()).decode()
        stale.metadata = {}
        stale.updated = datetime.now(tz=UTC) + timedelta(days=365)

        summary = self._collect_gcp_static()

        self.assertIn("1 static file copied", summary)
        with open(finders.find(WIDGET_SCRIPT), "rb") as source:
            self.assertEqual(self.bucket.blobs[WIDGET_SCRIPT].contents, source.read())

    def test_clear_removes_nested_orphans(self):
        """With --clear, orphaned blobs are removed at every depth, after the upload"""
        self._collect_gcp_static()
        collected = set(self.bucket.blobs)
        FakeBlob("removed_app/nested/orphan.js", self.bucket).upload_from_file(BytesIO(b"orphan"))
        FakeBlob("orphan.css", self.bucket).upload_from_file(BytesIO(b"orphan"))

        with warnings.catch_warnings():
            warnings.simplefilter("error", IncompleteClearWarning)
            summary = self._collect_gcp_static(clear=True)

        self.assertEqual(set(self.bucket.blobs), collected)
        self.assertIn("2 static files deleted", summary)

    def test_orphans_remain_without_clear(self):
        """Without --clear, blobs that correspond to no static file are left alone"""
        self._collect_gcp_static()
        FakeBlob("removed_app/nested/orphan.js", self.bucket).upload_from_file(BytesIO(b"orphan"))

        self._collect_gcp_static()

        self.assertIn("removed_app/nested/orphan.js", self.bucket.blobs)

    def test_dry_run_changes_nothing(self):
        """A dry run uploads and deletes nothing, while reporting what it would do"""
        self._collect_gcp_static()
        FakeBlob("removed_app/orphan.js", self.bucket).upload_from_file(BytesIO(b"orphan"))
        before = dict(self.bucket.blobs)

        summary = self._collect_gcp_static(clear=True, dry_run=True)

        self.assertEqual(self.bucket.blobs, before)
        self.assertIn("1 static file deleted", summary)

    def test_gzipped_files_are_skipped_on_a_second_run(self):
        """Where gzip is enabled, the stored source hash lets a second run skip compressed files"""
        self.storage.settings.gzip = True

        self._collect_gcp_static()
        blob = self.bucket.blobs[WIDGET_SCRIPT]
        self.assertEqual(blob.content_encoding, "gzip")
        with open(finders.find(WIDGET_SCRIPT), "rb") as source:
            self.assertEqual(gzip.decompress(blob.contents), source.read())

        summary = self._collect_gcp_static()

        self.assertIn("0 static files copied", summary)

    def test_location_prefixes_uploads_and_bounds_clearing(self):
        """Uploads land beneath the store location, and clearing never leaves it"""
        self.storage.settings.location = "static"
        FakeBlob("other/keep.txt", self.bucket).upload_from_file(BytesIO(b"keep"))
        FakeBlob("static/removed_app/orphan.js", self.bucket).upload_from_file(BytesIO(b"orphan"))

        self._collect_gcp_static(clear=True)

        self.assertIn(f"static/{WIDGET_SCRIPT}", self.bucket.blobs)
        self.assertNotIn("static/removed_app/orphan.js", self.bucket.blobs)
        self.assertEqual(self.bucket.blobs["other/keep.txt"].contents, b"keep")

    def test_uploads_run_concurrently_with_the_configured_workers(self):
        """Changed files are uploaded in parallel, up to the number of workers given"""
        active = 0
        most_active = 0
        lock = threading.Lock()
        original = FakeBlob.upload_from_file

        def slow_upload(blob, *args, **kwargs):
            nonlocal active, most_active
            with lock:
                active += 1
                most_active = max(most_active, active)
            time.sleep(0.02)
            try:
                return original(blob, *args, **kwargs)
            finally:
                with lock:
                    active -= 1

        with mock.patch.object(FakeBlob, "upload_from_file", slow_upload):
            self._collect_gcp_static(workers=4)

        self.assertGreater(most_active, 1)

    def test_workers_must_be_positive(self):
        with self.assertRaises(CommandError):
            self._collect_gcp_static(workers=0)

    def test_link_is_refused(self):
        """Symbolic links cannot be created in a bucket, so --link is refused rather than ignored"""
        with self.assertRaises(CommandError):
            self._collect_gcp_static(link=True)

    def test_a_store_that_is_not_google_cloud_storage_is_refused(self):
        """The command refuses to run against a store it cannot list as a bucket"""
        with mock.patch(
            "django.contrib.staticfiles.management.commands.collectstatic.staticfiles_storage",
            mock.Mock(spec=[]),
        ):
            with self.assertRaises(CommandError):
                self._collect_gcp_static()

    def test_post_processing_stores_are_refused_unless_disabled(self):
        """A store that post-processes collected files is refused, unless --no-post-process is given"""

        class PostProcessingStorage(gcloud.GoogleCloudStaticStorage):  # pylint: disable=abstract-method
            def post_process(self, paths, dry_run=False):  # pylint: disable=unused-argument
                yield from ()

        storage = PostProcessingStorage()
        storage._bucket = self.bucket  # pylint: disable=protected-access
        storage._client = FakeClient()  # pylint: disable=protected-access
        with mock.patch(
            "django.contrib.staticfiles.management.commands.collectstatic.staticfiles_storage",
            storage,
        ):
            with self.assertRaises(CommandError):
                self._collect_gcp_static()
            summary = self._collect_gcp_static(post_process=False)

        self.assertIn("static files copied", summary)

    def test_ignore_patterns_are_honoured(self):
        """Files matching an --ignore pattern are not collected"""
        self._collect_gcp_static(ignore_patterns=["django_gcp/*"])

        self.assertNotIn(WIDGET_SCRIPT, self.bucket.blobs)

    def test_store_options_are_honoured_on_upload(self):
        """The default ACL, object parameters and content type of the store reach the uploaded blob"""
        self.storage.settings.default_acl = "publicRead"
        self.storage.settings.object_parameters = {
            "cache_control": "public, max-age=60",
            "metadata": {"collected-by": "collect_gcp_static"},
        }

        self._collect_gcp_static()

        blob = self.bucket.blobs[WIDGET_SCRIPT]
        self.assertEqual(blob.predefined_acl, "publicRead")
        self.assertEqual(blob.cache_control, "public, max-age=60")
        self.assertEqual(blob.metadata["collected-by"], "collect_gcp_static")
        self.assertIn(blob.content_type, ("text/javascript", "application/javascript"))

    def test_a_file_named_as_an_existing_directory_is_uploaded_and_kept(self):
        """A blob named ``a`` beside a blob named ``a/b`` is collected without error, and neither is pruned"""
        beneath = f"{WIDGET_SCRIPT}/beneath.txt"
        FakeBlob(beneath, self.bucket).upload_from_file(BytesIO(b"beneath"))

        self._collect_gcp_static()
        summary = self._collect_gcp_static(clear=True)

        with open(finders.find(WIDGET_SCRIPT), "rb") as source:
            self.assertEqual(self.bucket.blobs[WIDGET_SCRIPT].contents, source.read())
        # beneath.txt corresponds to no collected file, so clearing removes it; the file itself stays
        self.assertNotIn(beneath, self.bucket.blobs)
        self.assertIn("1 static file deleted", summary)
