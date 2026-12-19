"""Assert the production async startup path never loads gevent through our code.

Two layers of defense, both in subprocess scripts:

- A ``builtins.__import__`` guard watches every gevent import request issued
  through the import-statement path for the whole audited window — including
  ``sys.modules`` cache hits that never reach meta-path finders. The
  importlib family is covered separately because ``importlib.import_module``
  and ``importlib.reload`` resolve via ``_bootstrap._gcd_import`` and never
  call ``builtins.__import__``: both are wrapped (the gevent-relevant name
  is recorded before delegating), and a name-based meta-path recorder
  installed ahead of the real finders catches cold gevent loads regardless
  of entry point. Every record is attributed to the frame that issued the
  import (import machinery and the ddtrace exec_module wrapper are
  skipped). sentry_sdk and ddtrace import gevent on purpose to detect
  monkey-patching (upstream's documented allowance); ANY other attribution —
  osprey_worker, skywatch_plugins, or another third
  party — fails the audit.
- Negative controls use a subprocess-local synthetic gevent module after
  bootstrap. Plain imports, cached dynamic imports, and reloads must succeed
  and produce an osprey-attributed violation. Separate tests prove gevent is
  uninstalled. Recorder-blinding mutations must make the attribution controls fail.

What the audited window covers: configure_from_env with compose-shaped env,
the real ``osprey_async_plugin`` group (fork glue), the REAL output-sink
constructors, compile of the configured ruleset (``OSPREY_RULES_PATH``;
default ``example_rules``, the exemplar the compose stack boots by default),
Kafka input-stream construction,
and one action executed end-to-end through the configured UDFs and pushed
through the output sinks — so lazy imports fired by the first
classify/poll-equivalent path are inside the window too.

Only network boundaries are stubbed: ``clickhouse_connect.get_client``
(schema query + inserts go to a fake client), ``kafka.KafkaConsumer``
(its constructor is the broker boundary), and the Bluesky/Ozone HTTP session
(``requests.Session.request``/``send`` fail fast — live endpoints can trip
long rate-limit backoffs). Residual gap, documented: the
OzoneLabelSink constructor runs its real code, but OzoneClient fails open on
absent OSPREY_BLUESKY_* credentials and the sink's push path guards on the
missing client — the live Ozone HTTP boundary is exercised by the compose
smoke instead. Rules that need live Redis/Postgres produce captured per-node
errors; the audit asserts execution and sink delivery, not rule outcomes.

Allowance detail: gevent's own submodule imports (``site-packages/gevent/…``)
are part of gevent initializing itself once some caller imports it; every
caller is judged separately, so an allowance there still catches any
osprey/skywatch or other third-party trigger.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

_TESTS_DIR = Path(__file__).parent
_MEMBER_ROOT = _TESTS_DIR.parents[3]
_WORKSPACE_ROOT = _TESTS_DIR.parents[4]

# Rules entry point selection: OSPREY_RULES_PATH (same variable the compose
# stack and entrypoint.sh use) resolved against the workspace root, default
# 'example_rules' (the tracked public exemplar the worker itself defaults to).
_RULES_PATH_ENV = 'OSPREY_RULES_PATH'
_DEFAULT_RULES_DIR = 'example_rules'


def _resolve_rules_path() -> Path:
    """Resolve the rules entry-point directory for the audit subprocess."""
    configured = os.environ.get(_RULES_PATH_ENV)
    if configured is None:
        return _WORKSPACE_ROOT / _DEFAULT_RULES_DIR
    candidate = Path(configured)
    return candidate if candidate.is_absolute() else _WORKSPACE_ROOT / candidate


def _rules_path_is_usable(path: Path) -> bool:
    """A rules directory is usable when its main.sml entry point exists and is non-empty.

    An existing-but-empty directory must not pass a directory-existence
    check; the entry point is the contract Require chains hang off.
    """
    entry_point = path / 'main.sml'
    try:
        return entry_point.is_file() and entry_point.stat().st_size > 0
    except OSError:
        return False


# Paths containing any of these fragments are always violations.
_OUR_CODE_FRAGMENTS = (
    '/osprey_worker/src/',
    '/skywatch_plugins/src/',
)

_SUBPROCESS_SCRIPT = dedent(
    """
    import asyncio
    import builtins
    import importlib
    import importlib.abc
    import importlib.util
    import json
    import os
    import sys
    from datetime import datetime, timezone

    RESULT = {
        'ok': False,
        'gevent_imports': [],
        'violation': None,
        'plugin_udf_count': 0,
        'plugins': [],
        'sinks': [],
        'action_executed': False,
        'result_pushed': False,
        'error': None,
    }

    # Compose-shaped env with dummy hosts/values; live I/O stays behind the
    # boundary stubs below (and behind captured per-node errors for rules
    # that need Redis/Postgres).
    os.environ.setdefault('POSTGRES_HOSTS', '{"osprey_db":"postgresql://x:x@localhost:1/osprey"}')
    os.environ.setdefault('OSPREY_KAFKA_BOOTSTRAP_SERVERS', '["localhost:1"]')
    os.environ.setdefault('OSPREY_KAFKA_INPUT_STREAM_TOPIC', 'osprey.actions_input')
    os.environ.setdefault('OSPREY_KAFKA_GROUP_ID', 'osprey-workers')
    os.environ.setdefault('OSPREY_KAFKA_OUTPUT_SINK', 'False')
    os.environ.setdefault('OSPREY_CLICKHOUSE_HOST', 'localhost')
    os.environ.setdefault('OSPREY_CLICKHOUSE_PORT', '1')
    os.environ.setdefault('OSPREY_REDIS_HOST', 'localhost')
    os.environ.setdefault('OSPREY_REDIS_PORT', '1')
    os.environ.setdefault('OSPREY_BLUESKY_IDENTIFIER', 'dummy-identifier')
    os.environ.setdefault('OSPREY_BLUESKY_PASSWORD', 'dummy-password')
    os.environ.setdefault('OSPREY_SHIELD_API_KEY', 'dummy-key')
    # start_http(0) binds an ephemeral port so parallel runs cannot conflict.
    os.environ.setdefault('OSPREY_PROM_METRICS_PORT', '0')
    os.environ.setdefault('OSPREY_PROM_METRICS_ADDR', '127.0.0.1')


    _OWN_FILE = globals().get('__file__', '<stdin>')

    def _immediate_caller(start_frame) -> str:
        import inspect

        frame = start_frame if start_frame is not None else inspect.currentframe()
        # Walk past this script's own frames, import machinery, and the
        # ddtrace exec_module wrapper, to the frame that issued the import.
        while frame is not None:
            filename = frame.f_code.co_filename
            if filename == _OWN_FILE or filename.startswith('<'):
                frame = frame.f_back
                continue
            if '/importlib/' in filename:
                frame = frame.f_back
                continue
            if filename.endswith('/ddtrace/internal/module.py'):
                frame = frame.f_back
                continue
            return filename
        return '<unknown>'


    class ImportGuard:
        '''First net: record every gevent import request issued through the
        import-statement path, cached (sys.modules) hits included — the gap
        a meta-path-only tracker cannot see.
        '''

        def __init__(self, record) -> None:
            self._record = record
            self._original = builtins.__import__

        def __call__(self, name, globals=None, locals=None, fromlist=(), level=0):
            module = self._original(name, globals, locals, fromlist, level)
            if name == 'gevent' or name.startswith('gevent.'):
                import inspect

                self._record('import', name, _immediate_caller(inspect.currentframe().f_back))
            return module


    class ColdLoadRecorder(importlib.abc.MetaPathFinder):
        '''Second net: record cold gevent module loads by name, regardless of
        which entry point (import statement, importlib.import_module,
        importlib.reload) materialized them. Installed ahead of the real
        finders; never decides anything itself.
        '''

        def __init__(self, record) -> None:
            self._record = record

        def find_spec(self, fullname, path=None, target=None):
            if fullname == 'gevent' or fullname.startswith('gevent.'):
                import inspect

                self._record('meta_path', fullname, _immediate_caller(inspect.currentframe()))
            return None


    def _install_importlib_wrappers(record) -> None:
        '''Third net: wrap importlib.import_module and importlib.reload.

        Both resolve via _bootstrap._gcd_import and never call
        builtins.__import__, so without these wrappers an osprey-attributed
        dynamic import or reload passes the audit unnoticed. The gevent-
        relevant name is recorded before delegating.
        '''
        import importlib

        original_import_module = importlib.import_module
        original_reload = importlib.reload

        def _guarded_import_module(name, package=None):
            if name == 'gevent' or name.startswith('gevent.'):
                import inspect

                record('import_module', name, _immediate_caller(inspect.currentframe().f_back))
            return original_import_module(name, package)

        def _guarded_reload(module):
            name = getattr(module, '__name__', '')
            if name == 'gevent' or name.startswith('gevent.'):
                import inspect

                record('reload', name, _immediate_caller(inspect.currentframe().f_back))
            return original_reload(module)

        importlib.import_module = _guarded_import_module
        importlib.reload = _guarded_reload


    def main() -> int:
        gevent_imports = []

        def record(channel: str, name: str, importer: str) -> None:
            gevent_imports.append({'channel': channel, 'name': name, 'importer': importer})

        guard = ImportGuard(record)
        builtins.__import__ = guard
        sys.meta_path.insert(0, ColdLoadRecorder(record))
        _install_importlib_wrappers(record)

        try:
            # Stub ONLY the network boundaries; constructor code runs for real.
            import clickhouse_connect

            class _FakeQueryResult:
                result_rows = []

            class _FakeClient:
                def query(self, query_string):
                    return _FakeQueryResult()

                def insert(self, *args, **kwargs):
                    pass

                def command(self, *args, **kwargs):
                    return []

            clickhouse_connect.get_client = lambda **kwargs: _FakeClient()

            import kafka

            class _FakeConsumer:
                def __init__(self, *args, **kwargs):
                    pass

            kafka.KafkaConsumer = _FakeConsumer

            # Third network boundary: the Bluesky/Ozone HTTP session. Without
            # this, dummy credentials hit bsky.social and can trip long
            # rate-limit backoffs; failing fast keeps the audit deterministic.
            import requests

            def _no_network(*args, **kwargs):
                raise ConnectionError('audit: network disabled')

            requests.Session.request = _no_network
            requests.Session.send = _no_network

            from osprey.async_worker.cli.main import (
                AsyncStaticInputStream,
                bootstrap_plugin_engine,
                build_kafka_input_stream,
            )
            from osprey.async_worker.adaptor.plugin_manager import plugin_manager
            from osprey.async_worker.executor import execute
            from osprey.async_worker.sinks.sink.rules_sink import AsyncRulesSink
            from osprey.engine.executor.execution_context import Action

            from osprey.worker.lib.singletons import CONFIG

            CONFIG.instance().configure_from_env()

            engine, udf_helpers, output_sink = bootstrap_plugin_engine(
                rules_path=os.environ['AUDIT_RULES_PATH']
            )
            sink = AsyncRulesSink(
                engine=engine,
                input_stream=AsyncStaticInputStream([]),
                output_sink=output_sink,
                udf_helpers=udf_helpers,
            )

            build_kafka_input_stream(
                topic='osprey.actions_input',
                bootstrap_servers='localhost:1',
                group_id='osprey-workers',
                offset_reset='latest',
            )

            plugin_udf_count = sum(len(result) for result in plugin_manager.hook.register_udfs())
            RESULT['plugin_udf_count'] = plugin_udf_count
            RESULT['plugins'] = [name for name, _plugin in plugin_manager.list_name_plugin()]
            RESULT['sinks'] = [type(inner).__name__ for inner in getattr(output_sink, '_sinks', [])]

            async def run_one_action() -> None:
                action = Action(
                    action_id=990001,
                    action_name='create_post',
                    data={
                        'action_name': 'create_post',
                        'user_id': 'audit_user',
                        'ip_address': '127.0.0.1',
                        'event_type': 'create_post',
                        'post': {'text': 'audit probe post hello world'},
                    },
                    timestamp=datetime.now(timezone.utc),
                )
                result = await execute(engine.execution_graph, udf_helpers, action, max_concurrent=2)
                RESULT['action_executed'] = True
                await output_sink.push(result)
                RESULT['result_pushed'] = True

            injection = os.environ.get('AUDIT_INJECT', '')
            if injection:
                class SyntheticGevent(importlib.abc.MetaPathFinder, importlib.abc.Loader):
                    def find_spec(self, fullname, path=None, target=None):
                        if fullname in ('gevent', 'gevent.pool'):
                            return importlib.util.spec_from_loader(fullname, self, is_package=fullname == 'gevent')
                        return None

                    def create_module(self, spec):
                        return None

                    def exec_module(self, module):
                        module.audit_load_count = getattr(module, 'audit_load_count', 0) + 1

                # Seed the cache without an import request. Reload must still execute the loader.
                loader = SyntheticGevent()
                sys.meta_path.append(loader)
                spec = loader.find_spec('gevent')
                module = importlib.util.module_from_spec(spec)
                loader.exec_module(module)
                sys.modules['gevent'] = module
                injected_path = '/osprey_worker/src/osprey/worker/audit_injected_forbidden.py'
                if injection == 'plain':
                    exec(compile('import gevent\\nimport gevent.pool', injected_path, 'exec'))
                elif injection == 'dynamic':
                    exec(compile('import importlib\\nimportlib.import_module("gevent")', injected_path, 'exec'))
                elif injection == 'reload':
                    exec(compile('import importlib, sys\\nimportlib.reload(sys.modules["gevent"])', injected_path, 'exec'))

                RESULT['injection_completed'] = True
                RESULT['synthetic_load_count'] = module.audit_load_count

            asyncio.run(run_one_action())

            RESULT['ok'] = True
        except Exception as error:  # noqa: BLE001
            import traceback as tb

            RESULT['error'] = f'{type(error).__name__}: {error}'
            RESULT['error_traceback'] = tb.format_exc()

        def _is_allowed(importer: str) -> bool:
            if '/sentry_sdk/' in importer or '/ddtrace/' in importer:
                return True
            # gevent initializing its own internals — it only loads because a
            # caller above imported it, and every such caller is judged too.
            return 'site-packages/gevent/' in importer

        offenders = [entry for entry in gevent_imports if not _is_allowed(entry['importer'])]
        RESULT['gevent_imports'] = gevent_imports
        RESULT['violation'] = offenders[0] if offenders else None

        print(json.dumps(RESULT))
        return 0


    if __name__ == '__main__':
        raise SystemExit(main())
    """
)


def _run_audit_script(inject: str = '') -> dict:
    env = {**os.environ, 'AUDIT_RULES_PATH': str(_resolve_rules_path())}
    if inject:
        env['AUDIT_INJECT'] = inject
    proc = subprocess.run(
        [sys.executable, '-c', _SUBPROCESS_SCRIPT],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
        cwd=str(_WORKSPACE_ROOT),
    )

    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith('{')]
    if proc.returncode != 0 or not lines:
        message = (
            'audit subprocess did not produce a JSON result\n'
            f'returncode: {proc.returncode}\nstdout: {proc.stdout[-2000:]}\nstderr: {proc.stderr[-2000:]}'
        )
        raise AssertionError(message)
    return json.loads(lines[-1])


def test_production_startup_is_gevent_free() -> None:
    """Every gevent import in the audited window must be sentry_sdk/ddtrace detection."""
    rules_path = _resolve_rules_path()
    if not _rules_path_is_usable(rules_path):
        if os.environ.get(_RULES_PATH_ENV) is not None:
            # Explicitly configured unusable path: fail, never silently
            # degrade — public CI sets OSPREY_RULES_PATH=example_rules and
            # must catch a broken exemplar here.
            raise AssertionError(
                f'OSPREY_RULES_PATH={os.environ[_RULES_PATH_ENV]!r} resolves to '
                f'{rules_path}, which has no non-empty main.sml — explicitly '
                'configured rules must compile, not silently degrade'
            )
        pytest.skip(
            f'default rules directory {rules_path} has no non-empty main.sml (ruleset not checked out)'
        )
    result = _run_audit_script()

    if result['error']:
        raise AssertionError(f'audited bootstrap raised: {result["error"]}\n{result.get("error_traceback", "")}')

    violation = result['violation']
    if violation is not None:
        imports_summary = json.dumps(result['gevent_imports'])
        raise AssertionError(
            f'gevent import attributed outside the sentry_sdk/ddtrace allowance: {violation}\n'
            f'all gevent imports: {imports_summary}'
        )
    assert result['gevent_imports'], (
        'no gevent imports recorded at all — the guard or the sentry detection import did not run'
    )

    # The audited window must actually cover the production path.
    assert result['plugin_udf_count'] > 0, f'no plugin UDFs registered; plugins: {result["plugins"]}'
    assert 'register_async_plugins' in result['plugins'], f'fork glue not loaded; plugins: {result["plugins"]}'
    assert 'AsyncClickhouseExecutionResultsSink' in result['sinks'] and 'AsyncOzoneLabelSink' in result['sinks'], (
        f'native async sinks not wired: {result["sinks"]}'
    )
    assert result['action_executed'], 'the audited action did not execute'
    assert result['result_pushed'], 'the executed result did not reach the output sinks'


def _assert_injected_import_is_attributed(result: dict, injection: str) -> None:
    assert result['error'] is None, result
    assert result['injection_completed'], result
    assert result['synthetic_load_count'] == (2 if injection == 'reload' else 1), result
    channel = {'plain': 'import', 'dynamic': 'import_module', 'reload': 'reload'}[injection]
    assert any(
        entry['channel'] == channel and entry['name'] == 'gevent' and '/osprey_worker/src/' in entry['importer']
        for entry in result['gevent_imports']
    ), f'missing osprey-attributed {channel} violation: {result}'
    assert result['violation'] is not None, result


@pytest.mark.parametrize('injection', ['plain', 'dynamic', 'reload'])
def test_injected_gevent_import_is_attributed(injection: str) -> None:
    _assert_injected_import_is_attributed(_run_audit_script(inject=injection), injection)


@pytest.mark.parametrize('injection', ['plain', 'dynamic', 'reload'])
@pytest.mark.parametrize('recorder', ['allowance_only', 'disabled'])
def test_injected_controls_reject_blind_recorder(
    injection: str, recorder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    append = "gevent_imports.append({'channel': channel, 'name': name, 'importer': importer})"
    replacement = (
        "if '/sentry_sdk/' in importer or '/ddtrace/' in importer: " + append
        if recorder == 'allowance_only'
        else 'pass'
    )
    assert _SUBPROCESS_SCRIPT.count(append) == 1
    monkeypatch.setitem(globals(), '_SUBPROCESS_SCRIPT', _SUBPROCESS_SCRIPT.replace(append, replacement))
    result = _run_audit_script(inject=injection)
    assert result['error'] is None, result
    assert result['injection_completed'], result
    with pytest.raises(AssertionError, match='missing osprey-attributed'):
        _assert_injected_import_is_attributed(result, injection)


@pytest.mark.parametrize('statement', ['import gevent', 'import gevent.pool', 'importlib.import_module("gevent")'])
def test_gevent_is_uninstalled(statement: str) -> None:
    proc = subprocess.run(
        [sys.executable, '-c', 'import importlib\n' + statement],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(_WORKSPACE_ROOT),
    )
    assert proc.returncode != 0
    assert "ModuleNotFoundError: No module named 'gevent'" in proc.stderr, proc.stderr


# ============================================================================
# Rules-path selection (OSPREY_RULES_PATH) unit tests
# ============================================================================


def test_rules_path_missing_directory_is_unusable(tmp_path: Path) -> None:
    """A rules path that does not exist is unusable (guard must skip/fail, not pass)."""
    assert not _rules_path_is_usable(tmp_path / 'does-not-exist')


def test_rules_path_empty_directory_is_unusable(tmp_path: Path) -> None:
    """An existing-but-empty directory — e.g. a stale or wiped rules checkout — is unusable."""
    empty_dir = tmp_path / 'empty-rules'
    empty_dir.mkdir()
    assert empty_dir.is_dir()
    assert not _rules_path_is_usable(empty_dir)


def test_rules_path_usable_example_rules_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """OSPREY_RULES_PATH=example_rules resolves to the tracked exemplar and is usable."""
    monkeypatch.setenv(_RULES_PATH_ENV, 'example_rules')
    resolved = _resolve_rules_path()
    assert resolved == _WORKSPACE_ROOT / 'example_rules'
    assert _rules_path_is_usable(resolved), (
        f'{resolved} must carry a non-empty main.sml — the public CI contract '
        'and the audit test depend on the exemplar compiling'
    )


def test_rules_path_defaults_to_example_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without OSPREY_RULES_PATH the tracked public exemplar is the default,
    matching the compose stack and entrypoint.sh. The exemplar is tracked, so
    it must be usable — a missing entry point would silently skip the audit."""
    monkeypatch.delenv(_RULES_PATH_ENV, raising=False)
    resolved = _resolve_rules_path()
    assert resolved == _WORKSPACE_ROOT / _DEFAULT_RULES_DIR
    assert _rules_path_is_usable(resolved), (
        f'{resolved} must carry a non-empty main.sml — the audit runs against '
        'the tracked exemplar by default instead of skipping'
    )
