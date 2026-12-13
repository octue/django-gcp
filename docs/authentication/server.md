# Authenticating the server

The server authenticates to Google Cloud as a service account. `django-gcp` uses
[Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials)
(ADCs), so it reads whichever credentials the environment provides and needs no
authentication settings of its own in most deployments.

Prefer credentials that hold no private key. Every part of the library works without one,
including [signing URLs for storage](../services/storage.md#signing-urls), which by default is
done through a Google API instead of with a key. A service account key file is supported, and
is only required if you choose
[private key signing](../services/storage.md#private-key-signing) for performance reasons.

## Create a service account

In most cases the default service accounts are not sufficient to read, write, and sign files in
GCS, so you will need to create a dedicated service account:

- Create a service account ([Google's guide](https://cloud.google.com/iam/docs/service-accounts-create)).
- Make sure the service account has access to the bucket and appropriate permissions
  ([using IAM permissions](https://cloud.google.com/storage/docs/access-control/using-iam-permissions)).
- If the server signs URLs (any store holding private files does), grant the service account
  the `roles/iam.serviceAccountTokenCreator` role on itself and enable the IAM Service Account
  Credentials API, as described in
  [Keyless signing](../services/storage.md#keyless-signing-default).

## On GCP infrastructure

The library reads the credentials provided by Google Cloud infrastructure. Ensure your service
account is the one used by the deployed Cloud Run, GKE, or GCE instance. No key file and no
further configuration are needed.

## On GitHub Actions

You may need to use the library on infrastructure external to Google, for example running
`collectstatic` within a GitHub Actions release flow, or running integration tests.

Use [Workload Identity Federation](https://cloud.google.com/blog/products/identity-security/enabling-keyless-authentication-from-github-actions),
which is made straightforward by [Google's official GitHub Actions](https://github.com/google-github-actions),
and do not inject a service account JSON file into the workflow. Configure the federation to
impersonate a service account (the `service_account` input of `google-github-actions/auth`),
because signing URLs requires the credentials to identify a service account. This repository's
own [test workflow](https://github.com/octue/django-gcp/blob/main/.github/workflows/ci.yml)
and [terraform configuration](https://github.com/octue/django-gcp/tree/main/terraform) are a
working example.

## Locally

Impersonate a service account, so that no key file exists on your machine:

```shell
gcloud auth application-default login --impersonate-service-account=my-server@my-project.iam.gserviceaccount.com
```

Your user account needs the `roles/iam.serviceAccountTokenCreator` role on that service
account. If you are developing in a container (like a VS Code devcontainer), run the command
inside the container, or mount your `gcloud` configuration directory into it.

Credentials for your own user account, created without `--impersonate-service-account`, work
for everything except signing URLs, because a signature must be made by a service account.

## Using a service account key file

!!! danger

    Google advises against service account keys: see its
    [best practices for managing service account keys](https://cloud.google.com/iam/docs/best-practices-for-managing-service-account-keys).
    A key file is a long-lived credential, and anyone who obtains it can act as the service
    account until the key is revoked. Use one only if you need
    [private key signing](../services/storage.md#private-key-signing).

To authenticate with a key file:

- Create a service account key and download the `your-project-XXXXX.json` file.
- Set the `GOOGLE_APPLICATION_CREDENTIALS` environment variable to the path of the JSON file.
- If you are developing in a container, bind-mount the file into the container from somewhere
  else on your local system.

A key file alone does not change how URLs are signed. Stores sign through the IAM API unless
you set [`dangerous_sign_with_private_key`](../services/storage.md#dangerous_sign_with_private_key)
on them.

Do not store the key file in your project, to prevent accidentally committing it or building
it into a Docker image layer. If you must keep it within your project, name the file
`gha-creds-<whatever>.json` and make sure that `gha-creds-*` is in your `.gitignore` and
`.dockerignore` files.
