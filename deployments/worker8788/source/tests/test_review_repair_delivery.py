import pytest

from codex_remote_worker.common import JobError, file_digest, write_json
from codex_remote_worker.contextual_tm import missing_terms, tm_protected_error, tm_terms_present
from codex_remote_worker.project_controller import ProjectController
from codex_remote_worker.project_session import ProjectSession
from codex_remote_worker.review_issues import (build_review_report, delivery_defects,
                                             project_compounds, repeated_term_hints)
from codex_remote_worker.translation_tasks import TaskManager
from test_project_session import check_all, fixture_session, read_all, translated


def test_same_rules_in_draft_and_report_for_customer_examples():
    def case(source, target, tb=()):
        rec = {'source_text':source, 'tb_list':[{'source_text':s,'target_text':t} for s,t in tb]}
        plan = {'notes':[], 'locked':{}, 'records':[rec]}
        assert not delivery_defects(rec, target)
        assert build_review_report(plan, {'0':target}, {}, str)['review_status'] == 'passed'
        return list(repeated_term_hints(rec,target))

    assert not case('As long as the AS is active.', '只要 AS 已激活。', [('AS','AS')])
    assert not case('Readme (pdmbase-readme)', '自述文件 (pdmbase-readme)', [('Readme','自述文件')])
    assert case('One OS server of each OS server pair.', '每对 OS 服务器中的一台。', [('OS','OS')])
    case('The PC bundles use IPCs.', '个人计算机套装使用 IPC。', [('PC','个人计算机')])
    case('CP 443-1, 6GK7443-1EX11-0XE0: 1 October 2009.', 'CP 443-1，6GK7443-1EX11-0XE0：2009 年 10 月 1 日。')


def test_specific_term_only_covers_its_own_occurrence_and_target_only_chat_terms_still_work():
    r = {'source_text':'Check HW configuration.', 'tb_list':[
        {'source_text':'configuration','target_text':'组态'}, {'source_text':'HW configuration','target_text':'硬件配置'}]}
    assert not missing_terms(r, '检查硬件配置。') and tm_terms_present(r,'检查硬件配置。')
    r['source_text'] += ' Then check the network configuration.'
    assert missing_terms(r,'检查硬件配置。') == [{'source_text':'configuration','target_text':'组态'}]
    assert not tm_terms_present(r,'检查硬件配置。')
    assert tm_terms_present({'tb_list':[{'target_text':'服务器'}]},'打开服务器。')


@pytest.mark.parametrize('source,target', [
    ('Use {n} on 1 October 2009.', '请于 2009 年 10 月 1 日使用。'),
    ('File %1 on 1 October 2009.', '请于 2009 年 10 月 1 日使用文件 1。'),
    ('3 April 2025', '2025 年 3 月 4 日'), ('October 1, 2009', '2009 年 11 月 1 日'),
    ('Use 230 V on 1 October 2009.', '请于 2009 年 10 月 1 日使用 230 A。'),
    ('Connect CPUs to IPCs.', '将 GPU 连接至 IPC。'),
    ('Check 6GK7443-1EX11-0XE0.', '检查 6GK7443-1EX11-0XA0。')])
def test_normalizing_valid_dates_and_plurals_preserves_real_errors(source,target):
    assert tm_protected_error({'source_text':source,'tb_list':[]},target)


def test_cross_row_compound_cannot_move_a_binding_to_another_entity():
    def record(source, terms):
        return {'source_language':'en', 'target_language':'zh-CN', 'source_text':source,
                'tb_list':[{'source_text':s,'target_text':t} for s,t in terms]}
    r=record('Create a runtime group in OB 100.', [('runtime','运行系统'), ('OB','OB')])
    other=record('The runtime groups', [('runtime group','运行组')])
    refs=project_compounds([r,other])
    assert not delivery_defects(r,'在 OB 100 中创建运行系统组。',refs)
    assert not delivery_defects(r,'在 OB 100 中创建运行系统的运行组。',refs)
    assert delivery_defects(r,'在运行系统的 OB 100 中创建运行组。',refs)['term_scope']
    assert not delivery_defects(other,'这些运行组',refs)
    # A local full term, or another explicit occurrence of the short term, has its own binding.
    local=record(r['source_text'], [('runtime','运行系统'),('runtime group','运行系统组')])
    assert not delivery_defects(local,'在 OB 100 中创建运行系统组。',refs)
    assert not list(repeated_term_hints(record('Network configuration and HW configuration',
                    [('configuration','组态'),('HW configuration','硬件配置')]),'网络组态与硬件配置'))


def test_editable_revision_cannot_be_acknowledged_without_new_text_even_after_resume(settings):
    settings = settings.model_copy(update={'port':8788})
    s=fixture_session(settings)
    read_all(s)
    first=translated(0,'打开服务器设置。')
    s.call('project_write',{'rows':[first,translated(2,'打开服务器设置。')],'notes':''})
    read_all(s)
    change=translated(0,'打开该服务器的设置。')
    assert s.call('project_write',{'rows':[change],'notes':''})['review_before_edit']==['0']
    reason={'row_id':'0','decision':'revise','message':'保留指代关系。'}
    lock_issue={'row_id':'1','decision':'revise','message':'原样复用的锁定译文有疑点。'}
    policy={'row_id':'2','decision':'policy_applied','message':'已采用本行生效术语。'}
    val=s.call('project_review',{'row_ids':['0','1','2'],'issues':[reason,lock_issue,policy],'note':''})
    assert val['repair_rows']==[{'row_id':'0','reasons':['保留指代关系。']}]
    assert s.progress()['reviewed_segments']==2
    assert s.calls[-1]['activity']['segment_count']==2
    assert s.semantic_findings['1'][0]['decision']=='needs_review'
    check_all(s)
    assert ProjectController(s).remaining()==['0']
    with pytest.raises(JobError):s.finish()
    s=ProjectSession(settings,s.root)
    read_all(s)
    metadata_only={**first,'term_decisions':[{'source_text':'server','target_text':'服务器'}]}
    s.call('project_write',{'rows':[metadata_only],'notes':''})
    read_all(s)
    assert s.call('project_review',{'row_ids':['0'],'issues':[],'note':''})['repair_rows']
    assert s.call('project_write',{'rows':[change],'notes':''})['saved_row_ids']==['0']
    with pytest.raises(ValueError,match='CURRENT'):
        s.call('project_review',{'row_ids':['0'],'issues':[],'note':''})
    read_all(s);s.call('project_review',{'row_ids':['0'],'issues':[],'note':''})
    with pytest.raises(JobError):s.finish()
    check_all(s)
    with pytest.raises(JobError):s.finish()
    controller = ProjectController(s)
    assert controller.completed(b'{}')
    s=ProjectSession(settings,s.root)
    assert s.entry(0)['revision_comparison']['previous_text']==first['target_text']
    assert s.entry(0)['revision_comparison']['stage']=='compare'
    read_all(s);s.call('project_review',{'row_ids':['0'],'issues':[],'note':''});check_all(s)
    assert not ProjectController(s).completed(b'{}')
    out=s.finish()
    assert out['rows'][0]['target_text']==change['target_text']
    report=build_review_report(s.plan,{'0':change['target_text'],'1':'TM 原样译文','2':'打开服务器设置。'},s.semantic_findings,str)
    assert [i['code'] for i in report['issues']]==['SEMANTIC_NEEDS_REVIEW']
    assert any(n['code']=='TERM_POLICY_APPLIED' for n in report['notes'])


def test_rejected_rows_keep_siblings_and_can_be_fixed_in_same_session(settings):
    s=fixture_session(settings.model_copy(update={'port':8788}))
    s.records[0]['source_text']='See the "" section for server {1}.'
    read_all(s)
    partial=s.call('project_write',{'rows':[translated(0,'请参见服务器的“”一节。'), translated(2,'打开服务器设置。')],'notes':''})
    assert partial['saved_row_ids']==['2']
    assert set(partial['repair_rows'][0])=={'row_id','segment_id','empty_reference','protected_content'}
    read_all(s)
    repaired=translated(0,'有关服务器 {1} 的信息，请参见“检查服务器功能”一节。')
    assert s.call('project_write',{'rows':[repaired],'notes':''})['phase']=='reviewing'
    read_all(s);s.call('project_review',{'row_ids':['0','1','2'],'issues':[],'note':''});check_all(s)
    assert s.finish()['rows'][0]==repaired


@pytest.mark.parametrize('unresolved,code', [(True, 'PROJECT_REVIEW_INCOMPLETE'), (False, 'EMPTY_REFERENCE')])
def test_publication_cannot_skip_the_editable_row_repair_gate(settings, unresolved, code):
    settings = settings.model_copy(update={'port':8788})
    s = fixture_session(settings)
    task_id = s.task['task_id']
    root = settings.data_root / 'tasks'
    batch = root / task_id / 'results/batch_00000.json'
    text = '打开服务器设置。' if unresolved else '有关服务器，请参见“”一节。'
    write_json(batch, {'rows':[translated(0,text), translated(2,'打开服务器设置。')]})
    t = {**s.task, 'total_rows':3, 'batches':[{'indices':[0,2], 'result_sha256':file_digest(batch)}]}
    manager = TaskManager.__new__(TaskManager)
    manager.root, manager.settings, manager.cache = root, settings, {task_id:s.plan}
    findings = {'0':[{'row_id':'0','decision':'revise','message':'遗漏了必要条件。'}]} if unresolved else {}
    with pytest.raises(JobError) as exc:
        manager._finish(t, semantic_issues=findings)
    assert exc.value.code==code
    assert not (root/task_id/'result.json').exists()
