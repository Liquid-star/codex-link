"""Small public synthetic PDF fixture for the reader, not a user document."""


def write_pdf(path, pages=3, author=None):
    objects = []
    def add(value):
        objects.append(value.encode('ascii') if isinstance(value, str) else value)
        return len(objects)
    add('<< /Type /Catalog /Pages 2 0 R >>')
    add('')
    font = add('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')
    children = []
    for number in range(1, pages + 1):
        text = ('BT /F1 22 Tf 50 735 Td (Remote PDF preview - page %s) Tj ET\n' % number)
        text += 'BT /F1 11 Tf 50 704 Td (Synthetic document. No research content.) Tj ET\n'
        for line in range(24):
            y = 660 - line * 20
            text += 'BT /F1 10 Tf 50 %s Td (Left column: line %s, page %s.) Tj ET\n' % (y, line + 1, number)
            text += 'BT /F1 10 Tf 320 %s Td (Right column: line %s, page %s.) Tj ET\n' % (y, line + 1, number)
        content = text.encode('ascii')
        stream = add(('<< /Length %s >>\nstream\n' % len(content)).encode() + content + b'endstream')
        page = add('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 %s 0 R >> >> /Contents %s 0 R >>' % (font, stream))
        children.append('%s 0 R' % page)
    objects[1] = ('<< /Type /Pages /Count %s /Kids [%s] >>' % (pages, ' '.join(children))).encode()
    info = add('<< /Author (' + author + ') >>') if author else None
    output = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for number, value in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(('%s 0 obj\n' % number).encode() + value + b'\nendobj\n')
    xref = len(output)
    output.extend(('xref\n0 %s\n0000000000 65535 f \n' % len(offsets)).encode())
    for offset in offsets[1:]:
        output.extend(('%010d 00000 n \n' % offset).encode())
    extra = ' /Info %s 0 R' % info if info else ''
    output.extend(('trailer\n<< /Size %s /Root 1 0 R%s >>\nstartxref\n%s\n%%%%EOF\n' % (len(offsets), extra, xref)).encode())
    path.write_bytes(output)
    return path
