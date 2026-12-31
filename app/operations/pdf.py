"""Minimal PDF writer for documents the API sends (carrier invoices): Letter pages, Helvetica text, rules and filled
boxes. A port of the client's `src/lib/pdf.ts`; content streams are uncompressed and no external library is used."""

PAGE_W, PAGE_H = 612, 792
# Standard AFM advance widths for Helvetica / Helvetica-Bold, characters 32-126 (1/1000 em).
W_REG = [278,278,355,556,556,889,667,191,333,333,389,584,278,333,278,278,556,556,556,556,556,556,556,556,556,556,278,278,584,584,584,556,1015,667,667,722,722,667,611,778,722,278,500,667,556,833,722,778,667,778,722,667,611,722,667,944,667,667,611,278,278,278,469,556,333,556,556,500,556,556,278,556,556,222,222,500,222,833,556,556,556,556,333,500,278,556,500,722,500,500,500,334,260,334,584]
W_BOLD = [278,333,474,556,556,889,722,238,333,333,389,584,278,333,278,278,556,556,556,556,556,556,556,556,556,556,333,333,584,584,584,611,975,722,722,722,722,667,611,778,722,278,556,722,611,833,722,778,667,778,722,667,611,722,667,944,667,667,611,333,278,333,584,556,333,556,611,556,611,556,333,611,611,278,278,556,278,889,611,611,611,611,389,556,333,611,556,778,556,556,500,389,280,389,584]
STAND_INS = {'→': '->', '−': '-', '–': '-', '—': '-', '“': '"', '”': '"', '‘': "'", '’': "'", '·': '\xb7'}


def pdf_text(s: str) -> str:
    """WinAnsi-safe text: characters outside Latin-1 get ASCII stand-ins."""
    s = ''.join(STAND_INS.get(ch, ch) for ch in s)
    return ''.join(ch if ' ' <= ch <= '\xff' else '?' for ch in s)


def text_width(s: str, size: float, bold: bool = False) -> float:
    table = W_BOLD if bold else W_REG
    return sum(table[ord(ch) - 32] if 32 <= ord(ch) <= 126 else 556 for ch in pdf_text(s)) * size / 1000


def wrap(s: str, max_width: float, size: float, bold: bool = False) -> list[str]:
    lines, line = [], ''
    for word in s.split():
        candidate = f'{line} {word}' if line else word
        if text_width(candidate, size, bold) <= max_width or not line: line = candidate
        else: lines.append(line); line = word
    if line: lines.append(line)
    return lines


def _n(v: float) -> str:
    return f'{round(v, 2):g}'


def _escape(s: str) -> str:
    return pdf_text(s).replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')


class PdfDocument:
    def __init__(self, width=PAGE_W, height=PAGE_H):
        self.width, self.height, self.pages = width, height, [[]]

    def new_page(self): self.pages.append([])

    def text(self, x, y, s, size=10, bold=False, color='0 0 0'):
        """Text with its baseline at `y` from the top of the page."""
        self.pages[-1].append(f'BT /{"F2" if bold else "F1"} {_n(size)} Tf {color} rg {_n(x)} {_n(self.height - y)} Td ({_escape(s)}) Tj ET')

    def text_right(self, right, y, s, size=10, bold=False, color='0 0 0'):
        self.text(right - text_width(s, size, bold), y, s, size, bold, color)

    def rule(self, x1, y, x2, gray=0.85, width=0.5):
        self.pages[-1].append(f'{_n(gray)} G {_n(width)} w {_n(x1)} {_n(self.height - y)} m {_n(x2)} {_n(self.height - y)} l S')

    def box(self, x, y, w, h, gray=0):
        self.pages[-1].append(f'{_n(gray)} g {_n(x)} {_n(self.height - y - h)} {_n(w)} {_n(h)} re f')

    def build(self) -> bytes:
        objects: list[str] = []
        def add(body):
            objects.append(body); return len(objects)
        font1 = add('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>')
        font2 = add('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>')
        pages_id = len(objects) + 1 + len(self.pages) * 2
        page_ids = []
        for ops in self.pages:
            stream = '\n'.join(ops)
            content = add(f'<< /Length {len(stream.encode("latin-1"))} >>\nstream\n{stream}\nendstream')
            page_ids.append(add(f'<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {_n(self.width)} {_n(self.height)}] '
                f'/Resources << /Font << /F1 {font1} 0 R /F2 {font2} 0 R >> >> /Contents {content} 0 R >>'))
        add(f'<< /Type /Pages /Kids [{" ".join(f"{i} 0 R" for i in page_ids)}] /Count {len(page_ids)} >>')
        catalog = add(f'<< /Type /Catalog /Pages {pages_id} 0 R >>')
        out = bytearray('%PDF-1.4\n%\xe2\xe3\xcf\xd3\n'.encode('latin-1'))
        offsets = []
        for index, body in enumerate(objects, 1):
            offsets.append(len(out))
            out += f'{index} 0 obj\n{body}\nendobj\n'.encode('latin-1')
        xref = f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n' + ''.join(f'{o:010d} 00000 n \n' for o in offsets)
        out += (xref + f'trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{len(out)}\n%%EOF\n').encode('latin-1')
        return bytes(out)
