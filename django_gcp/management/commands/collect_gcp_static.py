"""Collect static files into a Cloud Storage bucket with one listing and parallel uploads"""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import mimetypes
import os

from django.contrib.staticfiles.finders import get_finders
from django.contrib.staticfiles.management.commands.collectstatic import Command as CollectStaticCommand
from django.core.management.base import CommandError

from django_gcp.storage.gcloud import CONTENT_ENCODING, CONTENT_TYPE, GoogleCloudStorage

SOURCE_MD5_METADATA_KEY = "django-gcp-source-md5"
DEFAULT_WORKERS = 8


class Command(CollectStaticCommand):
    """Collect static files into a ``GoogleCloudStorage`` bucket

    Django's own ``collectstatic`` treats the destination store one file at a time: for every
    static file it asks the store whether the file exists and when it was modified, which is
    one Cloud Storage request per file even where nothing has changed, and its ``--clear``
    option cannot delete files beneath directories, because Cloud Storage has no directories
    for it to descend into.

    This command instead lists the bucket once, without a delimiter, and decides from that
    listing which files to skip, upload and delete. A file is skipped where the MD5 hash of
    its source equals the hash of the stored object, so modification times (which are
    unreliable in container builds) play no part. Uploads and deletions run concurrently.
    Clearing prunes only the objects that are no longer collected, and does so after the
    uploads complete, so a live site is never left without its static files.
    """

    help = "Collect static files into a Google Cloud Storage bucket, listing the bucket once."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--workers",
            type=int,
            default=DEFAULT_WORKERS,
            help="The number of files to upload or delete concurrently (default: %(default)s).",
        )
        parser.add_argument(
            "--prune",
            action="store_true",
            help="Delete objects that are no longer collected, after uploading. "
            "This is what --clear does in this command; the two options are equivalent.",
        )

    def set_options(self, **options):
        super().set_options(**options)
        self.workers = options.get("workers", DEFAULT_WORKERS)
        # Clearing is pruning: only objects that are no longer collected are deleted, and
        # only once the uploads have completed, rather than everything being deleted first.
        self.clear = self.clear or options.get("prune", False)

    def handle(self, **options):
        self.set_options(**options)
        self._check_options()

        if self.interactive:
            message = f"\nYou have requested to collect static files into the bucket '{self.storage.bucket_name}'.\n"
            if self.clear:
                message += "Objects that are no longer collected will be DELETED after uploading.\n"
            else:
                message += "This will overwrite existing files!\n"
            message += "Are you sure you want to do this?\n\nType 'yes' to continue, or 'no' to cancel: "
            if input(message) != "yes":
                raise CommandError("Collecting static files cancelled.")

        collected = self.collect()

        if self.verbosity >= 1:
            deleted_count = len(collected["deleted"])
            modified_count = len(collected["modified"])
            unmodified_count = len(collected["unmodified"])
            skipped_count = len(collected["skipped"])
            return ("\n%(deleted)s%(modified_count)s %(identifier)s copied%(unmodified)s%(skipped)s.") % {
                "deleted": (
                    "%s static file%s deleted, " % (deleted_count, "" if deleted_count == 1 else "s")
                    if deleted_count > 0
                    else ""
                ),
                "modified_count": modified_count,
                "identifier": "static file" if modified_count == 1 else "static files",
                "unmodified": ", %s unmodified" % unmodified_count if collected["unmodified"] else "",
                "skipped": ", %s skipped due to conflict" % skipped_count if collected["skipped"] else "",
            }
        return None

    def _check_options(self):
        if self.workers < 1:
            raise CommandError("--workers must be at least 1.")
        if self.symlink:
            raise CommandError("Can't symlink to a remote destination.")
        if not isinstance(self.storage, GoogleCloudStorage):
            raise CommandError(
                "collect_gcp_static requires the 'staticfiles' store to be a GoogleCloudStorage "
                f"(for example GoogleCloudStaticStorage), but it is a {type(self.storage).__name__}. "
                "Use Django's collectstatic command for other stores."
            )
        if self.post_process and hasattr(self.storage, "post_process"):
            raise CommandError(
                "collect_gcp_static does not support stores that post-process collected files, "
                f"and {type(self.storage).__name__} defines post_process. Run with "
                "--no-post-process to collect the files without post-processing, or use "
                "Django's collectstatic command."
            )

    @property
    def _prefix(self):
        """The blob name prefix beneath which the store keeps its files"""
        location = self.storage.settings.location.strip("/")
        return f"{location}/" if location else ""

    def _list_existing(self):
        """List the bucket once, returning the blobs beneath the store location by relative name"""
        existing = {}
        for blob in self.storage.bucket.list_blobs(prefix=self._prefix, delimiter=None):
            relative_name = blob.name[len(self._prefix) :]
            if relative_name:
                existing[relative_name] = blob
        return existing

    def _found_files(self):
        """Return the static files to collect, by destination path, as (source storage, source path)"""
        found_files = {}
        for finder in get_finders():
            for path, storage in finder.list(self.ignore_patterns):
                if getattr(storage, "prefix", None):
                    prefixed_path = os.path.join(storage.prefix, path)
                else:
                    prefixed_path = path
                prefixed_path = prefixed_path.replace(os.sep, "/")

                if prefixed_path not in found_files:
                    found_files[prefixed_path] = (storage, path)
                else:
                    self.skipped_files.append(prefixed_path)
                    self.log(
                        "Found another file with the destination path '%s'. It "
                        "will be ignored since only the first encountered file "
                        "is collected. If this is not what you want, make sure "
                        "every static file has a unique path." % prefixed_path,
                        level=2,
                    )
        return found_files

    @staticmethod
    def _source_hash(source_storage, path):
        """Return the MD5 hex digest and size of a source file"""
        digest = hashlib.md5()
        size = 0
        with source_storage.open(path, "rb") as source_file:
            for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size

    def _is_unmodified(self, blob, source_md5, content_type):
        """Return True where the stored object already holds the source contents

        The hash recorded in the object's metadata at upload time is authoritative, and is
        the only comparison available where the stored bytes are compressed. Failing that,
        the MD5 hash that Cloud Storage reports for the object is compared, which covers
        objects uploaded by Django's collectstatic command. An object for which Cloud
        Storage reports no MD5 (a composite object) and which carries no recorded hash is
        uploaded again, after which the recorded hash lets it be skipped.
        """
        metadata = blob.metadata or {}
        if metadata.get(SOURCE_MD5_METADATA_KEY) == source_md5:
            return True
        if blob.content_encoding not in (None, "identity") or self._will_gzip(content_type, {}):
            return False
        if not blob.md5_hash:
            return False
        return blob.md5_hash == base64.b64encode(bytes.fromhex(source_md5)).decode()

    def _will_gzip(self, content_type, blob_params):
        """Return True where an upload of this content type would be compressed, as in ``_save``"""
        return bool(
            self.storage.settings.gzip
            and content_type in self.storage.settings.gzip_content_types
            and CONTENT_ENCODING not in blob_params
        )

    def _upload(self, prefixed_path, source_storage, path, source_md5, size):
        """Upload one file, honouring the store options that ``GoogleCloudStorage._save`` applies"""
        content_type = mimetypes.guess_type(prefixed_path)[0]
        with source_storage.open(path, "rb") as content:
            content.name = prefixed_path
            blob_params = self.storage.get_object_parameters(content)
            predefined_acl = blob_params.pop("acl", self.storage.settings.default_acl)
            content_type = blob_params.pop(CONTENT_TYPE, content_type)

            # get_object_parameters does not carry metadata or custom_time configured in the
            # store's object_parameters through, so merge them here rather than dropping them.
            configured = self.storage.settings.object_parameters
            metadata = {**configured.get("metadata", {}), **blob_params.pop("metadata", {})}
            metadata[SOURCE_MD5_METADATA_KEY] = source_md5
            if blob_params.get("custom_time") is None and configured.get("custom_time") is not None:
                blob_params["custom_time"] = configured["custom_time"]

            gzipped = self._will_gzip(content_type, blob_params)
            if gzipped:
                content = self.storage._compress_content(content)  # pylint: disable=protected-access
                blob_params[CONTENT_ENCODING] = "gzip"
                size = None

            blob = self.storage.bucket.blob(
                f"{self._prefix}{prefixed_path}",
                chunk_size=self.storage.settings.blob_chunk_size,
            )
            for prop, val in blob_params.items():
                if val is not None:
                    setattr(blob, prop, val)
            blob.metadata = metadata
            blob.upload_from_file(
                content,
                # The source has just been opened, and the compressing wrapper cannot seek
                rewind=not gzipped,
                size=size,
                content_type=content_type,
                predefined_acl=predefined_acl,
            )

    def _run_concurrently(self, work, description):
        """Run (name, callable) pairs concurrently, raising a CommandError for the first failure"""
        if not work:
            return
        failures = []
        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            futures = {executor.submit(task): name for name, task in work}
            for future, name in futures.items():
                try:
                    future.result()
                except Exception as error:  # pylint: disable=broad-exception-caught
                    failures.append((name, error))
        if failures:
            name, error = failures[0]
            raise CommandError(f"Failed to {description} '{name}': {error}") from error

    def collect(self):
        """Perform the bulk of the work, split off from handle() to facilitate testing"""
        self._check_options()

        found_files = self._found_files()
        existing = self._list_existing()

        uploads = []
        for prefixed_path, (source_storage, path) in found_files.items():
            source_md5, size = self._source_hash(source_storage, path)
            content_type = mimetypes.guess_type(prefixed_path)[0]
            blob = existing.get(prefixed_path)
            if blob is not None and self._is_unmodified(blob, source_md5, content_type):
                self.unmodified_files.append(prefixed_path)
                self.log("Skipping '%s' (not modified)" % path)
            else:
                self.copied_files.append(prefixed_path)
                if self.dry_run:
                    self.log("Pretending to copy '%s'" % path, level=1)
                else:
                    self.log("Copying '%s'" % path, level=2)
                    uploads.append(
                        (
                            prefixed_path,
                            lambda p=prefixed_path, s=source_storage, src=path, h=source_md5, n=size: self._upload(
                                p, s, src, h, n
                            ),
                        )
                    )

        if not self.dry_run:
            self._run_concurrently(uploads, "upload")

        if self.clear:
            # Prune after uploading, so the bucket always holds a complete set of files.
            orphans = sorted(set(existing) - set(found_files))
            self.deleted_files.extend(orphans)
            deletions = []
            for orphan in orphans:
                if self.dry_run:
                    self.log("Pretending to delete '%s'" % orphan, level=1)
                else:
                    self.log("Deleting '%s'" % orphan, level=2)
                    deletions.append(
                        (orphan, lambda name=orphan: self.storage.bucket.delete_blob(f"{self._prefix}{name}"))
                    )
            if not self.dry_run:
                self._run_concurrently(deletions, "delete")

        return {
            "modified": self.copied_files,
            "unmodified": self.unmodified_files,
            "post_processed": self.post_processed_files,
            "skipped": self.skipped_files,
            "deleted": self.deleted_files,
        }
