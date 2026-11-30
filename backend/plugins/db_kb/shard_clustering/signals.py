"""Deterministic, inspectable signals on the existing S/D/T/P projection contract.

No fitted labels, model calls, baseline memberships, or execution budgets enter
these signals. Sparse lexical vectors are proxies, not semantic ground truth.
"""
from collections import Counter, defaultdict
from itertools import combinations
from math import log, sqrt
import re


STOP = set("select from where create table insert into as on and or join left right inner outer null cast case when then else end partition by group order distinct varchar string int decimal date timestamp id name sql scripts docs backup archive materials sources files root".split())
GENERIC_PATH = re.compile(r"^(?:交接.*|.*交接材料.*|历史|归档|原始脚本|待上线|已上线.*|\{period\}|\d+)$", re.I)


def tokens(text):
    result = Counter()
    for part in re.findall(r"[a-zA-Z][a-zA-Z0-9]*|[\u4e00-\u9fff]+", text.casefold()):
        if part in STOP or len(part) < 2:
            continue
        if '\u4e00' <= part[0] <= '\u9fff':
            result.update(part[i:i + 2] for i in range(len(part) - 1))
        else:
            result[part] += 1
    return result


def lexical_vectors(texts, *, max_terms=192):
    """Sublinear TF-IDF, unit length, bounded sparse terms; stable tie breaking."""
    counts = {key: tokens(value) for key, value in sorted(texts.items())}
    df = Counter(t for count in counts.values() for t in count)
    vectors = {}
    for key, count in counts.items():
        weights = {t: (1 + log(n)) * (1 + log((1 + len(counts)) / (1 + df[t]))) for t, n in count.items()}
        chosen = sorted(weights, key=lambda t: (-weights[t], t))[:max_terms]
        norm = sqrt(sum(weights[t] ** 2 for t in chosen)) or 1
        vectors[key] = {t: weights[t] / norm for t in chosen}
    return vectors


def cosine(a, b):
    if len(a) > len(b):
        a, b = b, a
    return min(1.0, sum(v * b.get(k, 0) for k, v in a.items()))


def path_vector(text):
    """Preserve ancestor identity; suppress generic containers and date suffixes."""
    weights = {}
    for path in text.splitlines():
        parts = re.sub(r"\d{6,}", "{period}", path.replace('\\', '/').casefold()).split('/')
        meaningful = [p for p in parts[:-1] if p and p not in STOP and not GENERIC_PATH.fullmatch(p)]
        for i in range(len(meaningful)):
            weights['/'.join(meaningful[:i + 1])] = 1.0
        # Filename semantics have lower weight than an actual business ancestor.
        for term in tokens(parts[-1]):
            weights['file:' + term] = 0.25
    norm = sqrt(sum(v * v for v in weights.values())) or 1
    return {k: v / norm for k, v in weights.items()}


def build_signals(projection, parameters):
    targets = sorted(projection['target_node_ids'])
    target_set = set(targets)
    profiles = {(p['channel'], p['object_id']): p['text'] for p in projection['business_profiles']}
    lex = lexical_vectors({key: value for key, value in profiles.items() if key[0] in {'D', 'T'}},
                          max_terms=parameters['max_terms'])
    paths = {oid: path_vector(value) for (channel, oid), value in profiles.items() if channel == 'P'}
    reads, writes, mentions = defaultdict(set), defaultdict(set), defaultdict(set)
    lineage, path_contexts = set(), set()
    for row in projection['rows']:
        value, oid = row['value'], row['object_id']
        if not isinstance(value, dict):
            continue
        relation, others = value.get('relation'), value.get('object_ids', [])
        if row['channel'] == 'S':
            if relation == 'reads':
                reads[oid].update(others)
            elif relation == 'writes':
                writes[oid].update(others)
            elif relation == 'lineage':
                lineage.update((oid, other) for other in others)
            elif relation == 'processing_path_context':
                path_contexts.add(tuple(sorted(set(others))))
        elif row['channel'] == 'T' and relation == 'explicit_mention':
            mentions[oid].update(others)
    family_targets = {f: (writes[f] | reads[f]) & target_set for f in sorted(set(reads) | set(writes))}
    family_affinity = defaultdict(float)
    upstreams = defaultdict(set)
    for f, members in family_targets.items():
        # Broad write-only families (e.g. DDL registries) are weak grouping evidence.
        strength = min(1.0, 4 / max(1, len(members) - 1))
        if not reads[f] and len(members) > 1:
            strength *= 0.2
        for a, b in combinations(sorted(members), 2):
            family_affinity[a, b] = max(family_affinity[a, b], strength)
        for member in writes[f] & target_set:
            upstreams[member].update(reads[f] - {member})
    for a, b in lineage:
        if b in target_set:
            upstreams[b].add(a)
    frequency = Counter(u for values in upstreams.values() for u in values)
    doc_links, explicit = {}, {}
    documents = sorted(o['object_id'] for o in projection['objects'] if o['kind'] == 'document')
    for doc in documents:
        hard = set(mentions[doc]) & target_set
        for mentioned in mentions[doc]:
            hard.update(family_targets.get(mentioned, ()))
            # A document naming an upstream also informs its direct consumers.
            hard.update(b for a, b in lineage if a == mentioned and b in target_set)
        scores = {}
        for t in targets:
            content = cosine(lex.get(('T', doc), {}), lex.get(('D', t), {}))
            path = cosine(paths.get(doc, {}), paths.get(t, {}))
            score = max(content, 0.6 * path)
            if t in hard:
                scores[t] = 1.0
            elif score >= parameters['document_floor']:
                scores[t] = score
        doc_links[doc] = scores
        explicit[doc] = hard
    text_affinity = defaultdict(float)
    for doc, links in doc_links.items():
        # Generic wide documents cannot become strong bridges between all tables.
        attenuation = min(1.0, 4 / max(1, len(links) - 1))
        for a, b in combinations(sorted(links), 2):
            text_affinity[a, b] = max(text_affinity[a, b], links[a] * links[b] * attenuation)
    path_affinity = defaultdict(float)
    for context in sorted(path_contexts):
        for pair in combinations(sorted(set(context) & target_set), 2):
            path_affinity[pair] = max(path_affinity[pair], min(0.35, 1 / max(1, len(context) - 1)))
    pairs = {}
    for a, b in combinations(targets, 2):
        common, union = upstreams[a] & upstreams[b], upstreams[a] | upstreams[b]
        upstream = (sum(1 / frequency[u] for u in common) / sum(1 / frequency[u] for u in union)) if union else 0
        structure = max(float((a, b) in lineage or (b, a) in lineage), family_affinity[a, b], 0.65 * upstream,
                        path_affinity[a, b])
        pairs[a, b] = {'S': structure,
                       'D': cosine(lex.get(('D', a), {}), lex.get(('D', b), {})),
                       'T': text_affinity[a, b],
                       'P': cosine(paths.get(a, {}), paths.get(b, {}))}
    return {'targets': targets, 'pairs': pairs, 'family_targets': family_targets,
            'document_links': doc_links, 'explicit_mentions': explicit,
            'lineage': sorted(lineage), 'channels': projection['channels'],
            'table_ids': sorted(o['object_id'] for o in projection['objects'] if o['kind'] == 'table'),
            'path_contexts': sorted(path_contexts)}
