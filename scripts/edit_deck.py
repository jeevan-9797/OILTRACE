from pathlib import Path
from pptx import Presentation
from pptx.util import Pt, Inches
from pptx.dml.color import RGBColor

SOURCE = Path(r"C:\Users\jeeva\OneDrive\Documents\OILTRACE_SIH2026_Submission_Corrected.pptx")
OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "OILTRACE_SIH2026.pptx"


def set_text(shape, text, size=10, font="Times New Roman"):
    shape.text = text
    for paragraph in shape.text_frame.paragraphs:
        paragraph.space_after = Pt(2)
        for run in paragraph.runs:
            run.font.name = font
            run.font.size = Pt(size)
            run.font.color.rgb = RGBColor(0, 0, 0)


def find(slide, name):
    return next(shape for shape in slide.shapes if shape.name == name)


def main():
    prs = Presentation(str(SOURCE))
    title_font = "Times New Roman"
    # Cover: preserve the official cover and add only the requested metadata.
    cover = find(prs.slides[0], "TextBox 9")
    set_text(cover, "• Problem Statement ID – SIH26143\n• Problem Statement Title – AI-Powered Oil Spill Detection, Drift Prediction & Vessel Attribution\n• Theme – Disaster Management\n• PS Category – Software\n• Team ID – 137138\n• Team Name – Innovators\n\nProject – OILTRACE: satellite slick → drift hindcast → ranked vessel dossier\nTeam size / members / college: TODO(team details)", 11)

    s2 = prs.slides[1]
    set_text(find(s2, "Rounded Rectangle 15370"), "OILTRACE turns a satellite slick into a drift hindcast, ranked vessel candidates, and a structured evidence dossier.", 11)
    set_text(find(s2, "TextBox 15371"), "PROBLEM\nA slick sighted from space does not identify the polluter; the ship nearest at sighting is usually wrong after hours of drift.\n\nUSER\nIndian Coast Guard / Mercantile Marine Department pollution-response cells.\n\nDELTA\nHindcast to release point and time, then rank vessels with a visible score breakdown.", 10)
    set_text(find(s2, "TextBox 15372"), "EVIDENCE AND WEIGHTS\nWeights are expert priors (25/25/20/20/10); top-1 rank stability under ±5% perturbation: 10/10 fixture runs unchanged (VESSEL ALPHA).\n\nDossier is structured to MARPOL Annex I evidence fields; legal review pending.\n\nDataset: DARTIS Sentinel-1 SAR imagery. Full dataset-name expansion: TODO(dataset README/page).", 10)

    s3 = prs.slides[2]
    # Replace emoji/missing glyphs in workflow labels with plain editable labels.
    for name, text in {
        "Rounded Rectangle 15373": "01\nSAR INPUT",
        "Rounded Rectangle 15375": "02\nSPILL\nDETECTION",
        "Rounded Rectangle 15377": "03\nDRIFT\nCONTEXT",
        "Rounded Rectangle 15379": "04\nVESSEL\nEVIDENCE",
        "Rounded Rectangle 15381": "05\nEXPLAINABLE\nDOSSIER",
    }.items():
        set_text(find(s3, name), text, 10)
    set_text(find(s3, "TextBox 15382"), "OILTRACE workflow: detect, locate, contextualise, review and document.", 10)
    set_text(find(s3, "TextBox 37"), "SYSTEM ARCHITECTURE & DATA PIPELINE", 10)
    set_text(find(s3, "TextBox 51"), "Sentinel-1 SAR", 10)
    find(s3, "TextBox 51").left = Inches(0.08)
    set_text(find(s3, "TextBox 53"), "Wind/current source", 10)
    set_text(find(s3, "TextBox 54"), "TODO(source used by code)", 10)
    set_text(find(s3, "TextBox 61"), "5-FACTOR VESSEL ATTRIBUTION WEIGHTS", 10)
    for name, text in {
        "TextBox 73": "Spatial",
        "TextBox 75": "Trajectory",
        "TextBox 77": "Temporal",
        "TextBox 79": "Environment",
        "TextBox 81": "Behaviour",
        "TextBox 74": "25%",
        "TextBox 76": "25%",
        "TextBox 78": "20%",
        "TextBox 80": "20%",
        "TextBox 82": "10%",
    }.items():
        # duplicate shape names exist on this slide; update the first matching text shape.
        target = next(shape for shape in s3.shapes if shape.name == name and hasattr(shape, "text_frame"))
        set_text(target, text, 10)
    for name, top in {
        "TextBox 74": 2.05,
        "TextBox 76": 2.36,
        "TextBox 78": 2.67,
        "TextBox 80": 2.99,
        "TextBox 82": 3.30,
    }.items():
        target = next(shape for shape in s3.shapes if shape.name == name and hasattr(shape, "text_frame"))
        target.top = Inches(top)
    set_text(find(s3, "TextBox 41"), "S = 0.25Sp + 0.25Str + 0.20St + 0.20Se + 0.10Sb", 10)
    set_text(find(s3, "TextBox 42"), "YOLOv8-seg mAP@50 = TODO(run scripts/eval_segmentation.py)", 10)

    s4 = prs.slides[3]
    set_text(find(s4, "TextBox 17418"), "FEASIBILITY & PROTOTYPE READINESS\n• Built: working prototype (links, slide 6).\n• Fixture test: 3 synthetic vessels, source ranked #1.\n• Next: real Sentinel-1 scene + AIS, top-3 hit rate = TODO(real scene + AIS).\n• Stack: React, FastAPI, Ultralytics YOLO, PyTorch, Supabase PostgreSQL/PostGIS.", 10)
    set_text(find(s4, "TextBox 17419"), "", 10)
    table = s4.shapes.add_table(5, 3, find(s4, "TextBox 17419").left, find(s4, "TextBox 17419").top, find(s4, "TextBox 17419").width, find(s4, "TextBox 17419").height).table
    for row, values in enumerate([
        ("Risk", "Trigger", "Mitigation"),
        ("SAR revisit gaps", "No recent pass", "Multi-pass feeds; optional commercial SAR"),
        ("AIS gap / dark vessel", "Gap overlaps release window", "Cap score; label unattributable; list track-gap vessels"),
        ("Look-alike scene", "Low wind or ambiguous texture", "Wind-speed gate; flag for human review"),
        ("CPU latency", "Slow inference", "ONNX Runtime CPU path; asynchronous queue"),
    ]):
        for col, value in enumerate(values):
            cell = table.cell(row, col)
            cell.text = value
            for paragraph in cell.text_frame.paragraphs:
                for run in paragraph.runs:
                    run.font.name = title_font
                    run.font.size = Pt(10)
                    run.font.color.rgb = RGBColor(0, 0, 0)

    s5 = prs.slides[4]
    for shape in list(s5.shapes):
        if shape.has_table:
            s5.shapes._spTree.remove(shape._element)
    set_text(find(s5, "TextBox 17418"), "OPERATIONAL IMPACT\n• 3-week figure: working assumption, to be confirmed with Coast Guard/MMD.\n• Scene-to-dossier runtime: TODO(measured real-pipeline runtime).\n• Drift output supports earlier containment planning; no measured warning lead time is claimed.\n• AIS evidence in the current prototype uses synthetic AIS fixtures until a real scene + AIS pair is validated.", 10)
    set_text(find(s5, "TextBox 17420"), "Assumptions and unmeasured results remain TODO until real-scene validation.", 10)

    s6 = prs.slides[5]
    for shape in list(s6.shapes):
        if shape.has_table:
            s6.shapes._spTree.remove(shape._element)
    rounded = [shape for shape in s6.shapes if shape.name == "Rounded Rectangle 7"]
    left, right = rounded[0], rounded[-1]
    set_text(left, "PAPER → WHAT WE REUSED\nLongépé et al. (2015) | Full title: TODO(verify DOI 10.1016/j.marpolbul.2015.08.006) | Reused: TODO\nLuo et al. (2024) | Full title: TODO(verify DOI 10.1016/j.marpolbul.2024.116808) | Reused: TODO\nNaz et al. (2021) | Full title: TODO(verify DOI 10.1016/j.marpolbul.2020.111921) | Reused: TODO", 10)
    set_text(right, "DATA SOURCES\nCopernicus Sentinel-1\nWind/current: TODO(source used by code)\nAIS: synthetic fixtures; real source TODO(real AIS source)\nMARPOL Annex I\nPROJECT RESOURCES\nDemo Video: Click Here\nPrototype: https://oil-trace-two.vercel.app/\nGitHub: https://github.com/jeevan-9797/OILTRACE.git\nModel stack: YOLOv8 + PyTorch", 10)

    # Slides 2–6 use one title family, preserving the template's title sizing where possible.
    for slide in list(prs.slides)[1:]:
        for shape in slide.shapes:
            if shape.name == "Title 1":
                for paragraph in shape.text_frame.paragraphs:
                    for run in paragraph.runs:
                        run.font.name = title_font

    for slide in prs.slides:
        for shape in slide.shapes:
            if not hasattr(shape, "text_frame"):
                continue
            for paragraph in shape.text_frame.paragraphs:
                for run in paragraph.runs:
                    if run.font.size is None or run.font.size.pt < 10:
                        run.font.size = Pt(10)
                    run.font.color.rgb = RGBColor(0, 0, 0)

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(OUTPUT))
    print(OUTPUT)


if __name__ == "__main__":
    main()
