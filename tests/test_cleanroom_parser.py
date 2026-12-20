"""Original offline unit tests for ai_mode_mcp.parser (Milestone 3)."""

from __future__ import annotations

from pathlib import Path
import sys

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from ai_mode_mcp.models import Citation
from ai_mode_mcp.parser import ParsedAnswer, extract_answer_region, parse_answer


def test_headings_paragraphs_emphasis_links_and_whitespace() -> None:
    html = """
    <div class="otQkpb">  ###   Overview &amp; Basics  </div>
    <div class="n6owBd">
      Python\u200b   uses   <span class="Yjhzub">  dynamic   typing  </span>
      and <em>  readable  </em> syntax.
      Read the <a href="https://docs.python.org/3/">official docs</a>,
      visit <a href="https://example.org/plain"></a>,
      or ignore <a href="javascript:void(0)">noop text</a>.
    </div>
    <h3>## Deep Dive</h3>
    <div class="T286Pc">
      Use <code>dict.get()</code> for safe lookups, and <strong>never</strong> panic.
      <b>   </b><i>   </i>
    </div>
    <div class="otQkpb">##   </div>
    <pre><code class="language-python">def add(a, b):
    return a + b
</code></pre>
    """
    result = parse_answer(html)
    assert isinstance(result, ParsedAnswer)
    assert "## Overview & Basics" in result.content
    assert "### Overview" not in result.content
    assert "### Deep Dive" in result.content
    assert "### ## Deep Dive" not in result.content
    assert "Python uses **dynamic typing** and *readable* syntax." in result.content
    assert "[official docs](https://docs.python.org/3/)" in result.content
    assert "[https://example.org/plain](https://example.org/plain)" in result.content
    assert "noop text" in result.content
    assert "javascript:" not in result.content
    assert "`dict.get()`" in result.content
    assert "**never**" in result.content
    assert "** dynamic" not in result.content
    assert "typing **" not in result.content
    assert "* readable" not in result.content
    assert "readable *" not in result.content
    assert "```python\ndef add(a, b):\n    return a + b\n```" in result.content
    assert "\u200b" not in result.content
    assert "\n## \n" not in result.content
    assert "## Sources" not in result.content


def test_citation_chip_void_img_does_not_swallow_following_text() -> None:
    html = (
        '<div class="n6owBd">'
        "Water boils at 100 C "
        '<a class="NMq1me" href="https://physics.example/boiling" aria-label="Opens in new tab">'
        '<img src="https://www.google.com/s2/favicons?domain=physics.example">'
        "<span>Physics Guide 3 sites</span>"
        "</a> "
        "at standard atmospheric pressure."
        "</div>"
    )
    result = parse_answer(html)
    assert (
        result.content
        == "Water boils at 100 C [[Physics Guide](https://physics.example/boiling)] "
        "at standard atmospheric pressure."
    )
    assert result.citations == [
        Citation(index=1, url="https://physics.example/boiling", title="Physics Guide")
    ]
    assert result.images == []


def test_multiple_citation_chips_dedupe_badges_and_hostname_fallback() -> None:
    html = (
        "<p>"
        "First claim "
        '<a class="PMDqCb" href="https://alpha.example/article">'
        '<img src="https://alpha.example/favicon.ico">[Alpha Reference 2 个站点]'
        "</a>, "
        "second claim "
        '<a href="https://beta.example/docs" aria-label="View related links">'
        '<img src="https://beta.example/icon.png">'
        "</a>, "
        "repeated first "
        '<span class="source-chip"><a href="https://alpha.example/article">Alpha Again</a></span>.'
        "</p>"
    )
    result = parse_answer(html)
    assert "[[Alpha Reference](https://alpha.example/article)]" in result.content
    assert "[[beta.example](https://beta.example/docs)]" in result.content
    assert "[[Alpha Again](https://alpha.example/article)]" in result.content
    assert "个站点" not in result.content
    assert result.citations == [
        Citation(
            index=1,
            url="https://alpha.example/article",
            title="Alpha Reference",
        ),
        Citation(
            index=2,
            url="https://beta.example/docs",
            title="beta.example",
        ),
    ]
    assert "## Sources" not in result.content


def test_images_collected_deduped_and_appended_not_inline() -> None:
    img1 = "https://encrypted-tbn0.gstatic.com/images?q=tbn:ANd9GcFirst"
    img2 = "https://encrypted-tbn1.gstatic.com/images?q=tbn:ANd9GcSecond"
    html = f"""
    <div class="n6owBd">
      A scenic view of the mountains.
      <img src="{img1}" alt="Peak">
      <img src="/encrypted-tbn0/relative-should-skip.jpg">
      <img src="https://cdn.example.com/regular-photo.jpg">
      <a class="NMq1me" href="https://geo.example/alps">
        <img src="https://www.google.com/s2/favicons?domain=geo.example">
        Alps
      </a>
      <img src="{img1}">
      <div aria-hidden="true">
        Hidden caption text
        <img src="{img2}">
      </div>
    </div>
    """
    result = parse_answer(html)
    assert result.images == [img1, img2]
    assert "Hidden caption text" not in result.content
    assert "regular-photo.jpg" not in result.content
    assert "relative-should-skip.jpg" not in result.content

    body, sep, tail = result.content.partition("\n\n## Images\n\n")
    assert sep == "\n\n## Images\n\n"
    assert img1 not in body
    assert img2 not in body
    assert tail == f"![]({img1})\n![]({img2})"


def test_follow_up_questions_extracted_filtered_and_appended() -> None:
    html = """
    <div class="n6owBd">Rust guarantees memory safety at compile time.</div>
    <button class="zckduc">"How does the borrow checker work?"</button>
    <div class="RkJvxe">[Compare Rust vs C++ performance?] 4 sites</div>
    <span class="YHsVn">How does the borrow checker work?</span>
    <button class="zckduc">Copy</button>
    <button class="RkJvxe">Share</button>
    <button class="YHsVn">Good response</button>
    """
    result = parse_answer(html)
    assert result.follow_up_questions == [
        "How does the borrow checker work?",
        "Compare Rust vs C++ performance?",
    ]
    body, sep, tail = result.content.partition("\n\n## Follow-ups\n\n")
    assert sep == "\n\n## Follow-ups\n\n"
    assert "borrow checker" not in body
    assert "Rust guarantees memory safety at compile time." == body
    assert tail == (
        "- How does the borrow checker work?\n"
        "- Compare Rust vs C++ performance?"
    )


def test_region_selection_cut_markers_and_non_cut_chip_labels() -> None:
    prefix = (
        '<div class="n6owBd">Keep this '
        '<a class="NMq1me" aria-label="Opens in new tab" href="https://a.example">A</a> '
        'and <a class="PMDqCb" aria-label="在新标签页中打开" href="https://b.example">B</a>.'
        "</div>"
    )

    assert extract_answer_region(prefix) == prefix

    cut_cases = [
        '<div aria-label="7 sites">Trailing panel</div>',
        '<button aria-label="N sites">Generic panel</button>',
        '<section data-type="hovc">Hover card</section>',
        '<div class="outer N6Axvb extra">Evidence list</div>',
        '<footer class="vIWmYe">Feedback chrome</footer>',
    ]
    for suffix in cut_cases:
        combined = prefix + suffix
        assert extract_answer_region(combined) == prefix
        parsed = parse_answer(combined)
        assert "Keep this" in parsed.content
        assert "Trailing panel" not in parsed.content
        assert "Generic panel" not in parsed.content
        assert "Hover card" not in parsed.content
        assert "Evidence list" not in parsed.content
        assert "Feedback chrome" not in parsed.content
        assert len(parsed.citations) == 2

    # Whichever marker comes first wins.
    earliest_first = (
        prefix
        + '<div class="vIWmYe">Chrome first</div>'
        + '<div aria-label="12 sites">Sites second</div>'
    )
    assert extract_answer_region(earliest_first) == prefix


def test_nested_lists_line_breaks_tables_and_noise_cleanup() -> None:
    html = """
    <div class="n6owBd">[Highlight start]Line one<br>Line two[Highlight end]   </div>
    <ul>
      <li>Top A
        <ul>
          <li>Nested A1</li>
          <li>Nested A2</li>
        </ul>
      </li>
      <li>Top B</li>
    </ul>
    <div class="Z1qcYe">Standalone bullet 1</div>
    <div class="Z1qcYe">Standalone bullet 2</div>
    <table>
      <thead>
        <tr><th>Feature</th><th>Status</th></tr>
      </thead>
      <tbody>
        <tr><td><strong>Speed</strong></td><td>Fast   &amp;   lean</td></tr>
        <tr><td><em>Safety</em></td><td>Verified</td></tr>
      </tbody>
    </table>
    """
    result = parse_answer(html)
    assert "[Highlight start]" not in result.content
    assert "[Highlight end]" not in result.content
    assert "Line one\nLine two" in result.content
    assert "- Top A\n  - Nested A1\n  - Nested A2\n- Top B" in result.content
    assert "- Standalone bullet 1\n- Standalone bullet 2" in result.content
    expected_table = (
        "| Feature | Status |\n"
        "| --- | --- |\n"
        "| **Speed** | Fast & lean |\n"
        "| *Safety* | Verified |"
    )
    assert expected_table in result.content
    for line in result.content.splitlines():
        assert line == line.rstrip(" \t")


def test_malformed_html_and_ignored_elements_never_raise() -> None:
    malformed = """
    <html>
      <head><title>Ignored Head</title><meta charset="utf-8"><link rel="icon"></head>
      <style>.hidden { color: red; }</style>
      <script>const x = 1 < 2; console.log("secret");</script>
      <noscript>Enable JS</noscript>
      <template><p>Template text</p></template>
      <svg><text>SVG label</text></svg>
      <div aria-hidden="true">Screen reader hidden</div>
      <div class="n6owBd">
        Condition: x < 10 and y > 3.
        <b>Unclosed bold with <a class="NMq1me" href="https://one.example">
          <img src="https://one.example/fav.ico">One
          <a class="NMq1me" href="https://two.example">Two</a>
        </a>
        <div attr="unterminated
    """
    region = extract_answer_region(malformed)
    assert isinstance(region, str)

    result = parse_answer(malformed)
    assert isinstance(result, ParsedAnswer)
    assert "Ignored Head" not in result.content
    assert "color: red" not in result.content
    assert "secret" not in result.content
    assert "Enable JS" not in result.content
    assert "Template text" not in result.content
    assert "SVG label" not in result.content
    assert "Screen reader hidden" not in result.content
    assert "x < 10 and y > 3." in result.content
    assert "[[One](https://one.example)]" in result.content
    assert "[[Two](https://two.example)]" in result.content

    assert extract_answer_region("") == ""
    assert parse_answer("") == ParsedAnswer(content="")


def test_observed_chinese_ui_chrome_and_highlight_markers_are_stripped():
    from ai_mode_mcp.parser import parse_answer

    html = (
        "<h3>AI 模式针对“问题”的回复</h3>"
        "<p>2 + 2 equals [突显文字开始] <strong>4</strong> [突显文字结束] .</p>"
        "<p>全部显示收起</p><p>已复制到剪贴板</p><p>关于此回答</p>"
        "<p>AI 可能会出错，请注意核查 AI 回答</p><p>关于您的地点</p>"
        "<h3>已分享</h3><p>0 个文件</p><p>真正的答案结尾。</p>"
    )
    out = parse_answer(html)
    assert "2 + 2 equals **4** ." in out.content
    assert "真正的答案结尾。" in out.content
    for noise in (
        "AI 模式针对", "突显文字", "全部显示", "已复制", "关于此回答",
        "AI 可能会出错", "关于您的地点", "已分享", "个文件",
    ):
        assert noise not in out.content, noise
