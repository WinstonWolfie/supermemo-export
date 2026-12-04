import argparse
from collections import Counter
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

try:
    from bs4 import BeautifulSoup, NavigableString, Tag
    from markdownify import MarkdownConverter
except ImportError as error:
    raise SystemExit(
        "Install the converter dependency with: python -m pip install markdownify==1.2.4"
    ) from error


MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<>])")
SUPERMEMO_LINK = re.compile(r"SuperMemoElementNo=\((\d+)\)", re.IGNORECASE)
AUTOLINK_URI = r"[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*"
INLINE_HTML = ("b", "strong", "code", "sup", "mark")
VOID_HTML = frozenset(
    ("area", "base", "br", "col", "embed", "hr", "img", "input", "link",
     "meta", "param", "source", "track", "wbr")
)


def escape_text(text):
    return MARKDOWN_SPECIAL.sub(r"\\\1", re.sub(r"\s+", " ", text))


def first_repetition_date(history, entry_id):
    pattern = rf"\bElNo={re.escape(entry_id)}\s+Rep=1\b[^<]*?\bDate=(\d{{2}}\.\d{{2}}\.\d{{4}})\b"
    dates = re.findall(pattern, history)
    if not dates or len(set(dates)) != 1:
        return None
    try:
        return datetime.strptime(dates[0], "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None


def parse_reference_date(value):
    value = value.strip()
    iso_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", value)
    if iso_match:
        try:
            return datetime.strptime(
                iso_match.group(1), "%Y-%m-%d"
            ).date().isoformat()
        except ValueError:
            return None
    try:
        return datetime.strptime(value, "%d %b %Y").date().isoformat()
    except ValueError:
        if re.fullmatch(r"\d{4}(?:\s*[（(].*[）)])?", value):
            return None
        return None


class UnclosedTagScanner(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.source = source
        self.line_starts = [0] + [match.end() for match in re.finditer("\n", source)]
        self.open_tags = {}
        self.tags = []
        self.token_ranges = []

    def source_offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def handle_starttag(self, tag, attrs):
        start = self.source_offset()
        end = start + len(self.get_starttag_text())
        self.token_ranges.append((start, end))
        if tag not in VOID_HTML:
            record = [tag, start, end, None]
            self.tags.append(record)
            self.open_tags.setdefault(tag, []).append(record)

    def handle_startendtag(self, tag, attrs):
        start = self.source_offset()
        self.token_ranges.append((start, start + len(self.get_starttag_text())))

    def handle_endtag(self, tag):
        start = self.source_offset()
        end = self.source.find(">", start)
        self.token_ranges.append((start, len(self.source) if end < 0 else end + 1))
        if self.open_tags.get(tag):
            self.open_tags[tag].pop()[3] = start

    def handle_comment(self, data):
        start = self.source_offset()
        end = self.source.find("-->", start)
        self.token_ranges.append((start, len(self.source) if end < 0 else end + 3))


def close_unclosed_tags(source):
    scanner = UnclosedTagScanner(source)
    scanner.feed(source)
    scanner.close()
    insertions = {}
    repairs = []
    removals = []
    edits = []
    for tag, start, tag_end, close_start in scanner.tags:
        if close_start is not None:
            continue
        end = source.find("\n", tag_end)
        if end < 0:
            end = len(source)
        elif end > 0 and source[end - 1] == "\r":
            end -= 1
        line = source.count("\n", 0, start) + 1
        if ("\n" in source[start:tag_end]
                or any(begin < end < finish for begin, finish in scanner.token_ranges)
                or any(start < inner_start < end <= inner_close
                       for _, inner_start, _, inner_close in scanner.tags
                       if inner_close is not None)):
            edits.append((start, tag_end, ""))
            removals.append((tag, line))
            continue
        insertions.setdefault(end, []).append((start, tag))
        repairs.append((tag, line))
    for end, tags in insertions.items():
        closing = "".join(f"</{tag}>" for _, tag in sorted(tags, reverse=True))
        edits.append((end, end, closing))
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    return source, repairs, removals


def content_parent(entry, parents):
    parent = parents.get(entry)
    if parent is not None and parent.find("Content") is None:
        parent = parents.get(parent)
    if parent is not None and parent.find("Content") is not None:
        return parent
    return None


def reference_lines(reference):
    parts = []
    for node in reference.descendants:
        if isinstance(node, Tag) and node.name in ("br", "p", "li", "hr"):
            parts.append("\n")
        elif isinstance(node, NavigableString):
            parts.append(re.sub(r"\s+", " ", str(node)))
    return [line.strip() for line in "".join(parts).splitlines() if line.strip()]


class LibraryConverter(MarkdownConverter):
    def __init__(self, source):
        super().__init__(heading_style="ATX", bullets="-")
        source = source.replace("\r\n", "\n").replace("\r", "\n")
        self.soup = BeautifulSoup(source, "html.parser")
        self.internal_links = []
        self.markdown_internal_links = []
        self.formatted_internal_links = []
        self.external_links = []
        self.empty_external_links = []
        self.discarded_nested_links = []
        self.reference_dates = []
        self.unresolved_reference_dates = []
        self.retained_matching_dates = []
        self.reference_blocks = []
        self.date = ""
        for anchor in list(self.soup.find_all("a")):
            if anchor.find_parent("a") is not None:
                self.discarded_nested_links.append(anchor.sourceline)
                anchor.unwrap()
        for reference in self.soup.find_all("supermemoreference"):
            for line in reference_lines(reference):
                match = re.match(r"^#Date\s*:\s*(.*)$", line, re.IGNORECASE)
                if match:
                    date = parse_reference_date(match.group(1))
                    if date:
                        self.reference_dates.append(date)
                    else:
                        self.unresolved_reference_dates.append(line)

    def convert_a(self, el, text, parent_tags):
        href = el.get("href") or ""
        matches = list(SUPERMEMO_LINK.finditer(href))
        if len(matches) > 1:
            raise ValueError(f"Ambiguous SuperMemo link: {href}")
        if matches:
            target = matches[0].group(1)
            label = re.sub(r"\s+", " ", el.get_text()).strip()
            if not label or label == f"#{target}":
                rendered = f"[[{target}]]"
            elif any(char in label for char in r"|\[]"):
                rendered = f"[{escape_text(label)}](<{target}.md>)"
                self.markdown_internal_links.append(target)
            else:
                rendered = f"[[{target}|{label}]]"
            if el.find(["b", "strong", "em", "i", "code", "sup", "mark"]):
                self.formatted_internal_links.append(target)
            self.internal_links.append((target, label, rendered))
            return rendered
        if href and not text.strip():
            self.empty_external_links.append(href)
            return ""
        if href:
            self.external_links.append((href, el.get_text()))
        return super().convert_a(el, text, parent_tags)

    def convert_supermemoreference(self, el, text, parent_tags):
        lines = reference_lines(el)
        values = []
        other_lines = []
        for line in lines:
            match = re.match(r"^#Date\s*:\s*(.*)$", line, re.IGNORECASE)
            if match and parse_reference_date(match.group(1)) == self.date and self.date:
                values.append(match.group(1))
            elif line.lower() != "#supermemo reference:":
                other_lines.append(line)
        if values and not other_lines:
            return ""
        for value in values:
            pattern = rf"(?mi)^[ \t]*\\?#Date[ \t]*:[ \t]*{re.escape(value)}[ \t]*(?:\n|$)"
            text, count = re.subn(pattern, "", text)
            if not count:
                self.retained_matching_dates.append(value)
        text = re.sub(r"(?m)^([^\n#]*)#", r"\1\\#", text).strip()
        return f"\n\n{text}\n\n" if text else ""

    def result(self, date):
        self.date = date
        for reference in list(self.soup.find_all("supermemoreference")):
            lines = reference_lines(reference)
            dates = [
                parse_reference_date(match.group(1))
                for line in lines
                for match in [re.match(r"^#Date\s*:\s*(.*)$", line, re.IGNORECASE)]
                if match
            ]
            other_lines = [
                line for line in lines
                if not re.match(r"^#Date\s*:", line, re.IGNORECASE)
                and line.lower() != "#supermemo reference:"
            ]
            previous = reference.previous_sibling
            while isinstance(previous, NavigableString) and not previous.strip():
                previous = previous.previous_sibling
            has_separator = (
                isinstance(previous, Tag) and previous.name == "hr"
                and previous.has_attr("supermemo")
            )
            if has_separator:
                previous.decompose()
            date_only = date and dates and all(value == date for value in dates) and not other_lines
            if not date_only:
                for heading in list(reference.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])):
                    heading.unwrap()
                rendered = self.convert_soup(reference).strip()
                if rendered:
                    self.reference_blocks.append(
                        ("---\n\n" if has_separator else "") + rendered
                    )
            reference.decompose()
        text = self.convert_soup(self.soup).replace("\r\n", "\n").replace("\r", "\n")
        return re.sub(r"\n{3,}", "\n\n", text).strip()


def main():
    parser = argparse.ArgumentParser(
        description="Convert SuperMemo XML content entries to numbered Markdown files."
    )
    parser.add_argument("source", type=Path, help="SuperMemo XML export")
    parser.add_argument("destination", type=Path, help="Existing, empty output folder")
    parser.add_argument(
        "--root-id", help="Only convert entries under this SuperMemo element ID"
    )
    args = parser.parse_args()
    root = ET.parse(args.source).getroot()
    parents = {
        child: parent
        for parent in root.iter("SuperMemoElement")
        for child in parent.findall("SuperMemoElement")
    }
    if args.root_id:
        roots = [e for e in root.iter("SuperMemoElement") if e.findtext("ID") == args.root_id]
        if len(roots) != 1:
            raise ValueError(f"Expected exactly one element with ID {args.root_id}")
        root = roots[0]
    entries = [e for e in root.iter("SuperMemoElement") if e.find("Content") is not None]
    if not entries:
        raise ValueError("No content entries found")
    outputs = {}
    index_entries = []
    total_internal = 0
    total_external = 0
    total_empty_external = 0
    targets = set()
    formatted_internal_links = []
    markdown_internal_links = []
    empty_external_links = []
    discarded_nested_links = []
    repaired_tags = []
    removed_tags = []
    unresolved_reference_dates = []
    retained_matching_dates = []
    no_date_entries = []
    for entry in entries:
        entry_id = entry.findtext("ID")
        if not entry_id or not re.fullmatch(r"[0-9]+", entry_id) or entry_id in outputs:
            raise ValueError(f"Invalid or duplicate ID: {entry_id}")
        content = entry.find("Content")
        if ([field.tag for field in content] not in (["Question"], ["Question", "Answer"])
                or any(len(field) for field in content)):
            raise ValueError(f"Unexpected content structure for entry {entry_id}")
        converters = []
        for field in content:
            html, repairs, removals = close_unclosed_tags(field.text or "")
            repaired_tags.extend(
                (entry_id, field.tag, tag, line) for tag, line in repairs
            )
            removed_tags.extend(
                (entry_id, field.tag, tag, line) for tag, line in removals
            )
            converters.append((field.tag, LibraryConverter(html)))
        reference_dates = {
            date for _, converter in converters for date in converter.reference_dates
        }
        unresolved_reference_dates.extend(
            (entry_id, value)
            for _, converter in converters
            for value in converter.unresolved_reference_dates
        )
        if len(reference_dates) > 1:
            raise ValueError(f"Conflicting SuperMemo reference dates for entry {entry_id}")
        history = entry.findtext("LearningData/RepHist") or ""
        date = first_repetition_date(history, entry_id) or (
            reference_dates.pop() if reference_dates else ""
        )
        if not date:
            no_date_entries.append(entry_id)
        sections = []
        reference_blocks = []
        for tag, converter in converters:
            body = converter.result(date)
            reference_blocks.extend(converter.reference_blocks)
            for target, label, rendered in converter.internal_links:
                if rendered not in body and not any(
                    rendered in reference for reference in converter.reference_blocks
                ):
                    raise ValueError(f"Internal link preservation failed for entry {entry_id}")
                targets.add(target)
            for target, label, _ in converter.internal_links:
                if label == f"#{target}":
                    body = body.replace(f"[[{target}|{label}]]", f"[[{target}]]")
            total_internal += len(converter.internal_links)
            total_external += len(converter.external_links)
            total_empty_external += len(converter.empty_external_links)
            empty_external_links.extend(
                (entry_id, href) for href in converter.empty_external_links
            )
            discarded_nested_links.extend(
                (entry_id, tag, line) for line in converter.discarded_nested_links
            )
            retained_matching_dates.extend(
                (entry_id, value) for value in converter.retained_matching_dates
            )
            formatted_internal_links.extend(
                (entry_id, target) for target in converter.formatted_internal_links
            )
            markdown_internal_links.extend(
                (entry_id, target) for target in converter.markdown_internal_links
            )
            if len(converters) == 1:
                sections.append(body)
            else:
                heading = "Extract" if tag == "Question" else "Comment"
                sections.append(f"## {heading}" + (f"\n\n{body}" if body else ""))
        body = "\n\n".join(section for section in sections + reference_blocks if section)
        parent = content_parent(entry, parents)
        parent_field = ""
        if parent is not None:
            parent_id = parent.findtext("ID")
            if not parent_id or not re.fullmatch(r"[0-9]+", parent_id):
                raise ValueError(f"Invalid parent ID for entry {entry_id}")
            parent_field = f'parent: "[[{parent_id}]]"\n'
        outputs[entry_id] = f"---\ndate: {date}\n{parent_field}---\n{body}\n"
        index_entries.append((date, entry))

    index_lines = []
    date_entries = {}
    for date, entry in sorted(
        index_entries,
        key=lambda item: (not bool(item[0]), item[0], int(item[1].findtext("ID"))),
    ):
        date_entries.setdefault(date, []).append(entry)
    for date, group in date_entries.items():
        if date:
            index_lines.append(f"- {date}")
        grouped_entries = set(group)
        date_roots = []
        date_children = {}
        for entry in group:
            parent = content_parent(entry, parents)
            if parent in grouped_entries:
                date_children.setdefault(parent, []).append(entry)
            else:
                date_roots.append(entry)
        stack = [(entry, 1 if date else 0) for entry in reversed(date_roots)]
        while stack:
            entry, depth = stack.pop()
            index_lines.append(f'{"  " * depth}- [[{entry.findtext("ID")}]]')
            stack.extend(
                (child, depth + 1)
                for child in reversed(date_children.get(entry, []))
            )
    selected_entries = set(entries)
    roots = []
    children = {}
    for entry in entries:
        parent = content_parent(entry, parents)
        if parent in selected_entries:
            children.setdefault(parent, []).append(entry)
        else:
            roots.append(entry)
    if children:
        index_lines.append("- Tree")
        stack = [(entry, 1) for entry in reversed(roots)]
        while stack:
            entry, depth = stack.pop()
            index_lines.append(f'{"  " * depth}- [[{entry.findtext("ID")}]]')
            stack.extend((child, depth + 1) for child in reversed(children.get(entry, [])))
    index_content = "\n".join(index_lines) + "\n"

    if not args.destination.is_dir():
        raise ValueError("Archive destination does not exist")
    if list(args.destination.iterdir()):
        raise ValueError("Archive destination is not empty")
    for entry_id, content in outputs.items():
        path = args.destination / f"{entry_id}.md"
        with path.open("x", encoding="utf-8", newline="\n") as out:
            out.write(content)
    index_path = args.destination / "index.md"
    with index_path.open("x", encoding="utf-8", newline="\n") as out:
        out.write(index_content)
    for entry_id, content in outputs.items():
        path = args.destination / f"{entry_id}.md"
        if path.read_text(encoding="utf-8") != content:
            raise ValueError(f"Read-back verification failed for entry {entry_id}")
    if index_path.read_text(encoding="utf-8") != index_content:
        raise ValueError("Index read-back verification failed")
    if len(list(args.destination.glob("*.md"))) != len(outputs) + 1:
        raise ValueError("Unexpected Markdown file count")
    print(f"Entries written and verified: {len(outputs)}")
    print(f"Index dates: {len(set(date for date, _ in index_entries))}")
    print(f"Internal wikilinks preserved: {total_internal}")
    print(f"External links preserved: {total_external}")
    print(f"Empty external links without visible text omitted: {total_empty_external}")
    print(f"Distinct internal targets absent from archive: {len(targets - outputs.keys())}")
    print(
        f"Entries without a usable date: {len(no_date_entries)}"
        + (f" ({', '.join(no_date_entries)})" if no_date_entries else "")
    )
    for entry_id, target in formatted_internal_links:
        print(
            f"Warning: formatting within the wikilink to {target} in entry {entry_id} "
            "was not preserved",
            file=sys.stderr,
        )
    for entry_id, target in markdown_internal_links:
        print(
            f"Warning: used a Markdown link to {target}.md in entry {entry_id} "
            "because the label cannot be represented as a wikilink",
            file=sys.stderr,
        )
    for entry_id, count in sorted(Counter(entry_id for entry_id, _ in empty_external_links).items()):
        print(
            f"Warning: omitted {count} empty external links without visible text "
            f"in entry {entry_id}",
            file=sys.stderr,
        )
    for entry_id, field, line in discarded_nested_links:
        print(
            f"Warning: discarded nested link in entry {entry_id}, "
            f"{field}, line {line}; kept outer link",
            file=sys.stderr,
        )
    for entry_id, field, tag, line in repaired_tags:
        print(
            f"Warning: closed unclosed <{tag}> at end of line {line} "
            f"in entry {entry_id}, {field}",
            file=sys.stderr,
        )
    for entry_id, field, tag, line in removed_tags:
        print(
            f"Warning: removed unclosed multiline <{tag}> opening tag "
            f"in entry {entry_id}, {field}, line {line}",
            file=sys.stderr,
        )
    for entry_id, value in unresolved_reference_dates:
        print(
            f"Warning: no usable date in SuperMemo reference for entry {entry_id}; "
            f"retained {value}",
            file=sys.stderr,
        )
    for entry_id, value in retained_matching_dates:
        print(
            f"Warning: could not safely remove matching reference date {value} "
            f"in entry {entry_id}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
