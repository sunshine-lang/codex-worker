import pytest

from codex_remote_worker.common import JobError, file_digest, write_json
from codex_remote_worker.contextual_tm import CONTEXTUAL_TM, contextual_candidates, missing_terms, target_term_count
from codex_remote_worker.review_issues import build_review_report
from codex_remote_worker.translation_tasks import TaskManager
from test_project_session import fixture_session, read_all, translated


@pytest.mark.parametrize('contextual', [False, True])
def test_only_rows_missing_effective_terms_are_returned(settings, contextual):
    session = fixture_session(settings.model_copy(update={'port': 8788}))
    first, _, last = session.records
    first['tb_list'] = [{'source_text': 'error compensation', 'target_text': '误差补偿'},
                        {'source_text': 'unused', 'target_text': '已停用', 'enabled': False}]
    last['tb_list'] = [{'source_text': 'PC station', 'target_text': 'PC站'}]
    read_all(session)
    bad, good = translated(0, '用于修正错误。'), translated(2, '重启 PC 站。')
    if contextual:
        session.contextual_tm = True
        session.plan['tm_policy'] = CONTEXTUAL_TM
        first['tm_list'] = contextual_candidates({**first, 'tm_list': [
            {'source_text': first['source_text'], 'target_text': '修正旧错误。', 'match_rate': 100}]})
        bad['tm_decision'] = {'action': 'adapt', 'candidate_id': first['tm_list'][0]['candidate_id']}
        good['tm_decision'] = {'action': 'retranslate', 'candidate_id': ''}
    reply = session.call('project_write', {'rows': [bad, good], 'notes': ''})
    assert reply['saved_row_ids'] == ['2']
    assert reply['term_revisions'][0]['row_id'] == '0'
    assert reply['term_revisions'][0]['missing_terms'] == [first['tb_list'][0]]
    assert session.phase == 'translating' and session.calls[-1]['written_row_ids'] == ['2']
    if contextual:
        reused = {**bad, 'tm_decision': {**bad['tm_decision'], 'action': 'reuse'}, 'target_text': ''}
        assert session.call('project_write', {'rows': [reused], 'notes': ''})['saved_row_ids'] == []
    bad['target_text'] = '此更新仅用于误差补偿。'
    assert session.call('project_write', {'rows': [bad], 'notes': ''})['saved_row_ids'] == ['0']
    assert session.versions['2'] == 1 and session.phase == 'reviewing'
    assert not any(i['rule'] == 'term' for i in session.warnings(2))
    report = build_review_report(session.plan, {'0': bad['target_text'], '1': '', '2': good['target_text']},
                                 {}, lambda v: v)
    assert not any(i['code'] == 'TERM_MISMATCH' for i in report['issues'])


def test_spacing_preserves_word_boundaries_and_glossary_alternatives():
    assert target_term_count('分布式I/O系统', '分布式 I/O 系统') == 1
    assert target_term_count('STOP 模式', 'STOP模式') == 1
    assert target_term_count('PC站', 'IPC 站') == 0
    assert target_term_count('操作模式 / 工作模式', '在 RUN 工作模式下') == 1
    assert target_term_count('I/O', 'I') == 0
    assert target_term_count('set up', 'setup') == 0


def test_publishing_rechecks_saved_batches(settings):
    settings = settings.model_copy(update={'port': 8788})
    session = fixture_session(settings)
    root = settings.data_root / 'tasks'
    task_id = session.task['task_id']
    path = root / task_id / 'results/batch_00000.json'
    write_json(path, {'rows': [translated(0, '漏词'), translated(2, '服务器')]})
    manager = TaskManager.__new__(TaskManager)
    manager.settings, manager.root, manager.cache = settings, root, {task_id: session.plan}
    task = {**session.task, 'total_rows': 3,
            'batches': [{'indices': [0, 2], 'result_sha256': file_digest(path)}]}
    with pytest.raises(JobError) as exc:
        manager._finish(task)
    assert exc.value.code == 'TERM_MISMATCH'
    assert not (root / task_id / 'result.json').exists()


def test_term_in_surrounding_prose_does_not_satisfy_a_quoted_menu_label():
    label = 'Download station configuration in RUN mode'
    record = {'source_text': f'Select the "{label}" function.',
              'tb_list': [{'source_text': 'mode', 'target_text': '操作模式'}]}
    bad = f'选择用于 RUN 操作模式的“在 RUN 模式下下载站组态”({label}) 功能。'
    assert missing_terms(record, bad) == [{**record['tb_list'][0], 'required_in_source_phrases': [label]}]
    assert not missing_terms(record, f'选择“在 RUN 操作模式下下载站组态”({label}) 功能。')
    record['source_text'] = f'Select "{label}" and then "Open".'
    assert missing_terms(record, f'选择“打开”(Open)，再选择用于操作模式的“下载组态”({label})。')
    assert not missing_terms(record, f'选择“打开”(Open)，再选择“在 RUN 操作模式下下载站组态”({label})。')
    record = {'source_text': 'Press the "Info button".',
              'tb_list': [{'source_text': 'button', 'target_text': '按钮'}]}
    assert not missing_terms(record, '按“信息”(Info) 按钮。')
