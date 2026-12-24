"""DOCX -> HTML/Markdown. The only place that calls mammoth."""
from __future__ import annotations

from typing import Any, BinaryIO


def convert_docx(fileobj: BinaryIO, output_format: str) -> Any:
    """Convert without following links out of the document.

    A .docx can declare an image as an external link; mammoth before 1.11
    opened it (file:///proc/self/environ, internal URLs) and embedded the bytes
    in the output (CVE-2025-11849). ``external_file_access`` is passed
    explicitly so an older mammoth fails here instead of reading the file."""
    import mammoth
    convert = mammoth.convert_to_html if output_format == "html" else mammoth.convert_to_markdown
    return convert(fileobj, external_file_access=False)
