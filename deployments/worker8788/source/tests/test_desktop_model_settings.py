import importlib.util
import json
from pathlib import Path
import sqlite3
import tomllib
from types import SimpleNamespace

import pytest


def test_restart_drains_runnable_but_allows_blocked_project_chain(controller):
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE tasks (task_id TEXT PRIMARY KEY, status TEXT, record TEXT)')
        def put(task_id, status, **extra):
            raw = dict(task_id=task_id, status=status, project_id='p', **extra)
            db.execute('INSERT OR REPLACE INTO tasks VALUES(?,?,?)', (task_id,status,json.dumps(raw)))
        put('b','stopped')
        put('c','queued',stage='waiting_for_project_recovery',previous_project_task_id='b')
        put('d','queued',stage='waiting_for_project_order',previous_project_task_id='c')
        assert not controller.tasks_can_run(db)
        put('b','stopped',current_attempt_id='b2')
        put('b2','queued',stage='queued')
        assert controller.tasks_can_run(db)
        put('b2','completed')
        assert controller.tasks_can_run(db)
        put('b2','failed')
        assert not controller.tasks_can_run(db)


@pytest.fixture
def controller(tmp_path,monkeypatch):
    path=Path(__file__).resolve().parents[4]/'packaging/worker8788/settings8788.py'
    spec=importlib.util.spec_from_file_location('settings_test',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    module.DATA=tmp_path
    module.CONFIG=tmp_path/'config.toml'
    module.TRIAL=tmp_path/'config.trial.json'
    selected={'model_provider':'openai','model':'before','model_reasoning_effort':'high',
              'cli_auth_credentials_store':'file','thread_unload_delay_secs':0}
    source={'config':selected,'auth':{},'env':{},'public':{'configured_provider':'openai','source_signature':'fixture',
        'available_models':[{'model':m,'reasoning_efforts':['medium','high']} for m in ('before','after')]}}
    module.current_source=lambda:source
    module.CONFIG.write_text(module.replace_config(module.to_toml(selected),'before','high')+'\n[windows]\nsandbox="elevated"\n')
    for name,value in [('auth.json',{}),('provider-env.json',{}),('worker-models.json',source['public'])]:
        (tmp_path/name).write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
    module.TRIAL.write_text(json.dumps({'max_concurrent_jobs':8,'task_batch_concurrency':1,
        'project_context_enabled':True,'port':8788,'codex_home':'unchanged-home','authentication_mode':'codex_auto'}))
    module.ready=lambda:{'available_models':[{'model':m,'reasoning_efforts':['medium','high']} for m in ('before','after')],
        'ready':True,'configured_provider':'openai','configured_model':'before','configured_reasoning_effort':'high','max_concurrent_jobs':8,
        'task_batch_concurrency':1,'project_context_enabled':True,'independent_app_server_processes':8,
        'app_server_generations':{str(i):1 for i in range(8)}}
    module.real_assert_idle = module.assert_idle
    module.assert_idle=lambda:None
    module.command=lambda *a,**k:SimpleNamespace(returncode=0,stdout='<Task><Settings><Enabled>true</Enabled></Settings></Task>')
    module.stop_owned=lambda:None
    return module


def test_chat_drains_before_desktop_stop_and_settings_changes(controller, tmp_path):
    for name in ('tasks', 'jobs'):
        with sqlite3.connect(tmp_path / (name + '.sqlite3')) as db:
            db.execute(f'CREATE TABLE {name} (task_id TEXT, status TEXT, record TEXT)')
    controller.real_assert_idle(tmp_path)
    chat = tmp_path / 'chat.sqlite3'
    with controller.desktop_stop_window(tmp_path) as idle:
        assert idle
    with sqlite3.connect(chat) as db:
        db.execute('CREATE TABLE runs(status TEXT NOT NULL)')
        db.execute("INSERT INTO runs VALUES ('queued')")
        db.commit()
        for status in ('queued', 'running'):
            db.execute('UPDATE runs SET status=?', (status,))
            db.commit()
            with pytest.raises(ValueError, match='Chat'):
                controller.real_assert_idle(tmp_path)
            with controller.desktop_stop_window(tmp_path) as idle:
                assert not idle
        db.execute("UPDATE runs SET status='completed'")
        db.commit()
        controller.real_assert_idle(tmp_path)
        with controller.desktop_stop_window(tmp_path) as idle:
            assert idle
            db.execute('PRAGMA busy_timeout=0')
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                db.execute("INSERT INTO runs VALUES ('queued')")
        controller.desktop_stop()
        assert (tmp_path / '.desktop-stopped').exists()


def test_config_preserves_provider_and_permissions(controller):
    before=controller.CONFIG.read_text()
    after=tomllib.loads(controller.replace_config(before,'after','medium'))
    assert after['model']=='after' and after['model_reasoning_effort']=='medium'
    assert after['model_provider']=='openai' and after['windows']=={'sandbox':'elevated'}
    with pytest.raises(ValueError):controller.replace_config(before,'bad"\nmodel_provider="evil','high')


def test_busy_rejects_without_config_change(controller):
    before=controller.CONFIG.read_bytes()
    def busy():raise ValueError('unfinished')
    controller.assert_idle=busy
    with pytest.raises(ValueError,match='unfinished'):controller.apply('after','medium')
    assert controller.CONFIG.read_bytes()==before
    assert not (controller.DATA/'.maintenance.json').exists()


def test_failed_restart_rolls_back_original(controller):
    before=controller.CONFIG.read_bytes();attempts=[]
    def start(expected):
        attempts.append(expected)
        if len(attempts)==1:raise ValueError('new model failed')
        return {'ready':True}
    controller.start_and_wait=start
    with pytest.raises(ValueError,match='已恢复原配置'):controller.apply('after','medium')
    assert attempts==[('after','medium',8),('before','high',8)]
    assert controller.CONFIG.read_bytes()==before
    assert not (controller.DATA/'.maintenance.json').exists()


def test_successful_model_update(controller):
    controller.start_and_wait=lambda expected:{'ready':True,'configured_provider':'openai'}
    result=controller.apply('after','medium')
    assert result['changed'] and tomllib.loads(controller.CONFIG.read_text())['model']=='after'


def test_unavailable_effort_rejected_before_restart(controller):
    before=controller.CONFIG.read_bytes()
    with pytest.raises(ValueError,match='可用列表'):controller.apply('after','max')
    assert controller.CONFIG.read_bytes()==before


@pytest.mark.parametrize('count',[1,4,8])
def test_channels_preserve_sequential_project_and_model(controller,count):
    model_before=controller.CONFIG.read_bytes()
    controller.start_and_wait=lambda expected:{'ready':True,'configured_provider':'openai'}
    controller.apply('before','high',count)
    config=json.loads(controller.TRIAL.read_text())
    assert config['max_concurrent_jobs']==count and config['task_batch_concurrency']==1
    assert config['project_context_enabled'] is True and config['codex_home']=='unchanged-home'
    assert controller.CONFIG.read_bytes()==model_before


@pytest.mark.parametrize('count',[0,9,True,2.5,'4'])
def test_invalid_channels_do_not_mutate(controller,count):
    before=controller.TRIAL.read_bytes()
    with pytest.raises(ValueError,match='1～8'):controller.apply('before','high',count)
    assert controller.TRIAL.read_bytes()==before


def test_busy_channels_do_not_restart_or_mutate(controller):
    before=controller.TRIAL.read_bytes()
    def busy():raise ValueError('unfinished')
    controller.assert_idle=busy
    controller.stop_owned=lambda:pytest.fail('must not stop a busy service')
    with pytest.raises(ValueError,match='unfinished'):controller.apply('before','high',1)
    assert controller.TRIAL.read_bytes()==before


def test_channels_rollback_restores_both_files(controller):
    model=controller.CONFIG.read_bytes();trial=controller.TRIAL.read_bytes();attempts=[]
    def start(expected):
        attempts.append(expected)
        if len(attempts)==1:raise ValueError('startup failed')
        return {'ready':True}
    controller.start_and_wait=start
    with pytest.raises(ValueError,match='已恢复原配置'):controller.apply('after','medium',1)
    assert controller.CONFIG.read_bytes()==model and controller.TRIAL.read_bytes()==trial
    assert attempts==[('after','medium',1),('before','high',8)]


def test_ready_checks_real_capacity_and_project_order(controller):
    state=controller.ready();assert controller.ready_matches(state,('before','high',8))
    for key,value in [('task_batch_concurrency',8),('independent_app_server_processes',4),
                      ('app_server_generations',{}),('project_context_enabled',False)]:
        assert not controller.ready_matches({**state,key:value},('before','high',8))


def test_unchanged_settings_do_not_restart(controller):
    controller.stop_owned=lambda:pytest.fail('unchanged settings should not restart')
    assert controller.apply('before','high',8)['changed'] is False
