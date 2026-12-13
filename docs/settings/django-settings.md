# Django settings

This page indexes every Django setting read by `django-gcp`, grouped by module. Each row
links to the full description in the relevant part of the documentation; the table itself
holds only the type and default. Configuration read from the process environment rather than
from Django settings is indexed separately in
[Environment variables](environment-variables.md).

!!! note

    Contributors: any setting added or updated must be fully described in the relevant module
    page **and** cross-referenced as a row here. See the
    [documentation conventions](../conventions/documentation.md).

## Root level

These settings span the library; each row links to the full description.

| Setting                              | Type               | Default                       | Details                                                                                       |
| ------------------------------------ | ------------------ | ----------------------------- | --------------------------------------------------------------------------------------------- |
| `GCP_PROJECT_ID`                     | `string` or `None` | `None`                        | [Getting started](../getting-started.md#gcp_project_id)                                       |
| `GCP_CREDENTIALS`                    | credentials object | `None`                        | [Getting started](../getting-started.md#gcp_credentials)                                      |
| `GCP_INVOKER_SERVICE_ACCOUNT_EMAILS` | `list`             | absent (all callers rejected) | [Authenticating endpoints](../authentication/endpoints.md#gcp_invoker_service_account_emails) |

## Storage

Most storage configuration is per-store, passed via the `OPTIONS` dict for each alias in
Django's `STORAGES` setting; those options are described in
[Storage settings options](../services/storage.md#storage-settings-options). Among them,
[`dangerous_sign_with_private_key`](../services/storage.md#dangerous_sign_with_private_key)
(`boolean`, default `False`) selects how the store [signs URLs](../services/storage.md#signing-urls).
The following module-level settings also apply.

| Setting                                              | Type               | Default   | Details                                                                |
| ---------------------------------------------------- | ------------------ | --------- | ---------------------------------------------------------------------- |
| `GCP_STORAGE_OVERRIDE_BLOBFIELD_VALUE`               | `boolean`          | `False`   | [Storage](../services/storage.md#gcp_storage_override_blobfield_value) |
| `GCP_STORAGE_BLOBFIELD_MAX_SIZE_BYTES`               | `integer`          | unlimited | [Storage](../services/storage.md#gcp_storage_blobfield_max_size_bytes) |
| `GCP_STORAGE_OVERRIDE_GET_DESTINATION_PATH_CALLBACK` | callable or `None` | `None`    | [Storage](../services/storage.md#test-only-callback-overrides)         |
| `GCP_STORAGE_OVERRIDE_UPDATE_ATTRIBUTES_CALLBACK`    | callable or `None` | `None`    | [Storage](../services/storage.md#test-only-callback-overrides)         |

## Events

| Setting                                     | Type      | Default                    | Details                                                                   |
| ------------------------------------------- | --------- | -------------------------- | ------------------------------------------------------------------------- |
| `BASE_URL`                                  | `string`  | required for absolute URLs | [Events](../services/events.md#generating-endpoint-urls)                  |
| `GCP_EVENTS_INVOKER_SERVICE_ACCOUNT_EMAILS` | `list`    | absent (shared fallback)   | [Events](../services/events.md#gcp_events_invoker_service_account_emails) |
| `GCP_EVENTS_DISABLE_AUTH`                   | `boolean` | `False`                    | [Events](../services/events.md#gcp_events_disable_auth)                   |

## Tasks

| Setting                                    | Type               | Default                  | Details                                                                                  |
| ------------------------------------------ | ------------------ | ------------------------ | ---------------------------------------------------------------------------------------- |
| `GCP_TASKS_DEFAULT_QUEUE_NAME`             | `string`           | required                 | [Tasks settings](../services/tasks/settings.md#gcp_tasks_default_queue_name)             |
| `GCP_TASKS_DOMAIN`                         | `string`           | required                 | [Tasks settings](../services/tasks/settings.md#gcp_tasks_domain)                         |
| `GCP_TASKS_RESOURCE_AFFIX`                 | `string`           | `None`                   | [Tasks settings](../services/tasks/settings.md#gcp_tasks_resource_affix)                 |
| `GCP_TASKS_REGION`                         | `string`           | `"europe-west1"`         | [Tasks settings](../services/tasks/settings.md#gcp_tasks_region)                         |
| `GCP_TASKS_DELIMITER`                      | `string`           | `"--"`                   | [Tasks settings](../services/tasks/settings.md#gcp_tasks_delimiter)                      |
| `GCP_TASKS_EAGER_EXECUTE`                  | `boolean`          | `False`                  | [Tasks settings](../services/tasks/settings.md#gcp_tasks_eager_execute)                  |
| `GCP_TASKS_DISABLE_EXECUTE`                | `boolean`          | `False`                  | [Tasks settings](../services/tasks/settings.md#gcp_tasks_disable_execute)                |
| `GCP_TASKS_EMULATOR_TARGET`                | `string` or `None` | `None`                   | [Tasks settings](../services/tasks/settings.md#gcp_tasks_emulator_target)                |
| `GCP_TASKS_INVOKER_SERVICE_ACCOUNT_EMAILS` | `list`             | absent (shared fallback) | [Tasks settings](../services/tasks/settings.md#gcp_tasks_invoker_service_account_emails) |
| `GCP_TASKS_DISABLE_AUTH`                   | `boolean`          | `False`                  | [Tasks settings](../services/tasks/settings.md#gcp_tasks_disable_auth)                   |

## Workflows

| Setting                                        | Type   | Default                  | Details                                                                                        |
| ---------------------------------------------- | ------ | ------------------------ | ---------------------------------------------------------------------------------------------- |
| `GCP_WORKFLOWS_INVOKER_SERVICE_ACCOUNT_EMAILS` | `list` | absent (shared fallback) | [Workflows usage](../services/workflows/usage.md#gcp_workflows_invoker_service_account_emails) |

## Logs

| Setting                            | Type     | Default                      | Details                                     |
| ---------------------------------- | -------- | ---------------------------- | ------------------------------------------- |
| `GCP_ERROR_REPORTING_SERVICE_NAME` | `string` | required for Error Reporting | [Logs](../services/logs.md#error-reporting) |
