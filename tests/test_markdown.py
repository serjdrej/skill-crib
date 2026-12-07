"""Headings, sections, the outline and `auto` over the text of a skill or a Markdown resource.

Tests for docs/contracts.md, "The MCP surface", "Search, outline and resources" (Headings and
sections; `auto`, and Markdown).  The fence, outline-price and section tests, and the three
`auto` tests, are carried over from an earlier implementation, where they read through a
catalog; here they call the functions of `skill_crib.markdown` on the text itself.
"""

import re

import pytest

from skill_crib import markdown
from skill_crib.markdown import (
    AUTO_OUTLINE_THRESHOLD_BYTES,
    SectionNotFound,
    auto,
    is_markdown,
    outline,
    section,
)

THREE_SECTIONS = "# Overview\nShort introduction.\n## Details\nDeep detail.\n# Next\nAnother section."


def size(text: str) -> int:
    return len(text.encode("utf-8"))


def priced_lines(rendered: str) -> list[tuple[str, int]]:
    """The (heading line, price) of every priced line of an outline."""
    found = []
    for line in rendered.split("\n"):
        match = re.fullmatch(r"(#{1,6} .+?) +\[(\d+) B\]", line)
        if match is not None:
            found.append((match.group(1), int(match.group(2))))
    return found


def test_the_threshold_is_4096_bytes() -> None:
    assert AUTO_OUTLINE_THRESHOLD_BYTES == 4096


def test_outline_prices_every_section_so_a_section_read_can_be_chosen() -> None:
    rendered = outline(THREE_SECTIONS)

    heading_lines = [line for line in rendered.split("\n") if line.startswith("#")]
    assert len(heading_lines) == 3
    for line in heading_lines:
        assert re.search(r"\[\d+ B\]$", line), f"section is not priced: {line!r}"
    assert "section=" in rendered.split("\n")[0]


def test_the_outline_header_is_literal() -> None:
    header = outline(THREE_SECTIONS).split("\n")[0]

    assert header == (
        f"3 sections, {size(THREE_SECTIONS)} B of body. "
        'Read one with section="<heading text>" instead of the whole text; '
        "a size below counts a heading's nested sections with it."
    )
    assert outline("# Only\nx").startswith("1 sections, ")


def test_the_outline_lists_each_heading_line_as_on_disk_with_its_price() -> None:
    text = "# Overview\nShort introduction.\n## Details  \nDeep detail.\n"

    assert outline(text).split("\n")[1:] == [
        f"# Overview [{size('# Overview' + chr(10) + 'Short introduction.' + chr(10) + '## Details  ' + chr(10) + 'Deep detail.')} B]",
        f"## Details   [{size('## Details  ' + chr(10) + 'Deep detail.')} B]",
    ]


def test_a_section_named_by_its_outline_line_still_resolves() -> None:
    line = next(line for line in outline(THREE_SECTIONS).split("\n") if "Details" in line)

    bare = section(THREE_SECTIONS, "Details")
    pasted = section(THREE_SECTIONS, line)

    assert bare == "## Details\nDeep detail."
    assert pasted == bare


def test_outline_prices_a_section_at_what_that_section_read_returns() -> None:
    checked = 0
    for line in outline(THREE_SECTIONS).split("\n")[1:]:
        price = int(re.search(r"\[(\d+) B\]$", line).group(1))
        assert size(section(THREE_SECTIONS, line)) == price, line
        checked += 1
    assert checked == 3, "no priced heading was checked, so this proved nothing"


@pytest.mark.parametrize("heading_line", ["# #hashtag", "# ## x", "## # y"])
def test_a_heading_whose_text_begins_with_a_hash_is_readable_from_its_outline_line(
    heading_line: str,
) -> None:
    text = f"# Before\nb\n{heading_line}\nbody\n# After\na"

    lines = outline(text).split("\n")[1:]
    line = next(line for line in lines if line.startswith(heading_line + " ["))
    expected = size(section(text, line))
    assert expected == int(re.search(r"\[(\d+) B\]$", line).group(1))
    assert section(text, line).startswith(heading_line + "\nbody")
    assert section(text, heading_line) == section(text, line)


@pytest.mark.parametrize(
    "text",
    [
        "# A\nx\n# A [3 B]\ny",
        "# A [3 B]\ny\n# A\nx",
        "## x\none\n# ## x\ntwo",
        "# ## x\ntwo\n## x\none",
    ],
)
def test_every_outline_line_reads_exactly_its_own_price(text: str) -> None:
    lines = outline(text).split("\n")[1:]
    assert len(lines) == 2
    for line in lines:
        price = int(re.search(r"\[(\d+) B\]$", line).group(1))
        assert size(section(text, line)) == price, line
        assert section(text, line).startswith(line.rsplit(" [", 1)[0])


def test_a_bare_hashtag_reads_a_heading_whose_text_begins_with_a_hash() -> None:
    text = "# #hashtag\nbody\n# After\na"

    assert section(text, "#hashtag") == "# #hashtag\nbody"
    # An earlier reading that matches wins over the later one.
    assert section("# hashtag\nplain\n# #hashtag\nfancy", "#hashtag") == "# hashtag\nplain"


def test_an_exact_match_wins_over_a_stripped_price() -> None:
    text = "# Prices [12 B]\nx\n# Other\ny"

    assert section(text, "Prices [12 B]") == "# Prices [12 B]\nx"
    line = outline(text).split("\n")[1]
    assert section(text, line) == "# Prices [12 B]\nx"
    # With nothing matching as written, the trailing price is stripped.
    assert section("# Prices\nx", "Prices [99 B]") == "# Prices\nx"
    # A price with no space before it is not a price.
    with pytest.raises(SectionNotFound):
        section("# Prices\nx", "Prices[99 B]")


def test_a_section_ends_before_the_next_heading_of_its_level_or_higher() -> None:
    text = "# A\na\n## B\nb\n### B1\nb1\n## C\nc\n# D\nd"

    assert section(text, "B") == "## B\nb\n### B1\nb1"
    assert section(text, "C") == "## C\nc"
    assert section(text, "D") == "# D\nd"


def test_a_section_includes_its_nested_headings() -> None:
    text = "# A\na\n## B\nb\n### B1\nb1\n## C\nc\n# D\nd"

    assert section(text, "A") == "# A\na\n## B\nb\n### B1\nb1\n## C\nc"
    assert priced_lines(outline(text))[0] == ("# A", size(section(text, "A")))


def test_a_section_has_no_final_line_break() -> None:
    assert section("# A\nbody\n", "A") == "# A\nbody"
    assert section("# A\nbody\n\n", "A") == "# A\nbody\n"
    assert section("# A\nbody\n# B\nmore\n", "A") == "# A\nbody"
    assert section("# A", "A") == "# A"


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_a_crlf_body_sections_and_prices_in_its_own_bytes(newline: str) -> None:
    text = newline.join(["# A", "line", "## B", "x", "# C", "end", ""])

    assert section(text, "A") == newline.join(["# A", "line", "## B", "x"])
    assert section(text, "B") == newline.join(["## B", "x"])
    rendered = outline(text)
    assert "\r" not in rendered
    assert rendered.split("\n")[0].startswith(f"3 sections, {size(text)} B of body.")
    prices = priced_lines(rendered)
    assert [heading for heading, _ in prices] == ["# A", "## B", "# C"]
    for line in rendered.split("\n")[1:]:
        price = int(re.search(r"\[(\d+) B\]$", line).group(1))
        assert price == size(section(text, line)), line
    assert prices[0][1] == size(newline.join(["# A", "line", "## B", "x"]))


def test_a_lone_cr_and_a_form_feed_are_told_apart() -> None:
    # A lone CR ends a line; a form feed, a vertical tab and U+2028 do not.
    text = "# A\rbody\f# not a heading # nor this\r# B\rb"

    assert outline(text).split("\n")[0].startswith("2 sections, ")
    assert section(text, "A") == "# A\rbody\f# not a heading # nor this"


def test_a_heading_starts_at_column_zero_with_one_to_six_hashes_and_a_space() -> None:
    text = " # indented\n#nospace\n####### seven\n###### six\n#\n# \n# Real"

    assert [heading for heading, _ in priced_lines(outline(text))] == ["###### six", "# Real"]


def test_outline_does_not_sell_a_line_inside_a_fence_as_a_section() -> None:
    body = (
        "# Overview\n"
        "Short introduction.\n"
        "```bash\n"
        "# Capture the workspace before Step 5 changes directory\n"
        "echo capture\n"
        "```\n"
        "# Next\n"
        "Another section."
    )

    rendered = outline(body)

    assert "Capture the workspace" not in rendered
    assert rendered.startswith("2 sections,")


def test_a_tilde_fence_hides_its_contents_from_the_outline() -> None:
    body = (
        "# Overview\n"
        "~~~markdown\n"
        "## A sample heading, shown rather than declared\n"
        "~~~\n"
        "# Next\n"
        "Another section."
    )

    rendered = outline(body)

    assert "shown rather than declared" not in rendered
    assert rendered.startswith("2 sections,")


def test_a_fence_inside_a_longer_fence_does_not_end_it() -> None:
    body = (
        "# Overview\n"
        "````markdown\n"
        "## An outer sample\n"
        "```text\n"
        "## An inner sample\n"
        "```\n"
        "````\n"
        "# Next\n"
        "Another section."
    )

    rendered = outline(body)

    assert "sample" not in rendered
    assert rendered.startswith("2 sections,")


def test_a_fence_line_carrying_a_language_never_closes_a_block() -> None:
    body = (
        "# Overview\n"
        "```markdown\n"
        "## An outer sample\n"
        "```text\n"
        "## A leaked sample\n"
        "```\n"
        "# Next\n"
        "Another section."
    )

    rendered = outline(body)

    assert "sample" not in rendered
    assert "# Next" in rendered
    assert rendered.startswith("2 sections,")


def test_a_closing_fence_may_be_followed_by_spaces_or_tabs_and_nothing_else() -> None:
    def count(closer: str) -> str:
        body = f"# Overview\n```\n## inside\n{closer}\n# Next\n"
        return outline(body).split("\n")[0].split(" ")[0]

    assert count("```") == "2"
    assert count("``` ") == "2"
    assert count("```\t \t") == "2"
    # Not nothing: no-break space, form feed, vertical tab, ideographic space, text.
    for tail in (" ", "\f", "\v", "　", " x"):
        assert count("```" + tail) == "1", repr(tail)


def test_a_fence_of_the_other_character_does_not_close_a_block() -> None:
    body = "# Overview\n```\n~~~\n## inside\n```\n# Next\n"

    assert outline(body).startswith("2 sections,")
    assert "inside" not in outline(body)


def test_a_fence_indented_under_a_list_item_still_opens_and_closes() -> None:
    body = (
        "# Overview\n"
        "   ```bash\n"
        "   echo indented opener\n"
        "```\n"
        "# Middle\n"
        "```bash\n"
        "echo indented closer\n"
        "   ```\n"
        "# Next\n"
        "Another section."
    )

    rendered = outline(body)

    assert "# Middle" in rendered
    assert "# Next" in rendered
    assert rendered.startswith("3 sections,")


def test_a_fence_indented_four_spaces_is_not_a_fence() -> None:
    body = "# Overview\n    ```bash\n# Next\n"

    assert outline(body).startswith("2 sections,")


def test_a_fence_left_open_keeps_the_rest_of_the_file_inside_it() -> None:
    body = (
        "# Overview\n"
        "Short introduction.\n"
        "```bash\n"
        "# A comment the author never fenced off\n"
        "echo go\n"
    )

    rendered = outline(body)

    assert "never fenced off" not in rendered
    assert rendered.startswith("1 sections,")
    assert section(body, "Overview").endswith("echo go")


def test_several_matching_headings_follow_q18() -> None:
    body = "# Overview\n## Details\nThe first detail.\n# Next\n## details\nThe second detail.\n### DETAILS\nThird."

    with pytest.raises(SectionNotFound) as ambiguous:
        section(body, "Details")
    with pytest.raises(SectionNotFound) as missing:
        section(body, "Nowhere")

    assert "ambiguous" in ambiguous.value.message
    assert "3" in ambiguous.value.message
    assert "ambiguous" not in missing.value.message
    assert missing.value.message != ambiguous.value.message
    assert str(ambiguous.value) == ambiguous.value.message

    two = "# Overview\n## Details\na\n# Next\n## Details\nb"
    with pytest.raises(SectionNotFound) as pair:
        section(two, "## Details [5 B]")
    assert "ambiguous" in pair.value.message and "2" in pair.value.message


def test_a_section_matches_case_folded_and_ignores_the_outline_decoration() -> None:
    text = "# Straße\nx\n# Next\ny"

    assert section(text, "STRASSE") == "# Straße\nx"
    assert section(text, "  ## strasse  [12 B]") == "# Straße\nx"


def test_a_missing_section_message_carries_no_path_or_the_argument() -> None:
    with pytest.raises(SectionNotFound) as error:
        section("# A\nx", "secret-name")

    assert "secret-name" not in error.value.message


def test_the_kelvin_sign_is_not_a_k_in_a_markdown_name() -> None:
    assert not is_markdown("a.marKdown")
    assert is_markdown("a.marKdown")


def test_markdown_is_md_or_markdown_case_insensitively() -> None:
    for name in ("a.md", "A.MD", "dir/b.markdown", "dir/c.Markdown", "x.MarkDown", ".md"):
        assert is_markdown(name), name
    for name in ("a.mdx", "md", "notes.txt", "a.md.txt", "a.markdown.bak", "a.mkd", ""):
        assert not is_markdown(name), name


# --- mode="auto" -------------------------------------------------------------


def test_auto_returns_the_body_at_or_under_the_threshold() -> None:
    small_body = "# Overview\n" + ("x" * (AUTO_OUTLINE_THRESHOLD_BYTES - 20))
    exact = "# Overview\n" + ("x" * (AUTO_OUTLINE_THRESHOLD_BYTES - 11))

    assert auto(small_body) == small_body
    assert size(exact) == AUTO_OUTLINE_THRESHOLD_BYTES
    assert auto(exact) == exact


def test_auto_returns_the_outline_with_the_note_over_the_threshold() -> None:
    filler = "y" * (AUTO_OUTLINE_THRESHOLD_BYTES + 500)
    large_body = f"# Overview\n{filler}\n## Details\nMore detail.\n"

    result = auto(large_body)

    lines = result.split("\n")
    assert lines[0] == (
        f"Over {AUTO_OUTLINE_THRESHOLD_BYTES} B of body, so this is the outline; "
        'pass mode="full" for the whole text.'
    )
    assert lines[0] == 'Over 4096 B of body, so this is the outline; pass mode="full" for the whole text.'
    # Everything after the note line is exactly the outline.
    assert "\n".join(lines[1:]) == outline(large_body)


def test_auto_counts_bytes_and_not_characters() -> None:
    body = "# Overview\n" + ("é" * (AUTO_OUTLINE_THRESHOLD_BYTES // 2))

    assert len(body) < AUTO_OUTLINE_THRESHOLD_BYTES < size(body)
    assert auto(body).startswith("Over 4096 B of body")


def test_auto_returns_the_body_in_full_when_over_the_threshold_with_no_heading() -> None:
    headingless_body = "x" * (AUTO_OUTLINE_THRESHOLD_BYTES + 500)
    fenced_only = "```\n# not a heading\n```\n" + headingless_body

    assert auto(headingless_body) == headingless_body
    assert auto(fenced_only) == fenced_only


def _probe_auto_note() -> str:
    probe_body = "# Probe\n" + ("x" * (AUTO_OUTLINE_THRESHOLD_BYTES + 1000))
    probe_result = auto(probe_body)
    assert probe_result != probe_body
    return probe_result.split("\n", 1)[0]


def test_auto_literal_note_format() -> None:
    expected_note = (
        f"Over {AUTO_OUTLINE_THRESHOLD_BYTES} B of body, so this is the outline; "
        'pass mode="full" for the whole text.'
    )
    actual_note = _probe_auto_note()
    assert actual_note == expected_note
    assert actual_note == 'Over 4096 B of body, so this is the outline; pass mode="full" for the whole text.'


class TrackedMarks(list):
    """A list wrapper tracking item reads and slice copies to detect quadratic behavior."""

    def __init__(self, iterable=(), tracker_state: dict[str, int] | None = None):
        super().__init__(iterable)
        if tracker_state is None:
            self._state = {"item_reads": 0, "copied_elements": 0}
        else:
            self._state = tracker_state

    @property
    def item_reads(self) -> int:
        return self._state["item_reads"]

    @property
    def copied_elements(self) -> int:
        return self._state["copied_elements"]

    def __getitem__(self, index):
        if isinstance(index, slice):
            result = super().__getitem__(index)
            self._state["copied_elements"] += len(result)
            return TrackedMarks(result, tracker_state=self._state)
        self._state["item_reads"] += 1
        return super().__getitem__(index)

    def __iter__(self):
        for i in range(len(self)):
            self._state["item_reads"] += 1
            yield super().__getitem__(i)

    def copy(self):
        # Reject unobservable copy path
        raise TypeError("Unobservable .copy() to ordinary list is rejected by tracker")


def test_outline_work_is_linear_in_headings_and_does_not_copy_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for num_headings in (20, 50, 100):
        # Build document with distinct lines: natural heading lines and custom body lines
        lines_text = []
        for i in range(num_headings):
            lines_text.append(f"# Natural Heading {i}")
            lines_text.append(f"Injected Custom Title {i}")
        body = "\n".join(lines_text) + "\n"

        tracked_marks_instances: list[TrackedMarks] = []

        def intercept_headings(text: str, lines: list[tuple[int, int]]):
            # Inject distinguishable marks:
            # 1. line_idx points to the odd lines (Injected Custom Title i), not natural headings
            # 2. lvl alternates between 1 and 2 (so odd headings are nested under even headings)
            injected = [
                (2 * i + 1, 2 if i % 2 == 1 else 1, f"Ignored Text {i}")
                for i in range(num_headings)
            ]
            tracker = TrackedMarks(injected)
            tracked_marks_instances.append(tracker)
            return tracker

        monkeypatch.setattr(markdown, "_headings", intercept_headings)

        rendered = outline(body)

        assert len(tracked_marks_instances) == 1
        tracker = tracked_marks_instances[0]

        # The output must prove consumption of injected line_idx marks, differing from body headings
        assert rendered.startswith(f"{num_headings} sections,")
        rendered_lines = rendered.split("\n")[1:]
        assert len(rendered_lines) == num_headings

        for i in range(num_headings):
            assert f"Injected Custom Title {i}" in rendered
            assert f"# Natural Heading {i}" not in rendered

        # Section 0 extent proves consumption of injected lvl (nested level 2 under level 1)
        # Even headings have level 1, odd headings have level 2.
        # Section 0 (level 1) extends across heading 1 (level 2) until heading 2 (level 1),
        # so its price includes Injected Custom Title 1 and the line after it.
        body_spans = markdown._lines(body)
        byte_spans = markdown._line_byte_spans(body, body_spans)
        expected_sec0_price = byte_spans[4][1] - byte_spans[1][0]
        assert f"Injected Custom Title 0 [{expected_sec0_price} B]" in rendered

        # Structural check: positive observed reads, zero quadratic slice copies, strictly linear reads
        assert tracker.item_reads >= num_headings, f"tracker observed no reads: {tracker.item_reads}"
        assert tracker.copied_elements == 0, f"quadratic marks copies detected: {tracker.copied_elements}"
        assert tracker.item_reads <= 2 * num_headings, f"excessive item reads: {tracker.item_reads}"


def test_outline_negative_control_catches_copy_bypass_and_quadratic_walk() -> None:
    num_headings = 20
    tracker = TrackedMarks([(i, 1, f"Heading {i}") for i in range(num_headings)])

    # 1. Direct .copy() bypass is rejected to prevent unobservable ordinary list detachment
    with pytest.raises(TypeError, match="Unobservable .copy\\(\\)"):
        tracker.copy()

    # 2. Positive read assertion catches any 0-read bypass (such as unobserved list.copy)
    assert tracker.item_reads == 0
    with pytest.raises(AssertionError, match="positive observed reads"):
        assert tracker.item_reads >= num_headings, "positive observed reads required"

    # 3. Old quadratic walk (slicing marks[pos + 1:]) produces H*(H-1)/2 slice copies
    # and is caught by the zero-copy check
    legacy_tracker = TrackedMarks([(i, 1, f"Heading {i}") for i in range(num_headings)])
    for pos in range(len(legacy_tracker)):
        _tail = legacy_tracker[pos + 1 :]
    expected_copies = (num_headings * (num_headings - 1)) // 2
    assert legacy_tracker.copied_elements == expected_copies == 190
    with pytest.raises(AssertionError, match="quadratic marks copies detected"):
        assert legacy_tracker.copied_elements == 0, f"quadratic marks copies detected: {legacy_tracker.copied_elements}"


def test_outline_all_six_levels_nested_and_unicode() -> None:
    text = (
        "# L1 Заголовок\n"
        "Контент 1.\n"
        "## L2 Вложенный\n"
        "Контент 2.\n"
        "### L3 Gamma\n"
        "Content 3.\n"
        "#### L4 Delta\n"
        "Content 4.\n"
        "##### L5 Epsilon\n"
        "Content 5.\n"
        "###### L6 Zeta\n"
        "Content 6.\n"
        "# L1 Второй\n"
        "Конец.\n"
    )
    rendered = outline(text)
    assert rendered.startswith("7 sections,")
    lines = rendered.split("\n")[1:]
    assert len(lines) == 7
    for line in lines:
        price = int(re.search(r"\[(\d+) B\]$", line).group(1))
        sec_text = section(text, line)
        assert size(sec_text) == price, f"mismatch for {line}"
    sec_l1 = section(text, "L1 Заголовок")
    assert "Контент 1." in sec_l1
    assert "###### L6 Zeta\nContent 6." in sec_l1
    assert "L1 Второй" not in sec_l1


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_outline_repeated_headings_and_fences_across_line_breaks(newline: str) -> None:
    text = newline.join([
        "# Overview",
        "```python",
        "# Comment inside fence is not a heading",
        "def foo(): pass",
        "```",
        "~~~",
        "## Tilde fence inner",
        "~~~",
        "# Section Alpha",
        "Body alpha.",
        "## Section Beta",
        "Body beta.",
        "# Section Alpha",
        "Duplicate alpha body.",
        "",
    ])
    rendered = outline(text)
    assert "\r" not in rendered
    assert rendered.split("\n")[0].startswith(f"4 sections, {size(text)} B of body.")
    lines = rendered.split("\n")[1:]
    assert len(lines) == 4
    assert [line.rsplit(" [", 1)[0] for line in lines] == [
        "# Overview",
        "# Section Alpha",
        "## Section Beta",
        "# Section Alpha",
    ]
    for line in lines:
        price = int(re.search(r"\[(\d+) B\]$", line).group(1))
        if "Beta" in line:
            assert size(section(text, line)) == price
        elif "Overview" in line:
            assert size(section(text, line)) == price
    with pytest.raises(SectionNotFound) as exc:
        section(text, "Section Alpha")
    assert "ambiguous" in exc.value.message and "2" in exc.value.message


def test_auto_exact_threshold_4096_and_4097() -> None:
    body_4096 = "# Overview\n" + ("x" * (4096 - len("# Overview\n")))
    assert size(body_4096) == 4096
    assert auto(body_4096) == body_4096

    body_4097 = "# Overview\n" + ("x" * (4097 - len("# Overview\n")))
    assert size(body_4097) == 4097
    result_4097 = auto(body_4097)
    assert result_4097.startswith("Over 4096 B of body, so this is the outline")
    assert result_4097 == f"Over 4096 B of body, so this is the outline; pass mode=\"full\" for the whole text.\n{outline(body_4097)}"

    no_headings_4097 = "x" * 4097
    assert size(no_headings_4097) == 4097
    assert auto(no_headings_4097) == no_headings_4097


def test_auto_heading_heavy_returns_body() -> None:
    num_headings = 600
    body = "".join(f"# H{i}\nx\n" for i in range(num_headings))
    assert size(body) > 4096
    note = _probe_auto_note()
    framed = f"{note}\n{outline(body)}"
    assert size(framed) > size(body)
    assert auto(body) == body


def test_auto_counts_unicode_bytes_for_threshold_and_comparison() -> None:
    body = "# Заголовок\n" + ("ж" * 2100)
    assert len(body) < 4096 < size(body)
    result = auto(body)
    assert result.startswith("Over 4096 B of body")
    assert result == f"Over 4096 B of body, so this is the outline; pass mode=\"full\" for the whole text.\n{outline(body)}"


def test_auto_framed_outline_boundary_minus_one_equal_plus_one() -> None:
    def make_body(filler_len: int) -> str:
        headings = [f"# H{i:03d}\n" for i in range(400)]
        return "".join(headings) + ("a" * filler_len) + "\n"

    note = _probe_auto_note()

    target_filler = None
    for f_len in range(2000, 3500):
        b = make_body(f_len)
        f = f"{note}\n{outline(b)}"
        if size(f) == size(b):
            target_filler = f_len
            break

    assert target_filler is not None, "Failed to find equality point"

    body_plus_one = make_body(target_filler - 1)
    framed_plus_one = f"{note}\n{outline(body_plus_one)}"
    assert size(framed_plus_one) == size(body_plus_one) + 1
    assert auto(body_plus_one) == body_plus_one

    body_equal = make_body(target_filler)
    framed_equal = f"{note}\n{outline(body_equal)}"
    assert size(framed_equal) == size(body_equal)
    assert auto(body_equal) == body_equal

    body_minus_one = make_body(target_filler + 1)
    framed_minus_one = f"{note}\n{outline(body_minus_one)}"
    assert size(framed_minus_one) == size(body_minus_one) - 1
    assert auto(body_minus_one) == framed_minus_one


def test_auto_unicode_byte_versus_character_comparison_boundary() -> None:
    # Reviewer Unicode counterexample case:
    # ("# " + "ж" * 20 + "\n") * 200 -> 8600 UTF-8 body bytes
    body = ("# " + "ж" * 20 + "\n") * 200
    assert size(body) == 8600
    assert size(body) > AUTO_OUTLINE_THRESHOLD_BYTES

    # Framing obtained from actual auto probe
    note = _probe_auto_note()
    framed = f"{note}\n{outline(body)}"

    # In UTF-8 bytes, framed outline is larger than body
    assert size(framed) > size(body)
    # But in Python character count (len), framed outline is strictly smaller than body UTF-8 bytes
    assert len(framed) < size(body)

    # Flawed character comparison: len(framed) < size(body) would erroneously return framed
    flawed_char_comparison = len(framed) < size(body)
    assert flawed_char_comparison is True

    # Correct UTF-8 byte comparison: size(framed) < size(body) correctly returns False
    correct_byte_comparison = size(framed) < size(body)
    assert correct_byte_comparison is False

    # Correct auto returns the body, not framed outline
    result = auto(body)
    assert result == body
    assert result != framed
