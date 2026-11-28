import json

from django.contrib import admin
from django.http import Http404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.safestring import SafeString
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import JsonLexer

from .models import Category, Header, Hoard
from .sessions import build_session


@admin.register(Hoard)
class HoardAdmin(admin.ModelAdmin):
    list_display = (
        "recorded",
        "formatted_name",
        "category",
        "session_link",
    )

    _formatters = {}

    readonly_fields = ("pretty_json", "formatted_name", "session_link")

    def get_urls(self):
        return [
            path(
                "session/<str:session_id>/",
                self.admin_site.admin_view(self.session_view),
                name="hoarder_hoard_session",
            ),
        ] + super().get_urls()

    def session_view(self, request, session_id):
        summary = build_session(session_id)
        if summary is None:
            raise Http404("Unknown session")
        context = {
            **self.admin_site.each_context(request),
            "title": f"Session {session_id}",
            "opts": self.model._meta,
            "summary": summary,
        }
        return TemplateResponse(request, "admin/hoarder/hoard/session.html", context)

    @admin.display(description="Session")
    def session_link(self, o):
        session = o.data.get("session.id") if isinstance(o.data, dict) else None
        if not session:
            return "—"
        url = reverse("admin:hoarder_hoard_session", args=[session])
        return format_html(
            '<a href="{}" title="{}">{}</a>', url, session, f"{session[:8]}…"
        )

    @admin.display(description="Model")
    def formatted_name(self, o):
        return o.data.get("gen_ai.request.model")

    @admin.display(description="Data")
    def pretty_json(self, instance):
        """Function to display pretty version of our data"""

        # Convert the data to sorted, indented JSON
        response = json.dumps(
            instance.expanded_data(), sort_keys=True, indent=2
        )  # <-- your field here

        # Truncate the data. Alter as needed
        response = response[:3_500_000]

        # Get the Pygments formatter
        formatter = HtmlFormatter(style="colorful")

        # Highlight the data
        response = highlight(response, JsonLexer(), formatter)

        # Get the stylesheet
        style = "<style>" + formatter.get_style_defs() + "</style>"

        # Safe the output
        return SafeString(style + response)

    @admin.display(description="Data")
    def data_excerpt(self, obj):
        if len(str(obj.data)) > 127:
            ret = str(obj.data)[:127] + "..."
        else:
            ret = str(obj.data)
        return SafeString("<code>" + ret + "</code>")


class HeaderInline(admin.TabularInline):
    model = Header
    extra = 0

    readonly_fields = ("key", "value_truc")

    @admin.display(description="Value")
    def value_truc(self, obj):
        if len(obj.value) > 32:
            return obj.value[:12] + "..."
        return "..."


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name",)
    inlines = [HeaderInline]
    prepopulated_fields = {"slug": ("name",)}
