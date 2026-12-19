# SPDX-License-Identifier: Apache-2.0
"""Render a bounded, HTML-safe Markdown subset for standalone no-JS review pages."""

from __future__ import annotations

import re
from collections.abc import Mapping
from html import escape
from urllib.parse import quote, unquote, urlsplit

MAX_MARKDOWN_BYTES = 256 * 1024
_MAX_DEPTH = 8
_MAX_URL_LENGTH = 2048
_SAFE_RASTER_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_SAFE_RASTER_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_REFUSED_LINK_EXTS = (
    ".html",
    ".htm",
    ".xhtml",
    ".xht",
    ".svg",
    ".svgz",
    ".xml",
    ".xsl",
    ".xslt",
)
_REFUSED_LINK_TYPES = frozenset(
    {"text/html", "application/xhtml+xml", "image/svg+xml", "text/xml", "application/xml"}
)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_ESCAPABLE = set("\\`*_{}[]()#+-.!~|<>\"'")


def _media_type(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.split(";", 1)[0].strip().lower()


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def is_canonical_relative_path(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or "?" in path or "#" in path:
        return False
    if _has_control(path):
        return False
    parts = path.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def is_raster_image_artifact(artifact: Mapping[str, object]) -> bool:
    path = artifact.get("path")
    if not isinstance(path, str) or not path:
        return False
    # Refuse active document suffixes even if media_type claims a raster image.
    if path.lower().endswith(_REFUSED_LINK_EXTS):
        return False
    media = _media_type(artifact.get("media_type"))
    if media in _SAFE_RASTER_TYPES:
        return True
    return media in ("", "application/octet-stream") and path.lower().endswith(_SAFE_RASTER_EXTS)


def is_safe_linkable_artifact(artifact: Mapping[str, object]) -> bool:
    path = artifact.get("path")
    if not isinstance(path, str) or not path:
        return False
    if _media_type(artifact.get("media_type")) in _REFUSED_LINK_TYPES:
        return False
    return not path.lower().endswith(_REFUSED_LINK_EXTS)


def _safe_external_url(raw: str) -> str | None:
    if (
        not raw
        or raw != raw.strip()
        or len(raw) > _MAX_URL_LENGTH
        or _has_control(raw)
        or not re.match(r"^https?://", raw, re.IGNORECASE)
    ):
        return None
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in ("https", "http") or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return raw


def _resolve_relative_path(base_path: str, raw_href: str) -> str | None:
    if (
        not raw_href
        or len(raw_href) > _MAX_URL_LENGTH
        or _has_control(raw_href)
        or raw_href.startswith("/")
        or "\\" in raw_href
        or "?" in raw_href
        or "#" in raw_href
        or _SCHEME_RE.match(raw_href)
    ):
        return None
    parts = base_path.split("/")
    if len(parts) < 2:
        return None
    stack = parts[:-1]
    if any(part in ("", ".", "..") or "\\" in part for part in stack):
        return None
    for raw_part in raw_href.split("/"):
        if not raw_part:
            return None
        part = unquote(raw_part)
        if not part or "/" in part or "\\" in part or _has_control(part):
            return None
        if part == ".":
            continue
        if part == "..":
            if not stack:
                return None
            stack.pop()
            continue
        stack.append(part)
    return "/".join(stack) if stack else None


def _file_name(path: str) -> str:
    return path.rsplit("/", 1)[-1] or path


def _attr(value: str) -> str:
    return escape(value, quote=True)


def _is_word(ch: str | None) -> bool:
    return ch is not None and ch.isalnum() and ord(ch) < 128


def _find_matching_backticks(text: str, open_start: int) -> tuple[int, int, int] | None:
    length = len(text)
    tick_len = 0
    while open_start + tick_len < length and text[open_start + tick_len] == "`":
        tick_len += 1
    needle = "`" * tick_len
    search = open_start + tick_len
    while search < length:
        at = text.find(needle, search)
        if at < 0:
            return None
        end = at + tick_len
        while end < length and text[end] == "`":
            end += 1
        if end - at == tick_len:
            return at, end, tick_len
        search = end
    return None


def _parse_target(text: str, start: int) -> tuple[str, str | None, int] | None:
    if start >= len(text) or text[start] != "(":
        return None
    i = start + 1
    while i < len(text) and text[i] in " \t":
        i += 1
    dest_parts: list[str] = []
    if i < len(text) and text[i] == "<":
        i += 1
        while i < len(text) and text[i] != ">":
            if text[i] == "\n":
                return None
            if text[i] == "\\" and i + 1 < len(text):
                dest_parts.append(text[i + 1])
                i += 2
            else:
                dest_parts.append(text[i])
                i += 1
        if i >= len(text) or text[i] != ">":
            return None
        i += 1
    else:
        depth = 0
        while i < len(text):
            ch = text[i]
            if ch == "\\" and i + 1 < len(text) and text[i + 1] in _ESCAPABLE:
                dest_parts.append(text[i + 1])
                i += 2
                continue
            if ch == "(":
                depth += 1
                if depth > 4:
                    return None
                dest_parts.append(ch)
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
                dest_parts.append(ch)
            elif ch in " \t\n":
                break
            else:
                dest_parts.append(ch)
            i += 1
    while i < len(text) and text[i] in " \t":
        i += 1
    title: str | None = None
    if i < len(text) and text[i] in ('"', "'"):
        quote_ch = text[i]
        i += 1
        title_parts: list[str] = []
        while i < len(text) and text[i] != quote_ch:
            if text[i] == "\\" and i + 1 < len(text):
                title_parts.append(text[i + 1])
                i += 2
            else:
                title_parts.append(text[i])
                i += 1
        if i >= len(text) or text[i] != quote_ch:
            return None
        title = "".join(title_parts)
        i += 1
        while i < len(text) and text[i] in " \t":
            i += 1
    if i >= len(text) or text[i] != ")":
        return None
    return "".join(dest_parts), title, i + 1


def _compute_matching_brackets(text: str) -> dict[int, int]:
    """Single O(n) pass matching `[` to `]`, skipping escapes and exact code spans."""
    matches: dict[int, int] = {}
    stack: list[int] = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch == "\\" and i + 1 < length:
            i += 2
            continue
        if ch == "`":
            span = _find_matching_backticks(text, i)
            if span is not None:
                i = span[1]
                continue
            while i < length and text[i] == "`":
                i += 1
            continue
        if ch == "[":
            stack.append(i)
        elif ch == "]" and stack:
            matches[stack.pop()] = i
        i += 1
    return matches


def _find_closing_delim(text: str, start: int, marker: str, word_boundary: bool) -> int:
    i = start
    mlen = len(marker)
    length = len(text)
    while i < length:
        if text[i] == "\\" and i + 1 < length:
            i += 2
            continue
        if text[i] == "`":
            span = _find_matching_backticks(text, i)
            if span is not None:
                i = span[1]
            else:
                while i < length and text[i] == "`":
                    i += 1
            continue
        if text.startswith(marker, i):
            prev = text[i - 1] if i > 0 else None
            nxt = text[i + mlen] if i + mlen < length else None
            if (
                prev not in (" ", "\t", "\n")
                and (not word_boundary or not _is_word(nxt))
                and not (mlen == 1 and nxt == marker)
            ):
                return i
            if mlen == 1 and nxt == marker:
                while i < length and text[i] == marker:
                    i += 1
                continue
        i += 1
    return -1


def _parse_standalone_image(text: str) -> tuple[str, str, str | None] | None:
    stripped = text.strip()
    if not stripped.startswith("!["):
        return None
    brackets = _compute_matching_brackets(stripped)
    close_b = brackets.get(1)
    if close_b is None:
        return None
    target = _parse_target(stripped, close_b + 1)
    if target is None or target[2] != len(stripped):
        return None
    dest, title, _ = target
    alt = stripped[2:close_b].replace(r"\]", "]").replace(r"\[", "[")
    return dest, alt, title


def _is_hr(line: str) -> bool:
    stripped = line.strip()
    if len(stripped) < 3 or stripped[0] not in "-*_":
        return False
    ch = stripped[0]
    count = 0
    for c in stripped:
        if c == ch:
            count += 1
        elif c not in " \t":
            return False
    return count >= 3


def _match_fence(line: str) -> tuple[str, int] | None:
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3:
        return None
    rest = line[indent:]
    if not rest or rest[0] not in "`~":
        return None
    ch = rest[0]
    length = 0
    while length < len(rest) and rest[length] == ch:
        length += 1
    if length < 3:
        return None
    if ch == "`" and "`" in rest[length:]:
        return None
    return ch, length


def _is_fence_close(line: str, marker: str, length: int) -> bool:
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3:
        return False
    rest = line[indent:]
    count = 0
    while count < len(rest) and rest[count] == marker:
        count += 1
    return count >= length and not rest[count:].strip()


def _match_heading(line: str) -> tuple[int, str] | None:
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3:
        return None
    rest = line[indent:]
    depth = 0
    while depth < len(rest) and rest[depth] == "#":
        depth += 1
    if depth < 1 or depth > 6:
        return None
    if depth < len(rest) and rest[depth] not in " \t":
        return None
    text = re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", rest[depth:].strip()).strip()
    return depth, text


def _match_list(line: str) -> tuple[int, bool, int, int] | None:
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3:
        return None
    rest = line[indent:]
    m = re.match(r"^([-*+])(?:[ \t]+|$)", rest)
    if m:
        return indent, False, 1, indent + len(m.group(0))
    m = re.match(r"^(\d{1,9})([.)])(?:[ \t]+|$)", rest)
    if m:
        return indent, True, int(m.group(1)), indent + len(m.group(0))
    return None


def _split_cells(line: str) -> list[str]:
    trimmed = line.strip().removeprefix("|")
    if trimmed.endswith("|") and not trimmed.endswith("\\|"):
        trimmed = trimmed[:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    length = len(trimmed)
    while i < length:
        if trimmed[i] == "\\" and i + 1 < length and trimmed[i + 1] == "|":
            cur.append("|")
            i += 2
        elif trimmed[i] == "`":
            span = _find_matching_backticks(trimmed, i)
            if span is not None:
                cur.append(trimmed[i : span[1]])
                i = span[1]
            else:
                start = i
                while i < length and trimmed[i] == "`":
                    i += 1
                cur.append(trimmed[start:i])
        elif trimmed[i] == "|":
            cells.append("".join(cur).strip())
            cur = []
            i += 1
        else:
            cur.append(trimmed[i])
            i += 1
    cells.append("".join(cur).strip())
    return cells


def _table_align(line: str, expected: int) -> list[str] | None:
    if "|" not in line or expected == 0:
        return None
    cells = _split_cells(line)
    if len(cells) != expected:
        return None
    aligns: list[str] = []
    for cell in cells:
        if not re.fullmatch(r":?-{1,}:?", cell):
            return None
        if cell.startswith(":") and cell.endswith(":"):
            aligns.append("center")
        elif cell.endswith(":"):
            aligns.append("right")
        elif cell.startswith(":"):
            aligns.append("left")
        else:
            aligns.append("")
    return aligns


def _starts_block(lines: list[str], index: int) -> bool:
    line = lines[index]
    if not line.strip():
        return True
    if _match_fence(line) or _match_heading(line) or _is_hr(line) or _match_list(line):
        return True
    if re.match(r"^[ ]{0,3}>", line):
        return True
    if index + 1 < len(lines) and "|" in line:
        header = _split_cells(line)
        if _table_align(lines[index + 1], len(header)) is not None:
            return True
    return False


class _Renderer:
    def __init__(
        self,
        base_path: str,
        folder_prefix: str,
        own_outputs: Mapping[str, Mapping[str, object]],
    ) -> None:
        self.base_path = base_path
        self.folder_prefix = folder_prefix
        self.own_outputs = own_outputs
        self.rendered_images: set[str] = set()

    def _href(self, path: str) -> str:
        return f"{self.folder_prefix}/{quote(path, safe='/')}"

    def _render_image(
        self,
        src: str,
        alt: str,
        title: str | None,
        *,
        inline: bool,
        in_link: bool = False,
    ) -> str:
        resolved = _resolve_relative_path(self.base_path, src)
        artifact = self.own_outputs.get(resolved) if resolved else None
        if artifact is None or not is_raster_image_artifact(artifact):
            note = f"[Image omitted: {alt}]" if alt else "[Image omitted]"
            return f"<em>{escape(note)}</em>"
        path = str(artifact["path"])
        if not is_canonical_relative_path(path):
            note = f"[Image omitted: {alt}]" if alt else "[Image omitted]"
            return f"<em>{escape(note)}</em>"
        self.rendered_images.add(path)
        url = _attr(self._href(path))
        name = _file_name(path)
        alt_text = alt or str(artifact.get("title") or name)
        title_attr = f' title="{_attr(title)}"' if title else ""
        can_link = not in_link and is_safe_linkable_artifact(artifact)
        caption_parts: list[str] = []
        if alt:
            caption_parts.append(escape(alt))
        if can_link:
            caption_parts.append(
                f'<a href="{url}" title="{_attr(path)}">Original file: {escape(name)}</a>'
            )
        caption = " · ".join(caption_parts)
        if inline:
            tail = f" <span>{caption}</span>" if caption else ""
            return f'<span><img src="{url}" alt="{_attr(alt_text)}"{title_attr}>{tail}</span>'
        cap_el = f"<figcaption>{caption}</figcaption>" if caption else ""
        return f'<figure><img src="{url}" alt="{_attr(alt_text)}"{title_attr}>{cap_el}</figure>'

    def render_inlines(
        self,
        text: str,
        *,
        allow_links: bool = True,
        in_link: bool = False,
        depth: int = 0,
    ) -> str:
        if depth >= _MAX_DEPTH:
            return escape(text)
        brackets = _compute_matching_brackets(text)
        out: list[str] = []
        missing: set[str] = set()
        i = 0
        length = len(text)
        while i < length:
            ch = text[i]
            if ch == "\\" and i + 1 < length:
                if text[i + 1] == "\n":
                    out.append("<br>")
                    i += 2
                    continue
                if text[i + 1] in _ESCAPABLE:
                    out.append(escape(text[i + 1]))
                    i += 2
                    continue
            if ch == "\n":
                if len(out) >= 2 and out[-1] == " " and out[-2] == " ":
                    while out and out[-1] == " ":
                        out.pop()
                    out.append("<br>")
                else:
                    out.append("\n")
                i += 1
                continue
            if ch == "`":
                span = _find_matching_backticks(text, i)
                if span is not None:
                    close_at, end, tick_len = span
                    code = text[i + tick_len : close_at].replace("\n", " ")
                    if (
                        len(code) >= 2
                        and code.startswith(" ")
                        and code.endswith(" ")
                        and code.strip()
                    ):
                        code = code[1:-1]
                    out.append(f"<code>{escape(code)}</code>")
                    i = end
                    continue
                start = i
                while i < length and text[i] == "`":
                    i += 1
                out.append(escape(text[start:i]))
                continue
            if ch == "!" and i + 1 < length and text[i + 1] == "[":
                close_b = brackets.get(i + 1)
                if close_b is not None:
                    target = _parse_target(text, close_b + 1)
                    if target is not None:
                        dest, title, end = target
                        out.append(
                            self._render_image(
                                dest,
                                text[i + 2 : close_b],
                                title,
                                inline=True,
                                in_link=in_link,
                            )
                        )
                        i = end
                        continue
            if allow_links and ch == "[":
                close_b = brackets.get(i)
                if close_b is not None:
                    target = _parse_target(text, close_b + 1)
                    if target is not None:
                        dest, title, end = target
                        external = _safe_external_url(dest)
                        if external is not None:
                            label = self.render_inlines(
                                text[i + 1 : close_b],
                                allow_links=False,
                                in_link=True,
                                depth=depth + 1,
                            )
                            t_attr = f' title="{_attr(title)}"' if title else ""
                            out.append(
                                f'<a href="{_attr(external)}" target="_blank"'
                                f' rel="noopener noreferrer"{t_attr}>{label}</a>'
                            )
                        else:
                            resolved = _resolve_relative_path(self.base_path, dest)
                            artifact = self.own_outputs.get(resolved) if resolved else None
                            if (
                                artifact is not None
                                and is_safe_linkable_artifact(artifact)
                                and is_canonical_relative_path(str(artifact["path"]))
                            ):
                                path = str(artifact["path"])
                                label = self.render_inlines(
                                    text[i + 1 : close_b],
                                    allow_links=False,
                                    in_link=True,
                                    depth=depth + 1,
                                )
                                t_attr = f' title="{_attr(title or path)}"'
                                out.append(
                                    f'<a href="{_attr(self._href(path))}"{t_attr}>{label}</a>'
                                )
                            else:
                                label = self.render_inlines(
                                    text[i + 1 : close_b],
                                    allow_links=False,
                                    in_link=in_link,
                                    depth=depth + 1,
                                )
                                out.append(label)
                        i = end
                        continue
            if ch in "*_~":
                is_double = i + 1 < length and text[i + 1] == ch
                marker = ch * 2 if is_double else ch
                can_handle = ch != "~" or is_double
                prev = text[i - 1] if i > 0 else None
                nxt = text[i + len(marker)] if i + len(marker) < length else None
                word_boundary = ch == "_"
                if (
                    can_handle
                    and marker not in missing
                    and nxt is not None
                    and nxt not in " \t\n"
                    and (not word_boundary or not _is_word(prev))
                ):
                    close = _find_closing_delim(text, i + len(marker), marker, word_boundary)
                    if close > i + len(marker):
                        inner = self.render_inlines(
                            text[i + len(marker) : close],
                            allow_links=allow_links,
                            in_link=in_link,
                            depth=depth + 1,
                        )
                        tag = "del" if ch == "~" else ("strong" if is_double else "em")
                        out.append(f"<{tag}>{inner}</{tag}>")
                        i = close + len(marker)
                        continue
                    missing.add(marker)
                    out.append(escape(marker))
                    i += len(marker)
                    continue
            out.append(escape(ch))
            i += 1
        return "".join(out)

    def render_blocks(self, lines: list[str], depth: int = 0) -> str:
        if depth >= _MAX_DEPTH:
            joined = "\n".join(lines).strip()
            return f"<p>{escape(joined)}</p>" if joined else ""
        parts: list[str] = []
        i = 0
        total = len(lines)
        while i < total:
            line = lines[i]
            if not line.strip():
                i += 1
                continue
            fence = _match_fence(line)
            if fence is not None:
                marker, flen = fence
                body: list[str] = []
                i += 1
                while i < total and not _is_fence_close(lines[i], marker, flen):
                    body.append(lines[i])
                    i += 1
                if i < total:
                    i += 1
                parts.append(f"<pre><code>{escape(chr(10).join(body))}</code></pre>")
                continue
            heading = _match_heading(line)
            if heading is not None:
                level, text = heading
                # Sit beneath h2 Evaluations and h3 file heading.
                tag = f"h{min(level + 3, 6)}"
                parts.append(f"<{tag}>{self.render_inlines(text)}</{tag}>")
                i += 1
                continue
            if _is_hr(line):
                parts.append("<hr>")
                i += 1
                continue
            if re.match(r"^[ ]{0,3}>", line):
                quoted: list[str] = []
                while i < total and re.match(r"^[ ]{0,3}>", lines[i]):
                    quoted.append(re.sub(r"^[ ]{0,3}> ?", "", lines[i]))
                    i += 1
                parts.append(f"<blockquote>{self.render_blocks(quoted, depth + 1)}</blockquote>")
                continue
            first_list = _match_list(line)
            if first_list is not None:
                indent0, ordered0, start0, _ = first_list
                items: list[str] = []
                while i < total:
                    cur = _match_list(lines[i])
                    if not cur or cur[1] != ordered0 or cur[0] > indent0 + 1:
                        break
                    content_indent = max(cur[3], cur[0] + 2)
                    item_lines = [lines[i][cur[3] :]]
                    i += 1
                    while i < total:
                        nxt_line = lines[i]
                        if not nxt_line.strip():
                            peek = i + 1
                            while peek < total and not lines[peek].strip():
                                peek += 1
                            if (
                                peek < total
                                and (len(lines[peek]) - len(lines[peek].lstrip(" ")))
                                >= content_indent
                            ):
                                item_lines.append("")
                                i += 1
                                continue
                            if peek < total:
                                nxt_m = _match_list(lines[peek])
                                if nxt_m and nxt_m[1] == ordered0 and nxt_m[0] <= indent0 + 1:
                                    i = peek
                            break
                        nxt_indent = len(nxt_line) - len(nxt_line.lstrip(" "))
                        if nxt_indent >= content_indent:
                            item_lines.append(nxt_line[content_indent:])
                            i += 1
                            continue
                        nxt_m = _match_list(nxt_line)
                        if nxt_m and nxt_m[1] == ordered0 and nxt_m[0] <= indent0 + 1:
                            break
                        if not _starts_block(lines, i):
                            item_lines.append(nxt_line.lstrip())
                            i += 1
                            continue
                        break
                    items.append(f"<li>{self.render_blocks(item_lines, depth + 1)}</li>")
                if ordered0:
                    start_attr = f' start="{start0}"' if start0 != 1 else ""
                    parts.append(f"<ol{start_attr}>{''.join(items)}</ol>")
                else:
                    parts.append(f"<ul>{''.join(items)}</ul>")
                continue
            if i + 1 < total and "|" in line:
                header_cells = _split_cells(line)
                aligns = _table_align(lines[i + 1], len(header_cells))
                if aligns is not None:
                    i += 2
                    head_html = []
                    for cell, align in zip(header_cells, aligns, strict=True):
                        cls = f' class="md-align-{align}"' if align else ""
                        head_html.append(f'<th scope="col"{cls}>{self.render_inlines(cell)}</th>')
                    body_rows: list[str] = []
                    while i < total and lines[i].strip() and "|" in lines[i]:
                        cells = _split_cells(lines[i])
                        row_html = []
                        for col, align in enumerate(aligns):
                            cls = f' class="md-align-{align}"' if align else ""
                            cell_text = cells[col] if col < len(cells) else ""
                            row_html.append(f"<td{cls}>{self.render_inlines(cell_text)}</td>")
                        body_rows.append(f"<tr>{''.join(row_html)}</tr>")
                        i += 1
                    tbody = f"<tbody>{''.join(body_rows)}</tbody>" if body_rows else ""
                    parts.append(
                        f"<table><thead><tr>{''.join(head_html)}</tr></thead>{tbody}</table>"
                    )
                    continue
            para = [line]
            i += 1
            while i < total and not _starts_block(lines, i):
                para.append(lines[i])
                i += 1
            joined = "\n".join(para)
            standalone = _parse_standalone_image(joined)
            if standalone is not None:
                dest, alt, title = standalone
                parts.append(self._render_image(dest, alt, title, inline=False))
            else:
                parts.append(f"<p>{self.render_inlines(joined)}</p>")
        return "".join(parts)


def render_safe_markdown(
    source: str,
    *,
    base_path: str,
    folder_prefix: str,
    own_outputs: Mapping[str, Mapping[str, object]],
) -> tuple[str, set[str]]:
    """Return escaped HTML and the set of relative image artifact paths rendered inline."""
    renderer = _Renderer(base_path, folder_prefix, own_outputs)
    normalized = source.replace("\r\n", "\n").replace("\r", "\n")
    return renderer.render_blocks(normalized.split("\n")), renderer.rendered_images
