import argparse
from collections import Counter
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path


MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<>])")
SUPERMEMO_LINK = re.compile(r"SuperMemoElementNo=\((\d+)\)", re.IGNORECASE)
AUTOLINK_URI = r"[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*"
INLINE_HTML = ("b", "strong", "code", "sup", "mark")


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


class Converter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.source_text = []
        self.anchor = None
        self.internal_links = []
        self.formatted_internal_links = []
        self.external_links = []
        self.empty_external_links = []
        self.emphasis_depth = 0
        self.inline_tags = []
        self.blockquotes = []
        self.paragraph_tags = []
        self.reference_start = None
        self.reference_data = []
        self.reference_dates = []
        self.unresolved_reference_dates = []
        self.references_with_dates = []
        self.supermemo_separator = None
        self.reference_separator = None
        self.reference_has_embedded_content = False
        self.heading = None

    def block(self):
        self.parts.append("\n\n")

    def handle_starttag(self, tag, attrs):
        if self.reference_start is not None and tag in ("br", "p", "li", "hr"):
            self.reference_data.append("\n")
        if self.reference_start is not None and tag not in ("br", "p", "span", "font", "h5", "b", "strong", "em", "i"):
            self.reference_has_embedded_content = True
        if tag == "a":
            if self.anchor is not None:
                raise ValueError("Nested links cannot be converted safely")
            href = dict(attrs).get("href") or None
            self.anchor = [href, [], []]
        elif tag in INLINE_HTML:
            self.inline_tags.append(tag)
            if self.anchor is not None:
                self.anchor[2].append(f"<{tag}>")
            else:
                self.parts.append(f"<{tag}>")
        elif tag == "em":
            if self.anchor is not None:
                self.anchor[2].append("*")
            else:
                self.parts.append("*")
            self.emphasis_depth += 1
        elif tag == "supermemoreference":
            if self.blockquotes:
                raise ValueError("SuperMemo references inside blockquotes cannot be converted safely")
            if self.reference_start is not None:
                raise ValueError("Nested SuperMemo references cannot be converted safely")
            separator = self.supermemo_separator
            if separator is not None and any(part.strip() for part in self.parts[separator + 1:]):
                separator = None
            self.reference_separator = separator
            self.supermemo_separator = None
            self.block()
            self.reference_start = len(self.parts)
            self.reference_data = []
            self.reference_has_embedded_content = False
        elif tag == "blockquote":
            if self.reference_start is not None:
                raise ValueError("Blockquotes inside SuperMemo references cannot be converted safely")
            self.block()
            self.blockquotes.append(len(self.parts))
        elif tag in ("p", "ul"):
            if tag == "p":
                self.paragraph_tags.append(len(self.inline_tags))
            self.block()
        elif re.fullmatch(r"h[1-6]", tag) and self.reference_start is None:
            separator = self.supermemo_separator
            supermemo_heading = separator is not None and not any(
                part.strip() for part in self.parts[separator + 1:]
            )
            if not supermemo_heading:
                self.block()
                self.parts.append("#" * int(tag[1]) + " ")
                self.heading = tag
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag == "br":
            self.parts.append("  \n")
        elif tag == "hr":
            self.supermemo_separator = (
                len(self.parts) if any(name == "supermemo" for name, _ in attrs) else None
            )
            self.parts.append("\n\n---\n\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "a":
            if self.anchor is None:
                raise ValueError("Closing link without an opening link")
            href, text_parts, formatted_parts = self.anchor
            text = re.sub(r"\s+", " ", "".join(text_parts)).strip()
            formatted_text = re.sub(r"\s+", " ", "".join(formatted_parts)).strip()
            if not text:
                if href is None:
                    self.anchor = None
                    return
                match = SUPERMEMO_LINK.fullmatch(href)
                if match:
                    raise ValueError(
                        f"Internal link to {match.group(1)} has no visible text"
                    )
                if "supermemoelementno" in href.lower():
                    raise ValueError(f"Unrecognised SuperMemo link: {href}")
                if any(c in href for c in "<>\n\r"):
                    raise ValueError("External link has unsupported characters")
                self.empty_external_links.append(href)
                self.anchor = None
                return
            if href is None:
                self.parts.append(formatted_text)
                self.anchor = None
                return
            match = SUPERMEMO_LINK.fullmatch(href)
            if match:
                if any(c in text for c in r"|\[]"):
                    raise ValueError("Wikilink label contains unsupported characters")
                if re.search(r"</?(?:b|strong|code|sup|mark)>", formatted_text):
                    raise ValueError("Formatted wikilink labels cannot be converted safely")
                target = match.group(1)
                self.parts.append(f"[[{target}|{text}]]")
                self.internal_links.append((target, text))
                if formatted_text != escape_text(text):
                    self.formatted_internal_links.append(target)
            else:
                if "supermemoelementno" in href.lower():
                    raise ValueError(f"Unrecognised SuperMemo link: {href}")
                if any(c in href for c in "<>\n\r"):
                    raise ValueError("External link has unsupported characters")
                if text == href and formatted_text == escape_text(text) and re.fullmatch(AUTOLINK_URI, href):
                    self.parts.append(f"<{href}>")
                else:
                    self.parts.append(f"[{formatted_text}](<{href}>)")
                self.external_links.append((href, text))
            self.anchor = None
        elif tag in INLINE_HTML:
            if tag not in self.inline_tags:
                return
            if self.inline_tags[-1] != tag:
                raise ValueError("Overlapping inline formatting cannot be converted safely")
            self.inline_tags.pop()
            if self.anchor is not None:
                self.anchor[2].append(f"</{tag}>")
            else:
                self.parts.append(f"</{tag}>")
        elif tag == "em":
            if not self.emphasis_depth:
                raise ValueError("Closing emphasis without an opening tag")
            if self.anchor is not None:
                self.anchor[2].append("*")
            else:
                self.parts.append("*")
            self.emphasis_depth -= 1
        elif tag == "supermemoreference":
            if self.reference_start is None:
                raise ValueError("Closing SuperMemo reference without an opening tag")
            lines = [line.strip() for line in "".join(self.reference_data).splitlines() if line.strip()]
            reference_dates = []
            dated_lines = []
            for line in lines:
                if re.match(r"^\s*#Date\s*:", line, re.IGNORECASE):
                    date_value = re.sub(
                        r"^\s*#Date\s*:\s*", "", line, flags=re.IGNORECASE
                    )
                    date = parse_reference_date(date_value)
                    if date is None:
                        self.unresolved_reference_dates.append(line.strip())
                    else:
                        reference_dates.append(date)
                        dated_lines.append((date, date_value))
            self.reference_dates.extend(reference_dates)
            reference = "".join(self.parts[self.reference_start:])
            self.parts[self.reference_start:] = [
                re.sub(r"(?m)^([^\n#]*)#", r"\1\\#", reference)
            ]
            other_lines = [
                line for line in lines
                if not any(
                    line.lower().startswith("#date")
                    and line.split(":", 1)[-1].strip() == value
                    for _, value in dated_lines
                )
            ]
            date_only = not other_lines or (
                len(other_lines) == 1 and other_lines[0].lower() == "#supermemo reference:"
            )
            if reference_dates:
                self.references_with_dates.append(
                    (self.reference_start, self.reference_separator, dated_lines,
                     date_only, self.reference_has_embedded_content)
                )
            self.reference_start = None
            self.block()
        elif tag == "blockquote":
            if not self.blockquotes:
                raise ValueError("Closing blockquote without an opening tag")
            start = self.blockquotes.pop()
            quote = "".join(self.parts[start:])
            quote = re.sub(r"\n[ \t]+", "\n", quote)
            quote = re.sub(r"\n{3,}", "\n\n", quote).strip()
            self.parts[start:] = [
                "\n".join(f"> {line}" if line else ">" for line in quote.splitlines())
            ]
            self.supermemo_separator = None
            self.block()
        elif tag in ("p", "ul"):
            if tag == "p" and self.paragraph_tags:
                depth = self.paragraph_tags.pop()
                while len(self.inline_tags) > depth:
                    self.handle_endtag(self.inline_tags[-1])
            self.block()
        elif tag == self.heading:
            self.heading = None
            self.block()

    def handle_data(self, data):
        self.source_text.append(data)
        if self.reference_start is not None:
            self.reference_data.append(re.sub(r"\s+", " ", data))
        if self.anchor is not None:
            self.anchor[1].append(data)
            self.anchor[2].append(escape_text(data))
        else:
            text = escape_text(data)
            current_line = "".join(self.parts).rsplit("\n", 1)[-1]
            if re.fullmatch(r"[ \t]*(?:-[ \t]+)?", current_line):
                text = re.sub(r"^([ \t]*)-(?=[ \t])", r"\1\\-", text)
                text = re.sub(r"^([ \t]*)(#{1,6})(?=[ \t])", r"\1\\\2", text)
            self.parts.append(text)

    def result(self):
        self.close()
        if (self.anchor is not None or self.emphasis_depth or self.inline_tags
                or self.blockquotes or self.reference_start is not None):
            raise ValueError("Unclosed link, formatting, blockquote, or SuperMemo reference")
        text = "".join(self.parts)
        text = re.sub(r"\n[ \t]+", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return text

    def remove_redundant_reference_dates(self, date):
        for reference, separator, dated_lines, date_only, embedded in self.references_with_dates:
            matching_lines = [value for line_date, value in dated_lines if line_date == date]
            if not matching_lines:
                continue
            if date_only:
                if embedded:
                    raise ValueError("Cannot safely remove a date-only reference with embedded content")
                self.parts[reference] = ""
                if separator is not None:
                    self.parts[separator] = ""
            else:
                count = 0
                for value in matching_lines:
                    pattern = (
                        rf"(?mi)^[ \t]*\\#Date[ \t]*:[ \t]*{re.escape(value)}"
                        rf"[ \t]*(?:\n|$)"
                    )
                    self.parts[reference], removed = re.subn(pattern, "", self.parts[reference])
                    count += removed
                if count != len(matching_lines):
                    raise ValueError("Cannot safely remove a formatted or embedded reference date")


def visible_text(markdown):
    markdown = re.sub(r"(?<!\\)</?(?:b|strong|code|sup|mark)>", "", markdown)
    markdown = re.sub(r"\[\[(\d+)\|([^\]]+)\]\]", r"\2", markdown)
    markdown = re.sub(r"(?<!\\)((?:\\\\)*)\[((?:\\.|[^\]])+)\]\(<[^>]+>\)", r"\1\2", markdown)
    markdown = re.sub(rf"<({AUTOLINK_URI})>", lambda m: escape_text(m.group(1)), markdown)
    markdown = re.sub(r"(?m)^(?:> ?)+", "", markdown)
    markdown = re.sub(r"(?m)^---$", "", markdown)
    markdown = re.sub(r"(?m)^- ", "", markdown)
    markdown = re.sub(r"(?m)^#{1,6} ", "", markdown)
    markdown = re.sub(r"(?<!\\)\*", "", markdown)
    markdown = re.sub(r"\\([\\`*_\[\]<>#-])", r"\1", markdown)
    return re.sub(r"\s+", "", markdown)


def content_parent(entry, parents):
    parent = parents.get(entry)
    if parent is not None and parent.find("Content") is None:
        parent = parents.get(parent)
    if parent is not None and parent.find("Content") is not None:
        return parent
    return None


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
    empty_external_links = []
    unresolved_reference_dates = []
    no_date_entries = []
    for entry in entries:
        entry_id = entry.findtext("ID")
        if not entry_id or not re.fullmatch(r"[0-9]+", entry_id) or entry_id in outputs:
            raise ValueError(f"Invalid or duplicate ID: {entry_id}")
        content = entry.find("Content")
        if len(content) != 1 or content[0].tag != "Question" or len(content[0]):
            raise ValueError(f"Unexpected content structure for entry {entry_id}")
        converter = Converter()
        converter.feed(content[0].text or "")
        body = converter.result()
        reference_dates = set(converter.reference_dates)
        unresolved_reference_dates.extend(
            (entry_id, value) for value in converter.unresolved_reference_dates
        )
        if len(reference_dates) > 1:
            raise ValueError(f"Conflicting SuperMemo reference dates for entry {entry_id}")
        if reference_dates:
            date = reference_dates.pop()
        elif converter.unresolved_reference_dates:
            date = ""
        else:
            history = entry.findtext("LearningData/RepHist") or ""
            date = first_repetition_date(history, entry_id)
        if not date:
            no_date_entries.append(entry_id)
        source_text = re.sub(r"\s+", "", "".join(converter.source_text))
        if visible_text(body) != source_text:
            raise ValueError(f"Text preservation check failed for entry {entry_id}")
        converter.remove_redundant_reference_dates(date)
        body = converter.result()
        for target, label in converter.internal_links:
            if f"[[{target}|{label}]]" not in body:
                raise ValueError(f"Internal link preservation failed for entry {entry_id}")
            targets.add(target)
        for target, label in converter.internal_links:
            if label == f"#{target}":
                body = body.replace(f"[[{target}|{label}]]", f"[[{target}]]")
        total_internal += len(converter.internal_links)
        total_external += len(converter.external_links)
        total_empty_external += len(converter.empty_external_links)
        empty_external_links.extend(
            (entry_id, href) for href in converter.empty_external_links
        )
        formatted_internal_links.extend(
            (entry_id, target) for target in converter.formatted_internal_links
        )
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
    for entry_id, count in sorted(Counter(entry_id for entry_id, _ in empty_external_links).items()):
        print(
            f"Warning: omitted {count} empty external links without visible text "
            f"in entry {entry_id}",
            file=sys.stderr,
        )
    for entry_id, value in unresolved_reference_dates:
        print(
            f"Warning: no usable date in SuperMemo reference for entry {entry_id}; "
            f"left date blank and retained {value}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
