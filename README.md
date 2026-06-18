# Xiaomi Notes to Markdown

Converts Xiaomi/MIUI Notes backup files to Markdown.

## Prerequisites

- Python 3 installed - https://www.python.org/downloads/

## Getting Started

1. Clone this repository:
   ```bash
   git clone https://github.com/nicputilin/xiaomi-notes-to-markdown.git
   cd xiaomi-notes-to-markdown
   ```
2. On your Xiaomi phone: **Settings → About phone → Back up and restore → Mobile device**
3. Under "Other system app data", select only **Notes**
4. Create the backup
5. Open **File Manager → Internal shared storage → MIUI → backup → AllBackup**
6. Find the folder with `date_time` pattern (e.g., `20240115_120000`)
7. Copy `Notes(com.miui.notes).bak` into the cloned repository folder

## Usage

```bash
python3 xiaomi_notes_to_md.py
```

Or specify files explicitly:

```bash
python3 xiaomi_notes_to_md.py <backup.bak> [output_dir]
```

Exported notes go to `exported_notes/` by default.

By default, only active notes are exported. The backup file contains all notes ever created, including deleted ones. To include deleted notes:

```bash
python3 xiaomi_notes_to_md.py --include-deleted
```

To also extract images and audio recordings:

```bash
python3 xiaomi_notes_to_md.py --extract-media
```

Media files are saved to `exported_notes/attachments/` and linked in the markdown files.

## Limitations

- **Not all notes may be extracted**: The MIUI `.bak` format is not publicly documented, so this script is based on reverse-engineering the binary structure. It works well in most cases, but some notes may be missing or have incomplete content depending on your backup version. If you run into problems, please [open an issue](https://github.com/nicputilin/xiaomi-notes-to-markdown/issues) or reach out directly to the developer — it helps improve the script for everyone.
- **Folder structure is not preserved**: The MIUI Notes `.bak` export format does not include per-note folder assignments. All notes will be exported to a single directory regardless of their folder organization in the app.
