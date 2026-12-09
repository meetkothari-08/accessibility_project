"""Build a sample zip of synthetic PDFs to try the tool on: python tests/make_samples.py"""
import zipfile
from pathlib import Path

import pymupdf

OUT = Path(__file__).parent / "samples"


def page(doc, lines):
    p = doc.new_page()
    y = 72
    for text, size in lines:
        for chunk in text.split("\n"):
            p.insert_text((72, y), chunk, fontsize=size)
            y += size * 1.5
    return p


def thesis(path):
    doc = pymupdf.open()
    page(doc, [
        ("MACHINE LEARNING APPROACHES FOR", 16), ("PREDICTING CROP YIELD IN SEMI-ARID REGIONS", 16),
        ("", 11), ("A Thesis", 11), ("by", 11), ("Priya Raman", 11), ("", 11),
        ("Submitted to the Graduate and Professional School of", 11), ("Texas A&M University", 11),
        ("in partial fulfillment of the requirements for the degree of", 11), ("MASTER OF SCIENCE", 11), ("", 11),
        ("Chair of Committee, David L. Moreno", 11), ("Committee Members, Sarah Kim", 11),
        ("Head of Department, Alan Brooks", 11), ("", 11), ("May 2023", 11), ("", 11),
        ("Major Subject: Agricultural Engineering", 11), ("Copyright 2023 Priya Raman", 11)])
    page(doc, [("ABSTRACT", 12), ("", 11),
               ("Crop yield prediction in semi-arid regions is difficult because rainfall is highly\n"
                "variable. This thesis compares random forest, gradient boosting and recurrent neural\n"
                "network models trained on twenty years of satellite and weather data from West Texas.\n"
                "Gradient boosting gave the lowest error, reducing mean absolute error by 18 percent\n"
                "compared with the regression baseline currently used by extension agents.", 11),
               ("", 11), ("DEDICATION", 12), ("To my parents.", 11)])
    page(doc, [("TABLE OF CONTENTS", 12), ("1. Introduction ........ 1", 11)])
    doc.set_metadata({"title": "Microsoft Word - Raman_thesis_final.docx", "author": "pr123"})
    doc.save(path)


def article(path):
    doc = pymupdf.open()
    page(doc, [
        ("Journal of Urban Water Systems, Vol. 12, 2024. https://doi.org/10.1234/juws.2024.017", 8),
        ("", 10), ("Green Roofs and Stormwater Runoff:", 18), ("A Ten-Year Field Study in Houston", 18),
        ("", 10), ("Maria Gonzalez, Tom Becker and Li Wei", 11), ("Department of Civil Engineering, Rice University", 9),
        ("Received 3 January 2024; accepted 12 March 2024; published April 2, 2024", 9), ("", 10),
        ("Abstract", 12),
        ("We measured stormwater runoff from twelve green roofs and twelve conventional roofs over\n"
         "ten years. Green roofs retained on average 61 percent of rainfall, with retention falling\n"
         "during consecutive storm days. We provide design guidance for humid subtropical cities.", 10),
        ("Keywords: green roofs, stormwater, urban hydrology", 10)])
    page(doc, [("1. Introduction", 12), ("Urban flooding is increasing ...", 10)])
    page(doc, [("This article is distributed under the terms of the Creative Commons", 9),
               ("Attribution-NonCommercial 4.0 License https://creativecommons.org/licenses/by-nc/4.0/", 9)])
    doc.set_metadata({"title": "Green Roofs and Stormwater Runoff: A Ten-Year Field Study in Houston",
                      "author": "Maria Gonzalez; Tom Becker; Li Wei"})
    doc.save(path)


def scanned(path):
    """Image-only PDF: render a text page to an image and wrap it, so there is no text layer."""
    src = pymupdf.open()
    page(src, [("AN OLD SCANNED DISSERTATION", 18), ("by", 12), ("Robert Allen", 12), ("August 1987", 12)])
    pix = src[0].get_pixmap(dpi=100)
    doc = pymupdf.open()
    p = doc.new_page()
    p.insert_image(p.rect, pixmap=pix)
    doc.save(path)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    thesis(OUT / "Raman_thesis.pdf")
    article(OUT / "green_roofs.pdf")
    scanned(OUT / "old_scan.pdf")
    (OUT / "broken.pdf").write_bytes(b"this is not really a pdf")
    (OUT / "readme.txt").write_text("not a pdf")
    with zipfile.ZipFile(OUT / "sample_batch.zip", "w") as z:
        z.write(OUT / "Raman_thesis.pdf", "batch1/Raman_thesis.pdf")
        z.write(OUT / "green_roofs.pdf", "batch1/articles/green_roofs.pdf")
        z.write(OUT / "old_scan.pdf", "old_scan.pdf")
        z.write(OUT / "broken.pdf", "broken.pdf")
        z.write(OUT / "readme.txt", "readme.txt")
        z.writestr("__MACOSX/._Raman_thesis.pdf", b"junk")
    print("wrote", OUT / "sample_batch.zip")
