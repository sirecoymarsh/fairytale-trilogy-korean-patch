"""Merge the publisher's GSC changes onto the existing Korean engine layout."""
from collections import Counter
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
import json
import struct
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'encore-symphony' / 'collection'))
from collection_core import FMT, parse_commands, parse_gsc

# Both sound instructions consume one more integer than the original tool assumed.
FORMATS = {**FMT, 0x3e: ('ii', 'SOUND_LOAD'), 0x3f: ('iiii', 'SOUND_PLAY')}
STRING_ARGS = {14: (1, 7, 8, 9, 10, 11), 15: (1,), 32: (0,),
               81: (4, 5), 82: (4,), 121: (1,)}
PC_ARGS = {3: (0,), 4: (0,), 5: (0,), 14: (2, 3, 4, 5, 6), 200: (0,)}


def jump(target):
    return struct.pack('<Hi', 5, target)


def pack_gsc(base, command, strings, trailing):
    offsets, data = [], bytearray()
    for s in strings:
        if b'\0' in s:
            raise ValueError('Embedded NUL in scenario string')
        offsets.append(len(data))
        data.extend(s + b'\0')
    indexes = struct.pack('<' + 'I' * len(offsets), *offsets)
    h = list(base.header)
    h[0] += len(command) + len(indexes) + len(data) - sum(h[2:5])
    h[2:5] = len(command), len(indexes), len(data)
    result = struct.pack('<' + 'I' * len(h), *h) + command + indexes + data + trailing
    verify = parse_gsc(result)
    assert verify.strings == tuple(strings) and verify.command == command and verify.trailing == trailing
    return result


@lru_cache(maxsize=1)
def editorial():
    return json.loads(Path(__file__).with_name('korean_changes.json').read_text(encoding='utf8'))


def strings_for(name, retail, official, korean):
    """Keep existing Korean slot numbers, including slots saved by earlier releases."""
    assert len(retail.strings) == len(korean.strings)
    out = list(korean.strings)
    mapping = {}
    rules = editorial().get(name, {})
    applied = set()
    for tag, a, b, c, d in SequenceMatcher(None, retail.strings, official.strings, autojunk=False).get_opcodes():
        for n in range(c, d):
            ix = a + n - c if n - c < b - a else len(out)
            mapping[n] = ix
            if tag == 'equal':
                continue
            rule = rules.get(str(n))
            if rule is None:
                if ix == len(out):
                    raise ValueError(f'{name}:{n} needs Korean text')
                continue
            if 'text' in rule:
                value = rule['text']
            else:
                value = out[ix].decode('cp949')
                if rule.get('wrap'):
                    value = '『' + value.rstrip('.') + '』'
                for before, after in rule.get('replace', []):
                    if value.count(before) != 1:
                        raise ValueError(f'{name}:{n} replacement anchor')
                    value = value.replace(before, after)
            encoded = value.encode('cp949')
            if ix == len(out):
                out.append(encoded)
            else:
                out[ix] = encoded
            applied.add(str(n))
    assert applied == set(rules), (name, applied.symmetric_difference(rules))
    return mapping, out


def signature(cmd):
    if cmd.opcode == 15:
        return cmd.opcode, cmd.args[:2]
    if cmd.opcode in (12, 13):
        return cmd.opcode, cmd.args[:1]
    return cmd.opcode, ()


def merge(name, retail_bytes, official_bytes, korean_bytes):
    retail, official, korean = (parse_gsc(b) for b in (retail_bytes, official_bytes, korean_bytes))
    slots, text = strings_for(name, retail, official, korean)
    if retail.command == official.command and retail.trailing == official.trailing and all(a == b for a, b in slots.items()):
        return pack_gsc(korean, korean.command, text, korean.trailing), {'islands': 0}

    old = parse_commands(retail.command, FORMATS)
    new = parse_commands(official.command, FORMATS)
    old_for_new, insertions, deletions = {}, [], []
    match = SequenceMatcher(None, list(map(signature, old)), list(map(signature, new)), autojunk=False)
    for tag, a, b, c, d in match.get_opcodes():
        if tag in ('equal', 'replace'):
            assert b - a == d - c and all(len(x.raw) == len(y.raw) for x, y in zip(old[a:b], new[c:d])), (name, tag, a, c)
            old_for_new.update(zip(range(c, d), range(a, b)))
        elif tag == 'delete':
            deletions.append((a, b, d))
        else:
            insertions.append((a, c, d))

    buf = bytearray(korean.command)
    address = {new[i].offset: old[j].offset for i, j in old_for_new.items()}
    address[len(official.command)] = len(retail.command)
    islands, relocated = [], set()
    for anchor, first, after in insertions:
        j = after
        span = 0
        while span < 6:
            assert old_for_new[j] == anchor + j - after and j not in relocated, (name, j)
            span += len(new[j].raw)
            j += 1
        start = len(buf)
        for n in range(first, j):
            assert n not in relocated
            relocated.add(n)
            address[new[n].offset] = len(buf)
            buf.extend(bytes(len(new[n].raw)))
        return_at = len(buf)
        buf.extend(bytes(6))
        islands.append((anchor, first, j, span, start, return_at))

    def encoded(cmd):
        args = list(cmd.args)
        for pos in PC_ARGS.get(cmd.opcode, ()):
            value = args[pos]
            if value < 0 or (cmd.opcode == 14 and not value):
                continue
            args[pos] = address[value]
        for pos in STRING_ARGS.get(cmd.opcode, ()):
            value = args[pos]
            if value in slots:
                args[pos] = slots[value]
        return struct.pack('<H' + cmd.fmt, cmd.opcode, *args)

    changes = Counter()
    for i, cmd in enumerate(new):
        dst = address[cmd.offset]
        data = encoded(cmd)
        if i in old_for_new:
            previous = old[old_for_new[i]]
            live = korean.command[previous.offset:previous.offset + len(previous.raw)]
            if live != previous.raw:
                # Existing title, menu and progress tracking code predates this overlay.
                assert data == previous.raw and i not in relocated, (name, previous.offset, 'overlapping Korean change')
                data = live
                changes['preserved_local_instructions'] += 1
            elif data != previous.raw:
                changes['changed_instructions'] += 1
        buf[dst:dst + len(data)] = data

    for anchor, first, end, span, start, return_at in islands:
        at = old[anchor].offset
        assert korean.command[at:at + span] == retail.command[at:at + span]
        buf[at:at + span] = jump(start) + bytes(span - 6)
        buf[return_at:return_at + 6] = jump(address[new[end].offset])
    for a, b, next_new in deletions:
        target = address[new[next_new].offset]
        assert len(old[a].raw) >= 6, (name, old[a].offset)
        for cmd in old[a:b]:
            assert korean.command[cmd.offset:cmd.offset + len(cmd.raw)] == cmd.raw
            if len(cmd.raw) >= 6:
                # Also redirect old saves which resume on a now-obsolete choice.
                buf[cmd.offset:cmd.offset+len(cmd.raw)] = jump(target) + bytes(len(cmd.raw)-6)

    tail = bytearray(official.trailing)
    if tail != retail.trailing:
        # The title label table stores script PCs at unaligned offsets.
        assert name == '0001' and len(tail) == len(retail.trailing)
        for p in (26, 30, 34):
            off = struct.unpack_from('<I', tail, p)[0]
            struct.pack_into('<I', tail, p, address[off])
        assert bytes(tail) == retail.trailing, (name, tail.hex(), retail.trailing.hex())
    assert retail.trailing == korean.trailing
    # Verify each official instruction, including its mapped branch/choice operands.
    for i, cmd in enumerate(new):
        dst = address[cmd.offset]
        expected = encoded(cmd)
        if i in old_for_new:
            v = old[old_for_new[i]]
            native = korean.command[v.offset:v.offset + len(v.raw)]
            if native != v.raw:
                expected = native
        assert buf[dst:dst+len(expected)] == expected, (name, cmd.offset, dst)
    for anchor, first, end, span, start, return_at in islands:
        assert buf[old[anchor].offset:old[anchor].offset+6] == jump(address[new[first].offset])
        assert buf[return_at:return_at+6] == jump(address[new[end].offset])
    # Prove ordinary fall-through (the only edges not encoded as operands).
    bridges = {old[a].offset: start for a, _, _, _, start, _ in islands}
    bridges.update({ret: address[new[end].offset] for _, _, end, _, _, ret in islands})
    for a,b,n in deletions:
        bridges.update({v.offset:address[new[n].offset] for v in old[a:b] if len(v.raw)>=6})
    def final_pc(pc):
        seen = set()
        while pc in bridges:
            assert pc not in seen
            seen.add(pc)
            pc = bridges[pc]
        return pc
    for cmd, following in zip(new,new[1:]):
        pc = address[cmd.offset] + len(cmd.raw)
        assert final_pc(pc) == final_pc(address[following.offset]), (name, cmd.offset, pc, following.offset)
    result = pack_gsc(korean, bytes(buf), text, bytes(tail))
    return result, {**changes, 'islands': len(islands), 'removed_instructions': sum(b-a for a,b,_ in deletions)}
