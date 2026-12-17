"""Supply exact source text even if Codex's shell cannot read its working copy."""

from itertools import chain
import json
from pathlib import Path
import re

from .project import DRAWINGS

# Leave room for annotations, the preview, and the structured response.
MAX_INLINE_BYTES = 48 * 1024
TOKENS = re.compile(r'"(?:[^"\\]++|\\.)*"|[()]', re.DOTALL)
NUMBER = r"(-?\d+(?:\.\d+)?)"
POSITION = re.compile(rf"\((?:at|position|start|end|xy)\s+{NUMBER}\s+{NUMBER}\b")
NET = re.compile(r'\(net\s+(\d+|"[^"]*")')
UUID = re.compile(r'\(uuid\s+"?([^"\s)]+)')
REFERENCE = re.compile(r'\(property\s+"Reference"\s+"([^"]+)"')


def forms(text):
    """Slice direct children, preserving whitespace, escapes and CRLF for edits."""
    depth = 0
    for token in TOKENS.finditer(text):
        pos = token.start()
        if text[pos] == "(":
            if depth == 1:
                start = pos
            depth += 1
        elif text[pos] == ")":
            depth -= 1
            if depth == 1:
                yield text[start : pos + 1]


def center(target):
    strokes = target.get("strokes_mm", {}).get(target.get("page"), [])
    points = [p for stroke in strokes for p in stroke]
    if not points:
        points = target.get("region_mm")
    if not points:
        points = []
        for item in target.get("selection_first_200", []):
            if box := item.get("bounds"):
                points.extend((box[:2], box[2:]))
    if points:
        return tuple((min(axis) + max(axis)) / 2 for axis in zip(*points))


def distance(fragment, point):
    if not point:
        return 0
    coords = POSITION.finditer(fragment)
    first = next(coords, None)
    if not first:
        return float("inf")
    x, y = map(float, first.groups())
    if fragment.startswith(("(segment", "(gr_line", "(wire")) and (
        end := next(coords, None)
    ):
        u, v = map(float, end.groups())
        dx, dy = u - x, v - y
        length = dx * dx + dy * dy
        if length:
            ratio = min(1, max(0, ((point[0] - x) * dx + (point[1] - y) * dy) / length))
            x, y = x + ratio * dx, y + ratio * dy
    return (x - point[0]) ** 2 + (y - point[1]) ** 2


def encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def excerpts(text, request, result):
    point = center(request)
    previous = request.get("reply_to", {}).get("target", {})
    if not point and previous.get("page") == request.get("page"):
        point = center(previous)
    selected = {item.get("uid") for item in request.get("selection_first_200", [])}
    refs = set(request.get("selected", []))
    nets = {}
    ranked = []
    for raw in forms(text):
        kind = raw[1:40].split(maxsplit=1)[0].rstrip(")")
        if kind == "net":
            if match := NET.match(raw):
                nets[match[1]] = raw
            continue
        if kind in ("lib_symbols", "embedded_files", "group", "image"):
            continue
        # Keep a single polygon fill or a large footprint from consuming the budget.
        part = raw[:4096]
        if kind in ("version", "layers"):
            priority = 0
        elif ((uid := UUID.search(part)) and uid[1] in selected) or (
            (ref := REFERENCE.search(part)) and ref[1] in refs
        ):
            priority = 4
        elif '"Edge.Cuts"' in part and kind.startswith("gr_"):
            priority = 2
        elif kind == "via":
            net = NET.search(part)
            name = nets.get(net[1], net[1]) if net else ""
            priority = 1 if "GND" in name.upper() else 3
        elif POSITION.search(part):
            priority = 5
        else:
            continue
        ranked.append((priority, distance(part, point), part))

    # Reserve distinct slots for board outline, ground connections and all nearby
    # geometry. Additional detail is then ordered purely by distance.
    ranked.sort(key=lambda entry: entry[:2])
    first = []
    rest = []
    counts = {}
    for priority, dist, part in ranked:
        counts[priority] = counts.get(priority, 0) + 1
        if priority < 5 and counts[priority] <= (2 if priority == 4 else 6):
            first.append(part)
        else:
            rest.append((dist, part))
    result["fragments"] = []
    remaining = MAX_INLINE_BYTES - encoded_size(result)
    wanted = {'"GND"'}
    if name := request.get("highlighted_net"):
        wanted.add(f'"{name}"')
    definitions = []
    for key, net in list(nets.items()):
        if any(name in net for name in wanted):
            definitions.append(nets.pop(key))
    rest.sort(key=lambda entry: entry[0])
    attempts = 0
    for part in chain(definitions, first, (part for _, part in rest)):
        if remaining < 80:
            break
        # A short, verified prefix lets Codex insert a new top-level object.
        if (
            "insert_before" not in result
            and attempts < 8
            and part.startswith(
                ("(via", "(segment", "(footprint", "(gr_", "(symbol ", "(symbol\n")
            )
        ):
            attempts += 1
            anchor = part[:160]
            if len(part) > len(anchor) and "\n" in anchor:
                anchor = anchor.rsplit("\n", 1)[0].rstrip("\r")
            cost = encoded_size({"insert_before": anchor})
            if cost <= remaining and text.count(anchor) == 1:
                result["insert_before"] = anchor
                remaining -= cost
        related = []
        if match := NET.search(part):
            if raw := nets.pop(match[1], None):
                related.append(raw)
        for value in [*related, part]:
            size = encoded_size(value) + 2
            if size <= remaining:
                result["fragments"].append(value)
                remaining -= size
    return result


def design_context(project, request):
    drawings = {
        str(path): data
        for path, data in project.files.items()
        if path.suffix in DRAWINGS
    }
    if sum(map(len, drawings.values())) <= MAX_INLINE_BYTES:
        full = {"text": {name: data.decode() for name, data in drawings.items()}}
        if encoded_size(full) <= MAX_INLINE_BYTES:
            return full
    board = project.main(".kicad_pcb")
    sheet = project.main(".kicad_sch")
    target = (
        board
        if board and (not sheet or request.get("page", "基板") == "基板")
        else sheet
    )
    file = Path(request.get("source_file", ""))
    if target == sheet and file.suffix == ".kicad_sch" and file in project.files:
        target = file
    elif target == sheet:
        for item in request.get("selection_first_200", []):
            if uid := item.get("uid"):
                target = next(
                    (
                        p
                        for p, data in project.files.items()
                        if p.suffix == ".kicad_sch" and uid.encode() in data
                    ),
                    target,
                )
                break
    text = project.files[target].decode()
    result = {"drawings": list(drawings)}
    if encoded_size(result) > 2048:
        result = {}
    if len(text) <= MAX_INLINE_BYTES:
        full = {**result, "text": {str(target): text}}
        if encoded_size(full) <= MAX_INLINE_BYTES:
            return full
    return excerpts(text, request, {**result, "file": str(target)})
