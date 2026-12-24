# Creating and using tasks

## Creating tasks

A task is created by subclassing one of the `OnDemandTask`, `PeriodicTask`, or `SubscriberTask`
classes. In each task, the `run` method must be overridden and any relevant class variables
set. See the
[full example implementation](https://github.com/octue/django-gcp/tree/main/tests/server) for
example tasks of each kind.

## Registering tasks

For tasks to be registered, they must be imported in the app's `AppConfig.ready` method. For
example, if the classes are defined in modules in a subpackage of the app called `tasks`, the
app config would look like this:

```python
class ExampleAppConfig(AppConfig):
    """Example (test server) app showing how you would use django-gcp within your own django server"""

    # ...

    def ready(self):
        # Import the tasks only once the app is ready, in order to register them.
        from . import tasks
```

Note that this requires the task classes to be imported in `tasks/__init__.py`.

## Creating scheduler jobs and subscriptions with Terraform

Periodic tasks are triggered by cron jobs in Google Cloud Scheduler, and subscriber tasks are
triggered by Pub/Sub messages arriving at subscriptions. These resources are infrastructure, so
they are not created by django-gcp: define them declaratively in Terraform (or equivalent
infrastructure-as-code), where their state is visible to the tooling that owns it. This also
means the webserver's service account does not need administrative IAM roles at runtime.

A scheduler job for a `PeriodicTask` posts to the task's endpoint, which is the
`GCP_TASKS_DOMAIN` followed by the `tasks/<TaskName>` path. The job's schedule is the task's
`run_every` cron expression, and its body is the JSON payload the task should receive:

```hcl
resource "google_cloud_scheduler_job" "my_periodic_task" {
  name     = "my-periodic-task"
  schedule = "0 * * * *" # the task's run_every value

  http_target {
    http_method = "POST"
    uri         = "https://worker.example.com/tasks/MyPeriodicTask"
    body        = base64encode(jsonencode({}))
  }
}
```

A push subscription for a `SubscriberTask` delivers messages from the task's topic to the
`subscriber-tasks/<TaskName>` endpoint:

```hcl
resource "google_pubsub_subscription" "my_subscriber_task" {
  name  = "my-subscriber-task"
  topic = "my-topic" # the task's topic_id value

  push_config {
    push_endpoint = "https://worker.example.com/subscriber-tasks/MySubscriberTask"
  }
}
```

## Enqueuing on-demand tasks

`OnDemandTask` subclasses are enqueued from your code with their `enqueue()` method (or
`enqueue_later()` to schedule execution for a future time). The payload you pass is delivered
to the task's `run` method by Cloud Tasks via your worker's endpoint.

### Deduplicating tasks

`OnDemandTask` subclasses with the attribute `deduplicate = True` have the special property
that the task cannot be repeated. Deduplication uses both the task name **and** a `short_sha`
of the payload data. That is:

- You can enqueue the same task twice in succession with different payloads.
- If you enqueue the same task with the same payload twice in quick succession, you get a
  `DuplicateTaskError`.
- A duplicate task will fail for around one hour after it is either executed or deleted from
  the queue.

!!! tip

    Deduplicating tasks introduces significant additional latency into the task queue, so do
    not enable it unless you have to.

!!! note

    GCP requires a task ID to deduplicate tasks, and for optimal queue performance the string
    ordering of task IDs should be approximately binomially distributed. `django-gcp` prefixes
    the `short_sha` of the payload to ensure this (as opposed to prefixing the task name, which
    would give a highly non-optimal distribution in N clusters, where N is the number of
    differently-named tasks).

## More information

Have a look at the management commands available, both in `django-gcp` and the
[example app](https://github.com/octue/django-gcp/tree/main/tests/server). If you are having
problems, get in touch by raising an issue on GitHub and we will help you configure your app.
