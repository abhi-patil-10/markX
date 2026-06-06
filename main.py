from __future__ import annotations

import math
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Callable

import fitz
from PIL import Image
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QProgressBar,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)


MAX_PAGES = 10
MAX_FILE_SIZE_MB = 100
RENDER_SCALE = 2.0


@dataclass(frozen=True)
class CompareSettings:
    minimum_text_tolerance: float = 28.0
    maximum_text_tolerance: float = 95.0
    unchanged_text_move_tolerance: float = 220.0


@dataclass(frozen=True)
class Box:
    x0: float
    y0: float
    x1: float
    y1: float

    @classmethod
    def from_rect(cls, rect: fitz.Rect) -> "Box":
        return cls(rect.x0, rect.y0, rect.x1, rect.y1)

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)

    def expanded(self, amount: float) -> "Box":
        return Box(self.x0 - amount, self.y0 - amount, self.x1 + amount, self.y1 + amount)

    def translated(self, dx: float, dy: float) -> "Box":
        return Box(self.x0 + dx, self.y0 + dy, self.x1 + dx, self.y1 + dy)

    def intersects(self, other: "Box") -> bool:
        return not (
            self.x1 < other.x0
            or other.x1 < self.x0
            or self.y1 < other.y0
            or other.y1 < self.y0
        )

    def merge(self, other: "Box") -> "Box":
        return Box(
            min(self.x0, other.x0),
            min(self.y0, other.y0),
            max(self.x1, other.x1),
            max(self.y1, other.y1),
        )

    def clipped(self, page_rect: fitz.Rect) -> "Box":
        return Box(
            max(page_rect.x0, self.x0),
            max(page_rect.y0, self.y0),
            min(page_rect.x1, self.x1),
            min(page_rect.y1, self.y1),
        )


@dataclass(frozen=True)
class TextEntity:
    text: str
    norm: str
    box: Box


@dataclass(frozen=True)
class Change:
    page_index: int
    box: Box
    label: str
    source: str


def normalize_text(text: str) -> str:
    keep = []
    for char in text.upper().strip():
        if char.isalnum() or char in {".", ",", "+", "-", "/", "(", ")", "\u00d8"}:
            keep.append(char)
    return "".join(keep)


def looks_engineering_text(value: str) -> bool:
    if not value:
        return False
    has_digit = any(char.isdigit() for char in value)
    has_alpha = any(char.isalpha() for char in value)
    has_symbol = any(char in value for char in "+-./(),\u00d8")
    return has_digit or (has_alpha and len(value) >= 2) or has_symbol


def validate_pdf_path(path: Path, role: str) -> None:
    if not path.exists():
        raise ValueError(f"{role} PDF does not exist: {path}")
    if not path.is_file():
        raise ValueError(f"{role} PDF path is not a file: {path}")
    if path.suffix.lower() != ".pdf":
        raise ValueError(f"{role} file must be a PDF.")
    size_mb = path.stat().st_size / (1024 * 1024)
    if size_mb > MAX_FILE_SIZE_MB:
        raise ValueError(f"{role} PDF is too large ({size_mb:.1f} MB). Limit is {MAX_FILE_SIZE_MB} MB.")


def validate_document(doc: fitz.Document, role: str) -> None:
    if doc.is_encrypted:
        raise ValueError(f"{role} PDF is encrypted or password protected.")
    if doc.page_count <= 0:
        raise ValueError(f"{role} PDF contains no pages.")
    if doc.page_count > MAX_PAGES:
        raise ValueError(f"{role} PDF has {doc.page_count} pages. Limit is {MAX_PAGES}.")
    for page_index in range(doc.page_count):
        rect = doc[page_index].rect
        if rect.width <= 0 or rect.height <= 0:
            raise ValueError(f"{role} PDF page {page_index + 1} has an invalid page size.")


def unique_output_path(updated_pdf: Path) -> Path:
    candidate = updated_pdf.with_name(f"{updated_pdf.stem}_highlighted.pdf")
    if not candidate.exists():
        return candidate
    for index in range(1, 1000):
        candidate = updated_pdf.with_name(f"{updated_pdf.stem}_highlighted_{index}.pdf")
        if not candidate.exists():
            return candidate
    raise ValueError("Could not create a unique highlighted PDF filename.")


def double_asterisk_note_word_keys(page: fitz.Page) -> set[tuple[int, int, int]]:
    note_word_keys: set[tuple[int, int, int]] = set()
    words_by_line: dict[tuple[int, int], list[tuple]] = {}
    for word in page.get_text("words"):
        key = (int(word[5]), int(word[6]))
        words_by_line.setdefault(key, []).append(word)

    for line_words in words_by_line.values():
        inside_note = False
        for word in sorted(line_words, key=lambda item: int(item[7])):
            text = word[4]
            word_key = (int(word[5]), int(word[6]), int(word[7]))
            marker_count = text.count("**")
            starts_note = "**" in text and not inside_note
            if starts_note:
                inside_note = True

            if inside_note:
                note_word_keys.add(word_key)

            if marker_count:
                if marker_count >= 2:
                    inside_note = False
                elif not starts_note:
                    inside_note = False
    return note_word_keys


def distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def render_page_to_image(doc: fitz.Document, page_index: int, scale: float = RENDER_SCALE) -> Image.Image:
    page = doc[page_index]
    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)


def extract_text_entities(page: fitz.Page) -> list[TextEntity]:
    note_word_keys = double_asterisk_note_word_keys(page)
    entities: list[TextEntity] = []
    for word in page.get_text("words"):
        x0, y0, x1, y1, text = word[:5]
        word_key = (int(word[5]), int(word[6]), int(word[7]))
        if word_key in note_word_keys:
            continue
        box = Box(x0, y0, x1, y1)
        norm = normalize_text(text)
        if norm and looks_engineering_text(norm):
            entities.append(TextEntity(text=text, norm=norm, box=box))
    return entities


def estimate_page_shift(old_text: list[TextEntity], new_text: list[TextEntity]) -> tuple[float, float]:
    old_by_norm: dict[str, list[TextEntity]] = {}
    new_by_norm: dict[str, list[TextEntity]] = {}
    for entity in old_text:
        old_by_norm.setdefault(entity.norm, []).append(entity)
    for entity in new_text:
        new_by_norm.setdefault(entity.norm, []).append(entity)

    dx_values: list[float] = []
    dy_values: list[float] = []
    for norm, old_matches in old_by_norm.items():
        new_matches = new_by_norm.get(norm)
        if not new_matches or len(old_matches) != 1 or len(new_matches) != 1:
            continue
        old_center = old_matches[0].box.center
        new_center = new_matches[0].box.center
        dx_values.append(new_center[0] - old_center[0])
        dy_values.append(new_center[1] - old_center[1])

    if len(dx_values) < 3:
        return (0.0, 0.0)
    return (float(median(dx_values)), float(median(dy_values)))


def adaptive_text_tolerance(
    old_text: list[TextEntity],
    new_text: list[TextEntity],
    shift: tuple[float, float],
    settings: CompareSettings,
) -> float:
    old_by_norm: dict[str, list[TextEntity]] = {}
    new_by_norm: dict[str, list[TextEntity]] = {}
    for entity in old_text:
        old_by_norm.setdefault(entity.norm, []).append(entity)
    for entity in new_text:
        new_by_norm.setdefault(entity.norm, []).append(entity)

    residuals: list[float] = []
    for norm, old_matches in old_by_norm.items():
        new_matches = new_by_norm.get(norm)
        if not new_matches:
            continue
        for old_entity in old_matches:
            shifted_center = old_entity.box.translated(*shift).center
            nearest = min(distance(shifted_center, new_entity.box.center) for new_entity in new_matches)
            if nearest <= settings.unchanged_text_move_tolerance:
                residuals.append(nearest)

    if not residuals:
        return settings.minimum_text_tolerance

    residuals.sort()
    percentile_index = min(len(residuals) - 1, int(len(residuals) * 0.85))
    estimated = residuals[percentile_index] + 14.0
    return max(settings.minimum_text_tolerance, min(settings.maximum_text_tolerance, estimated))


def match_text_changes(
    old_text: list[TextEntity],
    new_text: list[TextEntity],
    shift: tuple[float, float],
    tolerance: float,
    move_tolerance: float,
    page_index: int,
) -> list[Change]:
    changes: list[Change] = []
    matched_old: set[int] = set()
    matched_new: set[int] = set()

    exact_pairs: list[tuple[float, int, int]] = []
    for new_index, new_entity in enumerate(new_text):
        for old_index, old_entity in enumerate(old_text):
            if old_entity.norm != new_entity.norm:
                continue
            shifted_center = old_entity.box.translated(*shift).center
            current_distance = distance(shifted_center, new_entity.box.center)
            if current_distance <= move_tolerance:
                exact_pairs.append((current_distance, old_index, new_index))

    for _, old_index, new_index in sorted(exact_pairs, key=lambda item: item[0]):
        if old_index in matched_old or new_index in matched_new:
            continue
        matched_old.add(old_index)
        matched_new.add(new_index)

    for new_index, new_entity in enumerate(new_text):
        if new_index in matched_new:
            continue

        best_index: int | None = None
        best_distance = float("inf")
        for old_index, old_entity in enumerate(old_text):
            if old_index in matched_old:
                continue
            shifted_center = old_entity.box.translated(*shift).center
            current_distance = distance(shifted_center, new_entity.box.center)
            if current_distance < best_distance:
                best_distance = current_distance
                best_index = old_index

        if best_index is None or best_distance > tolerance:
            changes.append(Change(page_index, new_entity.box.expanded(3), f"Added text\nOld: -\nNew: {new_entity.text}", "text"))
            continue

        matched_old.add(best_index)
        matched_new.add(new_index)
        old_entity = old_text[best_index]
        if old_entity.norm != new_entity.norm:
            label = f"Modified text\nOld: {old_entity.text}\nNew: {new_entity.text}"
            changes.append(Change(page_index, new_entity.box.expanded(4), label, "text"))

    for old_index, old_entity in enumerate(old_text):
        if old_index not in matched_old:
            translated = old_entity.box.translated(*shift)
            changes.append(Change(page_index, translated.expanded(3), f"Removed text\nOld: {old_entity.text}", "text"))

    return changes


def is_removed_change(change: Change) -> bool:
    return change.label.startswith("Removed")


def merge_changes_with_labels(changes: list[Change], gap: float) -> list[Change]:
    merged: list[Change] = []
    for change in changes:
        current_box = change.box
        labels = [change.label]
        changed = True
        while changed:
            changed = False
            remaining: list[Change] = []
            for other in merged:
                if is_removed_change(change) == is_removed_change(other) and current_box.expanded(gap).intersects(other.box.expanded(gap)):
                    current_box = current_box.merge(other.box)
                    labels.extend(other.label.split("\n\n"))
                    changed = True
                else:
                    remaining.append(other)
            merged = remaining
        unique_labels = list(dict.fromkeys(labels))
        merged.append(Change(change.page_index, current_box, "\n\n".join(unique_labels), "text"))
    return merged


def add_overlay(page: fitz.Page, change: Change) -> None:
    rect = fitz.Rect(change.box.x0, change.box.y0, change.box.x1, change.box.y1) & page.rect
    if rect.is_empty or rect.width < 1 or rect.height < 1:
        return
    is_removed = is_removed_change(change)
    stroke = (0.95, 0.38, 0.0) if is_removed else (0.65, 0, 0)
    fill = (1.0, 0.68, 0.24) if is_removed else (0.95, 0.25, 0.25)
    annot = page.add_rect_annot(rect)
    annot.set_colors(stroke=stroke, fill=fill)
    annot.set_border(width=1.8)
    annot.set_opacity(0.45)
    annot.set_info(title="Revision change", content=change.label)
    annot.update()


def compare_and_highlight(
    old_pdf: Path,
    updated_pdf: Path,
    output_pdf: Path,
    settings: CompareSettings,
    progress_callback: Callable[[int], None],
) -> tuple[int, dict[str, int], dict[int, list[dict[str, object]]]]:
    validate_pdf_path(old_pdf, "Old")
    validate_pdf_path(updated_pdf, "Updated")
    if old_pdf.resolve() == updated_pdf.resolve():
        raise ValueError("Old PDF and updated PDF must be different files.")

    old_doc = fitz.open(old_pdf)
    updated_doc = fitz.open(updated_pdf)

    try:
        validate_document(old_doc, "Old")
        validate_document(updated_doc, "Updated")

        page_count = min(old_doc.page_count, updated_doc.page_count)

        summary = {"text": 0, "vector": 0, "image": 0}
        hover_changes: dict[int, list[dict[str, object]]] = {}
        total_changes = 0
        for page_index in range(page_count):
            progress_callback(int((page_index / page_count) * 90))
            old_page = old_doc[page_index]
            updated_page = updated_doc[page_index]

            old_text = extract_text_entities(old_page)
            new_text = extract_text_entities(updated_page)
            shift = estimate_page_shift(old_text, new_text)

            changes = match_text_changes(
                old_text,
                new_text,
                shift,
                adaptive_text_tolerance(old_text, new_text, shift, settings),
                settings.unchanged_text_move_tolerance,
                page_index,
            )
            merged_changes = merge_changes_with_labels(changes, 2)
            hover_changes[page_index] = [
                {
                    "box": (change.box.x0, change.box.y0, change.box.x1, change.box.y1),
                    "label": change.label,
                }
                for change in merged_changes
            ]
            for change in merged_changes:
                add_overlay(updated_page, change)
            for change in changes:
                summary[change.source] = summary.get(change.source, 0) + 1
            total_changes += len(merged_changes)

        updated_doc.save(output_pdf, garbage=4, deflate=True)
        progress_callback(100)
        return total_changes, summary, hover_changes
    finally:
        old_doc.close()
        updated_doc.close()


class CompareWorker(QThread):
    progress = pyqtSignal(int)
    finished = pyqtSignal(str, int, dict, object)
    failed = pyqtSignal(str)

    def __init__(self, old_pdf: Path, updated_pdf: Path, settings: CompareSettings) -> None:
        super().__init__()
        self.old_pdf = old_pdf
        self.updated_pdf = updated_pdf
        self.settings = settings

    def run(self) -> None:
        try:
            output_pdf = unique_output_path(self.updated_pdf)
            change_count, summary, hover_changes = compare_and_highlight(
                self.old_pdf,
                self.updated_pdf,
                output_pdf,
                self.settings,
                self.progress.emit,
            )
            self.finished.emit(str(output_pdf), change_count, summary, hover_changes)
        except Exception as exc:
            self.failed.emit(str(exc))


class PdfPageViewer(QLabel):
    def __init__(self) -> None:
        super().__init__()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(480, 360)
        self.setMouseTracking(True)
        self._pixmap: QPixmap | None = None
        self._display_width = 0
        self._display_height = 0
        self._page_width = 0.0
        self._page_height = 0.0
        self._hover_changes: list[dict[str, object]] = []

    def set_page_pixmap(self, pixmap: QPixmap) -> None:
        self._pixmap = pixmap
        self.update_scaled_pixmap()

    def set_hover_changes(
        self,
        changes: list[dict[str, object]],
        page_width: float,
        page_height: float,
    ) -> None:
        self._hover_changes = changes
        self._page_width = page_width
        self._page_height = page_height

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.update_scaled_pixmap()

    def mouseMoveEvent(self, event) -> None:
        super().mouseMoveEvent(event)
        hit = self.change_at_position(event.position().x(), event.position().y())
        if hit:
            QToolTip.showText(event.globalPosition().toPoint(), str(hit["label"]), self)
        else:
            QToolTip.hideText()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        QToolTip.hideText()

    def change_at_position(self, x: float, y: float) -> dict[str, object] | None:
        if (
            self._pixmap is None
            or self._display_width <= 0
            or self._display_height <= 0
            or self._page_width <= 0
            or self._page_height <= 0
        ):
            return None

        offset_x = (self.width() - self._display_width) / 2.0
        offset_y = (self.height() - self._display_height) / 2.0
        if x < offset_x or y < offset_y or x > offset_x + self._display_width or y > offset_y + self._display_height:
            return None

        page_x = ((x - offset_x) / self._display_width) * self._page_width
        page_y = ((y - offset_y) / self._display_height) * self._page_height
        for change in self._hover_changes:
            x0, y0, x1, y1 = change["box"]
            if x0 <= page_x <= x1 and y0 <= page_y <= y1:
                return change
        return None

    def update_scaled_pixmap(self) -> None:
        if self._pixmap is None:
            self.clear()
            self._display_width = 0
            self._display_height = 0
            return
        scaled = self._pixmap.scaled(
            self.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._display_width = scaled.width()
        self._display_height = scaled.height()
        self.setPixmap(scaled)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("markX")
        self.resize(1280, 860)

        self.old_pdf: Path | None = None
        self.updated_pdf: Path | None = None
        self.highlighted_pdf: Path | None = None
        self.loaded_pdf: Path | None = None
        self.page_count = 0
        self.current_page = 0
        self.hover_changes: dict[int, list[dict[str, object]]] = {}
        self.worker: CompareWorker | None = None

        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(12, 12, 12, 12)
        root_layout.setSpacing(10)
        self.setCentralWidget(root)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        self.old_button = QPushButton("Old PDF")
        self.old_button.clicked.connect(self.select_old_pdf)
        toolbar.addWidget(self.old_button)

        self.updated_button = QPushButton("Updated PDF")
        self.updated_button.clicked.connect(self.select_updated_pdf)
        toolbar.addWidget(self.updated_button)

        self.compare_button = QPushButton("Compare")
        self.compare_button.clicked.connect(self.compare_pdfs)
        toolbar.addWidget(self.compare_button)

        self.export_button = QPushButton("Export")
        self.export_button.clicked.connect(self.export_highlighted_pdf)
        self.export_button.setEnabled(False)
        toolbar.addWidget(self.export_button)

        self.fullscreen_button = QPushButton("Full Screen")
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        toolbar.addWidget(self.fullscreen_button)

        root_layout.addLayout(toolbar)

        nav = QHBoxLayout()
        self.previous_button = QPushButton("Previous")
        self.previous_button.clicked.connect(self.previous_page)
        nav.addWidget(self.previous_button)

        self.page_label = QLabel("Page - / -")
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        nav.addWidget(self.page_label, 1)

        self.next_button = QPushButton("Next")
        self.next_button.clicked.connect(self.next_page)
        nav.addWidget(self.next_button)
        root_layout.addLayout(nav)

        self.status_label = QLabel("Select old and updated drawing PDFs. Supports up to 10 pages.")
        root_layout.addWidget(self.status_label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        root_layout.addWidget(self.progress)

        self.viewer = PdfPageViewer()
        root_layout.addWidget(self.viewer, 1)
        self.update_navigation()

    def select_old_pdf(self) -> None:
        path = self.pick_pdf("Select old drawing PDF")
        if path is None:
            return
        try:
            validate_pdf_path(path, "Old")
            doc = fitz.open(path)
            try:
                validate_document(doc, "Old")
            finally:
                doc.close()
        except Exception as exc:
            QMessageBox.warning(self, "Invalid PDF", str(exc))
            return
        self.old_pdf = path
        self.old_button.setText(path.name)
        self.update_status()

    def select_updated_pdf(self) -> None:
        path = self.pick_pdf("Select updated drawing PDF")
        if path is None:
            return
        try:
            validate_pdf_path(path, "Updated")
            doc = fitz.open(path)
            try:
                validate_document(doc, "Updated")
            finally:
                doc.close()
        except Exception as exc:
            QMessageBox.warning(self, "Invalid PDF", str(exc))
            return
        self.updated_pdf = path
        self.highlighted_pdf = None
        self.hover_changes = {}
        self.export_button.setEnabled(False)
        self.updated_button.setText(path.name)
        self.load_pdf(path)
        self.update_status()

    def pick_pdf(self, title: str) -> Path | None:
        filename, _ = QFileDialog.getOpenFileName(self, title, "", "PDF files (*.pdf)")
        return Path(filename) if filename else None

    def load_pdf(self, pdf_path: Path) -> None:
        self.loaded_pdf = pdf_path
        doc = fitz.open(pdf_path)
        try:
            validate_document(doc, "Loaded")
            self.page_count = min(doc.page_count, MAX_PAGES)
            self.current_page = min(self.current_page, max(0, self.page_count - 1))
        finally:
            doc.close()
        try:
            self.render_current_page()
        except Exception as exc:
            self.viewer.clear()
            self.status_label.setText("Could not render selected PDF.")
            QMessageBox.warning(self, "Render failed", str(exc))

    def render_current_page(self) -> None:
        if self.loaded_pdf is None or self.page_count == 0:
            self.viewer.clear()
            self.update_navigation()
            return
        doc = fitz.open(self.loaded_pdf)
        try:
            page = doc[self.current_page]
            page_rect = page.rect
            image = render_page_to_image(doc, self.current_page)
        finally:
            doc.close()
        qimage = QImage(
            image.tobytes("raw", "RGB"),
            image.width,
            image.height,
            image.width * 3,
            QImage.Format.Format_RGB888,
        ).copy()
        self.viewer.set_page_pixmap(QPixmap.fromImage(qimage))
        self.viewer.set_hover_changes(
            self.hover_changes.get(self.current_page, []),
            page_rect.width,
            page_rect.height,
        )
        self.update_navigation()

    def update_navigation(self) -> None:
        has_pages = self.page_count > 0
        self.previous_button.setEnabled(has_pages and self.current_page > 0)
        self.next_button.setEnabled(has_pages and self.current_page < self.page_count - 1)
        if has_pages:
            self.page_label.setText(f"Page {self.current_page + 1} / {self.page_count}")
        else:
            self.page_label.setText("Page - / -")

    def previous_page(self) -> None:
        if self.current_page > 0:
            self.current_page -= 1
            self.render_current_page()

    def next_page(self) -> None:
        if self.current_page < self.page_count - 1:
            self.current_page += 1
            self.render_current_page()

    def update_status(self) -> None:
        if self.old_pdf and self.updated_pdf:
            self.status_label.setText("Ready to compare semantic drawing revisions.")
        elif self.old_pdf:
            self.status_label.setText("Old PDF selected. Select the updated PDF.")
        elif self.updated_pdf:
            self.status_label.setText("Updated PDF selected. Select the old PDF.")

    def compare_pdfs(self) -> None:
        if not self.old_pdf or not self.updated_pdf:
            QMessageBox.warning(self, "Missing PDFs", "Select both the old PDF and updated PDF.")
            return

        settings = CompareSettings()
        self.set_controls_enabled(False)
        self.progress.setValue(0)
        self.status_label.setText("Extracting text and automatically adapting movement tolerance...")

        self.worker = CompareWorker(self.old_pdf, self.updated_pdf, settings)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.finished.connect(self.compare_finished)
        self.worker.failed.connect(self.compare_failed)
        self.worker.start()

    def compare_finished(self, output_path: str, change_count: int, summary: dict, hover_changes: object) -> None:
        self.set_controls_enabled(True)
        self.highlighted_pdf = Path(output_path)
        self.hover_changes = hover_changes if isinstance(hover_changes, dict) else {}
        self.export_button.setEnabled(True)
        self.load_pdf(self.highlighted_pdf)
        self.status_label.setText(f"Highlighted {change_count} changed text region(s). Hover a highlight to see old/new values.")

    def compare_failed(self, message: str) -> None:
        self.set_controls_enabled(True)
        self.progress.setValue(0)
        self.status_label.setText("Comparison failed.")
        QMessageBox.critical(self, "Comparison failed", message)

    def export_highlighted_pdf(self) -> None:
        if self.highlighted_pdf is None:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Export highlighted PDF",
            str(self.highlighted_pdf),
            "PDF files (*.pdf)",
        )
        if not filename:
            return
        destination = Path(filename)
        if destination.suffix.lower() != ".pdf":
            destination = destination.with_suffix(".pdf")
        try:
            if destination.exists() and destination.resolve() == self.highlighted_pdf.resolve():
                self.status_label.setText(f"Highlighted PDF already saved: {destination}")
                return
            shutil.copyfile(self.highlighted_pdf, destination)
            self.status_label.setText(f"Exported highlighted PDF: {destination}")
        except Exception as exc:
            QMessageBox.critical(self, "Export failed", str(exc))

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showMaximized()
            self.fullscreen_button.setText("Full Screen")
        else:
            self.showFullScreen()
            self.fullscreen_button.setText("Exit Full Screen")

    def set_controls_enabled(self, enabled: bool) -> None:
        self.old_button.setEnabled(enabled)
        self.updated_button.setEnabled(enabled)
        self.compare_button.setEnabled(enabled)
        self.export_button.setEnabled(enabled and self.highlighted_pdf is not None)
        self.fullscreen_button.setEnabled(enabled)


def main() -> int:
    app = QApplication(sys.argv)

    def show_unhandled_exception(exc_type, exc_value, _traceback) -> None:
        QMessageBox.critical(None, "Unexpected error", f"{exc_type.__name__}: {exc_value}")

    sys.excepthook = show_unhandled_exception
    window = MainWindow()
    window.showMaximized()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

