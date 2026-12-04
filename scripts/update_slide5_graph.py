import json
import shutil
from pathlib import Path

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE, MSO_CONNECTOR
from pptx.enum.text import PP_ALIGN
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "OILTRACE_SIH2026.pptx"
OUTPUT = ROOT / "docs" / "OILTRACE_SIH2026.pptx"
ARTIFACT = Path(r"C:\Users\jeeva\OneDrive\Documents\OILTRACE_SIH2026_Submission_Corrected.pptx")


def text_box(slide, x, y, w, h, text, size=10, bold=False, color=RGBColor(31, 41, 55), align=PP_ALIGN.LEFT):
    shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    frame = shape.text_frame
    frame.clear()
    frame.word_wrap = True
    paragraph = frame.paragraphs[0]
    paragraph.alignment = align
    run = paragraph.add_run()
    run.text = text
    run.font.name = "Times New Roman"
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color
    return shape


def main():
    data = json.loads((ROOT / "evaluation" / "benchmark_positive_results.json").read_text(encoding="utf-8"))
    results = data["results"]
    times = [float(row["total_api"]) for row in results]
    assert len(times) == 3
    assert all(row["http_status"] == 200 for row in results)
    assert all(row["detections_count"] == 6 and row["spills_created"] == 6 for row in results)

    prs = Presentation(str(SOURCE))
    slide = prs.slides[4]

    # Remove any previous slide-5 table or stale content boxes.
    for shape in list(slide.shapes):
        if shape.has_table or shape.name in {"TextBox 17418", "TextBox 17420"}:
            slide.shapes._spTree.remove(shape._element)

    navy = RGBColor(35, 63, 145)
    blue = RGBColor(18, 118, 187)
    gray = RGBColor(100, 116, 139)
    light = RGBColor(226, 232, 240)

    text_box(slide, 0.65, 1.25, 7.0, 0.3, "MEASURED POSITIVE-BENCHMARK RUNTIME", 11, True, navy)
    text_box(slide, 0.65, 1.58, 7.0, 0.25, "Total API time per run, seconds | CPU inference | 3 fixture runs", 9, False, gray)

    chart_x, chart_y, chart_w, chart_h = 1.15, 2.05, 6.15, 3.45
    max_value = 25.0
    # Editable axes and gridlines.
    for tick in (0, 5, 10, 15, 20, 25):
        y = chart_y + chart_h - chart_h * tick / max_value
        line = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(chart_x), Inches(y), Inches(chart_x + chart_w), Inches(y))
        line.line.color.rgb = light
        line.line.width = Pt(0.75)
        text_box(slide, 0.72, y - 0.08, 0.35, 0.18, str(tick), 8, False, gray, PP_ALIGN.RIGHT)
    axis = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(chart_x), Inches(chart_y), Inches(chart_x), Inches(chart_y + chart_h))
    axis.line.color.rgb = gray
    base = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(chart_x), Inches(chart_y + chart_h), Inches(chart_x + chart_w), Inches(chart_y + chart_h))
    base.line.color.rgb = gray

    bar_w = 1.15
    gap = 0.82
    for index, value in enumerate(times):
        height = chart_h * value / max_value
        x = chart_x + 0.8 + index * (bar_w + gap)
        y = chart_y + chart_h - height
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(bar_w), Inches(height))
        bar.fill.solid()
        bar.fill.fore_color.rgb = blue
        bar.line.color.rgb = blue
        text_box(slide, x, y - 0.28, bar_w, 0.2, f"{value:.2f}s", 10, True, navy, PP_ALIGN.CENTER)
        text_box(slide, x, chart_y + chart_h + 0.08, bar_w, 0.2, f"Run {index + 1}", 9, False, gray, PP_ALIGN.CENTER)

    text_box(slide, 0.65, 5.72, 7.0, 0.35, "Evidence: 3/3 runs returned HTTP 200; each produced 6 detections and 6 spills.", 9, True, navy)
    text_box(slide, 8.0, 1.35, 4.55, 0.3, "WHAT THIS PROVES", 11, True, navy)
    text_box(slide, 8.0, 1.78, 4.55, 1.05, "The saved positive benchmark measured a complete scene-to-API response in 23.06–23.52 seconds across three runs.", 11, False, RGBColor(31, 41, 55))
    text_box(slide, 8.0, 3.0, 4.55, 0.3, "WHAT IT DOES NOT PROVE", 11, True, navy)
    text_box(slide, 8.0, 3.42, 4.55, 1.1, "This is a fixture benchmark, not a real Sentinel-1 scene + AIS validation. Real-scene top-3 hit rate remains TODO(real scene + AIS).", 11, False, RGBColor(31, 41, 55))
    text_box(slide, 8.0, 4.95, 4.55, 0.45, "Source: evaluation/benchmark_positive_results.json", 8, False, gray)

    prs.save(str(OUTPUT))
    if ARTIFACT.exists():
        shutil.copy2(OUTPUT, ARTIFACT)
    print(f"updated slide 5 from {len(times)} measured benchmark runs")


if __name__ == "__main__":
    main()

