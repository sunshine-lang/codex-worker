"""Build the downstream v1 review-issues.json from the final project result."""
import re

from .contextual_tm import missing_terms, target_term_count, term_mentions, term_text, tm_protected_error

FILENAME = 'review-issues.json'
SEMANTIC_CODES = {'revise': 'SEMANTIC_REVISE', 'needs_review': 'SEMANTIC_NEEDS_REVIEW',
                  'policy_applied': 'TERM_POLICY_APPLIED'}
TM_NOTES = {
    'MULTIPLE_TM_100': '第一条 100% TM 优先，保持原样。',
    'TM_SOURCE_DIFFERENCE': '按上游 100% 匹配率复用，不重新计算匹配率。',
}


def group_semantic_issues(issues, allowed):
    """Check the model's data before associating it with the reviewed version."""
    if not isinstance(issues, list) or len(issues) > 8 * len(allowed):
        raise ValueError('Expected at most eight semantic issues per reviewed row.')
    grouped = {}
    seen = set()
    for item in issues:
        if not isinstance(item, dict) or set(item) != {'row_id', 'decision', 'message'}:
            raise ValueError('Each issue requires row_id, decision and message.')
        key, decision, message = item['row_id'], item['decision'], item['message']
        if (not isinstance(key, str) or key not in allowed or not isinstance(decision, str)
                or decision not in SEMANTIC_CODES or not isinstance(message, str)
                or not message.strip() or len(message) > 1000):
            raise ValueError('Issue row, decision or message is invalid.')
        issue = (key, decision, message.strip())
        row_issues = grouped.setdefault(key, [])
        if issue in seen or len(row_issues) == 8:
            raise ValueError('Duplicate issue or too many semantic issues for this row.')
        seen.add(issue)
        row_issues.append({**item, 'message': issue[2]})
    return grouped


def project_compounds(records):
    """Index longer TB entries in the same language pair by their possible shorter terms."""
    index = {}
    for row in records:
        pair = (row.get('source_language','').casefold(), row.get('target_language','').casefold())
        for term in row['tb_list']:
            if term.get('enabled') is False:
                continue
            words = term['source_text'].strip().casefold().split()
            if len(words) > 1:
                full = ' '.join(words)
                for word in set(words):
                    index.setdefault((*pair, word), set()).add((full, term['target_text']))
    return index


def misplaced_compounds(record, target, compounds):
    if not record.get('target_language','').lower().startswith('zh'):
        return
    active = [t for t in record['tb_list'] if t.get('enabled') is not False]
    local_targets = {t['target_text'] for t in active}
    local_sources = {' '.join(t['source_text'].casefold().split()) for t in active}
    pair = (record.get('source_language','').casefold(), record.get('target_language','').casefold())
    source = ' '.join(record['source_text'].casefold().split())
    for term in active:
        short = ' '.join(term['source_text'].casefold().split())
        options = compounds.get((*pair, short.partition(' ')[0]), ())
        if not options or len(re.findall(r'(?<!\w)'+re.escape(short)+r'(?!\w)', source)) != 1:
            continue
        for full, elsewhere in sorted(options):
            if full in local_sources or elsewhere.casefold() == full or elsewhere in local_targets:
                continue
            constituents = {s for s in local_sources if f' {s} ' in f' {full} '}
            if constituents != {short} or not re.search(r'(?<!\w)'+re.escape(full)+r'(?!\w)', source):
                continue
            required = term['target_text']
            if target_term_count(required, elsewhere) or any(target_term_count(elsewhere, t) for t in local_targets):
                continue
            if target_term_count(elsewhere, target):
                attached = re.escape(term_text(required)) + r'(?:的|中的)?' + re.escape(term_text(elsewhere))
                if not re.search(attached, term_text(target)):
                    yield {'source_phrase': full, 'required_term':required, 'other_row_target':elsewhere}


def delivery_defects(record, target, compounds=None):
    """Checks shared by the editable draft, current-version approval and result publication."""
    defects = {}
    terms = missing_terms(record, target)
    if terms:
        defects['missing_terms'] = terms
    if compounds:
        misplaced = list(misplaced_compounds(record, target, compounds))
        if misplaced:
            defects['term_scope'] = misplaced
    protected = tm_protected_error(record, target)
    if protected:
        defects['protected_content'] = protected
    if re.search(r'(?:[“「《"]\s*[”」》"]\s*(?:一?节|章节|一?章)|'
                 r'(?:section|chapter)\s+(?:titled\s+)?["“]\s*["”])', target, re.I):
        defects['empty_reference'] = '章节引用为空。核对本单标题、上下文和可信来源，写入有依据的引用。'
    return defects


def defect_messages(defects):
    for term in defects.get('missing_terms', []):
        message = '缺少生效术语：' + term['source_text'] + ' → ' + term['target_text']
        if term.get('required_in_source_phrases'):
            message += '；核对界面标签：' + '、'.join(term['required_in_source_phrases'])
        yield 'TERM_MISMATCH', message
    if 'protected_content' in defects:
        yield 'PROTECTED_CONTENT', defects['protected_content']
    if 'empty_reference' in defects:
        yield 'EMPTY_REFERENCE', defects['empty_reference']
    for scope in defects.get('term_scope', []):
        yield 'TERM_MISMATCH', (f"请将本行指定的“{scope['required_term']}”用于 {scope['source_phrase']} 中的实体，"
                                f"勿借用别行词条“{scope['other_row_target']}”并把本行术语移至其他对象。")


def repeated_term_hints(record, target):
    """Differences in repeated mentions need semantic review, not a translation word quota."""
    checked = set()
    terms = [t for t in record['tb_list'] if t.get('enabled') is not False]
    for term, mentions, _ in term_mentions(record['source_text'], terms):
        expected = term['target_text'].strip()
        surface = (term.get('source_surface') or term['source_text']).strip()
        key = (surface, expected)
        if not surface or key in checked:
            continue
        checked.add(key)
        if 0 < target_term_count(expected, target) < mentions:
            yield f'复核 {surface} 的每个指代、条件及界面标签。中文可合并重复表述，避免遗漏不同对象。'


def build_review_report(plan, values, semantic, redact):
    issues, notes = [], []
    compounds = project_compounds(plan['records'])
    plan_notes = {}
    for note in plan['notes']:
        code = note['code']
        if code in TM_NOTES:
            plan_notes.setdefault(note['row_id'], []).append((code, TM_NOTES[code]))
    for index, record in enumerate(plan['records']):
        key = str(index)
        identity = {'row_id': key, 'segment_id': str(record.get('segment_id', index + 1))}
        issue_identity = {**identity, 'row_number': index + 1}
        target = values[key]
        for code, message in plan_notes.get(key, ()):
            notes.append({**identity, 'code': code, 'message': message})
        for code, message in defect_messages(delivery_defects(record, target, compounds)):
            if key in plan['locked'] and code == 'TERM_MISMATCH':
                notes.append({**identity, 'code': 'TM_100_OVERRIDES_TB', 'message': redact(message)})
            else:
                issues.append({**issue_identity, 'category': 'rule', 'code': code,
                               'severity': 'warning' if code == 'PROTECTED_CONTENT' else 'error',
                               'message': redact(message)})
        for item in semantic.get(key, ()):
            if item['decision'] == 'policy_applied':
                notes.append({**identity, 'code': SEMANTIC_CODES['policy_applied'], 'message': redact(item['message'])})
                continue
            issues.append({**issue_identity, 'category': 'semantic',
                           'code': SEMANTIC_CODES[item['decision']], 'severity': 'error',
                           'message': redact(item['message'])})
    return {'review_status': 'needs_review' if issues else 'passed', 'issues': issues, 'notes': notes}
