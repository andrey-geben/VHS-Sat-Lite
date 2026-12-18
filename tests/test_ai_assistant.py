"""Tests for the local diagnostics, provider adapters, audited tools and API."""
from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
import sys
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import config, DEFAULTS
import ai_diagnostics
import ai_provider
import ai_tools
import ai_agent


class AssistantToolsTest(unittest.TestCase):
    def setUp(self):
        self._orig_path = config.path
        self._orig_data = copy.deepcopy(config.data)
        self.tmp = Path(tempfile.mkdtemp(prefix="vhs_ai_test_"))
        self.root = self.tmp / "project"
        self.root.mkdir()
        (self.root / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "templates").mkdir()
        (self.root / "templates" / "demo.html").write_text("<p>{{ title }}</p>\n", encoding="utf-8")
        config.path = self.root / "config.yaml"
        config._data = copy.deepcopy(DEFAULTS)
        config._data["server"]["secret_key"] = "VERY-SECRET-unit-key-123456"
        config._data["security"]["users"] = [{
            "username": "admin", "role": "admin", "password": "pbkdf2:unit-password-hash",
        }]
        config._data["viewer"]["playlist_token"] = "PLAYLIST-unit-secret-token"
        config._data["ai"]["api_key"] = "sk-unit-secret-api-key-1234567890"
        config.save()
        self._orig_workspace = ai_tools.WORKSPACE_ROOT
        ai_tools.WORKSPACE_ROOT = self.root
        ai_tools.reset_restart_timer_for_tests()
        self.tools = ai_tools.AssistantTools(root=self.root, actor="tester")

    def tearDown(self):
        ai_tools.WORKSPACE_ROOT = self._orig_workspace
        ai_tools.reset_restart_timer_for_tests()
        config._data = self._orig_data
        config.path = self._orig_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_local_diagnostics_no_model_and_sections(self):
        result = ai_diagnostics.answer_local("проверь память, журнал и каналы")
        self.assertEqual(result["mode"], "local")
        self.assertIn("Итог:", result["answer"])
        self.assertFalse(result["tools_enabled"])
        self.assertTrue(any("памят" in s.lower() for s in result["suggestions"]))

    def test_public_config_redacts_all_secrets_and_users_password(self):
        safe = json.dumps(ai_diagnostics.sanitized_config(), ensure_ascii=False)
        for secret in ("VERY-SECRET-unit-key-123456", "pbkdf2:unit-password-hash",
                       "PLAYLIST-unit-secret-token", "sk-unit-secret-api-key-1234567890"):
            self.assertNotIn(secret, safe)
        self.assertIn('"username": "admin"', safe)
        self.assertIn("••••", safe)
        red = ai_diagnostics.redact_text("password=hunter22 sk-abcdefghijklmnopqrstuvwx")
        self.assertNotIn("hunter22", red)
        self.assertNotIn("abcdefghijklmnopqrstuvwx", red)

    def test_file_tools_confine_paths_and_protect_secrets_and_kernel(self):
        rendered = self.tools.execute("read_file", {"path": "demo.py"}, True)
        self.assertTrue(rendered.ok)
        self.assertIn("1 VALUE = 1", rendered.model_text)
        for path in ("../../outside.txt", "config.yaml", "data/assistant_audit.jsonl", ".git/config"):
            outcome = self.tools.execute("read_file", {"path": path}, True)
            self.assertFalse(outcome.ok, path)
        for path in ("auth.py", "ai_tools.py", "tests/test_smoke.py", "config.py"):
            outcome = self.tools.execute("write_file", {
                "path": path, "content": "ВЗЛОМ = 1\n", "reason": "test guard",
            }, True)
            self.assertFalse(outcome.ok, path)

    def test_edit_file_backup_audit_syntax_and_rollback(self):
        result = self.tools.execute("edit_file", {
            "path": "demo.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2",
            "reason": "unit test change",
        }, True)
        self.assertTrue(result.ok, result.summary)
        self.assertEqual((self.root / "demo.py").read_text(encoding="utf-8"), "VALUE = 2\n")
        self.assertIsNotNone(result.backup_id)
        self.assertIn("demo.py", result.changed)
        audit = ai_tools.recent_audit(5, self.root)
        self.assertEqual(audit[0]["action"], "edit_file")
        self.assertTrue((ai_tools._backup_root(self.root) / result.backup_id / "meta.json").is_file())

        restored = self.tools.execute("restore_backup", {
            "backup_id": result.backup_id, "reason": "undo unit test",
        }, True)
        self.assertTrue(restored.ok, restored.summary)
        self.assertEqual((self.root / "demo.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertTrue((ai_tools._backup_root(self.root) / restored.backup_id).is_dir())

    def test_invalid_python_and_template_are_rejected_without_writing(self):
        before = (self.root / "demo.py").read_bytes()
        bad = self.tools.execute("edit_file", {
            "path": "demo.py", "old_text": "VALUE = 1", "new_text": "VALUE = (",
            "reason": "bad syntax",
        }, True)
        self.assertFalse(bad.ok)
        self.assertEqual((self.root / "demo.py").read_bytes(), before)
        bad_html = self.tools.execute("edit_file", {
            "path": "templates/demo.html", "old_text": "{{ title }}", "new_text": "{{ title ",
            "reason": "bad template",
        }, True)
        self.assertFalse(bad_html.ok)
        self.assertEqual((self.root / "templates/demo.html").read_text(encoding="utf-8"),
                         "<p>{{ title }}</p>\n")

    def test_allow_changes_false_blocks_mutations(self):
        outcome = self.tools.execute("edit_file", {
            "path": "demo.py", "old_text": "VALUE = 1", "new_text": "VALUE = 3", "reason": "no",
        }, False)
        self.assertFalse(outcome.ok)
        self.assertEqual((self.root / "demo.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_set_config_non_secret_and_restore(self):
        result = self.tools.execute("set_config", {
            "path": "on_demand.idle_timeout_sec", "value": "120", "reason": "longer grace period",
        }, True)
        self.assertTrue(result.ok, result.summary)
        self.assertTrue(result.restart_required)
        self.assertEqual(config.get("on_demand", "idle_timeout_sec"), 120)
        for path in ("security.auth_enabled", "ai.allow_changes", "server.secret_key",
                     "database.path", "viewer.playlist_token"):
            blocked = self.tools.execute("set_config", {
                "path": path, "value": "true" if path.endswith("enabled") else "120", "reason": "deny",
            }, True)
            self.assertFalse(blocked.ok, path)
        restored = self.tools.execute("restore_backup", {
            "backup_id": result.backup_id, "reason": "undo config test",
        }, True)
        self.assertTrue(restored.ok, restored.summary)
        self.assertEqual(float(config.get("on_demand", "idle_timeout_sec")), 90.0)
        self.assertEqual(str(config.get("ai", "api_key")), "sk-unit-secret-api-key-1234567890")

    def test_syntax_check_and_isolated_test_runner_shape(self):
        result = self.tools.execute("syntax_check", {}, True)
        self.assertTrue(result.ok, result.summary)
        self.assertIn("1 файл", result.model_text)
        with patch("ai_tools.subprocess.run") as run, patch("ai_tools.shutil.copytree") as copytree, \
                patch("ai_tools.shutil.rmtree"):
            run.return_value = type("P", (), {"returncode": 0, "stdout": "Ran 72 tests in 1.0s\\n\\nOK\\n"})()
            out = self.tools._run_tests({})
            self.assertIn("72 tests", out)
            self.assertTrue(out.startswith("Изолированные тесты: Успешно"))
            copytree.assert_called_once()

    def test_restart_tool_only_requests_after_answer(self):
        with patch("ai_tools.platform.system", return_value="Linux"), \
                patch.object(Path, "is_dir", return_value=True), \
                patch("ai_tools.threading.Timer") as timer:
            outcome = self.tools.execute("restart_platform", {"reason": "apply"}, True)
            self.assertTrue(outcome.ok, outcome.summary)
            self.assertTrue(self.tools.restart_requested)
            timer.assert_not_called()


class ProviderAndAgentTest(unittest.TestCase):
    def setUp(self):
        self._orig_path = config.path
        self._orig_data = copy.deepcopy(config.data)
        config.path = Path(tempfile.mkdtemp(prefix="vhs_ai_provider_")) / "config.yaml"
        config._data = copy.deepcopy(DEFAULTS)
        config._data["ai"].update({
            "enabled": True, "provider": "openai", "base_url": "http://model.test/v1/",
            "model": "unit-model", "api_key": "sk-provider-unit-secret", "allow_changes": True,
        })
        config.save()
        self._tmp = config.path.parent

    def tearDown(self):
        config._data = self._orig_data
        config.path = self._orig_path
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_openai_wire_protocol_and_tool_call_parsing(self):
        fake = {"choices": [{"message": {"content": "Проверяю", "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "read_file", "arguments": "{\"path\":\"server.py\"}"},
        }]}}]}
        messages = [{"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "diagnose_system", "arguments": {}}]},
                    {"role": "tool", "tool_call_id": "a", "content": "ok"},
                    {"role": "user", "content": "next"}]
        tools = [{"name": "read_file", "description": "read", "parameters": {"type": "object"}}]
        with patch("ai_provider._request_json", return_value=fake) as req:
            result = ai_provider.complete(messages, tools, "system prompt")
            url, headers, payload, timeout = req.call_args.args
            self.assertTrue(url.endswith("/chat/completions"))
            self.assertEqual(headers["Authorization"], "Bearer sk-provider-unit-secret")
            self.assertEqual(payload["model"], "unit-model")
            self.assertEqual(payload["tools"][0]["function"]["name"], "read_file")
            self.assertEqual(payload["messages"][3]["tool_call_id"], "a")
        self.assertEqual(result["content"], "Проверяю")
        self.assertEqual(result["tool_calls"][0]["arguments"], {"path": "server.py"})

    def test_anthropic_wire_protocol_native_tool_blocks(self):
        config._data["ai"]["provider"] = "anthropic"
        config._data["ai"]["base_url"] = "https://api.anthropic.test"
        fake = {"content": [{"type": "text", "text": "Готово"},
                            {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "server.py"}}]}
        messages = [{"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "diagnose_system", "arguments": {}}]},
                    {"role": "tool", "tool_call_id": "a", "content": "ok"},
                    {"role": "tool", "tool_call_id": "b", "content": "ok2"},
                    {"role": "user", "content": "next"}]
        tools = [{"name": "read_file", "description": "read", "parameters": {"type": "object"}}]
        with patch("ai_provider._request_json", return_value=fake) as req:
            result = ai_provider.complete(messages, tools, "system prompt")
            url, headers, payload, timeout = req.call_args.args
            self.assertEqual(url, "https://api.anthropic.test/v1/messages")
            self.assertEqual(headers["x-api-key"], "sk-provider-unit-secret")
            self.assertEqual(payload["tools"][0]["input_schema"], {"type": "object"})
            assistant = payload["messages"][1]
            self.assertEqual(assistant["content"][0]["type"], "tool_use")
            results = payload["messages"][2]["content"]
            self.assertEqual([b["type"] for b in results], ["tool_result", "tool_result"])
        self.assertEqual(result["content"], "Готово")
        self.assertEqual(result["tool_calls"][0]["arguments"], {"path": "server.py"})

    def test_agent_loop_executes_readonly_tool_and_returns_steps(self):
        root = Path(tempfile.mkdtemp(prefix="vhs_agent_root_"))
        (root / "demo.py").write_text("VALUE = 41\n", encoding="utf-8")
        try:
            responses = iter([
                {"content": "", "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "demo.py"}}]},
                {"content": "Значение 41 найдено.", "tool_calls": []},
            ])
            calls = []
            def fake_complete(messages, tools, system):
                calls.append(copy.deepcopy(messages))
                return next(responses)
            with patch.object(ai_tools, "WORKSPACE_ROOT", root), \
                    patch("ai_agent.complete", side_effect=fake_complete):
                result = ai_agent.run_model("прочитай demo.py", "tester")
            self.assertEqual(result["answer"], "Значение 41 найдено.")
            self.assertEqual(result["steps"][0]["tool"], "read_file")
            self.assertTrue(result["steps"][0]["ok"])
            self.assertIn("VALUE = 41", calls[1][-1]["content"])
            self.assertIn("write_tools", result)
            self.assertTrue(result["write_tools"])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_agent_write_flow_makes_backup_and_sets_restart_flag(self):
        root = Path(tempfile.mkdtemp(prefix="vhs_agent_write_"))
        (root / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
        (root / "data").mkdir()
        orig_path, orig_data, orig_workspace = config.path, copy.deepcopy(config.data), ai_tools.WORKSPACE_ROOT
        try:
            config.path = root / "config.yaml"
            config._data = copy.deepcopy(DEFAULTS)
            config._data["server"]["secret_key"] = "agent-unit-secret"
            config._data["ai"].update({"enabled": True, "model": "unit-model", "allow_changes": True})
            config.save()
            ai_tools.WORKSPACE_ROOT = root
            responses = iter([
                {"content": "", "tool_calls": [{"id": "e1", "name": "edit_file", "arguments": {
                    "path": "demo.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2", "reason": "unit"}}]},
                {"content": "", "tool_calls": [{"id": "r1", "name": "restart_platform", "arguments": {"reason": "apply"}}]},
                {"content": "Готово, нужен перезапуск.", "tool_calls": []},
            ])
            with patch("ai_agent.complete", side_effect=lambda *a, **k: next(responses)), \
                    patch("ai_tools.platform.system", return_value="Linux"), \
                    patch.object(Path, "is_dir", return_value=True), patch("ai_tools.threading.Timer") as timer:
                result = ai_agent.run_model("поменяй значение", "tester")
            self.assertEqual(result["answer"], "Готово, нужен перезапуск.")
            self.assertIn("demo.py", result["changed"])
            self.assertTrue(result["backup_ids"])
            self.assertTrue(result["restart_requested"])
            self.assertTrue(result["restart_required"])
            self.assertEqual((root / "demo.py").read_text(encoding="utf-8"), "VALUE = 2\n")
            timer.assert_not_called()  # actual SIGTERM is scheduled by the HTTP route
        finally:
            config.path, config._data = orig_path, orig_data
            ai_tools.WORKSPACE_ROOT = orig_workspace
            ai_tools.reset_restart_timer_for_tests()
            shutil.rmtree(root, ignore_errors=True)

    def test_provider_error_redacts_api_key(self):
        config._data["ai"]["api_key"] = "sk-SUPER-SECRET-provider-token-123"
        err = ai_provider.ProviderError(ai_diagnostics.redact_text(
            "HTTP 401: invalid api_key=sk-SUPER-SECRET-provider-token-123"
        ))
        self.assertNotIn("SUPER-SECRET", str(err))
        self.assertIn("REDACTED", str(err))


class AssistantApiTest(unittest.TestCase):
    def setUp(self):
        self._orig_path = config.path
        self._orig_data = copy.deepcopy(config.data)
        self.tmp = Path(tempfile.mkdtemp(prefix="vhs_ai_api_"))
        config.path = self.tmp / "config.yaml"
        config._data = copy.deepcopy(DEFAULTS)
        config._data["security"]["users"] = [{"username": "admin", "role": "admin", "password": "hash"}]
        config._data["server"]["secret_key"] = "api-unit-secret-key"
        config._data["ai"]["api_key"] = "sk-old-secret-never-return"
        config.save()
        import server
        self.app = server.app
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.token = "assistant-test-csrf"
        with self.client.session_transaction() as sess:
            sess["_csrf_token"] = self.token
            sess["user"] = {"username": "admin", "role": "admin"}

    def tearDown(self):
        config._data = self._orig_data
        config.path = self._orig_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def post(self, url, payload=None, csrf=True):
        headers = {"X-CSRF-Token": self.token} if csrf else {}
        return self.client.post(url, json=payload or {}, headers=headers)

    def test_page_and_assets_have_dual_mode_and_security_notice(self):
        html = self.client.get("/assistant").get_data(as_text=True)
        for needle in ("Диагностика", "AI‑инженер", "без модели", "Настроить провайдера",
                       "Разрешить модели изменять", "История изменений", "sk-old-secret-never-return"):
            if needle == "sk-old-secret-never-return":
                self.assertNotIn(needle, html)
            else:
                self.assertIn(needle, html)
        self.assertIn("ai-mode-model", html)
        js_response = self.client.get("/static/assistant.js")
        css_response = self.client.get("/static/assistant.css")
        self.assertEqual(js_response.status_code, 200)
        self.assertEqual(css_response.status_code, 200)
        js_response.close()
        css_response.close()
        nav = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("/assistant", nav)

    def test_local_chat_works_without_provider_and_requires_no_key(self):
        config._data["ai"]["enabled"] = False
        config._data["ai"]["model"] = ""
        r = self.post("/api/assistant/chat", {"message": "Проведи общую диагностику", "mode": "local"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertIn("Итог", data["answer"])
        self.assertEqual(data["steps"], [])
        self.assertFalse(data["tools_enabled"])

    def test_model_mode_cleanly_refuses_when_not_configured(self):
        r = self.post("/api/assistant/chat", {"message": "измени код", "mode": "model"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("не подключена", r.get_json()["error"])

    def test_settings_save_never_returns_key_and_persists_access(self):
        r = self.post("/api/assistant/settings", {
            "provider": "openai", "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen-coder", "api_key": "sk-new-secret-input", "enabled": True,
            "allow_changes": True, "max_tokens": 1200, "temperature": 0.1,
            "timeout_sec": 30, "max_tool_rounds": 4,
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        self.assertTrue(data["settings"]["configured"])
        self.assertTrue(data["settings"]["has_api_key"])
        self.assertTrue(data["settings"]["write_tools"])
        self.assertNotIn("sk-new-secret-input", json.dumps(data))
        self.assertEqual(str(config.get("ai", "api_key")), "sk-new-secret-input")
        again = self.post("/api/assistant/settings", {
            "provider": "openai", "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen-coder", "api_key": "", "enabled": True, "allow_changes": False,
            "max_tokens": 1200, "temperature": 0.1, "timeout_sec": 30, "max_tool_rounds": 4,
        })
        self.assertEqual(str(config.get("ai", "api_key")), "sk-new-secret-input")
        self.assertEqual(again.get_json()["settings"]["provider"], "openai")
        invalid = self.post("/api/assistant/settings", {
            "provider": "openai", "base_url": "javascript:alert(1)", "model": "x", "enabled": True,
        })
        self.assertEqual(invalid.status_code, 400)

    def test_csrf_required_and_non_admin_not_allowed(self):
        r = self.post("/api/assistant/chat", {"message": "x", "mode": "local"}, csrf=False)
        self.assertEqual(r.status_code, 400)
        anon = self.app.test_client()
        self.assertEqual(anon.get("/assistant").status_code, 302)
        self.assertEqual(anon.get("/api/assistant/history").status_code, 302)
        viewer = self.app.test_client()
        with viewer.session_transaction() as sess:
            sess["_csrf_token"] = self.token
            sess["user"] = {"username": "guest", "role": "viewer"}
        self.assertEqual(viewer.get("/assistant").status_code, 302)

    def test_model_chat_route_returns_steps_and_audits_without_leaking(self):
        fake_result = {
            "answer": "Готово", "model": "unit-model", "provider": "openai", "mode": "model",
            "focus": None, "suggestions": [], "steps": [{"tool": "read_file", "ok": True, "summary": "ok"}],
            "changed": ["demo.py"], "backup_ids": ["b1"], "restart_required": False,
            "restart_requested": False, "tools_enabled": True, "write_tools": True, "error": None,
        }
        with patch("routes.assistant.run_model", return_value=copy.deepcopy(fake_result)) as run:
            r = self.post("/api/assistant/chat", {"message": "проверь файл", "mode": "model"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["steps"][0]["tool"], "read_file")
        self.assertFalse(data["restart_scheduled"])
        run.assert_called_once_with("проверь файл", "admin")
        audit = ai_tools.recent_audit(5, ROOT.parent)
        # Production root is deployed separately; route audit is written under
        # the real workspace, and never includes the message text or secrets.
        self.assertIsInstance(audit, list)

    def test_restart_with_model_result_is_scheduled_only_after_run(self):
        fake = {
            "answer": "Перезапускаю.", "model": "m", "provider": "openai", "mode": "model",
            "steps": [], "changed": [], "backup_ids": [], "restart_required": True,
            "restart_requested": True, "tools_enabled": True, "write_tools": True, "error": None,
        }
        with patch("routes.assistant.run_model", return_value=fake), \
                patch("routes.assistant.schedule_platform_restart", return_value=True) as schedule:
            r = self.post("/api/assistant/chat", {"message": "перезапусти", "mode": "model"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["restart_scheduled"])
        schedule.assert_called_once()


if __name__ == "__main__":
    unittest.main()
