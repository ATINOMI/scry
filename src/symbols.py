"""Offline DWARF expression plans."""
import math
import re

def attr(die, key, default=None):
    item = die.attributes.get("DW_AT_" + key)
    return default if item is None else item.value


def name(die):
    return attr(die, "name", b"").decode("utf8", "replace")


def target(die):
    if "DW_AT_type" not in die.attributes:
        raise ValueError("Missing DWARF type")
    return die.get_DIE_from_attribute("DW_AT_type")


def unwrap(die):
    for _ in range(32):
        if die.tag not in ("DW_TAG_typedef", "DW_TAG_const_type", "DW_TAG_volatile_type",
                           "DW_TAG_restrict_type", "DW_TAG_atomic_type"):
            return die
        die = target(die)
    raise ValueError("Excessive type indirection")


def dimensions(die):
    result = []
    for item in die.iter_children():
        if item.tag == "DW_TAG_subrange_type":
            if attr(item, "lower_bound", 0) != 0:
                raise ValueError("Only zero-based arrays supported")
            result.append(attr(item, "count", attr(item, "upper_bound", -1) + 1))
    return result


def size(die):
    die = unwrap(die)
    if die.tag == "DW_TAG_array_type":
        return size(target(die)) * math.prod(dimensions(die))
    if die.tag == "DW_TAG_pointer_type":
        return die.cu["address_size"]
    return attr(die, "byte_size", 0)


def _member_offset(value):
    if isinstance(value, int):
        return value
    if isinstance(value, (list, bytes, bytearray)) and len(value) >= 2 and value[0] == 0x23:
        # DWARF v2/v3 (e.g. Keil ARMCC) DW_OP_plus_uconst + ULEB128
        result = shift = 0
        for idx, b in enumerate(value[1:], 1):
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                return result if idx == len(value) - 1 else None
            shift += 7
    return None


def fields(die):
    for item in unwrap(die).iter_children():
        if item.tag != "DW_TAG_member" or attr(item, "external"):
            continue
        raw_offset = attr(item, "data_member_location", 0 if unwrap(die).tag == "DW_TAG_union_type" else None)
        offset = _member_offset(raw_offset)
        if offset is None or attr(item, "bit_size") is not None:
            yield name(item), None, target(item)
        else:
            yield name(item), offset, target(item)


def member(die, key):
    for label, offset, kind in fields(die):
        if label == key and offset is not None:
            return offset, kind
    raise ValueError("Missing or unsupported field " + key)


def describe(die):
    raw = unwrap(die)
    info = dict(type=name(die) or name(raw) or raw.tag[7:], kind=raw.tag[7:], bytes=size(raw))
    if raw.tag == "DW_TAG_array_type":
        info.update(shape=dimensions(raw), element=describe(target(raw)))
    elif raw.tag == "DW_TAG_pointer_type":
        info["points_to"] = (name(target(raw)) or target(raw).tag[7:]) if attr(raw, "type") else "void"
    elif raw.tag == "DW_TAG_enumeration_type":
        info["enum"] = {name(x): attr(x, "const_value") for x in raw.iter_children()
                        if x.tag == "DW_TAG_enumerator"}
    return info


class Firmware:
    def __init__(self, stream):
        from elftools.elf.elffile import ELFFile
        self.elf = ELFFile(stream)
        if not self.elf.has_dwarf_info(strict=True):
            raise ValueError("Missing .debug_info. Use an unstripped ELF built with -g")
        self.dwarf = self.elf.get_dwarf_info(follow_links=False)
        self.symbols = self.elf.get_section_by_name(".symtab")
        self.variables = {}

    def index(self):
        self.variables.clear()
        for cu in self.dwarf.iter_CUs():
            for die in cu.iter_DIEs():
                if die.tag == "DW_TAG_variable" and not attr(die, "declaration"):
                    if die.get_parent().tag in ("DW_TAG_compile_unit", "DW_TAG_namespace"):
                        # Do not inherit declaration status from a specification.
                        chain = []
                        for _ in range(32):
                            chain.append(die)
                            ref = next((k for k in ("DW_AT_specification", "DW_AT_abstract_origin")
                                        if k in die.attributes), None)
                            if not ref:
                                break
                            die = die.get_DIE_from_attribute(ref)
                        label = next((name(d) for d in chain if name(d)), "")
                        typed = next((d for d in chain if "DW_AT_type" in d.attributes), None)
                        linkage = next((attr(d, "linkage_name") for d in chain
                                        if attr(d, "linkage_name")), label.encode())
                        if label and typed is not None:
                            self.variables.setdefault(label, []).append((typed, linkage.decode()))

    def root(self, label):
        matches = self.variables.get(label, [])
        if not matches:
            raise ValueError("Missing global definition: " + label)
        if len(matches) != 1:
            raise ValueError(f"Ambiguous global: {label} ({len(matches)} definitions)")
        var, symbol = matches[0]
        entries = self.symbols.get_symbol_by_name(symbol) if self.symbols else None
        entries = [e for e in entries or () if e["st_shndx"] != "SHN_UNDEF"]
        if len(entries) != 1:
            raise ValueError("Missing or ambiguous symbol: " + symbol)
        return entries[0]["st_value"], target(var)

    def plan(self, expression):
        match = re.fullmatch(r"([*&]?)([A-Za-z_]\w*)((?:(?:\.|->)[A-Za-z_]\w*|\[\d+\])*)",
                             expression, re.ASCII)
        if not match:
            raise ValueError("Expected [*&]global followed by .field, ->field or [index]")
        prefix, label, suffix = match.groups()
        base, die = self.root(label)
        # The first segment is absolute. Each later segment follows a live pointer read.
        steps = [base]
        pending = []

        def dereference(kind):
            ptr = unwrap(kind)
            if ptr.tag != "DW_TAG_pointer_type" or size(ptr) != 4:
                raise ValueError("Expected a 32-bit pointer")
            steps.append(0)
            return target(ptr)

        for op, key, index in re.findall(r"(\.|->)(\w+)|\[(\d+)\]", suffix):
            if key:
                if pending:
                    raise ValueError("Incomplete array index")
                if op == "->":
                    die = dereference(die)
                offset, die = member(die, key)
                steps[-1] += offset
            else:
                if not pending:
                    array = unwrap(die)
                    if array.tag != "DW_TAG_array_type":
                        raise ValueError("Index requires array")
                    pending = dimensions(array)
                    die = target(array)
                if not pending or int(index) >= pending.pop(0):
                    raise ValueError("Array index out of bounds")
                steps[-1] += int(index) * size(die) * math.prod(pending)
        if pending:
            raise ValueError("Specify all array indices or inspect the array itself")
        if prefix == "*":
            die = dereference(die)
        return base, steps, die

    def inspect(self, expression):
        if expression.startswith(("*", "&")) or "->" in expression:
            raise ValueError("Use global.field[index], without pointer dereferences")
        base, steps, die = self.plan(expression)
        pos = steps[0]
        return dict(expression=expression, address=hex(pos), offset=pos-base, **describe(die),
                    fields=[dict(name=k, offset=o, **describe(t)) for k, o, t in fields(die)])

    def locate(self, address):
        pc = address & ~1
        result = {"address": hex(pc)}
        if self.symbols:
            for sym in self.symbols.iter_symbols():
                start = sym["st_value"] & ~1
                if sym["st_info"]["type"] == "STT_FUNC" and start <= pc < start + sym["st_size"]:
                    result.update(function=sym.name, offset=pc-start)
                    break
        for cu in self.dwarf.iter_CUs():
            table = self.dwarf.line_program_for_CU(cu)
            if not table:
                continue
            last = None
            for entry in table.get_entries():
                state = entry.state
                if state is None:
                    continue
                if last and last.address <= pc < state.address:
                    idx = last.file - int(table["version"] < 5)
                    if 0 <= idx < len(table["file_entry"]):
                        result.update(file=table["file_entry"][idx].name.decode("utf8", "replace"),
                                      line=last.line)
                    return result
                last = None if state.end_sequence else state
        return result

def scalar_kind(raw, width):
    encoding = attr(raw, "encoding")
    if raw.tag == "DW_TAG_enumeration_type" and encoding is None:
        if attr(raw, "type"):
            encoding = attr(unwrap(target(raw)), "encoding")
        if encoding is None:
            encoding = 5 if any(v < 0 for v in describe(raw)["enum"].values()) else 7
    kind = {2: "bool", 4: "float", 5: "signed", 6: "signed",
            7: "unsigned", 8: "unsigned"}.get(encoding)
    if not kind or width not in ((4, 8) if kind == "float" else (1, 2, 4, 8)):
        raise ValueError("Unsupported scalar encoding or width")
    return kind


def live_plan(fw, expression):
    if fw.elf["e_type"] == "ET_REL":
        raise ValueError("Relocatable ELF has no runtime addresses")
    _, steps, die = fw.plan(expression)
    raw = unwrap(die)
    width = size(raw)
    if expression.startswith("&"):
        kind, width = "address", 0
    elif raw.tag == "DW_TAG_pointer_type" and width == 4:
        kind = "pointer"
    elif raw.tag in ("DW_TAG_base_type", "DW_TAG_enumeration_type"):
        kind = scalar_kind(raw, width)
    else:
        raise ValueError("Expected scalar leaf or &address")
    if any(not 0 <= step <= 0xffffffff for step in steps):
        raise ValueError("Address outside 32-bit target")
    return kind, width, tuple(steps)
