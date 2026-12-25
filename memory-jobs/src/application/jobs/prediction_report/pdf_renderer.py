"""Build prediction PDFs directly from the same domain data as the Markdown export."""

from __future__ import annotations

from functools import cache
from io import BytesIO
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

# ReportLab's registered TTFont objects must not be shared by concurrent builds.
_render_lock = Lock()


@cache
def _fonts() -> tuple[str, str]:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    directory = Path(__file__).with_name("fonts")
    regular, bold = "MiSans-Regular", "MiSans-Semibold"
    if all((directory / f"{name}.ttf").is_file() for name in (regular, bold)):
        for name in (regular, bold):
            pdfmetrics.registerFont(TTFont(name, str(directory / f"{name}.ttf")))
        return regular, bold
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    return "STSong-Light", "STSong-Light"


def render_pdf(title: str, paragraphs: list[tuple[str, str]], *, timeout: float) -> bytes:
    if not _render_lock.acquire(timeout=timeout):
        raise TimeoutError("PDF renderer busy")
    try:
        return _render(title, paragraphs)
    finally:
        _render_lock.release()


def _render(headline: str, paragraphs: list[tuple[str, str]]) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate

    regular, bold = _fonts()
    body = ParagraphStyle(
        "Body", fontName=regular, fontSize=11, leading=18, textColor="#1F2329",
        wordWrap="CJK", spaceAfter=6,
    )
    title = ParagraphStyle("Title", parent=body, fontName=bold, fontSize=19, leading=27)
    heading = ParagraphStyle(
        "Section", parent=body, fontName=bold, fontSize=14, leading=21,
        spaceBefore=10, keepWithNext=True, textColor="#155EEF",
    )
    statement = ParagraphStyle("Statement", parent=body, fontName=bold, fontSize=12)
    meta = ParagraphStyle("Meta", parent=body, fontSize=10, leading=16, textColor="#47505F")
    note = ParagraphStyle("Note", parent=meta, leftIndent=12, firstLineIndent=-12)
    output = BytesIO()
    doc = SimpleDocTemplate(
        output, pagesize=A4, title=headline,
        leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm, bottomMargin=18 * mm,
    )
    story = []

    def add(text: str, style: ParagraphStyle = body) -> None:
        if text.strip():
            # Treat model output and recalled text strictly as plain text.
            story.append(Paragraph("<br/>".join(escape(text).splitlines()), style))

    add(headline, title)
    story.append(HRFlowable(width="100%", thickness=1.5, color="#1F2329", spaceAfter=10))
    styles = {"body": body, "meta": meta, "heading": heading, "statement": statement, "note": note}
    for role, text in paragraphs:
        add(text, styles[role])

    doc.build(story)
    return output.getvalue()
