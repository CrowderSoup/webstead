"""The theme tools, end to end through /mcp."""
import base64
import hashlib
import json
from unittest.mock import patch
from urllib.parse import urlsplit

from core import theme_store
from core.models import SiteConfiguration, Theme
from core.test_utils import install_test_theme

from .models import McpRequestLog, ThemeUpload
from .tests import PNG, McpTestCase, mcp_request

INDEX = "templates/core/index.html"
BUILTIN = "webstead-default-2026"


def page(marker):
    return f"<!doctype html><html><body><p>{marker}</p></body></html>"


class ThemeToolTests(McpTestCase):
    scopes = ("read", "themes")

    def setUp(self):
        super().setUp()
        install_test_theme("live", activate=True, extra_files=[(INDEX, page("LIVE"))])
        install_test_theme("next", extra_files=[(INDEX, page("NEXT"))])

    def theme(self, slug="live"):
        return Theme.objects.select_related("draft_revision", "published_revision").get(slug=slug)

    def active(self):
        return SiteConfiguration.objects.get().active_theme

    def visit(self, url):
        parts = urlsplit(url)
        return self.client.get(f"{parts.path}?{parts.query}")

    def save(self, slug="live", **arguments):
        return self.ok("save_theme_draft", {"slug": slug, **arguments})

    def confirm(self, name, arguments):
        plan = self.ok(name, arguments)
        self.assertIn("Nothing changed yet", plan["message"])
        return plan, self.ok(name, arguments | {"confirm_token": plan["confirm_token"]})

    # reading

    def test_list_and_get(self):
        self.save(files=[{"path": "static/new.css", "text": "a{}"}], delete=["static/style.css"], note="Try")

        listed = {row["slug"]: row for row in self.ok("list_themes")["themes"]}
        theme = self.ok("get_theme", {"slug": "live"})
        published = self.ok("get_theme", {"slug": "live", "revision": "published"})
        builtin = self.ok("get_theme", {"slug": BUILTIN})

        self.assertEqual({slug: row["active"] for slug, row in listed.items()}, {BUILTIN: False, "live": True, "next": False})
        self.assertEqual((listed["live"]["has_draft"], listed["live"]["published_revision"]), (True, 1))
        self.assertEqual((theme["showing"], theme["published"]["revision"]), ("draft", 1))
        self.assertEqual(theme["draft"]["note"], "Try")
        self.assertEqual(
            theme["draft"]["changes"], {"added": ["static/new.css"], "changed": [], "deleted": ["static/style.css"]}
        )
        self.assertIn(
            {"path": "static/new.css", "bytes": 3, "sha256": hashlib.sha256(b"a{}").hexdigest()}, theme["files"]
        )
        self.assertEqual([row["revision"] for row in theme["revisions"]], [1])
        self.assertEqual(theme["theme_json"]["label"], "Test Theme")
        self.assertTrue(theme["static_url"].endswith(f"/{self.theme().draft_revision_id}/static/"))
        self.assertIn("static/style.css", [row["path"] for row in published["files"]])
        self.assertTrue(builtin["builtin"])
        self.assertIn("templates/base.html", [row["path"] for row in builtin["files"]])
        self.assertIn("No theme named nope", self.error("get_theme", {"slug": "nope"}))

    def test_read_a_file_from_any_revision(self):
        self.save(files=[{"path": INDEX, "text": page("DRAFT")}, {"path": "static/dot.png", "content_base64": base64.b64encode(PNG).decode()}])

        def read(**arguments):
            return self.ok("read_theme_file", {"slug": "live", "path": INDEX, **arguments})

        self.assertIn("DRAFT", read()["content"])
        self.assertIn("LIVE", read(revision="published")["content"])
        self.assertIn("LIVE", read(revision=1)["content"])
        self.assertEqual(base64.b64decode(read(path="static/dot.png")["content_base64"]), PNG)
        self.assertIn("extends", self.ok("read_theme_file", {"slug": BUILTIN, "path": INDEX})["content"])
        for arguments, text in (
            ({"path": "templates/no.html"}, "isn't in the draft"),
            ({"path": INDEX, "revision": 7}, "no published revision 7"),
            ({"path": INDEX, "revision": "old"}, "must be draft, published"),
        ):
            self.assertIn(text, self.error("read_theme_file", {"slug": "live", **arguments}))
        with patch("mcp_server.tools.themes.MAX_READ_BINARY_BYTES", 10):
            self.assertIn("static_url", self.error("read_theme_file", {"slug": "live", "path": "static/dot.png"}))

    def test_long_files_are_read_in_parts(self):
        text = "".join(f"/* {number} \u2028 */\r\n" for number in range(1, 101)) + "end"
        self.save(files=[{"path": "static/long.css", "text": text}])

        def read(**arguments):
            return self.ok("read_theme_file", {"slug": "live", "path": "static/long.css", **arguments})

        some = read(start_line=3, line_count=2)
        self.assertEqual(some["content"], "/* 3 \u2028 */\r\n/* 4 \u2028 */\r\n")
        self.assertEqual((some["total_lines"], some["next_line"]), (101, 5))
        with patch("mcp_server.tools.themes.MAX_READ_CHARS", 250):
            parts, line = [], 1
            while line:
                part = read(start_line=line)
                parts.append(part["content"])
                line = part.get("next_line")
            self.assertGreater(len(parts), 3)
            self.assertEqual("".join(parts), text)
        with patch("mcp_server.tools.themes.MAX_READ_CHARS", 5):
            self.assertIn("too long", read(line_count=1)["message"])
        self.assertIn("no line 102", self.error("read_theme_file", {"slug": "live", "path": "static/long.css", "start_line": 102}))

    def test_contract(self):
        contract = self.ok("get_theme_contract")

        self.assertIn("blog/post.html", contract["templates"]["pages"])
        self.assertIn("theme.json is missing.", contract["files"]["required"])

    # drafts

    def test_editing_the_active_theme_only_changes_its_draft(self):
        before = self.client.get("/").content

        saved = self.save(
            files=[{"path": "static/style.css", "text": "p{}"}],
            edits=[{"path": INDEX, "find": "<p>LIVE</p>", "replace": "<p>EDITED</p>"}],
        )

        self.assertEqual(self.client.get("/").content, before)
        self.assertEqual(self.theme().published_revision.number, 1)
        self.assertContains(self.visit(saved["preview_url"]), "EDITED")
        self.assertIn("live site hasn't changed", saved["message"])
        self.assertEqual({row["path"] for row in saved["files"]}, {INDEX, "static/style.css"})
        self.assertEqual(saved["files"][-1]["sha256"], self.theme().draft_revision.files[saved["files"][-1]["path"]]["sha256"])
        self.assertEqual(saved["total"]["files"], 4)

    def test_no_edit_tool_writes_to_the_published_revision(self):
        """Whatever the tools for editing do, the active theme's published files stay the same."""
        published = self.theme().published_revision
        self.save(files=[{"path": INDEX, "text": page("A")}])
        self.save(delete=["static/style.css"], files=[{"path": "static/a.css", "text": ""}])
        files = [{"path": "theme.json", "text": '{"label": "R"}'}, {"path": "templates/a.html", "text": ""}, {"path": "static/a.css", "text": ""}]
        self.save(files=files, mode="replace")
        self.ok("discard_theme_draft", {"slug": "live"})

        theme = self.theme()
        self.assertEqual(theme.published_revision, published)
        self.assertEqual(theme.published_revision.files, published.files)
        self.assertIsNone(theme.draft_revision)
        self.assertContains(self.client.get("/"), "LIVE")

    def test_edits_must_match_exactly_once(self):
        self.save(files=[{"path": "static/style.css", "text": "a{color:red}\nb{color:red}\n"}])
        draft = self.theme().draft_revision_id
        edit = {"path": "static/style.css", "find": "color:red", "replace": "color:blue"}

        self.assertIn("2 times", self.error("save_theme_draft", {"slug": "live", "edits": [edit]}))
        self.assertIn("doesn't contain", self.error("save_theme_draft", {"slug": "live", "edits": [edit | {"find": "nope"}]}))
        self.assertIn("isn't in this revision", self.error("save_theme_draft", {"slug": "live", "edits": [edit | {"path": "static/x.css"}]}))
        self.assertIn("also in files", self.error(
            "save_theme_draft",
            {"slug": "live", "edits": [edit], "files": [{"path": "static/style.css", "text": ""}]},
        ))
        self.assertEqual(self.theme().draft_revision_id, draft)

        self.save(edits=[edit | {"find": "a{color:red}", "replace": "a{}"}, edit, edit | {"find": "blue", "replace": "teal"}])
        self.assertEqual(theme_store.read_file(self.theme().draft_revision, "static/style.css"), b"a{}\nb{color:teal}\n")
        self.save(edits=[edit | {"find": "}", "replace": "}}", "replace_all": True}])
        self.assertEqual(theme_store.read_file(self.theme().draft_revision, "static/style.css"), b"a{}}\nb{color:teal}}\n")

    def _someone_else_saves(self, changes):
        """Save ``changes`` once, after the tool has read the theme but before it saves."""
        real = theme_store.save_draft
        pending = [changes]

        def wrapped(theme, *args, **kwargs):
            if pending:
                real(theme, pending.pop())
            return real(theme, *args, **kwargs)

        return patch.object(theme_store, "save_draft", wrapped)

    def test_an_edit_is_redone_on_top_of_someone_elses_change(self):
        with self._someone_else_saves({"static/style.css": b"body{} /* theirs */"}):
            self.save(edits=[{"path": "static/style.css", "find": "body{}", "replace": "body{margin:0}"}])

        self.assertEqual(
            theme_store.read_file(self.theme().draft_revision, "static/style.css"), b"body{margin:0} /* theirs */"
        )

    def test_expected_base_refuses_someone_elses_change(self):
        base = self.ok("get_theme", {"slug": "live"})["published"]["id"]
        edits = [{"path": "static/style.css", "find": "body{}", "replace": "x{}"}]
        with self._someone_else_saves({"static/other.css": b""}):
            self.assertIn("changed since", self.error("save_theme_draft", {"slug": "live", "edits": edits, "expected_base": base}))
        for change in ({"edits": edits}, {"files": [{"path": "static/a.css", "text": ""}]}):
            self.assertIn("changed since", self.error("save_theme_draft", {"slug": "live", "expected_base": base, **change}))

    def test_an_invalid_theme_is_not_saved_and_says_where(self):
        result = self.save(
            files=[
                {"path": "templates/a.html", "text": "ok\n{% if %}"},
                {"path": "templates/b.html", "text": "\n\n{% include 'missing.html' %}"},
            ]
        )
        self.assertEqual((result["changed"], result["valid"]), (False, False))
        where = {(issue["file"], issue["line"]) for issue in result["issues"]}
        self.assertEqual(where, {("templates/a.html", 2), ("templates/b.html", 3)})
        blocked = self.save(files=[{"path": "templates/a.html", "text": "\n{% load log %}"}])["issues"][0]
        self.assertEqual((blocked["file"], blocked["line"], blocked["code"]), ("templates/a.html", 2, "blocked_library"))
        for path in ("../live/x.html", "static/run.sh", "README.md"):
            self.assertFalse(self.save(files=[{"path": path, "text": ""}])["valid"])
        self.assertIsNone(self.theme().draft_revision)

    def test_bad_arguments(self):
        one = {"path": "static/a.css"}
        for arguments, text in (
            ({}, "Nothing to save"),
            ({"files": [one]}, "exactly one of"),
            ({"files": [one | {"text": "", "upload_id": "x"}]}, "exactly one of"),
            ({"files": [one | {"text": ""}, one | {"text": ""}]}, "listed twice"),
            ({"files": [one | {"content_base64": "%%"}]}, "valid base64"),
            ({"files": [one | {"upload_id": "x"}]}, "unknown, expired or already used"),
            ({"files": [one | {"text": ""}], "mode": "replace", "delete": ["static/b.css"]}, "takes only files"),
            ({"delete": ["static/none.css"]}, "can't be deleted"),
        ):
            with self.subTest(arguments=arguments):
                self.assertIn(text, self.error("save_theme_draft", {"slug": "live", **arguments}))
        self.assertIn("read-only", self.error("save_theme_draft", {"slug": BUILTIN, "delete": ["x"]}))

    def test_an_uploaded_file_ends_up_in_the_draft(self):
        upload = self.ok("create_theme_upload")
        self.assertTrue(upload["url"].startswith("http://testserver/mcp/uploads/"))
        self.assertNotIn(upload["url"], upload["message"])
        files = [{"path": "static/dot.png", "upload_id": upload["upload_id"]}]
        self.assertIn("Nothing has been sent", self.error("save_theme_draft", {"slug": "live", "files": files}))

        sent = mcp_request("PUT", body=PNG, path=urlsplit(upload["url"]).path)
        self.assertEqual(sent.json()["upload_id"], upload["upload_id"])
        broken = [*files, {"path": "templates/x.html", "text": "{% if %}"}]
        self.assertFalse(self.save(files=broken)["valid"])  # the upload is still good after this
        saved = self.save(files=files)

        self.assertEqual(saved["files"][0]["sha256"], sent.json()["sha256"])
        self.assertEqual(theme_store.read_file(self.theme().draft_revision, "static/dot.png"), PNG)
        self.assertFalse(ThemeUpload.objects.exists())
        self.assertIn("already used", self.error("save_theme_draft", {"slug": "live", "files": files}))

    def test_create(self):
        created = self.ok("create_theme", {"slug": "fresh", "label": "Fresh\n Theme"})
        copy = self.ok(
            "create_theme",
            {"slug": "copy", "label": "Copy", "copy_from": "live", "files": [{"path": "static/a.css", "text": ""}]},
        )
        builtin = self.ok("create_theme", {"slug": "mine", "label": "Mine", "copy_from": BUILTIN})

        self.assertEqual(self.active(), "live")
        self.assertContains(self.visit(created["preview_url"]), "css/theme.css")
        self.assertEqual(self.theme("fresh").draft_revision.metadata["label"], "Fresh Theme")
        self.assertContains(self.visit(copy["preview_url"]), "LIVE")
        metadata = self.theme("copy").draft_revision.metadata
        self.assertEqual((metadata["slug"], metadata["label"], metadata["version"]), ("copy", "Copy", "1.0"))
        self.assertEqual(self.visit(builtin["preview_url"]).context["theme"]["settings"]["radius_sm"], "12px")
        self.assertIn("already exists", self.error("create_theme", {"slug": "fresh", "label": "Again"}))
        self.assertFalse(self.ok("create_theme", {"slug": "Bad Slug", "label": "x"})["valid"])
        self.assertIn("No theme named", self.error("create_theme", {"slug": "x", "label": "x", "copy_from": "nope"}))

    # going live

    def test_publish_the_active_theme_and_revert_it(self):
        self.save(files=[{"path": INDEX, "text": page("TWO")}, {"path": "static/a.css", "text": ""}])

        plan = self.ok("publish_theme", {"slug": "live", "note": "Second"})
        self.assertTrue(plan["plan"]["changes_live_site"])
        self.assertIn("changes the live site at once", plan["message"])
        self.assertEqual(plan["plan"]["files"], {"added": ["static/a.css"], "changed": [INDEX], "deleted": []})
        self.assertContains(self.visit(plan["preview_url"]), "TWO")
        self.assertContains(self.client.get("/"), "LIVE")

        done = self.ok("publish_theme", {"slug": "live", "note": "Second", "confirm_token": plan["confirm_token"]})
        self.assertEqual((done["published"]["revision"], done["published"]["note"]), (2, "Second"))
        self.assertContains(self.client.get("/"), "TWO")
        self.assertIn("no draft", self.error("publish_theme", {"slug": "live"}))

        self.save(files=[{"path": INDEX, "text": page("THREE")}])
        plan, done = self.confirm("revert_theme", {"slug": "live", "revision": 1})
        self.assertEqual((plan["plan"]["from_revision"], plan["plan"]["to_revision"]), (2, 1))
        self.assertEqual(plan["plan"]["files"]["deleted"], ["static/a.css"])
        self.assertIn("draft is left alone", plan["message"])
        self.assertContains(self.visit(plan["preview_url"]), "LIVE")
        self.assertEqual(done["published"]["revision"], 3)
        self.assertContains(self.client.get("/"), "LIVE")
        self.assertIsNotNone(self.theme().draft_revision)
        self.assertIn("already the published", self.ok("revert_theme", {"slug": "live", "revision": 3})["message"])

    def test_an_old_token_cannot_publish_a_newer_draft(self):
        self.save(files=[{"path": INDEX, "text": page("REVIEWED")}])
        plan = self.ok("publish_theme", {"slug": "live"})
        self.save(files=[{"path": INDEX, "text": page("SNEAKY")}])

        message = self.error("publish_theme", {"slug": "live", "confirm_token": plan["confirm_token"]})

        self.assertIn("what they would change now", message)
        self.assertContains(self.client.get("/"), "LIVE")

    def test_a_draft_saved_during_the_publish_is_not_published(self):
        self.save(files=[{"path": INDEX, "text": page("REVIEWED")}])
        plan = self.ok("publish_theme", {"slug": "live"})
        real = theme_store.publish_draft

        def late(theme, *args, **kwargs):
            theme_store.save_draft(theme, {INDEX: page("SNEAKY").encode()})
            return real(theme, *args, **kwargs)

        with patch.object(theme_store, "publish_draft", late):
            self.assertIn("Nothing changed", self.error("publish_theme", {"slug": "live", "confirm_token": plan["confirm_token"]}))
        self.assertContains(self.client.get("/"), "LIVE")

    def test_tokens_stop_working_when_the_effect_would_differ(self):
        self.save("next", files=[{"path": INDEX, "text": page("NEXT-2")}])
        publish = self.ok("publish_theme", {"slug": "next"})
        self.assertFalse(publish["plan"]["changes_live_site"])
        activate = self.ok("activate_theme", {"slug": "next"})
        theme_store.activate("next")

        self.error("publish_theme", {"slug": "next", "confirm_token": publish["confirm_token"]})
        self.assertContains(self.client.get("/"), "NEXT")
        self.assertEqual(self.theme("next").published_revision.number, 1)

        theme_store.activate("live")
        theme_store.publish_draft(self.theme("next"))
        self.error("activate_theme", {"slug": "next", "confirm_token": activate["confirm_token"]})
        self.assertEqual(self.active(), "live")

        revert = self.ok("revert_theme", {"slug": "next", "revision": 1})
        theme_store.save_draft(self.theme("next"), {"static/a.css": b""})
        theme_store.publish_draft(self.theme("next"))
        self.error("revert_theme", {"slug": "next", "revision": 1, "confirm_token": revert["confirm_token"]})
        self.assertEqual(self.theme("next").published_revision.number, 3)

    def test_activate_uses_the_published_revision_and_keeps_the_draft(self):
        self.save("next", files=[{"path": INDEX, "text": page("UNPUBLISHED")}])

        plan, done = self.confirm("activate_theme", {"slug": "next"})

        self.assertEqual(plan["plan"], {
            "action": "activate", "from": "live", "to": "next", "changes_live_site": True, "draft": "stays unpublished",
        })
        self.assertIn("call publish_theme first", plan["message"])
        self.assertContains(self.visit(plan["preview_url"]), "NEXT")
        self.assertEqual((self.active(), done["replaced"]), ("next", "live"))
        self.assertContains(self.client.get("/"), "NEXT")
        self.assertIsNotNone(self.theme("next").draft_revision)
        self.assertIn("already the active", self.ok("activate_theme", {"slug": "next"})["message"])

        self.confirm("activate_theme", {"slug": BUILTIN})
        self.assertEqual(self.active(), BUILTIN)

    def test_activate_publishes_a_theme_that_never_was(self):
        self.ok("create_theme", {"slug": "fresh", "label": "Fresh"})

        plan, _done = self.confirm("activate_theme", {"slug": "fresh"})

        self.assertIn("publishing its draft as revision 1", plan["message"])
        self.assertEqual((self.active(), self.theme("fresh").published_revision.number), ("fresh", 1))

    def test_a_theme_that_no_longer_works_is_not_activated(self):
        plan = self.ok("activate_theme", {"slug": "next"})
        issue = theme_store.ThemeValidationIssue("template_syntax", "broken")
        with patch("core.theme_bundle.compile_issues", return_value=[issue]):
            message = self.error("activate_theme", {"slug": "next", "confirm_token": plan["confirm_token"]})

        self.assertIn("Nothing changed: broken", message)
        self.assertEqual(self.active(), "live")

    def test_discard(self):
        self.save(files=[{"path": "static/a.css", "text": ""}])
        self.assertIn("Revision 1 is still published", self.ok("discard_theme_draft", {"slug": "live"})["message"])
        self.assertFalse(self.ok("discard_theme_draft", {"slug": "live"})["discarded"])
        self.ok("create_theme", {"slug": "fresh", "label": "Fresh"})
        self.assertIn("theme is gone", self.ok("discard_theme_draft", {"slug": "fresh"})["message"])
        self.assertIn("No theme named", self.error("get_theme", {"slug": "fresh"}))

    # around them

    def test_a_read_token_sees_only_the_reading_tools(self):
        _, raw = self.mint(["read"])
        names = {tool["name"] for tool in self.modern("tools/list", raw_token=raw).json()["result"]["tools"]}

        self.assertLessEqual({"list_themes", "get_theme", "get_theme_contract"}, names)
        for name in ("read_theme_file", "create_theme_upload", "save_theme_draft", "publish_theme", "activate_theme"):
            self.assertNotIn(name, names)
            self.assertIn("`themes`", self.error(name, {}, raw_token=raw))

    def test_file_contents_stay_out_of_the_activity_log(self):
        content = base64.b64encode(PNG).decode()
        self.save(files=[{"path": "static/dot.png", "content_base64": content}])

        logged = McpRequestLog.objects.get(tool="save_theme_draft").arguments
        self.assertNotIn(content, json.dumps(logged))

    def test_the_guide_instructions_and_prompt_agree(self):
        guide = self.modern("resources/read", {"uri": "webstead://docs/agent-guide"}).json()["result"]["contents"][0]["text"]
        listed = {tool["name"] for tool in self.modern("tools/list").json()["result"]["tools"]}
        for name in ("get_theme_contract", "save_theme_draft", "create_theme_upload", "publish_theme", "revert_theme"):
            self.assertIn(name, guide)
            self.assertIn(name, listed)

        prompt = self.modern("prompts/get", {"name": "design-a-theme", "arguments": {"vibe": "a quiet\nnight"}})
        text = prompt.json()["result"]["messages"][0]["content"]["text"]
        self.assertIn("Vibe: a quiet night", text)
        self.assertIn("Do not call publish_theme or activate_theme", text)
        self.assertEqual(Theme.objects.count(), 2)
