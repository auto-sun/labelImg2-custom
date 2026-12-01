"""Merge new MCP boxes without interpreting or regenerating retained geometry."""
from codecs import BOM_UTF8
from io import BytesIO

from lxml import etree

from .yolo_obb_io import _parse_record


def merge_yolo(original, new, fmt, replace_ids):
    bom = BOM_UTF8 if original.startswith(BOM_UTF8) else b''
    kept = []
    count = 0
    newline = b'\n'
    lines = original[len(bom):].splitlines(keepends=True)
    for i, line in enumerate(lines, 1):
        if i == 1:
            newline = b'\r\n' if line.endswith(b'\r\n') else b'\r' if line.endswith(b'\r') else b'\n'
        content = line.decode('utf-8').strip()
        if content and not content.startswith('#'):
            record_format, class_id, _ = _parse_record(content, 'Existing label', i)
            if record_format != fmt:
                raise ValueError('Existing label format differs from the project format')
            if class_id in replace_ids:
                continue
            count += 1
        kept.append(line)
    if new and kept and not kept[-1].endswith((b'\r', b'\n')):
        kept.append(newline)
    return bom + b''.join(kept) + new.replace(b'\n', newline), count


def merge_xml(original, new, replace_names):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, strip_cdata=False)
    tree = etree.parse(BytesIO(original), parser)
    root = tree.getroot()
    if tree.docinfo.doctype or root.tag != 'annotation':
        raise ValueError('Existing label is not a supported Pascal VOC XML document')
    count = 0
    changed = False
    for obj in root.findall('object'):
        if replace_names:
            names = obj.findall('name')
            if len(names) != 1 or len(names[0]) or names[0].text is None:
                raise ValueError('Existing XML object has an ambiguous class name')
            if names[0].text in replace_names:
                if obj.tail:
                    previous = obj.getprevious()
                    if previous is None:
                        root.text = (root.text or '') + obj.tail
                    else:
                        previous.tail = (previous.tail or '') + obj.tail
                root.remove(obj)
                changed = True
                continue
        count += 1
    if new:
        for obj in etree.fromstring(new, parser).findall('object'):
            root.append(obj)
            changed = True
    if not changed:
        return original, count
    return etree.tostring(tree, encoding='UTF-8', xml_declaration=True), count
