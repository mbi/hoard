import json
from io import StringIO
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.users.models import User

from .models import Category, Header, Hoard, Session, search_tsquery
from .preprocessing import OPENROUTER_KEYS, flatten_openrouter, messages_sha
from .sessions import build_session


def otlp_trace(messages, completion, session="s1", model="m1"):
    attributes = [
        {"key": "session.id", "value": {"stringValue": session}},
        {
            "key": "span.input",
            "value": {"stringValue": json.dumps({"messages": messages})},
        },
        {
            "key": "span.output",
            "value": {"stringValue": json.dumps({"completion": completion})},
        },
        {"key": "gen_ai.request.model", "value": {"stringValue": model}},
        {
            "key": "span.metadata.openrouter_generation.tokens_prompt",
            "value": {"intValue": 10 * len(messages)},
        },
        {
            "key": "span.metadata.openrouter_generation.tokens_completion",
            "value": {"intValue": 5},
        },
        {
            "key": "trace.metadata.openrouter_generation.usage",
            "value": {"doubleValue": 0.01},
        },
    ]
    return {
        "resourceSpans": [{"scopeSpans": [{"spans": [{"attributes": attributes}]}]}]
    }


def add_one(data):
    return {"value": data["value"] + 1}


def double(data):
    return {"value": data["value"] * 2}


def broken(data):
    raise ValueError("boom")


def returns_list(data):
    return [1, 2]


class CategoryPreprocessorValidationTests(TestCase):
    def test_valid_path_saves(self):
        category = Category(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.tests.add_one"],
        )

        category.save()  # does not raise

        self.assertTrue(Category.objects.filter(pk=category.pk).exists())

    def test_unimportable_path_rejected_on_save_and_clean(self):
        category = Category(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.tests.does_not_exist"],
        )

        with self.assertRaises(ValidationError):
            category.save()
        with self.assertRaisesMessage(ValidationError, "Cannot import preprocessor"):
            category.full_clean()
        self.assertEqual(Category.objects.count(), 0)

    def test_non_callable_path_rejected(self):
        category = Category(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.tests.OPENROUTER_KEYS"],
        )

        with self.assertRaisesMessage(ValidationError, "not callable"):
            category.save()
        self.assertEqual(Category.objects.count(), 0)

    def test_non_list_value_rejected(self):
        category = Category(
            name="OpenRouter",
            slug="orl",
            preprocessors="apps.hoarder.tests.add_one",
        )

        with self.assertRaisesMessage(
            ValidationError, "must be a list of dotted import paths"
        ):
            category.save()
        self.assertEqual(Category.objects.count(), 0)


class FlattenOpenrouterTests(TestCase):
    def otlp(self, spans):
        return {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}

    def attr(self, key, value):
        return {"key": key, "value": value}

    def test_flattens_multi_span_payload(self):
        payload = self.otlp(
            [
                {
                    "name": "LLM Generation",
                    "attributes": [
                        self.attr("session.id", {"stringValue": "sess-1"}),
                        self.attr(
                            "trace.metadata.provider_responses",
                            {"stringValue": '[{"id": "req_1", "status": 200}]'},
                        ),
                        self.attr(
                            "trace.metadata.openrouter_generation.usage",
                            {"doubleValue": 0.00188},
                        ),
                        self.attr(
                            "trace.metadata.openrouter_generation.usage_upstream",
                            {"doubleValue": 0.00188},
                        ),
                        self.attr("span.type", {"stringValue": "generation"}),
                        self.attr(
                            "span.metadata.provider_responses",
                            {"stringValue": '[{"id": "req_1", "status": 200}]'},
                        ),
                        self.attr(
                            "span.metadata.openrouter_generation"
                            ".upstream_raw_response_usage",
                            {"stringValue": '{"prompt_tokens": 10}'},
                        ),
                        self.attr(
                            "span.metadata.openrouter_generation.tokens_prompt",
                            {"intValue": 42547},
                        ),
                        self.attr(
                            "span.metadata.openrouter_generation.tokens_completion",
                            {"intValue": 555},
                        ),
                        self.attr("span.input", {"stringValue": '{"messages": []}'}),
                        self.attr(
                            "span.output",
                            {"stringValue": '{"completion": "hi", "reasoning": null}'},
                        ),
                        self.attr("gen_ai.request.model", {"stringValue": "m1"}),
                        self.attr("gen_ai.response.model", {"stringValue": "m1"}),
                        self.attr("gen_ai.response.id", {"stringValue": "gen-1"}),
                        self.attr(
                            "gen_ai.usage.input_tokens.cached", {"intValue": 53568}
                        ),
                    ],
                },
                {
                    "name": "provider attempt 1: Relace",
                    "attributes": [
                        self.attr("span.type", {"stringValue": "span"}),
                        self.attr(
                            "gen_ai.response.id", {"stringValue": "gen-1:attempt-0"}
                        ),
                    ],
                },
            ]
        )

        result = flatten_openrouter(payload)

        self.assertEqual(
            result.pop("prompt"),
            {"sha": messages_sha([]), "len": 0},
        )
        self.assertEqual(
            result,
            {
                "session.id": "sess-1",
                "trace.metadata.openrouter_generation.usage": 0.00188,
                "trace.metadata.openrouter_generation.usage_upstream": 0.00188,
                "trace.metadata.openrouter_generation.usage_cache": None,
                "span.type": "generation",
                "span.metadata.provider_responses": [{"id": "req_1", "status": 200}],
                "span.metadata.openrouter_generation.upstream_raw_response_usage": {
                    "prompt_tokens": 10
                },
                "span.metadata.openrouter_generation.tokens_prompt": 42547,
                "span.metadata.openrouter_generation.tokens_completion": 555,
                "span.input": {"messages": []},
                "span.output": {"completion": "hi"},
                "gen_ai.request.model": "m1",
                "gen_ai.response.id": "gen-1",
                "gen_ai.usage.input_tokens.cached": 53568,
            },
        )

    def test_empty_resource_spans_yields_all_null(self):
        expected = dict.fromkeys(OPENROUTER_KEYS)
        self.assertEqual(flatten_openrouter({"resourceSpans": []}), expected)

    def test_plain_and_invalid_json_strings_are_kept(self):
        payload = self.otlp(
            [
                {
                    "attributes": [
                        self.attr("span.output", {"stringValue": "plain text"}),
                        self.attr("span.input", {"stringValue": "{not json"}),
                        self.attr("session.id", {"stringValue": ""}),
                    ]
                }
            ]
        )

        result = flatten_openrouter(payload)

        self.assertEqual(result["span.output"], "plain text")
        self.assertEqual(result["span.input"], "{not json")
        self.assertEqual(result["session.id"], "")

    def test_non_dict_payload_passes_through(self):
        self.assertEqual(flatten_openrouter([1, 2]), [1, 2])

    def test_non_otlp_dict_passes_through(self):
        payload = {"event": "click"}
        self.assertEqual(flatten_openrouter(payload), payload)


class PromptDeltaTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name="OpenRouter", slug="orl")

    def record(self, messages, session="sess-1"):
        attributes = [
            {"key": "session.id", "value": {"stringValue": session}},
            {
                "key": "span.input",
                "value": {"stringValue": json.dumps({"messages": messages})},
            },
        ]
        payload = {
            "resourceSpans": [{"scopeSpans": [{"spans": [{"attributes": attributes}]}]}]
        }
        return Hoard.objects.create(
            category=self.category, data=flatten_openrouter(payload)
        )

    def test_second_request_stores_only_appended_messages(self):
        first = self.record([{"role": "system", "content": "sys"}])
        second = self.record(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
            ]
        )

        self.assertEqual(
            second.data["span.input"]["messages"],
            [{"role": "user", "content": "hi"}],
        )
        self.assertEqual(second.data["prompt"]["base"], str(first.pk))
        self.assertEqual(second.data["prompt"]["len"], 2)
        self.assertEqual(
            second.expanded_data()["span.input"]["messages"],
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
            ],
        )

    def test_rewritten_prompt_is_stored_in_full(self):
        self.record([{"role": "user", "content": "a"}])
        second = self.record([{"role": "user", "content": "b"}])

        self.assertNotIn("base", second.data["prompt"])
        self.assertEqual(
            second.data["span.input"]["messages"],
            [{"role": "user", "content": "b"}],
        )

    def test_sessions_do_not_share_prompts(self):
        self.record([{"role": "user", "content": "a"}], session="s1")
        second = self.record(
            [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}],
            session="s2",
        )

        self.assertNotIn("base", second.data["prompt"])
        self.assertEqual(
            second.expanded_data()["span.input"]["messages"],
            [
                {"role": "user", "content": "a"},
                {"role": "user", "content": "b"},
            ],
        )


class CompactHoardsTests(TestCase):
    @staticmethod
    def legacy(messages, session="sess-1"):
        return {
            "session.id": session,
            "span.input": {"messages": messages},
            "span.output": {"completion": "hi", "rawRequest": {"tools": []}},
            "trace.metadata.provider_responses": [{"id": "req_1"}],
            "span.metadata.provider_responses": [{"id": "req_1"}],
            "gen_ai.request.model": "m1",
            "gen_ai.response.model": "m1",
            "gen_ai.response.id": "gen-1",
        }

    def test_rewrites_legacy_rows_once(self):
        category = Category.objects.create(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.preprocessing.flatten_openrouter"],
        )
        first = Hoard.objects.create(
            category=category, data=self.legacy([{"role": "user", "content": "a"}])
        )
        second = Hoard.objects.create(
            category=category,
            data=self.legacy(
                [
                    {"role": "user", "content": "a"},
                    {"role": "assistant", "content": "b"},
                ]
            ),
        )

        call_command("compact_hoards", stdout=StringIO())

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.data["span.output"], {"completion": "hi"})
        self.assertEqual(
            first.data["span.input"]["messages"], [{"role": "user", "content": "a"}]
        )
        self.assertEqual(
            second.data["span.input"]["messages"],
            [{"role": "assistant", "content": "b"}],
        )
        self.assertEqual(second.data["prompt"]["base"], str(first.pk))
        self.assertEqual(
            second.expanded_data()["span.input"]["messages"],
            [
                {"role": "user", "content": "a"},
                {"role": "assistant", "content": "b"},
            ],
        )

        compacted = second.data
        call_command("compact_hoards", stdout=StringIO())
        second.refresh_from_db()
        self.assertEqual(second.data, compacted)


class SessionTranscriptTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.preprocessing.flatten_openrouter"],
        )

    def add(self, messages, completion, session="s1"):
        return Hoard.objects.create(
            category=self.category,
            data=flatten_openrouter(otlp_trace(messages, completion, session)),
        )

    def test_builds_turns_across_appended_prompts(self):
        self.add(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "fix it"},
            ],
            "Let me look.",
        )
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "read", "arguments": '{"path": "x.py"}'},
        }
        self.add(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "fix it"},
                {
                    "role": "assistant",
                    "content": [],
                    "reasoning_content": "need the file",
                    "tool_calls": [call],
                },
                {"role": "tool", "content": "print(1)", "tool_call_id": "call_1"},
            ],
            "Fixed.",
        )

        summary = build_session("s1")

        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["models"], ["m1"])
        first, second = summary["turns"]
        self.assertEqual([m["role"] for m in first["context"]], ["system", "user"])
        self.assertEqual(first["reply"]["text"], "Let me look.")
        self.assertEqual(first["reply"]["reasoning"]["text"], "need the file")
        self.assertEqual(first["reply"]["tool_calls"][0]["name"], "read")
        self.assertEqual(second["context"][0]["role"], "tool")
        self.assertEqual(second["context"][0]["call_name"], "read")
        self.assertEqual(second["reply"]["text"], "Fixed.")

    def test_rewritten_prompt_is_marked_as_rewrite(self):
        self.add([{"role": "user", "content": "a"}], "one")
        self.add([{"role": "user", "content": "b"}], "two")

        summary = build_session("s1")

        self.assertTrue(summary["turns"][1]["rewrite"])
        self.assertEqual(summary["rewrites"], 1)
        self.assertEqual(summary["turns"][1]["context"][0]["text"]["text"], "b")

    def test_interleaved_conversations_are_split_by_system_prompt(self):
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "read", "arguments": "{}"},
        }
        self.add(
            [
                {"role": "system", "content": "main sys"},
                {"role": "user", "content": "do it"},
            ],
            "Looking.",
        )
        self.add(
            [
                {"role": "system", "content": "aux sys"},
                {"role": "user", "content": "extract"},
            ],
            "Memory.",
        )
        self.add(
            [
                {"role": "system", "content": "main sys"},
                {"role": "user", "content": "do it"},
                {
                    "role": "assistant",
                    "content": [],
                    "reasoning_content": "need it",
                    "tool_calls": [call],
                },
                {"role": "tool", "content": "body", "tool_call_id": "call_1"},
            ],
            "Done.",
        )

        summary = build_session("s1")

        self.assertEqual(len(summary["threads"]), 2)
        main, aux = summary["threads"]
        self.assertEqual(main["label"], "main sys")
        self.assertEqual(main["requests"], 2)
        self.assertEqual(aux["label"], "aux sys")
        self.assertEqual(aux["requests"], 1)
        first, second = main["turns"]
        self.assertEqual(first["reply"]["text"], "Looking.")
        self.assertEqual(first["reply"]["reasoning"]["text"], "need it")
        self.assertEqual(first["reply"]["tool_calls"][0]["name"], "read")
        self.assertEqual([m["role"] for m in second["context"]], ["tool"])
        self.assertEqual(second["context"][0]["call_name"], "read")
        self.assertEqual(second["reply"]["text"], "Done.")

    def test_unknown_session_returns_none(self):
        self.assertIsNone(build_session("nope"))

    def test_long_content_is_previewed(self):
        self.add([{"role": "user", "content": "x" * 5000}], "ok")

        summary = build_session("s1")

        item = summary["turns"][0]["context"][0]["text"]
        self.assertTrue(item["truncated"])
        self.assertEqual(item["size"], 5000)

    def test_long_context_is_truncated_to_the_last_messages(self):
        messages = [{"role": "user", "content": f"m{i}"} for i in range(70)]
        self.add(messages, "ok")

        turn = build_session("s1")["turns"][0]

        self.assertEqual(len(turn["context"]), 60)
        self.assertEqual(turn["overflow"], 10)
        self.assertEqual(turn["context_total"], 70)
        self.assertEqual(turn["context"][0]["text"]["text"], "m10")


class SessionViewTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.preprocessing.flatten_openrouter"],
        )
        self.user = User.objects.create_superuser(
            email="staff@example.com", password="pw"
        )
        hoard = Hoard.objects.create(
            category=self.category,
            data=flatten_openrouter(
                otlp_trace(
                    [
                        {"role": "user", "content": "fix the bug"},
                        {"role": "assistant", "content": "on it"},
                    ],
                    "Fixed.",
                )
            ),
        )
        self.url = reverse("admin:hoarder_session_change", args=[hoard.session_id])

    def test_anonymous_is_redirected_to_admin_login(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

    def test_staff_renders_session_transcript(self):
        self.client.force_login(self.user)

        # The admin site requires an OTP-verified session; the gate itself is
        # Django's, so bypass it and exercise our view and template.
        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fix the bug")
        self.assertContains(response, "Fixed.")

    def test_unknown_session_is_404(self):
        self.client.force_login(self.user)

        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            response = self.client.get(
                reverse(
                    "admin:hoarder_session_change",
                    args=["00000000-0000-0000-0000-000000000000"],
                )
            )

        self.assertEqual(response.status_code, 404)

    def test_changelist_links_to_session(self):
        self.client.force_login(self.user)

        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            response = self.client.get(reverse("admin:hoarder_hoard_changelist"))

        self.assertContains(response, self.url)

    def test_session_changelist_lists_sessions(self):
        self.client.force_login(self.user)

        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            response = self.client.get(reverse("admin:hoarder_session_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "s1")
        self.assertContains(response, self.url)

    def test_renders_markdown_and_escapes_raw_html(self):
        Hoard.objects.create(
            category=self.category,
            data=flatten_openrouter(
                otlp_trace(
                    [{"role": "user", "content": "show **bold** and `code`"}],
                    "**done** <script>alert(1)</script>",
                    session="md",
                )
            ),
        )
        self.client.force_login(self.user)

        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            response = self.client.get(
                reverse(
                    "admin:hoarder_session_change",
                    args=[Session.objects.get(key="md").pk],
                )
            )

        self.assertContains(response, "<strong>bold</strong>")
        self.assertContains(response, "<strong>done</strong>")
        self.assertContains(response, "<code>code</code>")
        self.assertNotContains(response, "<script>alert")


class SessionLinkTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.preprocessing.flatten_openrouter"],
        )

    def post(self, session="s1"):
        body = otlp_trace([{"role": "user", "content": "hi"}], "ok", session=session)
        response = self.client.post(
            "/api/hoard/orl",
            data=json.dumps(body),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        return Hoard.objects.get(pk=response.json()["id"])

    def test_creates_and_links_session(self):
        hoard = self.post()

        self.assertEqual(hoard.session.key, "s1")
        self.assertEqual(Session.objects.count(), 1)

    def test_reuses_session_for_same_key(self):
        first = self.post()
        second = self.post()

        self.assertEqual(Session.objects.count(), 1)
        self.assertEqual(first.session_id, second.session_id)

    def test_creates_distinct_sessions_per_key(self):
        first = self.post("s1")
        second = self.post("s2")

        self.assertNotEqual(first.session_id, second.session_id)
        self.assertEqual(Session.objects.count(), 2)

    def test_payload_without_session_id_leaves_fk_null(self):
        response = self.client.post(
            "/api/hoard/orl",
            data=json.dumps({"event": "click"}),
            content_type="application/json",
        )

        hoard = Hoard.objects.get(pk=response.json()["id"])
        self.assertIsNone(hoard.session)
        self.assertEqual(Session.objects.count(), 0)


class SessionCwdTests(TestCase):
    reminder = (
        "<system-reminder>\n"
        " Today: 2026-12-15; current working directory: "
        "'/home/marco/Code/unipop'. Do not repeat this information in your "
        "reply.\n"
        "</system-reminder>"
    )

    def setUp(self):
        self.category = Category.objects.create(
            name="OpenRouter",
            slug="orl",
            preprocessors=["apps.hoarder.preprocessing.flatten_openrouter"],
        )
        self.user = User.objects.create_superuser(
            email="staff@example.com", password="pw"
        )

    def add(self, messages, session="s1", model="m1"):
        return Hoard.objects.create(
            category=self.category,
            data=flatten_openrouter(
                otlp_trace(messages, "ok", session=session, model=model)
            ),
        )

    def test_extracts_last_cwd_segment_and_updates_it(self):
        hoard = self.add([{"role": "user", "content": self.reminder}])
        self.assertEqual(hoard.session.cwd, "unipop")

        changed = self.reminder.replace("/home/marco/Code/unipop", "/work/other/")
        hoard = self.add(
            [
                {"role": "user", "content": self.reminder},
                {"role": "user", "content": changed},
            ]
        )
        hoard.session.refresh_from_db()
        self.assertEqual(hoard.session.cwd, "other")

    def test_extracts_cwd_from_content_parts(self):
        hoard = self.add(
            [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": self.reminder}],
                }
            ]
        )
        self.assertEqual(hoard.session.cwd, "unipop")

    def test_admin_lists_filter_by_available_cwds(self):
        first = self.add([{"role": "user", "content": self.reminder}], session="s1")
        second_reminder = self.reminder.replace("unipop", "curio")
        self.add([{"role": "user", "content": second_reminder}], session="s2")
        self.client.force_login(self.user)

        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            sessions = self.client.get(
                reverse("admin:hoarder_session_changelist"), {"cwd": "unipop"}
            )
            hoards = self.client.get(
                reverse("admin:hoarder_hoard_changelist"), {"cwd": "unipop"}
            )

        self.assertEqual(
            [session.key for session in sessions.context["cl"].result_list], ["s1"]
        )
        self.assertContains(sessions, "?cwd=curio")
        self.assertEqual(
            [str(hoard.pk) for hoard in hoards.context["cl"].result_list],
            [str(first.pk)],
        )
        self.assertContains(hoards, "?cwd=curio")

    def test_hoard_count_links_to_session_hoards(self):
        first = self.add([{"role": "user", "content": "a"}], session="s1")
        self.add([{"role": "user", "content": "b"}], session="s2")
        self.client.force_login(self.user)

        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            sessions = self.client.get(reverse("admin:hoarder_session_changelist"))
            hoards = self.client.get(
                reverse("admin:hoarder_hoard_changelist"),
                {"session__id__exact": first.session_id},
            )

        self.assertContains(
            sessions,
            f"{reverse('admin:hoarder_hoard_changelist')}"
            f"?session__id__exact={first.session_id}",
        )
        self.assertEqual(
            [str(hoard.pk) for hoard in hoards.context["cl"].result_list],
            [str(first.pk)],
        )

    def test_model_filter_lists_and_filters_used_models(self):
        self.add([{"role": "user", "content": "a"}], session="s1", model="m1")
        second = self.add([{"role": "user", "content": "b"}], session="s2", model="m2")
        self.client.force_login(self.user)

        with mock.patch(
            "django_otp.admin.OTPAdminSite.has_permission", return_value=True
        ):
            response = self.client.get(
                reverse("admin:hoarder_hoard_changelist"), {"model": "m2"}
            )

        self.assertEqual(
            [str(hoard.pk) for hoard in response.context["cl"].result_list],
            [str(second.pk)],
        )
        self.assertContains(response, "?model=m1")
        self.assertContains(response, "?model=m2")


class RecordViewTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name="Logs", slug="logs")

    def post(self, slug="logs", body=None, **headers):
        if body is None:
            body = {"key": "value"}
        return self.client.post(
            f"/api/hoard/{slug}",
            data=json.dumps(body),
            content_type="application/json",
            **headers,
        )

    def test_stores_payload_and_returns_id(self):
        response = self.post(body={"event": "click", "count": 3})

        self.assertEqual(response.status_code, 200)
        hoard = Hoard.objects.get(pk=response.json()["id"])
        self.assertEqual(hoard.category, self.category)
        self.assertEqual(hoard.data, {"event": "click", "count": 3})
        self.assertIsNotNone(hoard.recorded)

    def test_stores_nested_json_unchanged(self):
        payload = {"outer": {"inner": [1, "two", None]}, "flag": False}

        response = self.post(body=payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.get(pk=response.json()["id"]).data, payload)

    def test_unknown_slug_returns_404(self):
        response = self.post(slug="missing")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(Hoard.objects.count(), 0)

    def test_get_returns_405(self):
        response = self.client.get("/api/hoard/logs")

        self.assertEqual(response.status_code, 405)
        self.assertEqual(Hoard.objects.count(), 0)

    def test_malformed_json_returns_400(self):
        response = self.client.post(
            "/api/hoard/logs", data="{not json", content_type="application/json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Hoard.objects.count(), 0)

    def test_empty_body_returns_400(self):
        response = self.client.post("/api/hoard/logs")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Hoard.objects.count(), 0)

    def test_missing_required_header_returns_400(self):
        Header.objects.create(category=self.category, key="X-Token", value="secret")

        response = self.post()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Hoard.objects.count(), 0)

    def test_wrong_header_value_returns_400(self):
        Header.objects.create(category=self.category, key="X-Token", value="secret")

        response = self.post(HTTP_X_TOKEN="nope")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Hoard.objects.count(), 0)

    def test_matching_header_is_case_insensitive(self):
        Header.objects.create(category=self.category, key="X-Token", value="secret")

        response = self.post(HTTP_X_TOKEN="secret")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.count(), 1)

    def test_all_required_headers_must_match(self):
        Header.objects.create(category=self.category, key="X-Token", value="secret")
        Header.objects.create(category=self.category, key="X-Other", value="other")

        response = self.post(HTTP_X_TOKEN="secret")
        self.assertEqual(response.status_code, 400)

        response = self.post(HTTP_X_TOKEN="secret", HTTP_X_OTHER="other")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.count(), 1)

    def test_category_without_headers_accepts_any_request(self):
        response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.count(), 1)

    def test_preprocessors_applied_in_configured_order(self):
        self.category.preprocessors = [
            "apps.hoarder.tests.add_one",
            "apps.hoarder.tests.double",
        ]
        self.category.save()

        response = self.post(body={"value": 3})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.get(pk=response.json()["id"]).data, {"value": 8})

        self.category.preprocessors = [
            "apps.hoarder.tests.double",
            "apps.hoarder.tests.add_one",
        ]
        self.category.save()

        response = self.post(body={"value": 3})

        self.assertEqual(Hoard.objects.get(pk=response.json()["id"]).data, {"value": 7})

    def test_failing_preprocessor_is_skipped(self):
        self.category.preprocessors = [
            "apps.hoarder.tests.broken",
            "apps.hoarder.tests.add_one",
        ]
        self.category.save()

        response = self.post(body={"value": 3})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.get(pk=response.json()["id"]).data, {"value": 4})

    def test_unimportable_preprocessor_is_skipped(self):
        # .update() bypasses save(), which rejects unimportable paths.
        Category.objects.filter(pk=self.category.pk).update(
            preprocessors=["apps.hoarder.tests.does_not_exist"]
        )

        response = self.post(body={"value": 3})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.get(pk=response.json()["id"]).data, {"value": 3})

    def test_non_dict_return_is_skipped(self):
        self.category.preprocessors = ["apps.hoarder.tests.returns_list"]
        self.category.save()

        response = self.post(body={"value": 3})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Hoard.objects.get(pk=response.json()["id"]).data, {"value": 3})


class HoardSearchTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name="Search", slug="search")
        self.row = Hoard.objects.create(
            category=self.category,
            data={
                "span.input": {
                    "messages": [
                        {"role": "user", "content": "Prépare le bon cadeau d'achat"}
                    ]
                },
                "span.output": {"completion": "Le programme de fidélité est prêt."},
            },
        )
        self.other = Hoard.objects.create(
            category=self.category,
            data={"span.output": {"completion": "Rien à voir"}},
        )

    def matches(self, term):
        return set(Hoard.objects.search(term).values_list("pk", flat=True))

    def test_matches_prompt_and_completion_text(self):
        self.assertEqual(self.matches("cadeau"), {self.row.pk})
        self.assertEqual(self.matches("fidélité"), {self.row.pk})

    def test_search_is_case_insensitive_and_prefix_matched(self):
        self.assertEqual(self.matches("CADEA"), {self.row.pk})
        self.assertEqual(self.matches("fidélit"), {self.row.pk})
        self.assertEqual(self.matches("cadeaux"), set())

    def test_every_word_must_match(self):
        self.assertEqual(self.matches("cadeau fidélité"), {self.row.pk})
        self.assertEqual(self.matches("cadeau absurde"), set())

    def test_single_letter_terms_are_not_prefix_matched(self):
        # "c++" must not match every word starting with "c", and elisions in
        # "d'achat" must not narrow the search down to nothing.
        self.assertEqual(self.matches("c++"), set())
        self.assertEqual(self.matches("d'achat"), {self.row.pk})

    def test_quotes_and_punctuation_only_separate_words(self):
        # Words are ANDed, so word order is not significant.
        self.assertEqual(self.matches('"programme de fidélité"'), {self.row.pk})
        self.assertEqual(self.matches('"fidélité de programme"'), {self.row.pk})

    def test_underscored_identifiers_become_anded_words(self):
        # A phrase query here makes GIN recheck every payload containing
        # "secret" or "key", which is unusably slow on large payloads.
        self.assertEqual(search_tsquery("SECRET_KEY"), "secret:* & key:*")

    def test_term_without_words_does_not_filter(self):
        self.assertEqual(self.matches("!?."), {self.row.pk, self.other.pk})
