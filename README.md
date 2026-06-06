# markX

A Windows desktop app built with Python, PyQt6, and PyMuPDF for comparing old and updated engineering drawing PDFs.

The comparison focuses on text. It extracts PDF text with coordinates, compares it with adaptive tolerance for slight drawing shifts, and highlights changed text regions in the updated drawing.

Supports PDFs up to 10 pages.

## What It Detects

- Modified dimensions and callouts, for example `514 -> 500` or `584 -> 560`.
- Added, removed, or modified notes and annotations.

## App Features

- Select old and updated PDF drawings.
- Full-screen responsive PDF viewing.
- Previous and next page navigation.
- Red overlays for added/modified text and orange overlays for removed text.
- In-app hover popup over each highlighted region showing old and new text values.
- Export the highlighted PDF.
- Automatic movement tolerance to reduce false highlights when unchanged drawing text shifts between revisions.
- Ignores watermark/note text wrapped with double asterisks using word-level boxes, so nearby drawing values are still compared normally.

## Setup

```powershell
cd C:\Users\Prime\markX
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

## Deployment Notes

- The app rejects non-PDF files, encrypted PDFs, empty PDFs, files over 100 MB, and PDFs over 10 pages.
- Highlighted output is saved with a unique filename such as `drawing_highlighted.pdf` or `drawing_highlighted_1.pdf`.
- Keep dependencies limited to `requirements.txt` for a smaller and safer deployment package.
- For Windows packaging, use a clean virtual environment before building an executable.

## How It Works

1. Text is extracted with PyMuPDF word coordinates.
2. Matching unchanged text is used to estimate page shift and page-specific movement tolerance.
3. Text near the same shifted coordinate is compared semantically, so changed dimensions are highlighted only around the updated value.
4. Identical text that moved because a revision block was inserted is treated as relocated, not changed.
5. Red/orange overlays are written only around changed text in the updated PDF.

## Limitations

- Scanned PDFs without selectable text need OCR before this app can detect text changes.
- If a drawing is heavily rotated, scaled, or re-laid out, increase tolerance or compare page exports that use the same sheet setup.
- Geometry, line, hatch, and symbol-only changes are intentionally ignored in this text-only mode.
