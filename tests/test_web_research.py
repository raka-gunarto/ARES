"""v1.26: web_search, fetch_page links and browser fallback, readable argument
errors, and tools that stay loaded for the conversation (spec §5, §6.6)."""
from __future__ import annotations

import base64

from ares.core.session import Session
from ares.core.tool import BaseTool, ToolContext, ToolResult, argument_error, run_tool
from ares.plugins.tools.browser_tools import FetchPage, build_browser_tools
from ares.plugins.tools.web_extract import page_links, parse_bing, parse_duckduckgo
from ares.plugins.tools.web_search import WebSearch
from tests.test_agent import FakeLLM, build_agent, make_cli_event, make_tool_call_message

ARTICLE = "<p>" + "Plenty of real article text about ticket prices. " * 10 + "</p>"


def ctx(session=None) -> ToolContext:
    return ToolContext(user_id="primary", event=None, session=session, router=None,
                       memory=None, tasks=None, registry=None, services={})


# --- search-result parsing ---------------------------------------------------

DDG = """
<div class="result results_links results_links_deep result--ad ">
 <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fduckduckgo.com%2Fy.js%3Fad_domain%3Dx.com">Ad title</a>
 <a class="result__snippet" href="#">Buy now</a></div>
<div class="result results_links results_links_deep web-result ">
 <h2><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.headout.com%2Fcombo%2F&amp;rut=abc">Combo <b>Ticket</b> &amp; more</a></h2>
 <a class="result__snippet" href="//duckduckgo.com/l/?uddg=x">From <b>MYR 231.90</b> per person</a></div>
<div class="result results_links results_links_deep web-result ">
 <h2><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fsunwaylagoon.com%2Fetickets%2F&amp;rut=def">Sunway eTickets</a></h2></div>
"""


def test_duckduckgo_results_decode_the_real_url_and_skip_ads():
    results = parse_duckduckgo(DDG)
    assert [r["url"] for r in results] == ["https://www.headout.com/combo/",
                                          "https://sunwaylagoon.com/etickets/"]
    assert results[0]["title"] == "Combo Ticket & more"
    assert results[0]["snippet"] == "From MYR 231.90 per person"
    assert results[1]["snippet"] == ""


def test_bing_results_decode_the_click_redirect():
    target = base64.urlsafe_b64encode(b"https://www.klook.com/aquaria/").decode().rstrip("=")
    html = (f'<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&amp;p=1&amp;u=a1{target}&amp;ntb=1">'
            'Aquaria at Klook</a></h2><div class="b_caption"><p>RM 46.90 &amp; up</p></div></li>'
            '<li class="b_algo"><h2><a href="https://plain.example/page">Plain</a></h2></li>')
    results = parse_bing(html)
    assert [r["url"] for r in results] == ["https://www.klook.com/aquaria/", "https://plain.example/page"]
    assert results[0]["snippet"] == "RM 46.90 & up"


def test_page_links_are_absolute_distinct_and_named():
    html = ('<a href="/tickets">Tickets</a><a href="/tickets">Tickets again</a>'
            '<a href="#top">Top</a><a href="mailto:a@b">Mail</a><a href="https://x.com/p">'
            '<span>Partner</span></a><a href="/empty"></a>')
    assert page_links(html, "https://site.com/home") == [
        ("Tickets", "https://site.com/tickets"), ("Partner", "https://x.com/p")]


# --- web_search --------------------------------------------------------------

class FakeFetcher:
    def __init__(self, pages: dict[str, tuple[str, str | None]]) -> None:
        self.pages, self.urls = pages, []

    async def render_html(self, url, timeout_s=None):
        self.urls.append(url)
        for key, (html, err) in self.pages.items():
            if key in url:
                return html, url, err
        return "", url, "error: no fake page"


async def test_web_search_returns_numbered_results_with_urls():
    fetcher = FakeFetcher({"duckduckgo": (DDG, None)})
    result = await WebSearch(fetcher).run(ctx(), query="aquaria  sunway combo")
    assert result.ok
    assert "1. Combo Ticket & more\n   https://www.headout.com/combo/" in result.content
    assert "q=aquaria+sunway+combo" in fetcher.urls[0]


async def test_web_search_falls_back_to_the_next_engine():
    fetcher = FakeFetcher({"duckduckgo": ("<html>captcha</html>", None),
                           "bing": ('<li class="b_algo"><h2><a href="https://a.com/">A</a></h2></li>', None)})
    result = await WebSearch(fetcher).run(ctx(), query="q")
    assert result.ok and "via Bing" in result.content and "https://a.com/" in result.content


async def test_web_search_reports_every_engine_when_all_fail():
    fetcher = FakeFetcher({"duckduckgo": ("", "error: page load timed out after 30s")})
    result = await WebSearch(fetcher).run(ctx(), query="q")
    assert not result.ok
    assert "DuckDuckGo: page load timed out" in result.content and "Bing:" in result.content


def test_web_search_is_core_and_built_with_fetch_page():
    fetch, search = build_browser_tools({"sandbox_user": "ares-sbx", "workdir": "/x"})
    assert search.name == "web_search" and search.core and search.fetcher is fetch


# --- fetch_page: links and the browser fallback ------------------------------

class FakeBrowser:
    def __init__(self, ok: bool = True) -> None:
        self.ok, self.calls = ok, []

    async def run(self, ctx, **kw):
        self.calls.append(kw)
        return ToolResult(self.ok, "URL: https://x.com\n[1] button \"Accept\"\nPrices from RM 82")


def fetch_with(html: str, browser=None) -> FetchPage:
    tool = FetchPage("ares-sbx", "/home/ares-sbx")
    tool.browser = browser

    async def render(url, timeout_s=None):
        return html, url, None
    tool.render_html = render
    return tool


async def test_fetch_page_lists_the_page_links():
    tool = fetch_with(f'<html>{ARTICLE}<a href="/buy">Buy tickets</a></html>')
    result = await tool.run(ctx(), url="https://x.com/a")
    assert result.ok and "[links on this page]\n- Buy tickets → https://x.com/buy" in result.content


async def test_blocked_page_is_reopened_in_the_browser_in_a_conversation():
    browser = FakeBrowser()
    tool = fetch_with("<p>Just a moment...</p>", browser)
    result = await tool.run(ctx(session=Session(user_id="primary")), url="https://x.com")
    assert result.ok and "opened in the browser instead" in result.content
    assert "Prices from RM 82" in result.content
    assert browser.calls == [{"action": "open", "url": "https://x.com"}]


async def test_subagents_never_fall_back_to_the_signed_in_browser():
    browser = FakeBrowser()
    tool = fetch_with("<p>Just a moment...</p>", browser)
    result = await tool.run(ctx(session=None), url="https://x.com")
    assert not result.ok and "Try a different source" in result.content
    assert browser.calls == []


async def test_a_failed_browser_fallback_reports_the_block():
    tool = fetch_with("<p>Just a moment...</p>", FakeBrowser(ok=False))
    result = await tool.run(ctx(session=Session(user_id="primary")), url="https://x.com")
    assert not result.ok and "bot check" in result.content


# --- argument errors ---------------------------------------------------------

class NeedsEntity(BaseTool):
    name = "control_device"
    description = "x"
    keywords = ()
    parameters = {"type": "object", "properties": {"entity_id": {"type": "string"},
                                                   "action": {"type": "string"}, "data": {}},
                  "required": ["entity_id", "action"]}

    async def run(self, ctx, **kw):
        return ToolResult(True, f"{kw['action']} sent to {kw['entity_id']}")


def test_missing_argument_is_named_with_what_was_passed():
    msg = argument_error(NeedsEntity(), {"entity": "climate.x", "action": "set_hvac_mode"})
    assert "missing required argument(s): entity_id" in msg
    assert "You passed: entity, action" in msg
    assert "entity_id (required), action (required), data" in msg
    assert "The tool works" in msg


async def test_run_tool_turns_a_key_error_into_a_readable_one():
    class Crashes(NeedsEntity):
        parameters = {"type": "object", "properties": {"entity_id": {}, "action": {}}}
    result = await run_tool(Crashes(), ctx(), {"action": "on"})
    assert not result.ok and "needed argument 'entity_id'" in result.content


async def test_run_tool_runs_a_good_call():
    result = await run_tool(NeedsEntity(), ctx(), {"entity_id": "climate.x", "action": "on"})
    assert result.ok and result.content == "on sent to climate.x"


# --- tools stay loaded for the conversation ----------------------------------

class Hidden(NeedsEntity):
    name = "hidden_tool"
    keywords = ("hidden",)
    parameters = {"type": "object", "properties": {}}

    async def run(self, ctx, **kw):
        return ToolResult(True, "done")


def offered(llm: FakeLLM, call: int) -> set[str]:
    return {t["function"]["name"] for t in llm.calls[call]["tools"] or []}


async def test_a_tool_found_by_search_is_still_loaded_next_turn():
    llm = FakeLLM([make_tool_call_message("c1", "search_tools", {"query": "hidden"}),
                   {"role": "assistant", "content": "found it"},
                   {"role": "assistant", "content": "still here"}])
    agent, _, sessions = build_agent(llm)
    agent.registry.register(Hidden())
    await agent.handle(make_cli_event("find the hidden tool"))
    await agent.handle(make_cli_event("again"))
    assert "hidden_tool" not in offered(llm, 0)
    assert "hidden_tool" in offered(llm, 2)


async def test_a_tool_called_by_name_is_loaded_from_then_on():
    llm = FakeLLM([make_tool_call_message("c1", "hidden_tool", {}),
                   {"role": "assistant", "content": "ok"}])
    agent, _, sessions = build_agent(llm)
    agent.registry.register(Hidden())
    await agent.handle(make_cli_event("go"))
    assert "hidden_tool" in offered(llm, 1)
    assert "hidden_tool" in sessions.get("primary").loaded_tools


def test_home_read_and_control_are_core():
    from ares.plugins.tools.home_tools import ControlDevice, GetHomeState
    assert GetHomeState.core and ControlDevice.core
