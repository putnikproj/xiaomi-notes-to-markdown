#!/usr/bin/env python3
"""
Xiaomi Notes Backup to Markdown Converter

Parses MIUI Notes backup files (.bak) and exports notes as Markdown files.
"""

import argparse
import html
import re
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Note:
    """Represents a parsed Xiaomi Note."""
    title: str
    content: str
    folder: str = "common"


@dataclass
class Attachment:
    """Represents an extracted media attachment."""
    file_id: str
    extension: str
    data: bytes


def configure_stdio() -> None:
    """Use UTF-8 for console output so non-local note titles can be printed.

    Windows consoles default to a legacy code page (for example cp1257) that
    cannot encode many Unicode characters in filenames.
    """
    if sys.platform == 'win32':
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except (AttributeError, OSError):
            pass

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, OSError, ValueError):
            pass


def find_notes_section(data: bytes) -> bytes:
    """Find and extract the notes data section from the backup."""
    marker = b'miui_bak/_tmp_bak'
    start_idx = data.find(marker)
    if start_idx == -1:
        return data

    data = data[start_idx:]

    # Find end of notes data
    end_markers = [b'miui_att/', b'apps/com.miui.notes/miui_att']
    for end_marker in end_markers:
        end_idx = data.find(end_marker)
        if end_idx != -1 and end_idx > 1000:
            data = data[:end_idx]
            break

    return data


def extract_attachments(data: bytes) -> list[Attachment]:
    """Extract media attachments (images, audio) from backup data."""
    attachments = []

    # Find all miui_att/ entries (tar-style headers)
    entries = []
    for m in re.finditer(rb'miui_att/([a-f0-9]{40})(\.[a-z0-9]+)?', data):
        file_id = m.group(1).decode()
        ext = m.group(2).decode() if m.group(2) else ''
        entries.append({
            'id': file_id,
            'ext': ext,
            'header_pos': m.start()
        })

    if not entries:
        return attachments

    # Process each entry
    for i, entry in enumerate(entries):
        header_pos = entry['header_pos']
        file_id = entry['id']

        # Search region: from header position to next entry (or EOF)
        # Include some area within header since files may start before +512
        if i + 1 < len(entries):
            region_end = entries[i + 1]['header_pos']
        else:
            region_end = len(data)

        region = data[header_pos:region_end]
        ext = entry['ext'].lstrip('.')

        # JPEG detection - search entire region for signature
        jpeg_start = region.find(b'\xff\xd8\xff')
        if jpeg_start != -1:
            jpeg_end = region.find(b'\xff\xd9', jpeg_start)
            if jpeg_end != -1:
                attachments.append(Attachment(
                    file_id=file_id,
                    extension='jpg',
                    data=region[jpeg_start:jpeg_end + 2]
                ))
                continue

        # PNG detection
        png_start = region.find(b'\x89PNG\r\n\x1a\n')
        if png_start != -1:
            png_end = region.find(b'IEND', png_start)
            if png_end != -1:
                attachments.append(Attachment(
                    file_id=file_id,
                    extension='png',
                    data=region[png_start:png_end + 8]
                ))
                continue

        # MPEG audio detection - search for sync bytes after header area
        audio_region = region[100:]  # Skip past filename
        for j in range(len(audio_region) - 1):
            if audio_region[j] == 0xff and (audio_region[j + 1] & 0xe0) == 0xe0:
                # Found MPEG sync, extract until significant null padding
                audio_data = audio_region[j:]
                # Find end (trailing nulls)
                end_pos = len(audio_data)
                null_count = 0
                for k in range(len(audio_data) - 1, 0, -1):
                    if audio_data[k] == 0:
                        null_count += 1
                    else:
                        if null_count > 50:
                            end_pos = k + 1
                        break
                attachments.append(Attachment(
                    file_id=file_id,
                    extension=ext if ext else 'mp3',
                    data=audio_data[:end_pos]
                ))
                break

    return attachments


def extract_notes(data: bytes, include_deleted: bool = False) -> list[Note]:
    """Extract notes from the binary data.

    Args:
        data: Binary backup data
        include_deleted: If True, include deleted notes from backup history
    """
    notes = []
    seen_titles = set()

    # Build list of (segment, folder_name) from note boundaries
    segments = []

    # Method 1: folder markers (z + length_byte + common/secret)
    folder_pattern = re.compile(rb'z.(common|secret)')
    folder_matches = list(folder_pattern.finditer(data))

    if folder_matches:
        for i, match in enumerate(folder_matches):
            folder_name = match.group(1).decode('utf-8')
            start = folder_matches[i - 1].end() if i > 0 else 0
            segments.append((data[start:match.end()], folder_name))
    else:
        # Fallback: MIME type markers as note boundaries
        mime_marker = b'vnd.android.cursor.item/text_note'
        mime_positions = [m.start() for m in re.finditer(re.escape(mime_marker), data)]
        for i, pos in enumerate(mime_positions):
            end = mime_positions[i + 1] if i + 1 < len(mime_positions) else len(data)
            segments.append((data[pos:end], "common"))

    for segment, folder_name in segments:

        title = None
        xml_content = None

        # Try format 1: title in field 14 (0x72 = 'r')
        # Pattern: r + length + title + z + folder
        title_match = re.search(
            rb'r(.)([\x20-\xff]{1,200}?)z.(?:common|secret)$',
            segment,
            re.DOTALL
        )

        if title_match:
            title_len = title_match.group(1)[0]
            title_bytes = title_match.group(2)
            if title_len > 0 and title_len <= len(title_bytes):
                title = title_bytes[:title_len].decode('utf-8', errors='replace')

        # Try protobuf field 8 (0x42) for note content
        for fm in re.finditer(rb'\x42', segment):
            pos = fm.end()
            if pos >= len(segment):
                continue
            first_byte = segment[pos]
            if first_byte & 0x80:
                if pos + 1 >= len(segment):
                    continue
                second_byte = segment[pos + 1]
                length = (first_byte & 0x7f) | (second_byte << 7)
                content_start = pos + 2
            else:
                length = first_byte
                content_start = pos + 1

            if not (2 <= length <= 50000) or content_start + length > len(segment):
                continue

            try:
                text = segment[content_start:content_start + length].decode('utf-8')
                if len(text) > len(xml_content or '') and any(c.isalpha() for c in text):
                    xml_content = text
            except UnicodeDecodeError:
                pass

        # Derive title from field 8 content
        if xml_content and (not title or len(title.strip()) < 2):
            clean_text = re.sub(
                r'</?(text|quote|bullet|order|input|hr|sound|new-format|size|mid-size|h3-size|b|i|u|delete|background|center|right)[^>]*>', '', xml_content)
            clean_text = re.sub(r'[\x00-\x09\x0b\x0c\x0e-\x1f].*$', '', clean_text).strip()
            if clean_text:
                title = next((l.strip() for l in clean_text.split('\n') if l.strip()), '')

        # Fallback: title from field 4 (0x22)
        if not title or len(title.strip()) < 2:
            field4_matches = list(re.finditer(rb'\x22', segment))
            for fm in reversed(field4_matches):
                pos = fm.end()
                if pos >= len(segment):
                    continue
                first_byte = segment[pos]
                if first_byte & 0x80:
                    if pos + 1 >= len(segment):
                        continue
                    second_byte = segment[pos + 1]
                    length = (first_byte & 0x7f) | (second_byte << 7)
                    content_start = pos + 2
                else:
                    length = first_byte
                    content_start = pos + 1

                if not (2 <= length <= 50000) or content_start + length > len(segment):
                    continue

                content_bytes = segment[content_start:content_start + length]
                try:
                    text = content_bytes.decode('utf-8')
                    text = re.sub(r'</?(text|quote|bullet|order|input|hr|sound|new-format|size|mid-size|h3-size|b|i|u|delete|background|center|right)[^>]*>', '', text)
                    text = re.sub(r'[\x00-\x09\x0b\x0c\x0e-\x1f].*$', '', text)
                    text = text.strip()
                    if (any(c.isalpha() for c in text) and
                        not text.startswith('vnd.') and
                        not text.startswith('sound fileid=') and
                        not text.startswith('<') and
                        not re.match(r'^[a-f0-9]{38,42}', text) and
                        not text.startswith('/>') and
                        len(text.strip()) >= 2):
                        title = next((l.strip() for l in text.split('\n') if l.strip()), '')
                        if not xml_content:
                            xml_content = text
                        break
                except UnicodeDecodeError:
                    pass

        # Fallback title for audio-only notes
        if not title and xml_content:
            sound_match = re.search(r'sound fileid="([^"]+)"', xml_content)
            if sound_match:
                title = f"Audio {sound_match.group(1)[:8]}"

        if not title:
            continue

        title = clean_title(title)
        if not title or title in seen_titles:
            continue

        seen_titles.add(title)

        # Extract XML content from this segment (prefer longer version)
        segment_xml = extract_xml_content(segment.decode('utf-8', errors='replace'))
        if segment_xml and len(segment_xml) > len(xml_content or ''):
            xml_content = segment_xml

        notes.append(Note(
            title=title,
            content=xml_content if xml_content else title,
            folder=folder_name
        ))

    # Extract deleted notes from protobuf-style records (only if requested)
    if include_deleted:
        pos = 0
        while pos < len(data) - 3:
            if data[pos] == 0x12:  # Field 2 tag
                length = data[pos + 1]

                if 2 <= length <= 200 and pos + 2 + length <= len(data):
                    title_bytes = data[pos + 2:pos + 2 + length]

                    try:
                        title = title_bytes.decode('utf-8')

                        # Filter for valid titles
                        if (any(c.isalpha() for c in title) and
                            not title.startswith('<') and
                            not title.startswith('vnd.') and
                            not title.endswith('.mp3') and
                            not title.endswith('.jpeg') and
                            title not in ('false', 'true') and
                            len(title) >= 2):

                            clean = clean_title(title)
                            if clean and clean not in seen_titles:
                                seen_titles.add(clean)
                                notes.append(Note(
                                    title=clean,
                                    content=clean,  # No content for these
                                    folder="common"
                                ))

                            pos += 2 + length
                            continue
                    except UnicodeDecodeError:
                        pass

            pos += 1

    return notes


def extract_xml_content(text: str) -> str:
    """Extract XML-formatted content from a note segment."""
    # Find XML content block - it appears twice, take the first complete block
    # The content ends at J followed by a high byte (separator before MIME type)

    first_tag = re.search(r'<(new-format|text|bullet|order|input|hr|quote|sound)', text)
    if not first_tag:
        return ""

    xml_section = text[first_tag.start():]

    # Truncate at first null byte (binary data boundary)
    null_pos = xml_section.find('\x00')
    if null_pos > 0:
        xml_section = xml_section[:null_pos]
        last_close = max(
            xml_section.rfind('</quote>'),
            xml_section.rfind('</text>'),
            xml_section.rfind('<hr />'),
            xml_section.rfind('/>'),
        )
        if last_close > 0:
            close_pos = xml_section.find('>', last_close)
            if close_pos > 0:
                xml_section = xml_section[:close_pos + 1]

    # Find where the XML content ends
    # Pattern: closing tag followed by J and high byte (0x80-0xff) = field separator
    # The pattern is: </quote>J\xNN or </text>J\xNN where \xNN is a high byte
    separator_match = re.search(r'(</quote>|</text>|/>)J[\x80-\xff]', xml_section)
    if separator_match:
        # Include the closing tag, exclude J and separator
        xml_section = xml_section[:separator_match.end() - 2]
    else:
        # Fallback - look for MIME type marker
        mime_match = re.search(r'vnd\.android', xml_section)
        if mime_match and mime_match.start() > 10:
            xml_section = xml_section[:mime_match.start()]
            # Find last valid closing tag
            last_close = max(
                xml_section.rfind('</quote>'),
                xml_section.rfind('</text>'),
                xml_section.rfind('<hr />'),
                xml_section.rfind('/>'),
            )
            if last_close > 0:
                close_pos = xml_section.find('>', last_close)
                if close_pos > 0:
                    xml_section = xml_section[:close_pos + 1]

    return xml_section


def clean_title(title: str) -> str:
    """Clean up a note title."""
    title = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', title)
    title = title.replace('�', '')
    title = title.strip()
    title = re.sub(r'^[^\w\dА-Яа-яЁё]+', '', title)
    title = re.sub(r'[^\w\dА-Яа-яЁё!?.\)]+$', '', title)
    # Remove binary garbage patterns
    title = re.sub(r'\(0BJ.*$', '', title)
    title = re.sub(r'text\(.*$', '', title)
    title = re.sub(r'text$', '', title)  # Remove trailing "text"
    # Reject titles that are just garbage markers
    if title.startswith('text') or title.startswith('0BJ'):
        return ""
    if len(title) > 100:
        title = title[:100]
    return title.strip() if title.strip() else ""


def xml_to_markdown(xml_content: str, extracted_files: dict[str, str] | None = None) -> str:
    """Convert Xiaomi Notes XML markup to Markdown.

    Args:
        xml_content: The XML content to convert
        extracted_files: Optional dict mapping file_id to relative path of extracted file
    """
    if not xml_content:
        return ""

    content = xml_content
    extracted_files = extracted_files or {}

    # Remove <new-format/> marker
    content = re.sub(r'<new-format\s*/?\s*>', '', content)

    # Process sound attachments
    def replace_audio(m):
        file_id = m.group(1)
        if file_id in extracted_files:
            return f'[Audio]({extracted_files[file_id]})'
        return f'[Audio: {file_id}]'

    content = re.sub(
        r'<sound\s+fileid="([^"]+)"\s*/?>',
        replace_audio,
        content
    )

    # Process image references
    def replace_image(m):
        file_id = m.group(1)
        if file_id in extracted_files:
            return f'![Image]({extracted_files[file_id]})'
        return f'[Image: {file_id}]'

    content = re.sub(
        r'[\x01☺]\s*([a-f0-9]{40})',
        replace_image,
        content
    )

    # Process checkboxes
    content = re.sub(
        r'<input\s+type="checkbox"[^/]*/>\s*([^\n<]+)',
        r'- [ ] \1\n',
        content
    )

    # Process bullets
    content = re.sub(
        r'<bullet\s+indent="\d+"[^/]*/>\s*([^\n<]+)',
        lambda m: f'- {m.group(1).strip()}\n',
        content
    )

    # Process ordered lists
    content = re.sub(
        r'<order\s+indent="\d+"[^/]*/>\s*([^\n<]+)',
        lambda m: f'1. {m.group(1).strip()}\n',
        content
    )

    # Process horizontal rules
    content = re.sub(r'<hr\s*/?\s*>', '\n---\n', content)

    # Process quotes
    def process_quote(m):
        quote_content = m.group(1)
        # Extract text from nested text tags
        lines = re.findall(r'<text[^>]*>([^<]*(?:<[^>]+>[^<]*</[^>]+>)?[^<]*)</text>', quote_content)
        if lines:
            # Clean formatting from each line
            cleaned_lines = []
            for line in lines:
                line = re.sub(r'<center>([^<]+)</center>', r'\1', line)
                line = re.sub(r'<right>([^<]+)</right>', r'\1', line)
                line = re.sub(r'<[^>]+>', '', line)
                cleaned_lines.append('> ' + line.strip())
            return '\n' + '\n'.join(cleaned_lines) + '\n'
        return '> ' + re.sub(r'<[^>]+>', '', quote_content).strip()

    content = re.sub(
        r'<quote>(.+?)</quote>',
        process_quote,
        content,
        flags=re.DOTALL
    )

    # Process text tags with formatting
    def process_text_tag(m):
        inner = m.group(1)

        # Headers
        inner = re.sub(r'<size>([^<]+)</size>', r'# \1', inner)
        inner = re.sub(r'<mid-size>([^<]+)</mid-size>', r'## \1', inner)
        inner = re.sub(r'<h3-size>([^<]+)</h3-size>', r'### \1', inner)

        # Text formatting
        inner = re.sub(r'<b>([^<]+)</b>', r'**\1**', inner)
        inner = re.sub(r'<i>([^<]+)</i>', r'*\1*', inner)
        inner = re.sub(r'<u>([^<]+)</u>', r'_\1_', inner)
        inner = re.sub(r'<delete>([^<]+)</delete>', r'~~\1~~', inner)
        inner = re.sub(r'<background[^>]*>([^<]+)</background>', r'==\1==', inner)

        # Alignment
        inner = re.sub(r'<center>([^<]+)</center>', r'\1', inner)
        inner = re.sub(r'<right>([^<]+)</right>', r'\1', inner)

        return inner + '\n'

    content = re.sub(
        r'<text[^>]*>([^<]*(?:<[^/][^>]*>[^<]*</[^>]+>)*[^<]*)</text>',
        process_text_tag,
        content
    )

    # Handle formatting tags outside of <text> blocks
    content = re.sub(r'<size>([^<]+)</size>', r'# \1', content)
    content = re.sub(r'<mid-size>([^<]+)</mid-size>', r'## \1', content)
    content = re.sub(r'<h3-size>([^<]+)</h3-size>', r'### \1', content)
    content = re.sub(r'<b>([^<]+)</b>', r'**\1**', content)
    content = re.sub(r'<i>([^<]+)</i>', r'*\1*', content)
    content = re.sub(r'<u>([^<]+)</u>', r'_\1_', content)
    content = re.sub(r'<delete>([^<]+)</delete>', r'~~\1~~', content)
    content = re.sub(r'<background[^>]*>([^<]+)</background>', r'==\1==', content)

    # Clean up remaining XML tags
    content = re.sub(r'<[^>]+/?>', '', content)

    # Clean up stray angle brackets (but preserve > at start of lines for blockquotes)
    content = re.sub(r'<(?![a-zA-Z/])', '', content)
    # Only remove > that's not part of a blockquote (blockquote > is after newline or at start)
    content = re.sub(r'(?<![\n\ra-zA-Z"\'])>', '', content)

    # Clean up special characters
    content = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', content)
    content = content.replace('�', '')

    # Clean up multiple newlines
    content = re.sub(r'\n{3,}', '\n\n', content)

    # Unescape HTML entities
    content = html.unescape(content)

    return content.strip()


def sanitize_filename(title: str) -> str:
    """Create a valid filename from a note title."""
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', title)
    filename = re.sub(r'\s+', ' ', filename).strip()

    if len(filename) > 80:
        filename = filename[:80]

    return filename if filename else "untitled"


def save_attachments(
    attachments: list[Attachment],
    output_dir: Path
) -> dict[str, str]:
    """Save attachments to disk and return a mapping of file_id to relative path."""
    if not attachments:
        return {}

    attachments_dir = output_dir / 'attachments'
    attachments_dir.mkdir(parents=True, exist_ok=True)

    file_map = {}
    for att in attachments:
        filename = f'{att.file_id}.{att.extension}'
        filepath = attachments_dir / filename
        with open(filepath, 'wb') as f:
            f.write(att.data)
        # Store relative path for markdown links
        # Map both with and without extension (XML may reference either way)
        rel_path = f'attachments/{filename}'
        file_map[att.file_id] = rel_path
        file_map[f'{att.file_id}.{att.extension}'] = rel_path

    return file_map


def export_notes(
    notes: list[Note],
    output_dir: str,
    extracted_files: dict[str, str] | None = None
) -> int:
    """Export notes to Markdown files."""
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    exported = 0
    seen_titles = {}

    for note in notes:
        md_content = xml_to_markdown(note.content, extracted_files)

        if not md_content or len(md_content.strip()) < 2:
            if note.title and len(note.title) > 2:
                md_content = ""
            else:
                continue

        base_filename = sanitize_filename(note.title)
        if not base_filename:
            base_filename = f"note_{exported + 1}"

        if base_filename in seen_titles:
            seen_titles[base_filename] += 1
            filename = f"{base_filename}_{seen_titles[base_filename]}.md"
        else:
            seen_titles[base_filename] = 0
            filename = f"{base_filename}.md"

        filepath = output_path / filename

        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(f"# {note.title}\n\n")
            if md_content:
                f.write(md_content)
                f.write('\n')

        print(f"  {filename}")
        exported += 1

    return exported


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description='Convert Xiaomi/MIUI Notes backup files to Markdown'
    )
    parser.add_argument(
        'backup_file',
        nargs='?',
        help='Path to .bak backup file (auto-detects if not specified)'
    )
    parser.add_argument(
        'output_dir',
        nargs='?',
        default='exported_notes',
        help='Output directory (default: exported_notes)'
    )
    parser.add_argument(
        '--include-deleted',
        action='store_true',
        help='Include deleted notes from backup history'
    )
    parser.add_argument(
        '--extract-media',
        action='store_true',
        help='Extract images and audio files from backup'
    )
    args = parser.parse_args()
    configure_stdio()

    if args.backup_file:
        bak_path = args.backup_file
    else:
        bak_files = list(Path('.').glob('*.bak'))
        if not bak_files:
            print("No .bak file found in current directory")
            parser.print_help()
            sys.exit(1)
        bak_path = str(bak_files[0])

    print(f"Reading: {bak_path}")

    with open(bak_path, 'rb') as f:
        data = f.read()

    print(f"File size: {len(data):,} bytes")

    notes_data = find_notes_section(data)
    print(f"Notes section: {len(notes_data):,} bytes")

    notes = extract_notes(notes_data, include_deleted=args.include_deleted)
    print(f"Found {len(notes)} notes" + (" (including deleted)" if args.include_deleted else ""))

    if not notes:
        print("No notes could be extracted.")
        sys.exit(1)

    # Extract media if requested
    extracted_files = {}
    if args.extract_media:
        attachments = extract_attachments(data)
        if attachments:
            print(f"Found {len(attachments)} media files")
            extracted_files = save_attachments(attachments, Path(args.output_dir))
            print(f"Saved media to: {args.output_dir}/attachments/")

    print(f"\nExporting to: {args.output_dir}/")
    exported = export_notes(notes, args.output_dir, extracted_files)

    print(f"\nExported {exported} notes successfully!")


if __name__ == '__main__':
    main()
