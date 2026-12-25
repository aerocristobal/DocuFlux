"""Steps for tests/features/capabilities/ocr_lifecycle/ (those not tagged @pending)."""
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from pytest_bdd import given, parsers, then, when

ADMIN_SECRET = 'test-admin-secret'


class _FakeRedis:
    """Just enough Redis for shared.surya_state."""

    def __init__(self):
        self.kv, self.h = {}, {}

    def get(self, k): return self.kv.get(k)
    def set(self, k, v, ex=None): self.kv[k] = v
    def delete(self, k): self.kv.pop(k, None)
    def hgetall(self, k): return dict(self.h.get(k, {}))
    def hget(self, k, f): return self.h.get(k, {}).get(f)
    def hset(self, k, mapping=None, **kw): self.h.setdefault(k, {}).update({a: str(b) for a, b in (mapping or {}).items()})


@pytest.fixture
def surya_redis(isolated_client):
    """Fake Redis behind web.app, with an admin secret configured."""
    import web.app as web_app
    fake = _FakeRedis()
    with patch.object(web_app, 'redis_client', fake), \
            patch.object(web_app.app_settings, 'admin_api_secret', SecretStr(ADMIN_SECRET)), \
            patch('web.app.check_disk_space', return_value=True):
        yield fake


@given(parsers.parse('an NVIDIA GPU with {gb:d} GB of memory is available'))
def _gpu(surya_redis, gb):
    from shared import surya_state
    surya_redis.kv[surya_state.GPU_STATUS_KEY] = 'available'
    surya_redis.h[surya_state.GPU_INFO_KEY] = {'vram_total': str(gb)}


@given('no GPU is available')
def _no_gpu(surya_redis):
    from shared import surya_state
    surya_redis.kv[surya_state.GPU_STATUS_KEY] = 'unavailable'


@given('I am signed in as an admin')
def _admin():
    """The admin secret is sent explicitly by the steps that need it."""


@given('the AI engine is running')
def _engine_running(surya_redis):
    from shared import surya_state
    surya_state.set_state(surya_redis, 'running')


@when('I open the OCR settings')
def _open_settings(bdd_client, surya_redis, ctx):
    ctx['status'] = bdd_client.get('/api/status/services').get_json()
    ctx['page'] = bdd_client.get('/').data.decode()


@when('I try to start the AI engine')
def _start_engine(bdd_client, surya_redis, ctx):
    ctx['response'] = bdd_client.post(
        '/api/v1/admin/surya', json={'action': 'load'},
        headers={'Authorization': f'Bearer {ADMIN_SECRET}'})


@then('the AI engine controls are shown')
def _controls_shown(ctx):
    assert ctx['status']['surya_supported'] is True


@then('the AI engine controls are hidden')
def _controls_hidden(ctx):
    assert ctx['status']['surya_supported'] is False


@then('I am told a GPU with at least 16 GB is needed')
def _hint(ctx):
    assert 'at least 16 GB' in ctx['page']


@then('I see that the AI engine is running')
def _sees_running(ctx):
    assert ctx['status']['surya_state'] == 'running'


@then('the request is refused')
def _refused(ctx):
    assert ctx['response'].status_code == 409


@then('the reason says no compatible GPU was found')
def _reason(ctx):
    assert 'no GPU' in ctx['response'].get_json()['error']


# ── Apple Silicon ────────────────────────────────────────────────────────────


@pytest.fixture
def mac(tmp_path):
    """A controller tick over fake Redis, with a stand-in for llama-server."""
    import importlib.util
    import pathlib
    import socket
    import sys

    import engines
    import fakeredis
    from shared import surya_state

    path = pathlib.Path(engines.__file__).with_name('main.py')
    spec = importlib.util.spec_from_file_location('surya_controller_main_bdd', path)
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    engine = engines.LlamaServerEngine('m', 'p', port=port)
    engine.command = lambda: [sys.executable, '-c', 'import time; time.sleep(60)']
    r = fakeredis.FakeStrictRedis(decode_responses=True)
    surya_state.set_ocr_settings(r, mode='on_demand', idle_timeout_min=15)
    yield {'engine': engine, 'tick': lambda now: controller.reconcile_once(engine, r, now=now),
           'want': lambda: surya_state.set_desired(r, 'running')}
    engine.stop()


@given("the Mac's AI engine is stopped")
def _mac_stopped(mac):
    assert mac['engine'].state() == 'exited'


@given("the Mac's AI engine was started by a conversion")
@when('a conversion asks for the AI engine')
def _mac_conversion(mac):
    mac['want']()
    mac['tick'](1000)
    assert mac['engine'].state() == 'running'


@when('no conversion has needed it for longer than the idle time')
def _mac_idle(mac):
    mac['tick'](1000 + 15 * 60 + 1)


@then(parsers.re(r"the Mac's AI engine is (?P<state>running|stopped)"))
def _mac_state(mac, state):
    assert mac['engine'].state() == {'running': 'running', 'stopped': 'exited'}[state]


@given('I have opted in to the external inference beta')
def _beta_opt_in(ctx):
    ctx['requested'] = 'auto'


@given('oMLX is running and reads accented text correctly')
def _omlx_good(ctx):
    from tests.support.fake_omlx import FakeOmlx
    ctx['omlx'] = FakeOmlx()


@given('oMLX is running but garbles accented text')
def _omlx_garbled(ctx):
    from tests.support.fake_omlx import FakeOmlx
    ctx['omlx'] = FakeOmlx(text='Le caf\ufffd de Z\ufffdrich')


def _mac_default_engine():
    """The engine run-mac.sh asks for when SURYA_ENGINE is unset."""
    import pathlib
    import re
    script = pathlib.Path(__file__).parents[3] / 'scripts' / 'run-mac.sh'
    return re.search(r'\$\{SURYA_ENGINE:-(\w+)\}', script.read_text()).group(1)


@when('DocuFlux chooses an AI engine')
def _choose_engine(ctx):
    import engines
    requested = ctx.get('requested') or _mac_default_engine()
    with patch.object(engines.urllib.request, 'urlopen', ctx['omlx']):
        ctx['engine'] = engines.resolve_engine(requested, {'OMLX_API_KEY': 'k', 'OMLX_MODEL': 'm'})


@then(parsers.re(r'(?P<name>oMLX|llama\.cpp) is chosen'))
def _engine_chosen(ctx, name):
    assert ctx['engine'] == {'oMLX': 'omlx', 'llama.cpp': 'llamacpp'}[name]


@then('oMLX was never contacted')
def _omlx_not_contacted(ctx):
    assert ctx['omlx'].calls == []


@then('only the OCR model was loaded and unloaded in oMLX')
def _omlx_untouched(ctx):
    changes = [path for method, path in ctx['omlx'].calls if method == 'POST' and 'completions' not in path]
    assert changes == ['/v1/models/m/load', '/v1/models/m/unload']


@given(parsers.parse('DocuFlux is running on an "{chip}" with {gb:d} GB of memory'))
def _mac_gpu(surya_redis, chip, gb):
    from shared import surya_state
    surya_redis.kv[surya_state.GPU_STATUS_KEY] = 'available'
    surya_redis.h[surya_state.GPU_INFO_KEY] = {'model': chip, 'vram_total': str(gb)}


@then(parsers.parse('the GPU is shown as "{chip}"'))
def _gpu_name(ctx, chip):
    assert ctx['status']['gpu_info']['model'] == chip
