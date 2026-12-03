"""hermes-recall Task 2: the Markdown chunker (metadata header, 400-token chunks with 20 % overlap,
2000-chunk cap, binary skip)."""

import time


def test_header_has_exact_format():
    from hermes_recall.chunker import header

    assert header("bank", "notes/a.md", "2026-11-23", "project:demo") == "[bank · notes/a.md · 2026-11-23 · project:demo]"


def test_chunks_carry_header_and_stay_within_token_budget():
    from hermes_recall.chunker import chunk_document, estimate_tokens

    text = "\n".join("line %d %s" % (i, "word " * 30) for i in range(200))

    result = chunk_document(text, source="bank", ref="a.md", date="2026-11-23", scope="general")

    assert len(result.chunks) > 1 and result.note is None
    assert all(c.header == "[bank · a.md · 2026-11-23 · general]" for c in result.chunks)
    assert all(estimate_tokens(c.header + "\n" + c.text) <= 400 for c in result.chunks)
    assert [c.ordinal for c in result.chunks] == list(range(len(result.chunks)))


def test_consecutive_chunks_overlap_by_about_a_fifth():
    from hermes_recall.chunker import chunk_document, estimate_tokens

    text = "\n".join("sentence number %d about the okapi" % i for i in range(400))

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    for prev, nxt in zip(chunks, chunks[1:]):
        prev_lines, next_lines = prev.text.split("\n"), nxt.text.split("\n")
        shared = [ln for ln in next_lines if ln in prev_lines]
        assert shared == prev_lines[len(prev_lines) - len(shared):]  # the tail of prev opens next
        ratio = estimate_tokens("\n".join(shared)) / estimate_tokens(prev.text)
        assert 0.1 <= ratio <= 0.3


def test_markdown_heading_starts_a_new_chunk():
    from hermes_recall.chunker import chunk_document

    body = "the okapi note " * 30
    text = "# Okapi\n\n%s\n\n## Tern\n\nthe tern note\n" % body.strip()

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    assert [c.text.split("\n")[0] for c in chunks] == ["# Okapi", "[Okapi]"]
    assert chunks[1].text == "[Okapi]\n## Tern\n\nthe tern note" and chunks[1].lines.startswith("5-")


def test_headings_and_short_sections_join_the_section_that_follows():
    from hermes_recall.chunker import chunk_document

    text = "# Okapi\n\n## Diet\n\n### Leaves\n\nmostly at dawn\n\n## Range\n\n%s\n\n## Empty\n" % ("the Ituri forest " * 40)

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    assert [c.text.split("\n")[0] for c in chunks] == ["# Okapi", "[Okapi]"]
    assert "mostly at dawn" in chunks[0].text and "Ituri" in chunks[0].text and chunks[1].text == "[Okapi]\n## Empty"


def test_every_chunk_of_a_long_section_names_its_headings_within_the_budget():
    from hermes_recall.chunker import chunk_document, estimate_tokens

    text = "# Okapi %s\n\n## Diet\n\n%s\n\n# Tern\n\nflies" % ("very " * 80, "leaf eaten at dawn\n" * 400)

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    diet = [c for c in chunks[1:-1]]
    assert len(diet) > 2 and all(c.text.startswith("[") and "› Diet]" in c.text or c.text.startswith("[Diet]") for c in diet)
    assert chunks[-1].text == "# Tern\n\nflies"  # a sibling heading closes the one above
    assert all(estimate_tokens(c.header + "\n" + c.text) <= 400 for c in chunks)


def test_title_opens_every_chunk_but_the_first():
    from hermes_recall.chunker import chunk_document

    chunks = chunk_document("word " * 2000, source="session", ref="s", date="d", scope="general", title="why okapi?").chunks

    assert not chunks[0].text.startswith("[") and all(c.text.startswith("[why okapi?]\n") for c in chunks[1:])


def test_oversized_line_is_split_within_budget():
    from hermes_recall.chunker import chunk_document, estimate_tokens

    text = " ".join("w%d" % i for i in range(3000))

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    assert len(chunks) > 1
    assert all(estimate_tokens(c.header + "\n" + c.text) <= 400 for c in chunks)
    assert "w0" in chunks[0].text and "w2999" in chunks[-1].text


def test_more_than_2000_chunks_is_capped_with_a_note():
    from hermes_recall.chunker import chunk_document

    text = "".join("## Part %d\n\n%s\n\n" % (i, "body " * 85) for i in range(3000))

    result = chunk_document(text, source="bank", ref="huge.md", date="d", scope="general")

    assert len(result.chunks) == 2000
    assert result.note is not None and "capped" in result.note and "3000" in result.note


def test_binary_input_is_skipped_with_a_note():
    from hermes_recall.chunker import chunk_document

    data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)) * 8

    result = chunk_document(data, source="bank", ref="data.md", date="d", scope="general")

    assert result.chunks == [] and "binary" in result.note and "skipped" in result.note


def test_utf8_bytes_are_chunked_as_text():
    from hermes_recall.chunker import chunk_document

    result = chunk_document("# Заметка\n\nпро окапи\n".encode(), source="bank", ref="a.md", date="d", scope="general")

    assert result.note is None and "окапи" in result.chunks[0].text


def test_token_estimate_is_deterministic_and_counts_words():
    from hermes_recall.chunker import estimate_tokens

    assert estimate_tokens("") == 0
    assert estimate_tokens("one two three") == estimate_tokens("one two three") >= 3
    assert estimate_tokens("a " * 100) >= 100


def test_unbreakable_token_is_cut_within_budget():
    from hermes_recall.chunker import chunk_document, estimate_tokens

    text = "![i](" + "a" * 8000 + ")"

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    assert len(chunks) > 1
    assert all(estimate_tokens(c.header + "\n" + c.text) <= 400 for c in chunks)


def test_split_long_line_keeps_source_whitespace():
    from hermes_recall.chunker import chunk_document

    text = "    " + "  ".join("x%d = f(y%d)" % (i, i) for i in range(800))

    chunks = chunk_document(text, source="bank", ref="a.py", date="d", scope="general").chunks

    assert len(chunks) > 1
    assert all(c.text in text for c in chunks)


def test_nul_after_probe_window_is_binary():
    from hermes_recall.chunker import chunk_document

    result = chunk_document(b"a" * 9000 + b"\0", source="bank", ref="a.md", date="d", scope="general")

    assert result.chunks == [] and result.note == "binary: skipped"


def test_header_over_budget_yields_no_chunks():
    from hermes_recall.chunker import chunk_document

    result = chunk_document("body", source="bank", ref="x" * 2000, date="d", scope="general")

    assert result.chunks == [] and result.note == "skipped: header leaves no room for the body within 400 tokens"


def test_long_lines_still_overlap():
    from hermes_recall.chunker import chunk_document, estimate_tokens

    line = " ".join("w%d" % i for i in range(100))
    assert estimate_tokens(line) == 100
    text = "\n".join(line for _ in range(7))

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    assert len(chunks) > 1
    for prev, nxt in zip(chunks, chunks[1:]):
        assert int(nxt.lines.split("-")[0]) <= int(prev.lines.split("-")[1])
    assert all(estimate_tokens(c.header + "\n" + c.text) <= 400 for c in chunks)


def test_split_line_keeps_trailing_hard_break():
    from hermes_recall.chunker import chunk_document

    line = " ".join("w%d" % i for i in range(1000)) + "  "

    chunks = chunk_document(line, source="bank", ref="a.md", date="d", scope="general").chunks

    assert len(chunks) > 1 and chunks[-1].text.endswith("w999  ")


def test_large_trailing_whitespace_is_linear():
    from hermes_recall.chunker import chunk_document

    line = " ".join("w%d" % i for i in range(1000)) + " " * 40000

    started = time.monotonic()
    chunks = chunk_document(line, source="bank", ref="a.md", date="d", scope="general").chunks

    assert time.monotonic() - started < 1.0
    assert chunks[-1].text.endswith("w999" + " " * 40000)


def test_line_filling_the_whole_budget_after_a_long_line_does_not_crash():
    from hermes_recall.chunker import chunk_document, estimate_tokens

    head = estimate_tokens("[bank · a.md · d · general]")
    full = " ".join("w%d" % i for i in range(400 - head))
    text = " ".join("v%d" % i for i in range(300)) + "\n" + full

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    assert [c.lines for c in chunks] == ["1-1", "2-2"]


def test_a_huge_heading_line_is_chunked_in_linear_time():
    from hermes_recall.chunker import chunk_document

    text = "# a" + " " * 500_000 + "b\n\nbody ##\n\n## Closed ##\n\n%s" % ("word " * 900)
    started = time.monotonic()

    chunks = chunk_document(text, source="bank", ref="a.md", date="d", scope="general").chunks

    assert time.monotonic() - started < 2.0 and chunks[-1].text.startswith("[a › Closed]\n")
