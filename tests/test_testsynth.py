"""Offline tests for the Day 5 Playwright-test synthesis.

Two LLM roles are faked: a structured-output client (Day 2) that returns canned
test-case JSON, and a scripted agent client (Day 3) that emits a locator tool
call then a final answer. No live Ollama server is needed.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from tracearchitect.testsynth import (
    NOT_FOUND,
    ResolvedStep,
    generate_playwright_test,
    page_locator_tools,
    render_playwright_test,
)

SAMPLE_HTML = """
<html><body>
  <main>
    <h1>Sign in</h1>
    <form id="login-form">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" />
      <label for="password">Password</label>
      <input id="password" name="password" type="password" />
      <button id="login-btn" type="submit">Log in</button>
    </form>
  </main>
</body></html>
"""

TEST_CASE_JSON = json.dumps(
    {
        "title": "User can log in",
        "summary": "A registered user signs in with valid credentials.",
        "priority": "high",
        "tags": ["auth"],
        "steps": [
            {
                "action": "Enter 'alice' in the Username field",
                "expected_result": "Username field contains alice",
            },
            {
                "action": "Enter 'secret' in the Password field",
                "expected_result": "Password field is masked",
            },
            {
                "action": "Click the Log in button",
                "expected_result": "The 'Welcome back' banner is shown",
            },
        ],
    }
)


class FakeClient:
    """Stands in for ollama.Client in JSON mode, returning a canned response."""

    def __init__(self, content: str):
        self._content = content
        self.calls: list[dict[str, Any]] = []

    def chat(self, *, model: str, messages: list[dict[str, str]], format: Any) -> Any:
        self.calls.append({"model": model, "messages": messages, "format": format})
        return {"message": {"content": self._content}}


class FakeAgentClient:
    """Resolves each step by calling get_locator, then answers with the selector.

    It mimics the shape ``run_agent`` expects: a first turn carrying
    ``message.tool_calls[].function.{name,arguments}``, then a plain answer built
    from whatever the tool returned.
    """

    def __init__(self, elements: list[str]):
        self._elements = list(elements)
        self.calls: list[dict[str, Any]] = []
        self._pending_element: str | None = None

    def chat(self, *, model: str, messages: list[dict[str, Any]], tools: Any) -> Any:
        self.calls.append({"model": model, "messages": list(messages), "tools": tools})
        tool_results = [m for m in messages if m.get("role") == "tool"]
        if not tool_results:
            self._pending_element = self._elements.pop(0)
            return {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "get_locator",
                                "arguments": {"element": self._pending_element},
                            }
                        }
                    ],
                }
            }
        selector = tool_results[-1]["content"]
        return {"message": {"content": f"Use {selector}", "tool_calls": None}}


def _generate(elements: list[str], *, url: str = "http://localhost:8000/login") -> str:
    return generate_playwright_test(
        "As a user I can log in with my username and password",
        SAMPLE_HTML,
        url=url,
        testgen_client=FakeClient(TEST_CASE_JSON),
        agent_client=FakeAgentClient(elements),
    )


def test_page_locator_tools_resolve_real_selectors():
    tools = {t.name: t for t in page_locator_tools(SAMPLE_HTML)}

    assert tools["get_locator"].run({"element": "Username"}) == "#username"
    assert tools["get_locator"].run({"element": "password field"}) == "#password"
    assert tools["get_locator"].run({"element": "Log in"}) == "#login-btn"
    assert tools["get_locator"].run({"element": "spaceship"}) == NOT_FOUND

    listed = tools["list_elements"].run({})
    assert 'textbox "Username"' in listed
    assert 'button "Log in"' in listed


def test_page_locator_tools_schema_shape_matches_tooluse():
    schemas = [t.schema() for t in page_locator_tools(SAMPLE_HTML)]
    get_locator = next(s for s in schemas if s["function"]["name"] == "get_locator")

    assert get_locator["type"] == "function"
    assert get_locator["function"]["parameters"]["required"] == ["element"]


def test_generated_source_uses_tool_resolved_selectors():
    source = _generate(["Username", "Password", "Log in"])

    assert 'page.goto("http://localhost:8000/login")' in source
    assert 'page.fill("#username", "alice")' in source
    assert 'page.fill("#password", "secret")' in source
    assert 'page.click("#login-btn")' in source
    assert 'expect(page.get_by_text("Welcome back")).to_be_visible()' in source
    assert "def test_user_can_log_in(page: Page) -> None:" in source
    assert "from playwright.sync_api import Page, expect" in source
    # Nothing was invented: only selectors that exist on the page appear.
    assert "NOT_FOUND" not in source


def test_unresolved_selector_is_flagged_not_invented():
    source = _generate(["spaceship", "spaceship", "spaceship"])

    assert "page.fill(" not in source
    assert "page.click(" not in source
    assert f"no page element matched this action ({NOT_FOUND})" in source


def test_render_is_pure_and_deterministic():
    from tracearchitect.testgen import GeneratedTestCase

    test_case = GeneratedTestCase.model_validate_json(TEST_CASE_JSON)
    steps = [
        ResolvedStep(
            action="Click the Log in button",
            expected_result="Dashboard is shown",
            selector="#login-btn",
        )
    ]

    first = render_playwright_test(test_case, steps, url="about:blank")
    second = render_playwright_test(test_case, steps, url="about:blank")

    assert first == second
    assert 'page.click("#login-btn")' in first
    assert 'expect(page.locator("#login-btn")).to_be_visible()' in first


def test_generated_source_is_valid_python():
    compile(_generate(["Username", "Password", "Log in"]), "generated.py", "exec")


def test_invalid_test_case_json_raises_validation_error():
    bad = json.dumps(
        {"title": "x", "summary": "y", "priority": "urgent", "steps": []}
    )
    with pytest.raises(ValidationError):
        generate_playwright_test(
            "story",
            SAMPLE_HTML,
            testgen_client=FakeClient(bad),
            agent_client=FakeAgentClient([]),
        )


def test_empty_user_story_rejected():
    with pytest.raises(ValueError):
        generate_playwright_test(
            "   ",
            SAMPLE_HTML,
            testgen_client=FakeClient(TEST_CASE_JSON),
            agent_client=FakeAgentClient([]),
        )
