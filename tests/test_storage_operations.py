# pylint: disable=missing-docstring

from datetime import date, datetime, timedelta, timezone
import os
import tempfile
from unittest import mock
from uuid import uuid4

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from google.cloud import storage
from google.cloud.exceptions import NotFound

from django_gcp.exceptions import AttemptedOverwriteError, MissingBlobError
from django_gcp.storage.blob_utils import get_blob
from django_gcp.storage.operations import copy_blob, delete_blob, get_generations, uploaded_blob
from tests.server.example.models import ExampleBlobFieldModel


class StorageOperationsMixin:
    """A mixin allowing TestCase to do full integration tests on GCS, with storage operations"""

    def setUp(self, *args, **kwargs):
        super().setUp(*args, **kwargs)
        self.storage_client = storage.Client()
        # Allows us to avoid cleanup overhead by having a sweeper function trigger
        # periodically to clear up test artefacts older than today,
        # and allows us to avoid race conditions by having a per-test UID.
        uid = str(uuid4()).replace("-", "")[0:8]
        today = str(date.today())
        self.test_path = f"test/{today}--{uid}/"

        # Allows us to choose either a regular or versioned bucket
        self.bucket = self.storage_client.bucket("example-media-assets")
        self.versioned_bucket = self.storage_client.bucket("example-extra-versioned-assets")

    def _prefix_blob_name(self, blob_name):
        """Adds the test prefix to a blob name"""
        return os.path.join(self.test_path, blob_name)

    def _create_test_blob(self, bucket, blob_name, content=""):
        """Create a plain text file and upload it to a blob under the test path, for test purposes"""
        blob = storage.Blob(name=blob_name, bucket=bucket)
        blob.upload_from_string(content)
        return blob

    def _create_temporary_blob(self, bucket, tmp_path=None, content=""):
        """Create a plain text file and upload it to a blob at a temporary path"""
        tmp_path = tmp_path or f"_tmp/{uuid4()}"
        blob = storage.Blob(name=tmp_path, bucket=bucket)
        blob.upload_from_string(content)
        return blob

    def _copy(self, bucket, test_name, **extras):
        source_blob_name = self._prefix_blob_name(f"{test_name}.source.txt")
        destination_blob_name = self._prefix_blob_name(f"{test_name}.destination.txt")

        source_blob = self._create_test_blob(bucket, source_blob_name)
        destination_blob = copy_blob(bucket, source_blob_name, bucket, destination_blob_name, **extras)
        return source_blob, destination_blob


class TestStorageOperations(StorageOperationsMixin, SimpleTestCase):
    """This class tests the StorageOperations module, and comprises a full
    integration test where operations are actually executed on GCS.
    """

    def test_copy_blob(self):
        """Test that a blob can be copied"""

        source_blob, destination_blob = self._copy(self.bucket, "test_copy_blob")

        # Ensure source and destination present
        self.assertTrue(source_blob.exists())
        self.assertTrue(destination_blob.exists())

    def test_move_blob(self):
        """Test that a blob can be moved"""
        source_blob, destination_blob = self._copy(self.bucket, "test_copy_blob", move=True)

        # Ensure source gone and destination present
        self.assertFalse(source_blob.exists())
        self.assertTrue(destination_blob.exists())

    def test_move_versioned_blob_removes_source_generation(self):
        """Moving on a versioned bucket leaves no generation of the source"""
        source_blob, destination_blob = self._copy(self.versioned_bucket, "test_move_versioned_blob", move=True)

        self.assertFalse(source_blob.exists())
        self.assertTrue(destination_blob.exists())
        self.assertEqual(get_generations(self.versioned_bucket, source_blob.name), [])

    def test_move_versioned_blob_with_older_generation_removes_only_live(self):
        """Only the live generation is moved; older generations stay put"""
        source_blob_name = self._prefix_blob_name("test_move_versioned_blob_with_older_generation.source.txt")
        destination_blob_name = self._prefix_blob_name("test_move_versioned_blob_with_older_generation.destination.txt")
        first_version = self._create_test_blob(self.versioned_bucket, source_blob_name, "first generation")
        self._create_test_blob(self.versioned_bucket, source_blob_name, "second generation")

        destination_blob = copy_blob(
            self.versioned_bucket, source_blob_name, self.versioned_bucket, destination_blob_name, move=True
        )

        with destination_blob.open("r") as fp:
            self.assertEqual(fp.read(), "second generation")
        generations = [blob.generation for blob in get_generations(self.versioned_bucket, source_blob_name)]
        self.assertEqual(generations, [first_version.generation])

    def test_copy_versioned_blob_without_move_leaves_source(self):
        source_blob, destination_blob = self._copy(self.versioned_bucket, "test_copy_versioned_blob")

        self.assertTrue(source_blob.exists())
        self.assertTrue(destination_blob.exists())
        generations = [blob.generation for blob in get_generations(self.versioned_bucket, source_blob.name)]
        self.assertEqual(generations, [source_blob.generation])

    def test_copy_blob_allows_overwrite(self):
        """Test that a blob can be overwritten if allowed"""

        source_blob_name = self._prefix_blob_name("test_copy_blob_allows_overwrite.to_overwrite.txt")
        destination_blob_name = self._prefix_blob_name("test_copy_blob_allows_overwrite.to_be_overwritten.txt")

        self._create_test_blob(self.bucket, source_blob_name, "to overwrite")
        self._create_test_blob(self.bucket, destination_blob_name, "to be overwritten")
        destination_blob = copy_blob(self.bucket, source_blob_name, self.bucket, destination_blob_name, overwrite=True)

        with destination_blob.open("r") as fp:
            content = fp.read()

        self.assertEqual(content, "to overwrite")

    def test_copy_blob_prevents_overwrite(self):
        """Test that overwrite is prevented by default"""
        source_blob_name = self._prefix_blob_name("test_copy_blob_prevents_overwrite.to_overwrite.txt")
        destination_blob_name = self._prefix_blob_name("test_copy_blob_prevents_overwrite.to_be_overwritten.txt")

        self._create_test_blob(self.bucket, source_blob_name, "to overwrite")
        self._create_test_blob(self.bucket, destination_blob_name, "to be overwritten")

        with self.assertRaises(AttemptedOverwriteError):
            copy_blob(self.bucket, source_blob_name, self.bucket, destination_blob_name)

    def test_overwrite_increments_generation(self):
        """Test that overwriting a blob in a versioned store creates a new generation"""

        source_blob_name = self._prefix_blob_name("test_overwrite_increments_generation.to_overwrite.txt")
        destination_blob_name = self._prefix_blob_name("test_overwrite_increments_generation.to_be_overwritten.txt")

        self._create_test_blob(self.versioned_bucket, source_blob_name, "to overwrite")
        og_destination_blob = self._create_test_blob(self.versioned_bucket, destination_blob_name, "to be overwritten")
        destination_blob = copy_blob(
            self.versioned_bucket,
            source_blob_name,
            self.versioned_bucket,
            destination_blob_name,
            overwrite=True,
        )

        with destination_blob.open("r") as fp:
            content = fp.read()

        self.assertEqual(content, "to overwrite")
        self.assertNotEqual(og_destination_blob.generation, destination_blob.generation)

    def test_copy_blob_handles_missing(self):
        """Test that overwrite is prevented by default"""

        source_blob_name = self._prefix_blob_name("test_copy_blob_prevents_overwrite.to_overwrite.txt")
        destination_blob_name = self._prefix_blob_name("test_copy_blob_prevents_overwrite.to_be_overwritten.txt")

        with self.assertRaises(MissingBlobError):
            copy_blob(self.bucket, source_blob_name, self.bucket, destination_blob_name)

    def test_delete_blob(self):
        """Test that deletion works"""
        blob_name = self._prefix_blob_name("test_delete_blob.to_delete.txt")
        blob = self._create_test_blob(self.bucket, blob_name)
        self.assertTrue(blob.exists())
        delete_blob(self.bucket, blob_name)
        self.assertFalse(blob.exists())

    def test_delete_versioned_blob(self):
        """Test that deletion works as intended on versioned objects
        In versioned objects, the blob should record when it was deleted.
        Only if passed a specific generation number should the blob actually be removed
        """
        # Prepare a blob for deletion
        blob_name = self._prefix_blob_name("test_delete_versioned_blob.to_delete.txt")
        blob = self._create_test_blob(self.versioned_bucket, blob_name)
        self.assertTrue(blob.exists())
        self.assertIsNone(blob.time_deleted)

        # Delete the versioned blob, without specifying generation...
        delete_blob(self.versioned_bucket, blob_name)
        blob.reload()
        self.assertIsNotNone(blob.time_deleted)

        # Repeat, specifying generation to ensure removal of the actual object...
        delete_blob(self.versioned_bucket, blob_name, generation=blob.generation)
        self.assertFalse(blob.exists())

    def test_delete_missing_blob(self):
        """Test that deletion works in the event of a missing blob"""
        blob_name = self._prefix_blob_name("test_delete_missing_blob.txt")
        # Don't create the blob in cloud, just locally so we can use the exists() method
        blob = storage.Blob(name=blob_name, bucket=self.bucket)
        self.assertFalse(blob.exists())
        delete_blob(self.bucket, blob_name, ignore_missing=True)
        self.assertFalse(blob.exists())
        with self.assertRaises(MissingBlobError):
            delete_blob(self.bucket, blob_name)

    def test_get_generations(self):
        blob_name = self._prefix_blob_name("test_get_generations.txt")
        first_version = self._create_test_blob(
            self.versioned_bucket,
            blob_name,
            content="first generation",
        )
        second_version = self._create_test_blob(
            self.versioned_bucket,
            blob_name,
            content="second generation",
        )
        # A blob whose name merely shares the prefix is not a generation
        # of the blob under test, and must be excluded.
        self._create_test_blob(self.versioned_bucket, f"{blob_name}.bak", content="prefix sibling")
        blobs = get_generations(self.versioned_bucket, blob_name)
        generations = [blob.generation for blob in blobs]
        self.assertEqual(generations, [first_version.generation, second_version.generation])


class TestStorageOperationsWithDatabase(StorageOperationsMixin, TestCase):
    def test_uploaded_blob(self):
        """Ensure that test_uploaded_blob will upload a blob and leave it there"""

        # Create a local file to upload
        with tempfile.TemporaryDirectory() as tmpdir:
            local_path = os.path.join(tmpdir, "test_file.txt")
            with open(local_path, "w"):
                pass  # Create an empty file

            self.assertTrue(os.path.exists(local_path))

            # Test with no destination path
            instance = ExampleBlobFieldModel()
            field_name = "blob"
            with uploaded_blob(instance, field_name, local_path) as value:
                instance.blob = value
                instance.save()
            assert get_blob(instance, "blob").exists()

            # Test with a file-like
            instance = ExampleBlobFieldModel()
            field_name = "blob"
            with open(local_path, "rb") as local_fp:
                with uploaded_blob(instance, field_name, local_fp) as value:
                    instance.blob = value
                    instance.save()
            assert get_blob(instance, "blob").exists()

            # Test raises exception on not implemented yet
            with self.assertRaises(NotImplementedError):
                instance2 = ExampleBlobFieldModel()
                with uploaded_blob(instance2, field_name, local_path, delete_on_exit=True) as value:
                    instance2.blob = value
                    instance2.save()


class FakeBlob:
    def __init__(self, name, generation=None, time_created=None, missing=False):
        self.name = name
        self.generation = generation
        self.time_created = time_created
        self.missing = missing

    def reload(self):
        if self.missing:
            raise NotFound("missing")


class FakeBucket:
    def __init__(self, name="bucket", source_blob=None, listed=None):
        self.name = name
        self.source_blob = source_blob
        self.listed = listed or []
        self.copied = []
        self.deleted = []
        self.client = mock.Mock()
        self.client.list_blobs.return_value = self.listed

    def blob(self, name):
        return self.source_blob

    def copy_blob(self, blob, destination_bucket, new_name, **kwargs):
        self.copied.append((blob, destination_bucket, new_name, kwargs))
        return FakeBlob(new_name, generation=999)

    def delete_blob(self, name, generation=None):
        self.deleted.append((name, generation))

    def list_blobs(self, prefix=None, versions=False):
        self.listed_with = (prefix, versions)
        return self.listed


class TestStorageOperationsUnit(SimpleTestCase):
    """Unit tests for the generation handling, without a live bucket"""

    def test_move_copies_and_deletes_the_same_generation(self):
        source = FakeBlob("source.txt", generation=123)
        bucket = FakeBucket(source_blob=source)

        copy_blob(bucket, "source.txt", bucket, "destination.txt", move=True)

        self.assertEqual(bucket.copied[0][3]["source_generation"], 123)
        self.assertEqual(bucket.deleted, [("source.txt", 123)])

    def test_copy_without_move_does_not_delete_source(self):
        source = FakeBlob("source.txt", generation=123)
        bucket = FakeBucket(source_blob=source)

        copy_blob(bucket, "source.txt", bucket, "destination.txt")

        self.assertEqual(bucket.copied[0][3]["source_generation"], 123)
        self.assertEqual(bucket.deleted, [])

    def test_copy_missing_source_raises_missing_blob_error(self):
        source = FakeBlob("source.txt", missing=True)
        bucket = FakeBucket(source_blob=source)

        with self.assertRaises(MissingBlobError):
            copy_blob(bucket, "source.txt", bucket, "destination.txt", move=True)

        self.assertEqual(bucket.copied, [])
        self.assertEqual(bucket.deleted, [])

    def test_get_generations_exact_name_sorted_by_generation(self):
        listed = [
            FakeBlob("a.txt", generation=30),
            FakeBlob("a.txt.bak", generation=20),
            FakeBlob("a.txt", generation=10),
        ]
        bucket = FakeBucket(name="versioned", listed=listed)

        generations = get_generations(bucket, "a.txt")

        bucket.client.list_blobs.assert_called_once_with("versioned", versions=True, prefix="a.txt")
        self.assertEqual([blob.generation for blob in generations], [10, 30])

    def test_cleanup_tmp_files_deletes_each_version_by_generation(self):
        now = datetime.now(timezone.utc)
        old_noncurrent = FakeBlob("_tmp/old", generation=11, time_created=now - timedelta(hours=25))
        old_live = FakeBlob("_tmp/old", generation=12, time_created=now - timedelta(hours=25))
        young = FakeBlob("_tmp/young", generation=13, time_created=now - timedelta(hours=1))
        bucket = FakeBucket(listed=[old_noncurrent, old_live, young])
        store = mock.Mock(bucket=bucket)

        with mock.patch("django_gcp.management.commands.cleanup_tmp_files.GoogleCloudStorage", return_value=store):
            call_command("cleanup_tmp_files", "default", "--delete")

        self.assertEqual(bucket.listed_with, ("_tmp", True))
        self.assertEqual(bucket.deleted, [("_tmp/old", 11), ("_tmp/old", 12)])

    def test_cleanup_tmp_files_dry_run_deletes_nothing(self):
        now = datetime.now(timezone.utc)
        old = FakeBlob("_tmp/old", generation=11, time_created=now - timedelta(hours=25))
        bucket = FakeBucket(listed=[old])
        store = mock.Mock(bucket=bucket)

        with mock.patch("django_gcp.management.commands.cleanup_tmp_files.GoogleCloudStorage", return_value=store):
            call_command("cleanup_tmp_files", "default")

        self.assertEqual(bucket.listed_with, ("_tmp", True))
        self.assertEqual(bucket.deleted, [])
