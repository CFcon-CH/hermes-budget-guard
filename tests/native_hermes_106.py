"""Offline Hermes 1.0.6 probe. Pass matching source and optional payload site-packages."""

import argparse
import json
import os
import runpy
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

CONFIG = '''
toolsets: [kanban, budget-guard]
plugins:
  isolation: in_process
  enabled: [hermes-budget-guard]
  entries:
    hermes-budget-guard:
      settings:
        enabled_boards: [probe-board]
        evaluate_every_seconds: 1
        profiles: {builder-a: codex, builder-b: claude, advisor-a: claude, local-a: local}
        profile_models: {advisor-a: fable}
        providers: {claude: probe-claude}
        fallback: {codex: [builder-b, local-a], claude: [local-a]}
        advisor_reroute: {claude: {advisor-a: advisor-b}}
'''
BOARD = 'probe-board'
PROVIDERS = ('openai-codex', 'probe-claude')
REPO = Path(__file__).resolve().parents[1]


def isolate(root):
    home = root / 'profile'
    os.environ.update(HOME=str(root), USERPROFILE=str(root), HERMES_HOME=str(home),
                      HERMES_RUNTIME_DIR=str(root / 'runtime'), HERMES_KANBAN_BOARD=BOARD,
                      HERMES_KANBAN_HOME=str(root / 'kanban'),
                      XDG_CONFIG_HOME=str(root / 'config'), XDG_CACHE_HOME=str(root / 'cache'),
                      APPDATA=str(root / 'appdata'), LOCALAPPDATA=str(root / 'localappdata'),
                      TEMP=str(root), TMP=str(root), TMPDIR=str(root))
    return home


def install_fixture(root):
    home = isolate(root)
    stage = root / 'stage' / 'hermes-budget-guard'
    shutil.copytree(REPO / 'budget_guard', stage / 'budget_guard', ignore=shutil.ignore_patterns('__pycache__'))
    for name in ('__init__.py', 'plugin.yaml', 'README.md', 'LICENSE'):
        shutil.copyfile(REPO / name, stage / name)
    shutil.copytree(stage, home / 'plugins' / 'hermes-budget-guard')
    (home / 'config.yaml').write_text(CONFIG, encoding='utf-8')
    return home, stage


def usage_probe(home):
    from agent import account_usage as usage
    from agent import account_usage_cache as cache

    now = datetime.now(UTC)
    fixtures = {
        PROVIDERS[0]: usage.AccountUsageSnapshot(PROVIDERS[0], 'usage_api', now, windows=(
            usage.AccountUsageWindow('Weekly', 95, reset_at=now + timedelta(days=3)),),
            raw={'credits': {'has_credits': True, 'unlimited': False, 'overage_limit_reached': False,
                             'balance': '5500.125', 'approx_local_messages': [11, 23],
                             'approx_cloud_messages': [3, 7]}}),
        PROVIDERS[1]: usage.AccountUsageSnapshot(PROVIDERS[1], 'claude_code_get_usage', now, windows=(
            usage.AccountUsageWindow('Current week', 62), usage.AccountUsageWindow('Fable week', 95))),
    }

    def fake_fetch(provider, **_):
        snapshot = fixtures[provider]
        cache.remember_account_usage(provider, snapshot)
        return snapshot

    assert all(cache.cached_account_usage(p) is None for p in PROVIDERS)
    with patch.object(usage, 'fetch_account_usage', side_effect=fake_fetch) as fetch:
        threads = cache.refresh_account_usage_async(PROVIDERS)
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        assert fetch.call_count == 2
        assert not cache.refresh_account_usage_async(PROVIDERS)
    assert all(cache.cached_account_usage(p) is fixtures[p] for p in PROVIDERS)
    with patch.dict(os.environ, {'HERMES_HOME': str(home.parent / 'other-profile')}):
        assert all(cache.cached_account_usage(p) is None for p in PROVIDERS)
    codex = cache.cached_account_usage(PROVIDERS[0])
    assert codex is not None and codex is fixtures[PROVIDERS[0]]
    assert codex.raw is not None and codex.raw['credits']['balance'] == '5500.125'
    print('Usage: same-process async refresh populated both test slots; other profile empty; refresh deduplicated.',
          flush=True)


def delegation_probe(official):
    model_map = runpy.run_path(str(official / 'advanced-delegation' / 'model_map.py'))
    provider = model_map['ModelMapDelegationProvider']()
    options = [{'name': name, 'description': 'Fixture route', 'provider': 'openai-codex', 'model': 'fixture-model'}
               for name in ('advisor-a', 'advisor-b')]
    settings = {'backend': 'model_map', 'backends': {'model_map': {'options': options}}}
    schema = provider.task_parameters(settings)
    assert schema['option']['enum'] == ['advisor-a', 'advisor-b'], schema
    print('Advanced Delegation model_map: schema uses option; enum contains the two fixture values.')


def pre(name, args):
    from agent.tool_executor import _pre_tool_block, _ToolCallRef

    blocked, rewritten = _pre_tool_block(SimpleNamespace(session_id='probe'),
                                         _ToolCallRef(name, args, 'probe', 'call', []))
    assert blocked is None
    return rewritten


def review_fixtures(kb, conn, tools):
    parent = kb.create_task(conn, title='Build parent', assignee='builder-b', board=BOARD)
    assert kb.complete_task(conn, parent, summary='Fixture completed')
    args = {'title': 'Assess the result', 'body': 'Second opinion requested', 'assignee': 'builder-a',
            'parents': [parent], 'board': BOARD}
    review = pre('kanban_create', args)
    assert review['assignee'] == 'builder-a' and 'review work, not rerouted' in review['body'], review
    created = json.loads(tools._handle_create(review))
    assert created['ok'] and kb.parent_ids(conn, created['task_id']) == [parent], created
    build = pre('kanban_create', args | {'title': 'Build child', 'body': 'Follow-up build'})
    assert build['assignee'] == 'local-a', build
    # A separate card and a later tool link use the same dependency relation as CLI link.
    linked = kb.create_task(conn, title='Check the result', body='Zweitmeinung requested', assignee='builder-a', board=BOARD)
    result = json.loads(tools._handle_link({'parent_id': parent, 'child_id': linked, 'board': BOARD}))
    assert result['ok'] and kb.parent_ids(conn, linked) == [parent], result
    runtime_only = kb.create_task(conn, title='Build again', assignee='builder-a', parents=[parent], board=BOARD)
    return (created['task_id'], linked), runtime_only


def inert_notice_probe(kb, conn, notices, dispatch_once):
    from gateway.kanban_watchers_dispatcher import (
        _KanbanDispatcher,
        _resolve_dispatcher_settings,
    )
    from hermes_cli import kanban_decompose, kanban_specify

    assert len(notices) == 2
    assert {c.status for c in notices} == {'blocked'}, notices
    assert any('projected full before reset' in (c.body or '') for c in notices), notices
    assert any('5500.125' in (c.body or '') for c in notices), notices
    triage = kb.create_task(conn, title='Triage control', assignee='default', triage=True, board=BOARD)
    dispatcher = _KanbanDispatcher(kb, _resolve_dispatcher_settings({}, kb))
    reply = ('{"fanout": false, "title": "Specified control", "body": "Fixture work", "assignee": "default"}', '')
    with patch.object(kanban_decompose, '_call_aux', return_value=reply) as auxiliary:
        assert dispatcher.auto_decompose_tick(10) == 1
        assert [call.args[1] for call in auxiliary.call_args_list] == [triage]
    with patch.object(kanban_specify, '_call_aux', side_effect=AssertionError('Notice reached auxiliary model')):
        assert not kanban_specify.list_triage_ids()
        assert all(not kanban_specify.specify_task(card.id).ok for card in notices)

    unassigned = kb.create_task(conn, title='Default assignee control', board=BOARD)
    with patch('hermes_cli.kanban_db_dispatch._profile_exists_fn', return_value=lambda name: name == 'default'):
        # Only the OS spawn is replaced; real claims create runs.
        result = dispatch_once(conn, board=BOARD, max_spawn=10, max_in_progress=20, reconcile_orphans=False,
                               default_assignee='default', spawn_fn=lambda *_args, **_kwargs: None)
    assert {task_id for task_id, _, _ in result.spawned} == {triage, unassigned}, result
    for card in notices:
        assert kb.get_task(conn, card.id) == card
        assert not kb.list_runs(conn, card.id)
        events = [r[0] for r in conn.execute('SELECT kind FROM task_events WHERE task_id = ? ORDER BY id', (card.id,))]
        assert events == ['created', 'blocked'], events
    print('Notices: unchanged in auto-decompose, specify and spawn-enabled dispatch with default assignee; zero runs.')


def kanban_probe():
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as db
    from hermes_cli import plugins
    from hermes_cli.kanban_db_boards import create_board
    from hermes_cli.kanban_db_dispatch import dispatch_once
    from tools import kanban_tools
    from tools.registry import registry

    create_board(BOARD)
    plugins.discover_plugins()
    entry = registry.get_entry('budget_status')
    assert entry is not None and entry.check_fn is not None and entry.check_fn()
    raw = registry.dispatch('budget_status', {})
    status = json.loads(raw) if isinstance(raw, str) else raw
    assert status['runtimes']['codex']['state'] == 'critical', status
    assert any('projected full before reset' in warning for warning in status['runtimes']['codex']['warnings']), status
    assert status['runtimes']['codex']['credits']['balance'] == '5500.125', status
    assert status['runtimes']['claude']['credits'] is None, status
    assert status['runtimes']['claude']['state'] == 'watch', status
    assert status['runtimes']['claude']['profiles']['advisor-a'] == 'critical', status
    # Per-profile model and reset, as review-route consumers read them.
    assert status['runtimes']['claude']['profile_details']['advisor-a'] == {'model': 'fable', 'resets_at': None}, status
    codex_reset = status['runtimes']['codex']['windows'][0]['reset_at']
    assert status['runtimes']['codex']['profile_details']['builder-a'] == {'model': None, 'resets_at': codex_reset}, status
    assert status['runtimes']['local']['state'] == 'ok', status

    args = {'title': 'Fixture create', 'body': 'Probe', 'assignee': 'builder-a', 'board': BOARD}
    rewritten = pre('kanban_create', args)
    assert rewritten['assignee'] == 'builder-b' and '[budget-guard]' in rewritten['body'], rewritten
    result = json.loads(kanban_tools._handle_create(rewritten))
    assert result['ok'], result
    options = pre('delegate_task', {'tasks': [{'goal': 'Fixture', 'option': 'advisor-a'}, {'goal': 'No option'}]})
    assert options['tasks'] == [{'goal': 'Fixture', 'option': 'advisor-b'}, {'goal': 'No option'}], options
    assert pre('kanban_request_review', {'reviewer': 'builder-b'}) == {'reviewer': 'builder-b'}
    print('Discovery, status registry, real executor modify, Kanban create handler, advisor rewrite: OK.')
    with db.connect_closing(board=BOARD) as conn:
        ready, running, review, native_ready = [kb.create_task(conn, title=title, assignee='builder-a', board=BOARD)
                                                for title in ('ready', 'running', 'review', 'native ready')]
        assert kb.reassign_task(conn, native_ready, 'builder-b', reclaim_first=False)
        assert kb.claim_task(conn, running, claimer='probe')
        assert not kb.reassign_task(conn, running, 'builder-b', reclaim_first=False)
        assert kb.request_review(conn, review, summary='Fixture')
        dedicated_reviews, runtime_only = review_fixtures(kb, conn, kanban_tools)
        def unexpected_spawn(*_args, **_kwargs):
            raise AssertionError('M0 may never spawn a worker.')

        dispatch_once(conn, board=BOARD, dry_run=True, max_spawn=0, spawn_fn=unexpected_spawn)
        assert kb.get_task(conn, ready).assignee == 'builder-a'
        dispatch_once(conn, board=BOARD, max_spawn=0, reconcile_orphans=False, spawn_fn=unexpected_spawn)
        assert kb.get_task(conn, ready).assignee == 'builder-b', kb.get_task(conn, ready)
        assert any('moved' in c.body for c in kb.list_comments(conn, ready))
        assert kb.get_task(conn, running).assignee == 'builder-a'
        assert kb.get_task(conn, review).status == 'review' and kb.get_task(conn, review).assignee == 'builder-a'
        for card in dedicated_reviews:
            task = kb.get_task(conn, card)
            assert task is not None and task.assignee == 'builder-a'
            assert [c.body for c in kb.list_comments(conn, card)] == ['[budget-guard] review work, not rerouted']
        child = kb.get_task(conn, runtime_only)
        assert child is not None and child.assignee == 'local-a'
        inert_notice_probe(kb, conn, kb.list_tasks(conn, tenant='hermes-budget-guard'), dispatch_once)
        assert conn.execute('SELECT count(*) FROM kanban_notify_subs').fetchone()[0] == 0
    print('Dispatch tick: ready moved; running/review unchanged; no notice subscriptions.')
    print('Review protection: native create parents and later tool links held review assignments; parent runtime excluded for build.')


def notice_retirement_probe():
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_boards import create_board

    from budget_guard.config import load
    from budget_guard.kanban import open_board
    from budget_guard.states import Reading

    slug = 'notice-retirement'
    create_board(slug)
    config = load({'hub_profile': 'default'}.get)
    with open_board(slug) as board:
        def status_of(card):
            task = kb.get_task(board.conn, card)
            assert task is not None
            return task.status

        runtimes = ('codex', 'claude', 'local')
        board.apply(config, dict.fromkeys(runtimes, Reading('warn')))
        cards = dict(board.conn.execute('SELECT runtime, card_id FROM budget_guard_notices'))
        reblocked, claimed, untouched = (cards[runtime] for runtime in runtimes)
        assert kb.unblock_task(board.conn, reblocked)
        assert status_of(reblocked) == 'ready'
        assert kb.block_task(board.conn, reblocked, kind='needs_input')
        assert not kb.list_runs(board.conn, reblocked)
        assert kb.unblock_task(board.conn, claimed)
        assert kb.claim_task(board.conn, claimed, claimer='probe')
        assert kb.block_task(board.conn, claimed, reason='Fixture run blocked', kind='needs_input')
        assert len(kb.list_runs(board.conn, claimed)) == 1
        assert [status_of(reblocked), status_of(claimed), status_of(untouched)] == ['blocked'] * 3
        board.apply(config, dict.fromkeys(runtimes, Reading('ok')))
        assert [status_of(reblocked), status_of(claimed), status_of(untouched)] == ['blocked', 'blocked', 'archived']
    print('Notice retirement: native operator reblock and blocked run preserved; untouched blocked notice archived.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hermes-src', type=Path, required=True)
    parser.add_argument('--site-packages', type=Path)
    parser.add_argument('--official-plugins', type=Path, help='Optional pinned checkout for the advisor schema probe.')
    parser.add_argument('--cache-child', type=Path, metavar='EXISTING_FIXTURE')
    args = parser.parse_args()
    source = args.hermes_src.resolve()
    sys.path.append(str(source))
    if args.site_packages:
        sys.path.append(str(args.site_packages.resolve()))
    keep = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'LANG'}
    for key in list(os.environ):
        if key not in keep:
            del os.environ[key]

    def offline(event, _args):
        if event in ('socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname'):
            raise AssertionError(f'Unexpected network operation: {event}')

    sys.addaudithook(offline)
    scratch = REPO / '.local'
    scratch.mkdir(exist_ok=True)
    if args.cache_child:
        fixture = args.cache_child.resolve()
        assert fixture.parent == scratch.resolve() and fixture.name.startswith('m0-')
        home = isolate(fixture)
        assert (home / 'config.yaml').is_file()
        from agent import account_usage_cache as cache
        from hermes_cli import kanban_db, plugins

        # Exercise the worker's inherited DB path as well as board slug resolution.
        os.environ['HERMES_KANBAN_DB'] = str(kanban_db.kanban_db_path(BOARD))
        assert all(cache.cached_account_usage(p) is None for p in PROVIDERS)
        plugins.discover_plugins()
        with patch.object(cache, 'refresh_account_usage_async', side_effect=AssertionError('Worker refreshed')) as fetch:
            create = pre('kanban_create', {'assignee': 'builder-a', 'body': 'Worker fixture'})
            assert create['assignee'] == 'builder-b' and 'weekly' in create['body'], create
            advisor = pre('delegate_task', {'tasks': [{'goal': 'Fixture', 'option': 'advisor-a'}]})
            assert advisor['tasks'][0]['option'] == 'advisor-b', advisor
            fetch.assert_not_called()
        assert all(cache.cached_account_usage(p) is None for p in PROVIDERS)
        print('Fresh worker: both cache slots empty; native create and model-scoped advisor routed from board.',
              flush=True)
        return
    with TemporaryDirectory(prefix='m0-', dir=scratch) as path:
        root = Path(path)
        home, stage = install_fixture(root)
        usage_probe(home)
        kanban_probe()
        child = [sys.executable, '-B', str(Path(__file__).resolve()), '--hermes-src', str(source),
                 '--cache-child', str(root)]
        if args.site_packages:
            child.extend(('--site-packages', str(args.site_packages.resolve())))
        subprocess.run(child, check=True, timeout=30)
        sys.path.insert(0, str(stage))
        notice_retirement_probe()
        if args.official_plugins:
            delegation_probe(args.official_plugins.resolve())
        from hermes_cli.plugins_cmd_catalog import cmd_validate

        # Invoke the same validator command implementation without the general
        # CLI bootstrap (a new packaged home can otherwise fetch defaults).
        # Apply the same audit guard to the validator's capability subprocess.
        (root / 'sitecustomize.py').write_text(
            'import sys\n'
            'def no_network(event, args):\n'
            '    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname"):\n'
            '        raise AssertionError("Network forbidden in M0")\n'
            'sys.addaudithook(no_network)\n', encoding='utf-8')
        os.environ['PYTHONPATH'] = os.pathsep.join(str(p) for p in (root, source, args.site_packages) if p)
        os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
        cmd_validate(str(stage), as_json=True)


if __name__ == '__main__':
    main()
