from django.core.management import get_commands
from django.test import SimpleTestCase

from django_gcp.tasks.manager import TaskManager


class RemovedTaskManagerCommandTest(SimpleTestCase):
    """Scheduler jobs and subscriptions are infrastructure, defined in Terraform."""

    def test_task_manager_command_is_gone(self):
        self.assertNotIn("task_manager", get_commands())

    def test_manager_cannot_create_resources(self):
        manager = TaskManager()
        self.assertFalse(hasattr(manager, "create_scheduler_jobs"))
        self.assertFalse(hasattr(manager, "create_pubsub_subscriptions"))
