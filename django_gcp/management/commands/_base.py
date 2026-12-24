import abc

from django.apps import apps
from django.core.management.base import BaseCommand as DjangoBaseCommand


class BaseCommand(DjangoBaseCommand, abc.ABC):
    """A BaseCommand with additional helpers for task-related management commands"""

    @property
    def task_manager(self):
        """Return the task manager via the app configuration"""
        return apps.get_app_config("django_gcp").task_manager
