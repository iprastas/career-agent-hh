# -*- coding: utf-8 -*-
"""
Markdown -> PDF (отчёты и инструкции): python-markdown -> HTML с вёрсткой -> печать в PDF
через Microsoft Edge (headless). Кириллица, таблицы, код и картинки (относительные пути
от .md) отображаются корректно.

  .venv\\Scripts\\python tools\\md_to_pdf.py docs\\report_finetune.md [out.pdf]

Зависимости: pip install markdown; Microsoft Edge (есть в Windows 10/11).
"""
import os
import subprocess
import sys
import tempfile

CSS = """
@page { size: A4; margin: 16mm 15mm 16mm 15mm; }
body { font-family: "Segoe UI", Arial, sans-serif; font-size: 10.5pt; line-height: 1.45;
       color: #1f2328; }
h1 { font-size: 20pt; margin: 0 0 6pt; border-bottom: 2px solid #2f6feb; padding-bottom: 4pt; }
h2 { font-size: 14.5pt; margin: 16pt 0 6pt; color: #1a4fb0; page-break-after: avoid; }
h3 { font-size: 12pt; margin: 12pt 0 4pt; page-break-after: avoid; }
p, li { margin: 3pt 0; }
code { font-family: Consolas, "Courier New", monospace; font-size: 9.5pt;
       background: #f0f2f5; padding: 1px 4px; border-radius: 3px; }
pre { background: #f6f8fa; border: 1px solid #d8dee4; border-radius: 5px; padding: 8px 10px;
      page-break-inside: avoid; white-space: pre-wrap; }
pre code { background: none; padding: 0; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0; font-size: 9.5pt;
        page-break-inside: avoid; }
th, td { border: 1px solid #c9d1d9; padding: 4px 6px; vertical-align: top; text-align: left; }
th { background: #eef2f7; }
blockquote { border-left: 3px solid #2f6feb; margin: 6pt 0; padding: 2pt 10pt; color: #444;
             background: #f5f8ff; }
hr { border: none; border-top: 1px solid #d8dee4; margin: 12pt 0; }
img { max-width: 100%; }
strong { color: #000; }
"""


def edge_path():
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if os.path.exists(p):
            return p
    sys.exit("Не найден Microsoft Edge")


def convert(md_path, pdf_path=None):
    import markdown
    md_path = os.path.abspath(md_path)
    pdf_path = os.path.abspath(pdf_path or os.path.splitext(md_path)[0] + ".pdf")
    text = open(md_path, encoding="utf-8").read()
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    base = "file:///" + os.path.dirname(md_path).replace("\\", "/") + "/"
    html = ("<!doctype html><html lang='ru'><head><meta charset='utf-8'><base href='%s'>"
            "<style>%s</style></head><body>%s</body></html>" % (base, CSS, body))
    fd, tmp = tempfile.mkstemp(suffix=".html")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(html)
    try:
        subprocess.run([edge_path(), "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                        "--allow-file-access-from-files", "--print-to-pdf=" + pdf_path,
                        "file:///" + tmp.replace("\\", "/")],
                       check=True, capture_output=True, timeout=120)
    finally:
        os.remove(tmp)
    if not os.path.exists(pdf_path):
        sys.exit("PDF не создан")
    return pdf_path


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(convert(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
