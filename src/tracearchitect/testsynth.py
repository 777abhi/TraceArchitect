"""Day 5 — Week 1 Synthesis: generate Playwright tests from user stories.

This is where Days 2–4 come together. A plain-English user story becomes a
runnable Playwright pytest file, in three moves:

1. **Structured outputs (Day 2)** — :func:`tracearchitect.testgen.generate_test_case`
   turns the story into validated ``action`` / ``expected_result`` steps.
2. **DOM / accessibility tree (Day 4)** — :func:`tracearchitect.domtree.interactive_elements`
   gives the page's *real* ``role + name + selector`` inventory.
3. **Tool use (Day 3)** — the model does **not** guess selectors. It calls
   page-specific locator tools (built by :func:`page_locator_tools`) through
   :func:`tracearchitect.tooluse.run_agent`, so every selector in the emitted
   test is grounded in the page that was actually parsed.

QA angle: hallucinated selectors are the number-one failure mode of
"LLM writes my test" demos. Grounding the model in the accessibility outline and
forcing it to resolve locators via tools makes the generated test executable
instead of merely plausible. The final rendering step is pure Python, so the
generated source is deterministic and unit-testable offline.

Example:
    from tracearchitect.testsynth import generate_playwright_test

    source = generate_playwright_test(
        "As a user I can log in with my username and password",
        html=open("examples/sample_login.html").read(),
        url="http://localhost:8000/login",
    )
    print(source)  # runnable Playwright pytest file

Both Ollama calls sit behind the existing ``ChatClient`` protocols, so the whole
flow can be exercised with fake clients and no live model.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from tracearchitect.domtree import (
    AxNode,
    accessibility_tree,
    interactive_elements,
    to_outline,
)
from tracearchitect.testgen import ChatClient, GeneratedTestCase, TestStep, generate_test_case
from tracearchitect.tooluse import ChatClient as AgentChatClient
from tracearchitect.tooluse import Tool, run_agent

DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "llama3.2"

NOT_FOUND = "NOT_FOUND"

_AGENT_PROMPT = (
    "You are writing a Playwright test step for this page.\n"
    "Accessibility outline of the page:\n{outline}\n\n"
    "Test step action: {action}\n"
    "Expected result: {expected_result}\n\n"
    "Use the tools to find the CSS selector of the element this step acts on. "
    "Never invent a selector. Reply with the selector only, or "
    f"{NOT_FOUND} if no element on the page matches."
)

_FILL_VERBS = ("fill", "enter", "type", "input", "provide", "supply")
_CLICK_VERBS = ("click", "press", "submit", "tap", "select", "check", "toggle")
_NAVIGATE_VERBS = ("navigate", "open", "go to", "visit", "browse", "load")


# --- Page-specific locator tools (Day 3 pattern, Day 4 data) -----------------


def page_locator_tools(html: str) -> list[Tool]:
    """Build locator tools bound to one page's real interactive elements.

    Unlike :func:`tracearchitect.tooluse.default_test_tools`, which exposes a
    hardcoded login registry, these tools close over
    :func:`~tracearchitect.domtree.interactive_elements` for *this* page, so the
    model can only resolve selectors that genuinely exist.
    """
    elements = interactive_elements(html)

    def get_locator(element: str) -> str:
        """Return the CSS selector for a named UI element, or NOT_FOUND."""
        match = _match_element(element, elements)
        return match.selector if match else NOT_FOUND

    def list_elements() -> str:
        """Return the interactive controls as ``role "name"`` entries."""
        if not elements:
            return "(no interactive elements found)"
        return ", ".join(f'{el.role} "{el.name}"' for el in elements)

    return [
        Tool(
            name="get_locator",
            description="Get the CSS selector for a named UI element on this page.",
            parameters={
                "type": "object",
                "properties": {
                    "element": {
                        "type": "string",
                        "description": "Human name of the element, e.g. 'Username'.",
                    }
                },
                "required": ["element"],
            },
            func=get_locator,
        ),
        Tool(
            name="list_elements",
            description="List the interactive controls available on this page.",
            parameters={"type": "object", "properties": {}},
            func=lambda: list_elements(),
        ),
    ]


def _match_element(name: str, elements: list[AxNode]) -> AxNode | None:
    """Find the element whose accessible name best matches ``name``."""
    wanted = name.strip().lower()
    if not wanted:
        return None
    for el in elements:  # exact accessible-name match
        if el.name.strip().lower() == wanted:
            return el
    for el in elements:  # selector given verbatim
        if el.selector.lower() == wanted:
            return el
    for el in elements:  # substring either way ("username field" -> "Username")
        el_name = el.name.strip().lower()
        if el_name and (el_name in wanted or wanted in el_name):
            return el
    return None


# --- Step resolution ---------------------------------------------------------


@dataclass
class ResolvedStep:
    """A test step with the concrete selector the agent resolved for it."""

    action: str
    expected_result: str
    selector: str = ""

    @classmethod
    def from_step(cls, step: TestStep, selector: str) -> "ResolvedStep":
        return cls(
            action=step.action,
            expected_result=step.expected_result,
            selector=selector,
        )


def _extract_selector(answer: str, elements: list[AxNode]) -> str:
    """Pick a real page selector out of the agent's free-text answer."""
    text = answer.strip()
    known = sorted({el.selector for el in elements if el.selector}, key=len, reverse=True)
    for selector in known:
        if selector in text:
            return selector
    return ""


def resolve_steps(
    test_case: GeneratedTestCase,
    html: str,
    *,
    model: str | None = None,
    host: str | None = None,
    client: AgentChatClient | None = None,
) -> list[ResolvedStep]:
    """Ask the tool-using agent to ground each step in a real page selector."""
    outline = to_outline(accessibility_tree(html))
    elements = interactive_elements(html)
    tools = page_locator_tools(html)

    resolved: list[ResolvedStep] = []
    for step in test_case.steps:
        prompt = _AGENT_PROMPT.format(
            outline=outline,
            action=step.action,
            expected_result=step.expected_result,
        )
        result = run_agent(prompt, tools=tools, model=model, host=host, client=client)
        resolved.append(
            ResolvedStep.from_step(step, _extract_selector(result.answer, elements))
        )
    return resolved


# --- Pure, deterministic rendering ------------------------------------------


def _quoted_value(text: str) -> str:
    """Return the first quoted literal in ``text`` (the value to type), if any."""
    match = re.search(r"[\"'\u2018\u2019\u201c\u201d]([^\"'\u2018\u2019\u201c\u201d]+)", text)
    return match.group(1).strip() if match else ""


def _py_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _snake_case(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug or "generated"


def _step_lines(step: ResolvedStep, index: int) -> list[str]:
    """Render one resolved step as Playwright calls plus its assertion."""
    action_lower = step.action.lower()
    lines = [f"    # Step {index}: {step.action}"]

    if step.selector:
        target = f"page.locator({_py_str(step.selector)})"
        if any(verb in action_lower for verb in _FILL_VERBS):
            value = _quoted_value(step.action) or f"step-{index}-value"
            lines.append(f"    page.fill({_py_str(step.selector)}, {_py_str(value)})")
        elif any(verb in action_lower for verb in _CLICK_VERBS):
            lines.append(f"    page.click({_py_str(step.selector)})")
        else:
            lines.append(f"    {target}.wait_for()")
    elif any(verb in action_lower for verb in _NAVIGATE_VERBS):
        target = ""
        lines.append("    page.reload()")
    else:
        # No selector could be grounded: keep the step visible, not invented.
        lines.append(f"    # TODO: no page element matched this action ({NOT_FOUND})")
        target = ""

    lines.append(f"    # Expected: {step.expected_result}")
    expected_text = _quoted_value(step.expected_result)
    if expected_text:
        lines.append(
            f"    expect(page.get_by_text({_py_str(expected_text)})).to_be_visible()"
        )
    elif target:
        lines.append(f"    expect({target}).to_be_visible()")
    else:
        lines.append("    # TODO: add an assertion for the expected result")
    return lines


def render_playwright_test(
    test_case: GeneratedTestCase,
    steps: list[ResolvedStep],
    *,
    url: str = "about:blank",
) -> str:
    """Render resolved steps as runnable Playwright pytest source.

    Pure and deterministic: no model calls, so it is easy to unit-test offline.
    """
    lines = [
        '"""Playwright test generated by TraceArchitect (Day 5 synthesis).',
        "",
        f"User story test case: {test_case.title}",
        f"Summary: {test_case.summary}",
        f"Priority: {test_case.priority}",
        "",
        "Selectors were resolved from the page's accessibility tree via locator",
        "tools — not invented by the model. Review before committing.",
        '"""',
        "",
        "from playwright.sync_api import Page, expect",
        "",
        "",
        f"def test_{_snake_case(test_case.title)}(page: Page) -> None:",
        f"    page.goto({_py_str(url)})",
        "",
    ]
    for index, step in enumerate(steps, start=1):
        lines.extend(_step_lines(step, index))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --- Primary entry point -----------------------------------------------------


def generate_playwright_test(
    user_story: str,
    html: str,
    *,
    url: str = "about:blank",
    model: str | None = None,
    host: str | None = None,
    testgen_client: ChatClient | None = None,
    agent_client: AgentChatClient | None = None,
) -> str:
    """Generate runnable Playwright pytest source from a user story and a page.

    Args:
        user_story: Plain-English story, e.g. "As a user I can log in".
        html: The page's HTML (raw or rendered — see Day 4).
        url: URL the generated test navigates to.
        model: Ollama model tag; defaults to ``OLLAMA_MODEL`` or ``llama3.2``.
        host: Ollama base URL; defaults to ``OLLAMA_HOST`` or localhost.
        testgen_client: Optional chat client for the Day 2 structured-output call.
        agent_client: Optional chat client for the Day 3 tool-using agent.

    Returns:
        Playwright pytest source as a string.

    Raises:
        ValueError: if ``user_story`` is empty or whitespace.
        pydantic.ValidationError: if the test-case JSON does not match the schema.
    """
    if not user_story or not user_story.strip():
        raise ValueError("user_story must be a non-empty string")

    model = model or os.environ.get("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    host = host or os.environ.get("OLLAMA_HOST", DEFAULT_OLLAMA_HOST)

    test_case = generate_test_case(
        user_story, model=model, host=host, client=testgen_client
    )
    steps = resolve_steps(
        test_case, html, model=model, host=host, client=agent_client
    )
    return render_playwright_test(test_case, steps, url=url)
