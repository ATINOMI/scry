from dataclasses import dataclass
from symbols import unwrap, dimensions, fields, target


@dataclass(frozen=True)
class Node:
    path: str
    depth: int = 0
    die: object = None
    shape: tuple = ()
    start: int = 0
    stop: int = 0
    disabled: bool = False

    @property
    def label(self):
        if self.stop:
            return f"[{self.start}..{self.stop - 1}]"
        return self.path.rsplit(".", 1)[-1] + (" (unsupported)" if self.disabled else "")


def search(names, query):
    q = query.casefold()
    if not q:
        return list(names)

    def rank(label):
        s = label.casefold()
        if s.startswith(q):
            return 0
        if q in s:
            return 1
        chars = iter(s)
        return 2 if all(c in chars for c in q) else 3

    scores = [(rank(n), n) for n in names]
    return [n for score, n in sorted(scores) if score < 3]


def children(fw, node):
    if node.disabled:
        raise ValueError("Unsupported field")
    raw = unwrap(node.die or fw.root(node.path)[1])
    depth = node.depth + 1
    shape = node.shape
    if not shape and raw.tag == "DW_TAG_array_type":
        shape = tuple(dimensions(raw))
        raw = target(raw)
    if shape:
        end = node.stop or shape[0]
        step = 1
        while end - node.start > 32 * step:
            step *= 32
        if step > 1:
            return [Node(node.path, depth, raw, shape, i, min(i + step, end))
                    for i in range(node.start, end, step)]
        return [Node(f"{node.path}[{i}]", depth, raw, shape[1:])
                for i in range(node.start, end)]
    return [Node(node.path + "." + key, depth, die, disabled=off is None or not key)
            for key, off, die in fields(raw)]
