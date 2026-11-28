"""Text-only protocol for painting model-suggested boxes on a captured crop."""
from dataclasses import dataclass
import json


BOX_MARKER = '[[RENACLIP_BOXES]]'
BOX_REFERENCE_PREFIX = 'renaclip-box:'
COORDINATE_SCALE = 1000
MAX_BOXES = 100
MAX_JSON_LENGTH = 32_768
MAX_LABEL_LENGTH = 48


@dataclass(frozen=True)
class AnnotationBox:
    number: int
    coordinates: tuple[int, int, int, int]
    label: str = ''

    @property
    def reference(self):
        return f'{BOX_REFERENCE_PREFIX}{self.number}'


def annotation_prompt(question):
    return (
        'Screenshot annotation mode: answer the user question in natural language first, '
        'with Markdown if useful. Then put the exact marker below on its own line, followed '
        'by one JSON object and nothing else. Do not use a code fence or generate an image.\n'
        f'{BOX_MARKER}\n'
        '{"boxes":[{"id":1,"label":"cat on the left","bbox":[100,150,350,600]},'
        '{"id":2,"label":"cat on the right","bbox":[450,200,800,750]}]}\n'
        'The values above are examples only. Give each box a unique integer id (1–100) '
        'and optionally a short label in the language of the answer. In the answer, refer '
        f'to a box using a Markdown link such as [Box 1]({BOX_REFERENCE_PREFIX}1); translate '
        'the link text if needed, but keep the destination exactly as shown with the matching id. '
        'Each bbox is [left,top,right,bottom] in integer '
        f'coordinates normalized to 0–{COORDINATE_SCALE} relative to the attached screenshot crop, '
        'not the whole desktop. The top-left of the image is [0,0]; its bottom-right is '
        f'[{COORDINATE_SCALE},{COORDINATE_SCALE}]. Use tight boxes around the objects or regions '
        f'requested, one box per instance, up to {MAX_BOXES} boxes. Use {{"boxes":[]}} if none '
        'can be located or the question has no visual target. Do not invent coordinates. '
        'The application will draw the boxes locally.\n\nUser question:\n' + question
    )


def split_annotation_answer(source):
    """Separate prose from validated geometry. None means invalid/missing metadata."""
    answer, marker, payload = source.partition(BOX_MARKER)
    if not marker:
        # No trusted boundary: the provider might have returned raw JSON alone.
        return '', None
    answer = answer.strip()
    payload = payload.strip()
    # Some models wrap even explicitly requested JSON in a Markdown fence.
    if payload.startswith(('```json\n', '```\n')) and payload.endswith('\n```'):
        payload = payload[payload.index('\n') + 1:-4].strip()
    if len(payload) > MAX_JSON_LENGTH:
        return answer, None
    try:
        parsed = json.loads(payload)
    except (ValueError, RecursionError):
        return answer, None
    raw_boxes = parsed.get('boxes') if isinstance(parsed, dict) else None
    if not isinstance(raw_boxes, list) or len(raw_boxes) > MAX_BOXES:
        return answer, None

    boxes = []
    used_ids = set()
    seen_coords = set()
    for index, entry in enumerate(raw_boxes, 1):
        # Also accept the earlier bare arrays, numbered by their original order.
        if isinstance(entry, dict):
            number, box, label = entry.get('id'), entry.get('bbox'), entry.get('label')
        else:
            number, box, label = index, entry, None
        if type(number) is not int or not 1 <= number <= MAX_BOXES or number in used_ids:
            continue
        if not isinstance(box, list) or len(box) != 4:
            continue
        if any(type(value) is not int or not 0 <= value <= COORDINATE_SCALE for value in box):
            continue
        left, top, right, bottom = box
        coords = (left, top, right, bottom)
        if left < right and top < bottom and coords not in seen_coords:
            seen_coords.add(coords)
            used_ids.add(number)
            if isinstance(label, str):
                # Keep tags single-line and strip invisible control characters.
                label = ' '.join(''.join(c for c in label if c.isprintable() or c.isspace()).split())
                label = label[:MAX_LABEL_LENGTH]
            else:
                label = ''
            boxes.append(AnnotationBox(number, coords, label))
    if raw_boxes and not boxes:
        return answer, None
    return answer, tuple(boxes)
