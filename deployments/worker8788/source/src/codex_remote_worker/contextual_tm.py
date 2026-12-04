"""Contextual TM reference identities, routing and binding of final decisions."""
from collections import Counter
import hashlib
import json
import math
import re
import unicodedata
from datetime import date


CONTEXTUAL_TM = 'contextual-v2'
TM_ID_FIELDS = ('id', 'tm_id', 'tm_target_id', 'resource_id', 'source_file', 'source_text',
                'target_text', 'source_surface', 'context', 'source_language', 'target_language', 'match_rate')
UNIT_PATTERN = r'(\d+(?:\.\d+)?)\s*(kV|mV|V|mA|kA|A|MHz|kHz|Hz|kW|mW|W|MPa|kPa|Pa|ms|mm|cm|kg)(?![A-Za-z])'


def tm_candidate_id(ref):
    identity = {k: ref[k] for k in TM_ID_FIELDS if ref.get(k) is not None}
    if isinstance(identity.get('match_rate'), float) and identity['match_rate'].is_integer():
        identity['match_rate'] = int(identity['match_rate'])
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return 'tm_' + hashlib.sha256(raw.encode()).hexdigest()[:24]


def contextual_candidates(record):
    candidates = {}
    for ref in record['tm_list']:
        if ref.get('enabled') is False:
            continue
        rate = ref.get('match_rate')
        if rate is not None and (type(rate) not in (int, float) or not math.isfinite(rate) or not 0 <= rate <= 100):
            raise ValueError('INVALID_TM_RATE: TM 匹配率必须在 0～100 之间。')
        key = tm_candidate_id(ref)
        previous = candidates.get(key)
        if previous and any(previous.get(k) != ref.get(k) for k in TM_ID_FIELDS):
            raise ValueError('TM_ID_CONFLICT: 不同候选产生了相同的编号。')
        candidates[key] = {**ref, 'candidate_id': key}
    return sorted(candidates.values(), key=lambda r: (-(r['match_rate'] if r.get('match_rate') is not None else -1),
                                                       r['candidate_id']))


def same_reference_languages(record, ref):
    # The existing en→zh contract treats zh and zh-CN as the same target.
    def normalized(value):
        return 'zh-cn' if str(value).lower() in ('zh', 'zh-cn') else str(value).lower()
    return all(not ref.get(k) or normalized(ref[k]) == normalized(record[k])
               for k in ('source_language', 'target_language'))


CJK = r'[\u3400-\u9fff\uf900-\ufaff]'
MIXED_SPACING = re.compile(rf'(?<={CJK}) +(?=[A-Za-z0-9])|(?<=[A-Za-z0-9]) +(?={CJK})')


def term_text(value):
    return MIXED_SPACING.sub('', ' '.join(value.split()))


def target_term_count(expected, target):
    patterns = []
    for word in sorted(re.split(r'\s+/\s+', expected.strip()), key=len, reverse=True):
        word = term_text(word)
        if word:
            left = r'(?<![A-Za-z0-9])' if re.match(r'[A-Za-z0-9]', word) else ''
            right = r'(?![A-Za-z0-9])' if re.search(r'[A-Za-z0-9]$', word) else ''
            patterns.append(left + re.escape(word) + right)
    return len(re.findall('|'.join(patterns), term_text(target))) if patterns else 0


QUOTED_TEXT = re.compile(r'"([^"\n]+)"|“([^”\n]+)”|「([^」\n]+)」')


def aligned_quoted_text(source, target):
    originals = [m.group(m.lastindex) for m in QUOTED_TEXT.finditer(source)]
    if not originals:
        return []
    phrases = []
    for label in QUOTED_TEXT.finditer(target):
        reference = re.match(r'\s*[（(]([^()（）\n]+)[)）]', target[label.end():])
        if reference:
            for phrase in originals:
                if term_text(reference[1]).casefold() == term_text(phrase).casefold():
                    phrases.append((phrase, label.group(label.lastindex)))
                    break
    return phrases


def term_mentions(text, effective):
    """Prefer a binding for the whole phrase at the same source position."""
    covered = []
    for term in sorted(effective, key=lambda t: len(t.get('source_surface') or t['source_text']), reverse=True):
        source = term['source_text']
        surface = (term.get('source_surface') or source).strip()
        if source.isupper() and surface.casefold() == source.casefold():
            surface = source
        left = r'(?<![A-Za-z0-9_-])' if re.match(r'[A-Za-z0-9]', surface) else ''
        right = r'(?![A-Za-z0-9_-])' if re.search(r'[A-Za-z0-9]$', surface) else ''
        matches = list(re.finditer(left + re.escape(surface) + right, text, 0 if source.isupper() else re.I))
        spans = [m.span() for m in matches if not any(
            a <= m.start() and m.end() <= b and (a,b) != m.span() for a,b in covered)]
        covered.extend(spans)
        yield term, len(spans), bool(matches and not spans)


def missing_terms(record, target, *, check_phrases=True):
    effective = [t for t in record['tb_list'] if t.get('enabled') is not False]
    phrases = aligned_quoted_text(record['source_text'], target) if effective and check_phrases else []
    gaps = []
    label_gaps = {}
    for phrase, label in phrases:
        for term, count, _ in term_mentions(phrase, effective):
            if count and not target_term_count(term['target_text'], label):
                label_gaps.setdefault((term['source_text'],term['target_text']), []).append(phrase)
    for term, _, superseded in term_mentions(record['source_text'], effective):
        if superseded:
            continue
        source = term['source_text']
        expected = term['target_text']
        misplaced = label_gaps.get((source,expected), [])
        if misplaced or not target_term_count(expected, target):
            gap = {'source_text': source, 'target_text': expected}
            if misplaced:
                gap['required_in_source_phrases'] = misplaced
            gaps.append(gap)
    return gaps


def tm_terms_present(record, target):
    # Chat's TM assessment can supply target-only terms, without source spans to resolve.
    if any('source_text' not in term for term in record['tb_list'] if term.get('enabled') is not False):
        return all(target_term_count(term['target_text'], target)
                   for term in record['tb_list'] if term.get('enabled') is not False)
    return not missing_terms(record, target, check_phrases=False)


_MONTHS = 'January February March April May June July August September October November December'.split()
_MONTH_PATTERN = '|'.join(_MONTHS)
_DATE = re.compile(
    rf'(?<![\w-])(?:(\d{{1,2}})\s+({_MONTH_PATTERN})\s+(\d{{4}})|'
    rf'({_MONTH_PATTERN})\s+(\d{{1,2}}),?\s+(\d{{4}}))(?![\w-])|'
    r'(?<![0-9A-Za-z-])(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日|'
    r'(?<![0-9A-Za-z-])(\d{4})-(\d{2})-(\d{2})(?![0-9A-Za-z-])', re.IGNORECASE)


def _calendar_dates(value):
    """Bind year, month and day before comparing the remaining technical numbers."""
    dates = Counter()
    def replace(match):
        day, month, year, us_month, us_day, us_year, cy, cm, cd, iy, im, iday = match.groups()
        if month or us_month:
            parts = (year or us_year, _MONTHS.index((month or us_month).capitalize()) + 1, day or us_day)
        else:
            parts = (cy or iy, cm or im, cd or iday)
        try:
            key = date(*map(int, parts))
        except ValueError:
            return match[0]
        dates[key] += 1
        return ' '
    rest = _DATE.sub(replace, value)
    return dates, rest


def tm_protected_error(record, target):
    source = record['source_text']
    pattern = (r'\$?\{\{?[^{}]*\}\}?|%(?:\([^)]+\)|\d+\$)?[-+#0 ]*(?:\d+)?(?:\.\d+)?[sdifouxXeEgGc]'
               r'|%L?[1-9]\d*(?![A-Za-z0-9_$])|<[^<>\n]+>')
    tags = re.findall(pattern, source)
    other_tags = re.findall(pattern, target)
    if Counter(tags) != Counter(other_tags):
        return '占位符或标签发生变化'
    # A matching multiset also has to preserve the nesting of paired markup.
    def nesting(tokens):
        stack, paths = [], []
        for token in tokens:
            tag = re.fullmatch(r'<(/?)([\w:-]+)(?:\s[^<>]*)?/?>', token)
            if not tag or token.endswith('/>'):
                continue
            closing, name = tag.groups()
            if closing:
                if not stack or stack.pop() != name:
                    return None
            else:
                paths.append((*stack, name))
                stack.append(name)
        return None if stack else Counter(paths)
    source_nesting = nesting(tags)
    if source_nesting is not None and nesting(other_tags) != source_nesting:
        return '标签嵌套发生变化'
    def numbers(value):
        value = unicodedata.normalize('NFKC', re.sub(pattern, ' ', value)).replace('−', '-')
        found = re.findall(r'[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)*', value)
        return Counter(n.replace(',', '') for n in found)
    src_dates, src_rest = _calendar_dates(source)
    dst_dates, dst_rest = _calendar_dates(target)
    if src_dates and dst_dates:
        if src_dates != dst_dates:
            return '日期发生变化'
        source_numbers, target_numbers = src_rest, dst_rest
    else:
        source_numbers, target_numbers = source, target
    before, after = numbers(source_numbers), numbers(target_numbers)
    if before - after or set(after) - set(before):
        return '技术数值发生变化'
    # Numeric equality alone misses e.g. a different letter revision of a part number.
    identifier = r'(?<![A-Za-z0-9_])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+(?![A-Za-z0-9_])'
    def part_numbers(value):
        value = unicodedata.normalize('NFKC', value).replace('‐', '-').replace('‑', '-')
        return {p for p in re.findall(identifier, value) if re.search(r'[0-9]', p) and re.search('[A-Za-z]', p)}
    source_parts, target_parts = part_numbers(source), part_numbers(target)
    for old in source_parts - target_parts:
        if any(re.findall(r'\d+', old) == re.findall(r'\d+', new)
               and re.sub(r'[^A-Za-z]', '', old) != re.sub(r'[^A-Za-z]', '', new)
               for new in target_parts - source_parts):
            return '技术型号或订货号发生变化'
    src_units, dst_units = set(re.findall(UNIT_PATTERN, source)), set(re.findall(UNIT_PATTERN, target))
    if {n for n, _ in src_units - dst_units} & {n for n, _ in dst_units - src_units}:
        return '相同数值的技术单位发生变化'
    resources = r'https?://[^\s<>"，。]+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:[A-Za-z]:\\|/)(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+'
    if Counter(s.rstrip('.,;:') for s in re.findall(resources, source)) != Counter(s.rstrip('.,;:') for s in re.findall(resources, target)):
        return '路径、URL 或邮箱发生变化'
    symbol = r'(?<![a-zA-Z0-9_])([A-Z]{2,})(?:s)?(?![a-zA-Z0-9_])'
    src, dst = set(re.findall(symbol, source)), set(re.findall(symbol, target))
    allowed = {v for term in record['tb_list'] if term.get('enabled') is not False
               for v in re.findall(symbol, term['target_text'])}
    if src - dst and dst - src - allowed:
        return '技术缩写被替换为当前原文和术语未指定的另一缩写'
    return None


def contextual_auto(record):
    hits = [r for r in contextual_candidates(record) if r.get('match_rate') == 100]
    context = record.get('context')
    if (not isinstance(context, str) or context.strip().casefold() in
            ('', '-', 'n/a', 'none', 'null', 'unknown', 'ui', 'button', '按钮', '未知', '无', '无上下文') or
            len({r['target_text'] for r in hits}) != 1):
        return None
    for ref in hits:
        target = ref['target_text']
        if (ref['source_text'] != record['source_text'] or ref.get('context') != context
                or not same_reference_languages(record, ref) or tm_protected_error(record, target)):
            continue
        if str(record.get('target_language', '')).lower().startswith('zh') and re.search(r'[a-zA-Z]', target) and not re.search(r'[\u3400-\u9fff]', target):
            # A product name may legitimately stay in Latin script; let the Agent verify its role.
            continue
        if Counter(re.findall(UNIT_PATTERN, record['source_text'])) - Counter(re.findall(UNIT_PATTERN, target)):
            continue
        if not tm_terms_present(record, target):
            continue
        # Treat unmatched product identifiers and acronyms as a reason to consult the Agent.
        code = r'(?<![A-Za-z0-9_])(?:[A-Z]{2,}|[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+|(?=[A-Za-z0-9.-]*[A-Za-z])(?=[A-Za-z0-9.-]*\d)[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)(?![A-Za-z0-9_])'
        if Counter(re.findall(code, record['source_text'])) != Counter(re.findall(code, target)):
            continue
        return ref
    return None


def resolve_tm_choice(record, target, decision, *, fill_reuse=False, check_reuse_terms=True, check_protected=True):
    if (not isinstance(decision, dict) or set(decision) != {'action', 'candidate_id'}
            or decision['action'] not in ('reuse', 'adapt', 'retranslate')
            or not isinstance(decision['candidate_id'], str) or not isinstance(target, str)):
        raise ValueError('TM_DECISION_INVALID: 需要 action 和 candidate_id。')
    action, key = decision['action'], decision['candidate_id']
    hits = [r for r in record['tm_list'] if r.get('enabled') is not False and r.get('match_rate') == 100]
    if action == 'retranslate':
        if key:
            raise ValueError('TM_DECISION_INVALID: 重新翻译的 candidate_id 应为空。')
    else:
        ref = next((r for r in hits if tm_candidate_id(r) == key), None)
        if ref is None or not same_reference_languages(record, ref):
            raise ValueError('TM_DECISION_INVALID: 候选编号或语言对不属于本句的生效 100% TM。')
        if action == 'reuse':
            if fill_reuse and target == '':
                target = ref['target_text']
            if target != ref['target_text']:
                raise ValueError('TM_REUSE_CHANGED: 原样复用必须等于被选候选的译文。')
            if check_reuse_terms and not tm_terms_present(record, target):
                raise ValueError('TM_TERM_CONFLICT: 被选候选缺少本句的生效术语，请调整译文或重新翻译。')
        elif target == ref['target_text']:
            raise ValueError('TM_DECISION_INVALID: 未改动被选候选时应使用 reuse。')
    if not target.strip():
        raise ValueError('EMPTY_TRANSLATION: 缺少完整译文。')
    problem = tm_protected_error(record, target) if hits and check_protected else None
    if problem:
        raise ValueError('PROTECTED_CONTENT: ' + problem)
    return target


def tm_receipt(record, actor, action, candidate_id):
    refs = [r for r in record['tm_list'] if r.get('enabled') is not False]
    index = next((i for i, r in enumerate(refs) if tm_candidate_id(r) == candidate_id), None) if candidate_id else None
    if candidate_id and index is None:
        raise ValueError('TM_DECISION_INVALID: 被选候选不属于原始输入。')
    return {'segment_id': record.get('segment_id'), 'actor': actor, 'action': action,
            'candidate_id': candidate_id, 'enabled_tm_index': index, 'upstream_id': refs[index].get('id') if index is not None else None}


def verify_tm_report(records, targets, decisions, direct):
    direct = set(direct)
    expected = {str(i) for i, row in enumerate(records)
                if any(r.get('enabled') is not False and r.get('match_rate') == 100 for r in row['tm_list'])}
    if not isinstance(decisions, dict) or set(decisions) != expected or not direct <= expected:
        raise ValueError('TM_DECISION_INVALID: 决策清单未覆盖正确的句段。')
    counts = {'direct_reused': 0, 'agent_reused': 0, 'agent_adapted': 0, 'agent_retranslated': 0}
    for key, item in decisions.items():
        i = int(key)
        if (not isinstance(item, dict) or type(item.get('enabled_tm_index')) is bool
                or item != tm_receipt(records[i], 'rule' if key in direct else 'agent',
                                      item.get('action'), item.get('candidate_id'))):
            raise ValueError('TM_DECISION_INVALID: 句段或决策来源不匹配。')
        choice = {'action': item['action'], 'candidate_id': item['candidate_id']}
        resolve_tm_choice(records[i], targets[i], choice)
        if item['actor'] == 'rule':
            ref = contextual_auto(records[i])
            if ref is None or choice != {'action': 'reuse', 'candidate_id': ref['candidate_id']}:
                raise ValueError('TM_DECISION_INVALID: 直接复用缺乏匹配的证据。')
            counts['direct_reused'] += 1
        else:
            counts[{'reuse': 'agent_reused', 'adapt': 'agent_adapted', 'retranslate': 'agent_retranslated'}[choice['action']]] += 1
    return counts
