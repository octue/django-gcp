from collections.abc import Callable
import json

from django.forms import Widget

from .operations import UNLIMITED_MAX_SIZE

DEFAULT_ACCEPT_MIMETYPE = "*/*"


class CloudObjectWidget(Widget):
    """A widget allowing upload of a file directly to cloud storage

    Must be placed in a form context. On submission of the form,
    upload is started. The submission is intercepted and re-triggered
    on completion of the upload.

    :param signed_ingress_url: A signed URL to which the browser uploads the file. Give this where the URL is already signed; it is rendered as given for as long as the widget lives
    :param get_signed_ingress_url: A callable taking no arguments, which returns the signed URL to which the browser uploads the file. It is called each time the URL is read (so each time the widget is rendered), which keeps the URL from being signed before it is needed and from expiring while the widget lives on. Give this or ``signed_ingress_url``, not both
    :param max_size_bytes: The maximum size of the uploaded file in bytes, 0 for no limit
    :param ingress_path: The path within the bucket to which the signed URL uploads
    :param accept_mimetype: The MIME types which the file input accepts
    """

    class Media:
        """Add css and js assets to the template rendering the widget"""

        css = {
            "all": ["django_gcp/cloud_object_widget.css"],
        }
        js = ["django_gcp/cloud_object_widget.js"]

    template_name = "django_gcp/cloud_object_widget.html"

    def __init__(
        self,
        *args,
        signed_ingress_url: str | None = None,
        get_signed_ingress_url: Callable[[], str] | None = None,
        max_size_bytes: int = UNLIMITED_MAX_SIZE,
        ingress_path: str | None = None,
        accept_mimetype: str = DEFAULT_ACCEPT_MIMETYPE,
        **kwargs,
    ) -> None:
        if signed_ingress_url is not None and get_signed_ingress_url is not None:
            raise ValueError("Give CloudObjectWidget either signed_ingress_url or get_signed_ingress_url, not both.")

        super().__init__(*args, **kwargs)
        self._args = args
        self._kwargs = kwargs
        self.accept_mimetype = accept_mimetype
        self.get_signed_ingress_url = get_signed_ingress_url
        self.signed_ingress_url = signed_ingress_url
        self.max_size_bytes = max_size_bytes
        self.ingress_path = ingress_path

    @property
    def signed_ingress_url(self) -> str | None:
        """The signed URL to which the browser uploads the file

        This is the URL which the widget was given or which was last assigned to this
        attribute. Where there is none, it is the result of calling ``get_signed_ingress_url``,
        which is called on every read, so that every read yields a newly signed URL. It is
        None where the widget has neither.
        """
        if self._signed_ingress_url is not None:
            return self._signed_ingress_url
        if self.get_signed_ingress_url is not None:
            return self.get_signed_ingress_url()
        return None

    @signed_ingress_url.setter
    def signed_ingress_url(self, value: str | None) -> None:
        self._signed_ingress_url = value

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["max_size_bytes"] = self.max_size_bytes
        context["signed_ingress_url"] = self.signed_ingress_url
        context["ingress_path"] = self.ingress_path
        context["accept_mimetype"] = self.accept_mimetype

        # Attach these to the instantiated widget in the ModelForm if you
        # want download and console buttons to appear
        if hasattr(self, "console_url"):
            context["console_url"] = self.console_url

        if hasattr(self, "download_url"):
            context["download_url"] = self.download_url

        # Yes I know this is a hack but I've been working on this for weeks and django's a nightmare
        value_or_dict = json.loads(value) or {}
        context["existing_path"] = value_or_dict.get("path", "")
        return context
