"""Static write steps in SQL evidence, including dollar-quoted routine bodies."""
import re

from ..engine import normalize_table_identifier


_PART = r'(?:[A-Za-z_](?:\w|\$?\{\w+\}|\$)*|"[^"]+"|\x60[^\x60]+\x60)'
_NAME = rf'{_PART}(?:\s*\.\s*{_PART})*'
_WRITE = re.compile(
    rf'\b(?P<op>insert\s+(?:into|overwrite)(?:\s+table)?|merge\s+into|update|delete\s+from|'
    rf'create\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+)?(?:table|view))\s+'
    rf'(?:if\s+not\s+exists\s+)?(?P<target>{_NAME})', re.I)
_READ = re.compile(rf'\b(?:from|join|using)\s+(?P<name>{_NAME})', re.I)
_CTE = re.compile(rf'(?:\bwith\s+(?:recursive\s+)?|,\s*)({_PART})\s*(?:\([^()]*\)\s*)?as\s*\(', re.I)
_LITERAL = re.compile(r"--[^\n]*|/\*.*?(?:\*/|$)|'(?:''|\\.|[^'])*(?:'|$)", re.S)
_TAG = re.compile(r'\$(?:[A-Za-z_]\w*)?\$')
_ROUTINE = re.compile(r'\bcreate\s+(?:or\s+replace\s+)?(?:function|procedure)\b', re.I)
_BODY = re.compile(r'\b(?:as|is)\s+(\$(?:[A-Za-z_]\w*)?\$)', re.I)


def _blank(match):
    return re.sub(r'[^\n]', ' ', match.group())


def _mask_dollar_quotes(masked):
    pos = 0
    while tag := _TAG.search(masked, pos):
        end = masked.find(tag[0], tag.end())
        stop = len(masked) if end < 0 else end + len(tag[0])
        masked = masked[:tag.start()] + re.sub(r'[^\n]', ' ', masked[tag.start():stop]) + masked[stop:]
        pos = stop
    return masked


def statement_header(sql):
    """Mask SQL data and comments while preserving actual names and source coordinates."""
    return _mask_dollar_quotes(_LITERAL.sub(_blank, sql))


def outline_read_names(sql):
    """Collect physical FROM/JOIN names; CTE aliases only apply within their statement."""
    masked = _LITERAL.sub(_blank, sql)
    if not _ROUTINE.search(masked):
        masked = _mask_dollar_quotes(masked)
    for statement in masked.split(';'):
        ctes = {m[1].strip('"`').casefold() for m in _CTE.finditer(statement)}
        for match in _READ.finditer(statement):
            name = re.sub(r'\s*\.\s*', '.', match['name'])
            if name.strip('"`').casefold() not in ctes:
                yield name


def static_writes(sql):
    """Return ordered table writes with fragment-relative lines. Dynamic SQL is opaque."""
    masked = _LITERAL.sub(_blank, sql)
    header = _ROUTINE.search(masked)
    if not header:
        return _fragment_writes(sql, masked, 0, None)
    writes = []
    index = 0
    outside = 0
    while header:
        writes.extend(_fragment_writes(sql, masked[outside:header.start()], outside, None))
        body = _BODY.search(masked, header.end())
        following = _ROUTINE.search(masked, header.end())
        if not body or (following and following.start() < body.start()):
            # Some procedural dialects use an unquoted BEGIN/END body.
            stop = following.start() if following else len(masked)
            begin = re.search(r'\bbegin\b', masked[header.end():stop], re.I)
            if begin:
                index += 1
                offset = header.end() + begin.end()
                writes.extend(_fragment_writes(sql, masked[offset:stop], offset, index))
            outside = stop
            header = following
            continue
        end = masked.find(body[1], body.end())
        if end < 0:
            outside = len(masked)
            break
        index += 1
        writes.extend(_fragment_writes(sql, masked[body.end():end], body.end(), index))
        outside = end + len(body[1])
        header = _ROUTINE.search(masked, outside)
    writes.extend(_fragment_writes(sql, masked[outside:], outside, None))
    return writes


def _fragment_writes(sql, masked, start, routine_index):
    # Other dollar-quoted literals can contain SQL-looking data or dynamic commands.
    masked = _mask_dollar_quotes(masked)
    top_level = routine_index is None and not re.search(
        r'\b(?:begin|loop|while)\b|\bif\b(?!\s+(?:not\s+)?exists\b)', masked, re.I)
    result = []
    for statement in re.finditer(r'[^;]+', masked):
        part = statement.group()
        write = _WRITE.search(part)
        if not write:
            continue
        target = normalize_table_identifier(re.sub(r'\s*\.\s*', '.', write['target']))['canonical']
        if not target or target.lower() == 'set':
            continue
        op = write['op'].lower().split()
        kind = {'insert': 'INSERT_INTO', 'merge': 'MERGE_INTO', 'update': 'UPDATE', 'delete': 'DELETE'}.get(op[0])
        if op[:2] == ['insert', 'overwrite']:
            kind = 'INSERT_OVERWRITE'
        if kind is None:
            kind = 'CREATE_' + op[-1].upper()
        ctes = {m[1].strip('"\x60').casefold() for m in _CTE.finditer(part)}
        physical_reads = sorted({re.sub(r'\s*\.\s*', '.', m['name']) for m in _READ.finditer(part)
                                 if m['name'].strip('"\x60').casefold() not in ctes
                                 and m.start('name') != write.start('target')})
        reads = {normalize_table_identifier(name)['canonical'] for name in physical_reads}
        reads.discard(target)
        reads.discard(None)
        mutation = not kind.startswith('CREATE_') or bool(re.search(r'\bAS\s*\(*\s*(?:WITH|SELECT)\b', part, re.I))
        prefix_cte = re.search(r'\bwith\b', part[:write.start()], re.I)
        begin = start + statement.start() + (prefix_cte.start() if prefix_cte else write.start())
        finish = start + statement.end()
        if start + statement.end() < len(sql) and sql[start + statement.end()] == ';':
            finish = start + statement.end() + 1
        result.append({'op_type': kind, 'target': target, 'reads': sorted(reads),
                       'physical_target': re.sub(r'\s*\.\s*', '.', write['target']),
                       'physical_reads': physical_reads, 'cte_names': sorted(ctes),
                       'offsets': [begin, finish],
                       'mutation': mutation, 'routine_index': routine_index,
                       'full_overwrite': bool(top_level and kind == 'INSERT_OVERWRITE'
                           and not part[:write.start()].strip()
                           and re.match(r'\s*(?:select|with|values)\b', part[write.end():], re.I)),
                       'start_line': 1 + sql.count('\n', 0, start + statement.start() + write.start()),
                       'end_line': 1 + sql.count('\n', 0, start + statement.end()),
                       'char_count': len(part.strip())})
    return result
