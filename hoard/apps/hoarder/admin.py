import json

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import Http404
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import SafeString
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import JsonLexer

from .models import Category, Header, Hoard, Session
from .sessions import build_session


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ("key", "created", "updated", "hoard_count")
    search_fields = ("key",)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(hoard_count=Count("hoards"))

    @admin.display(description="Hoards", ordering="hoard_count")
    def hoard_count(self, obj):
        return obj.hoard_count

    def has_add_permission(self, request):
        # Sessions are derived from incoming payloads.
        return False

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        session = self.get_object(request, object_id)
        if session is None:
            raise Http404("Unknown session")
        summary = build_session(session.key)
        if summary is None:
            raise Http404("Unknown session")
        context = {
            **self.admin_site.each_context(request),
            "title": f"Session {session.key}",
            "opts": self.model._meta,
            "summary": summary,
        }
        return TemplateResponse(request, "admin/hoarder/hoard/session.html", context)


@admin.register(Hoard)
class HoardAdmin(admin.ModelAdmin):
    list_display = (
        "recorded",
        "formatted_name",
        "category",
        "session_link",
    )

    list_select_related = ("session", "category")

    # Non-empty to show the admin search box. The payload is JSON, so the
    # default field lookups cannot search it: get_search_results does.
    search_fields = ("data",)
    search_help_text = (
        "Full-text search across payloads (prompts, completions, metadata). "
        "Words match from their start and all must match."
    )

    _formatters = {}

    readonly_fields = ("pretty_json", "formatted_name", "session_link")

    def get_search_results(self, request, queryset, search_term):
        return queryset.search(search_term), False

    @admin.display(description="Session")
    def session_link(self, o):
        if o.session_id is None:
            return "—"
        session = o.session.key
        url = reverse("admin:hoarder_session_change", args=[o.session_id])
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
