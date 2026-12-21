"""All samples are synthetic and generated within pytest temporary directories."""

from pathlib import Path

import pymupdf as fitz
import pytest

from src.models import Settings


@pytest.fixture
def settings():
    return Settings.load(Path(__file__).parents[1] / "config/settings.json")


def add_plan(doc, title="LEVEL 09 FLOOR PLAN", rotate=0):
    page = doc.new_page(width=500, height=700)
    page.draw_rect((25, 25, 475, 675))
    page.draw_line((350, 100), (350, 400))
    for i, label in enumerate([title, "LIVING ROOM", "KITCHEN", "0010", "=1+1"]):
        page.insert_text((50, 50 + i * 60), label, fontsize=12)
    page.insert_text((370, 400), "VERTICAL", rotate=90)
    page.set_rotation(rotate)
    return page


def add_scan(doc):
    page = doc.new_page(width=500, height=700)
    image = fitz.Pixmap(fitz.csRGB, (0, 0, 50, 70), False)
    image.clear_with(180)
    page.insert_image(page.rect, pixmap=image)
    return page
