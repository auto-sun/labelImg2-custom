"""Merge new MCP boxes without interpreting or regenerating retained geometry."""
import re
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


def _check_patch_ids(targets, count):
    if count > 2000 or any(box_id > count for box_id in targets):
        raise ValueError('box_id is outside the offered annotations')


def _check_patch_count(count):
    if count > 2000:
        raise ValueError('Patched labels may contain at most 2000 boxes')


def patch_yolo(original, new, fmt, classes, allowed, targets, additions):
    """Patch record positions (excluding comments); preserve unaffected lines byte for byte."""
    bom = BOM_UTF8 if original.startswith(BOM_UTF8) else b''
    new_records = new.splitlines()
    kept = []
    count = modified = deleted = 0
    newline = b'\n'
    for number, line in enumerate(original[len(bom):].splitlines(keepends=True), 1):
        if number == 1:
            newline = b'\r\n' if line.endswith(b'\r\n') else b'\r' if line.endswith(b'\r') else b'\n'
        raw = line.decode('utf-8')
        text = raw.strip()
        if not text or text.startswith('#'):
            kept.append(line)
            continue
        record = _parse_record(text, 'Existing label', number)
        record_format, class_id, _ = record
        if record_format != fmt:
            raise ValueError('Existing label format differs from the project format')
        count += 1
        operation = targets.get(count)
        if operation is not None:
            if not 0 <= class_id < len(classes) or classes[class_id] not in allowed:
                raise ValueError('Cannot edit a box outside the task class list')
            action, value = operation
            if action == 'delete':
                deleted += 1
                continue
            first = re.search(r'\S+', raw)
            if action == 'class' and class_id != value:
                line = (raw[:first.start()] + str(value) + raw[first.end():]).encode('utf-8')
                modified += 1
            elif action == 'box':
                rendered = new_records[value].decode('utf-8')
                if record != _parse_record(rendered, 'Updated label', count):
                    line = (raw[:first.start()] + rendered + raw[len(raw.rstrip()):]).encode('utf-8')
                    modified += 1
        kept.append(line)

    _check_patch_ids(targets, count)
    count += len(additions) - deleted
    _check_patch_count(count)
    if additions:
        if kept and not kept[-1].endswith((b'\r', b'\n')):
            kept.append(newline)
        kept.extend(new_records[index] + newline for index in additions)
    return bom + b''.join(kept), count, (modified, len(additions), deleted)


def _patch_xml_object(obj, replacement):
    old_geometry = [field for field in obj if field.tag in ('bndbox', 'robndbox')]
    if len(old_geometry) != 1:
        raise ValueError('Existing XML object has ambiguous box geometry')
    old = old_geometry[0]
    new = next(field for field in replacement if field.tag in ('bndbox', 'robndbox'))
    if old.tag != new.tag:
        new.tail = old.tail
        obj.replace(old, new)
        return True
    changed = False
    for field in new:
        matching = old.findall(field.tag)
        if len(matching) != 1 or len(matching[0]) or matching[0].text is None:
            raise ValueError('Existing XML object has ambiguous box coordinates')
        # Formatting-only differences in the same coordinate are not edits.
        if float(matching[0].text) != float(field.text):
            matching[0].text = field.text
            changed = True
    return changed


def patch_xml(original, new, classes, allowed, targets, additions):
    """Replace only the named box fields, retaining VOC document/object metadata."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, strip_cdata=False)
    tree = etree.parse(BytesIO(original), parser)
    root = tree.getroot()
    if tree.docinfo.doctype or root.tag != 'annotation':
        raise ValueError('Existing label is not a supported Pascal VOC XML document')
    objects = root.findall('object')
    _check_patch_ids(targets, len(objects))
    replacements = etree.fromstring(new, parser).findall('object') if new else []
    modified = deleted = 0
    for box_id, (action, value) in targets.items():
        obj = objects[box_id - 1]
        names = obj.findall('name')
        if len(names) != 1 or len(names[0]) or names[0].text is None:
            raise ValueError('Existing XML object has an ambiguous class name')
        name = names[0]
        if name.text not in allowed:
            raise ValueError('Cannot edit a box outside the task class list')
        if action == 'delete':
            if obj.tail:
                previous = obj.getprevious()
                if previous is None:
                    root.text = (root.text or '') + obj.tail
                else:
                    previous.tail = (previous.tail or '') + obj.tail
            root.remove(obj)
            deleted += 1
            continue
        updated_name = classes[value] if action == 'class' else replacements[value].findtext('name')
        changed = name.text != updated_name
        if changed:
            name.text = updated_name
        if action == 'box':
            changed = _patch_xml_object(obj, replacements[value]) or changed
        modified += int(changed)
    for index in additions:
        root.append(replacements[index])
    count = len(objects) - deleted + len(additions)
    _check_patch_count(count)
    stats = (modified, len(additions), deleted)
    return (etree.tostring(tree, encoding='UTF-8', xml_declaration=True) if any(stats) else original,
            count, stats)
