"""Capture pipeline reliability: web routes and worker tasks against one fake Redis.

The other capture tests mock Redis, so each side agrees with its own mocks. These run the
real routes, then hand what they stored to the real worker tasks — the only way to notice
that one side writes a field the other never reads.
"""
import base64
import io
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import fakeredis
import pytest

import tasks
import web.app as web_app

pytestmark = [pytest.mark.integration, pytest.mark.capture]

PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
)
PNG_URL = 'data:image/png;base64,' + base64.b64encode(PNG).decode()
SHOT = {'filename': 'shot.png', 'b64': PNG_URL, 'is_screenshot': True}


@pytest.fixture
def stack(client, monkeypatch):
    """Web client and worker sharing one fake Redis, storage, and a recorded task queue."""
    r = fakeredis.FakeRedis(decode_responses=True)
    queue = []

    def send_task(name, args=None, kwargs=None, queue=None, countdown=None):
        sent.append({'name': name, 'args': args or [], 'kwargs': kwargs or {},
                     'queue': queue, 'countdown': countdown})

    sent = queue
    fake_celery = MagicMock()
    fake_celery.send_task.side_effect = send_task

    def update(job_id, updates):
        r.hset(f'job:{job_id}', mapping=updates)

    monkeypatch.setattr(web_app, 'redis_client', r)
    monkeypatch.setattr(web_app, 'celery', fake_celery)
    monkeypatch.setattr(web_app, 'update_job_metadata', update)
    monkeypatch.setattr(web_app, 'get_job_metadata', lambda j: r.hgetall(f'job:{j}'))
    monkeypatch.setattr(tasks, 'redis_client', r)
    monkeypatch.setattr(tasks, 'storage', web_app.storage)
    monkeypatch.setattr(tasks, 'update_job_metadata', update)
    monkeypatch.setattr(tasks.celery, 'send_task', send_task, raising=False)
    return MagicMock(client=client, redis=r, sent=sent, storage=web_app.storage)


@pytest.fixture
def tesseract():
    """Worker without Marker (worker-light): Tesseract returns numbered text per image."""
    counter = iter(range(1, 1000))
    fake = MagicMock()
    fake.image_to_string.side_effect = lambda *a, **k: f'ocr text {next(counter)}'
    with patch.dict(sys.modules, {'pytesseract': fake, 'marker.converters.pdf': None}):
        yield fake


def start(stack, **body):
    data = stack.client.post('/api/v1/capture/sessions', json={'title': 'Book', **body}).get_json()
    return data['session_id'], data['job_id']


def add(stack, sid, **page):
    return stack.client.post(f'/api/v1/capture/sessions/{sid}/pages', json=page)


def finish(stack, sid):
    return stack.client.post(f'/api/v1/capture/sessions/{sid}/finish')


def status(stack, sid):
    return stack.client.get(f'/api/v1/capture/sessions/{sid}/status').get_json()


def work(stack, limit=50):
    """Run queued tasks in order until the queue is empty."""
    for _ in range(limit):
        if not stack.sent:
            return
        t = stack.sent.pop(0)
        getattr(tasks, t['name'].split('.')[1])(*t['args'], **t['kwargs'])
    raise AssertionError(f'tasks never settled: {stack.sent}')


def output(stack, job_id, name='Book.md'):
    return stack.storage.read_file(job_id, name).decode()


# ── images uploaded separately ────────────────────────────────────────────────

def upload(stack, sid, data=PNG, **form):
    return stack.client.post(
        f'/api/v1/capture/sessions/{sid}/images',
        data={'image': (io.BytesIO(data), 'big.png'), **form},
        content_type='multipart/form-data',
    ).get_json()['image_ref']


def test_separately_uploaded_image_reaches_the_document(stack):
    sid, job = start(stack)
    ref = upload(stack, sid)
    add(stack, sid, text='Look: ![fig](big.png) and plenty of other text on this page.',
        images=[{'filename': 'big.png', 'ref': ref, 'alt': 'fig'}])
    finish(stack, sid)
    work(stack)
    assert '![fig](images/big.png)' in output(stack, job)
    assert stack.storage.read_file(job, 'images/big.png') == PNG


@pytest.mark.parametrize('ref', ['../../../etc/passwd', 'images/../../x.png', '/etc/passwd', 7])
def test_image_ref_cannot_escape_the_job(stack, ref):
    sid, job = start(stack)
    add(stack, sid, text='A page with enough text to be treated as a text page, really.',
        images=[{'filename': 'x.png', 'ref': ref}])
    finish(stack, sid)
    work(stack)
    assert not stack.storage.file_exists(job, 'images/x.png')


def test_same_image_name_on_two_pages_keeps_both(stack):
    """The Percipio extractor restarts at percipio_img_0.png on every page."""
    sid, job = start(stack)
    for n, data in enumerate((PNG, PNG + b'different')):
        url = 'data:image/png;base64,' + base64.b64encode(data).decode()
        add(stack, sid, page_sequence=n, text=f'Page {n} ' + 'words ' * 20,
            images=[{'filename': 'percipio_img_0.png', 'b64': url}])
    finish(stack, sid)
    work(stack)
    images = [f for f in stack.storage.list_files(job) if f.startswith('images/')]
    assert len(images) == 2
    text = output(stack, job)
    assert all(f'({i})' in text for i in images)


# ── OCR without being asked ───────────────────────────────────────────────────

def test_screenshot_only_pages_are_read_without_force_ocr(stack, tesseract):
    sid, job = start(stack)
    add(stack, sid, page_sequence=1, text='First page typed text. ' * 5)
    add(stack, sid, page_sequence=2, text='', images=[SHOT])
    add(stack, sid, page_sequence=3, text='Third page typed text. ' * 5)
    finish(stack, sid)
    work(stack)
    text = output(stack, job)
    assert text.index('First page') < text.index('ocr text 1') < text.index('Third page')


def test_force_ocr_keeps_the_text_of_pages_that_have_no_image(stack, tesseract):
    sid, job = start(stack, force_ocr=True)
    add(stack, sid, page_sequence=1, text='Typed text that has no picture at all. ' * 3)
    add(stack, sid, page_sequence=2, text='', images=[SHOT])
    finish(stack, sid)
    work(stack)
    text = output(stack, job)
    assert 'Typed text that has no picture' in text and 'ocr text 1' in text


@pytest.mark.parametrize('gpu,mode,lane', [
    ('24', 'on_demand', 'gpu'),
    ('24', 'cpu_only', 'default'),
    (None, 'on_demand', 'default'),
])
def test_ocr_goes_to_a_worker_that_can_do_it(stack, gpu, mode, lane):
    if gpu:
        stack.redis.set('marker:gpu_status', 'available')
        stack.redis.hset('marker:gpu_info', 'vram_total', gpu)
    stack.redis.hset('settings:ocr', 'mode', mode)
    sid, _ = start(stack)
    add(stack, sid, text='', images=[SHOT])
    finish(stack, sid)
    batch = next(t for t in stack.sent if t['name'] == 'tasks.process_capture_batch')
    assert batch['queue'] == lane
    assert stack.redis.get('surya:desired') == ('running' if lane == 'gpu' else None)


def _give_gpu(stack):
    stack.redis.set('marker:gpu_status', 'available')
    stack.redis.hset('marker:gpu_info', 'vram_total', '24')


def _lanes(stack):
    return [t['queue'] for t in stack.sent if t['name'] == 'tasks.process_capture_batch']


@pytest.mark.parametrize('engine,lane', [('auto', 'gpu'), ('gpu', 'gpu'), ('basic', 'default'), ('nonsense', 'gpu')])
def test_the_ocr_engine_can_be_chosen(stack, engine, lane):
    _give_gpu(stack)
    sid, _ = start(stack, ocr_engine=engine)
    add(stack, sid, text='', images=[SHOT])
    finish(stack, sid)
    assert _lanes(stack) == [lane]


def test_choosing_the_gpu_is_refused_where_there_is_none(stack):
    response = stack.client.post('/api/v1/capture/sessions', json={'title': 'B', 'ocr_engine': 'gpu'})
    assert response.status_code == 409
    assert 'GPU' in response.get_json()['error']
    assert not list(stack.redis.scan_iter('capture:session:*'))


def test_health_says_whether_gpu_ocr_can_be_chosen(stack):
    def offered():
        return stack.client.get('/api/v1/capture/health').get_json()['gpu_ocr']
    assert offered() is False
    _give_gpu(stack)
    assert offered() is True
    stack.redis.hset('settings:ocr', 'mode', 'cpu_only')
    assert offered() is False


def test_an_engine_that_will_not_start_is_not_offered_or_waited_for(stack):
    _give_gpu(stack)
    sid, _ = start(stack)
    stack.redis.set('surya:state', 'error')
    assert stack.client.get('/api/v1/capture/health').get_json()['gpu_ocr'] is False
    add(stack, sid, text='', images=[SHOT])
    finish(stack, sid)
    assert _lanes(stack) == ['default']


def test_losing_the_gpu_part_way_is_reported(stack, tesseract):
    _give_gpu(stack)
    sid, job = start(stack, ocr_engine='gpu')
    stack.redis.delete('marker:gpu_status')
    add(stack, sid, text='', images=[SHOT])
    finish(stack, sid)
    work(stack)
    assert 'ocr text 1' in output(stack, job)
    assert 'GPU' in stack.redis.hget(f'job:{job}', 'batch_warnings')


def test_gpu_batches_are_small_enough_to_finish_in_time(stack):
    _give_gpu(stack)
    sid, _ = start(stack, ocr_engine='gpu')
    for n in range(1, 18):
        add(stack, sid, page_sequence=n, text='', images=[SHOT])
    finish(stack, sid)
    spans = [t['args'][3:5] for t in stack.sent if t['name'] == 'tasks.process_capture_batch']
    assert spans == [[0, 8], [8, 16], [16, 17]]


def test_marker_batches_run_inside_a_surya_session(stack, monkeypatch):
    session = MagicMock(side_effect=lambda *a: nullcontext())
    monkeypatch.setattr('tasks.surya_lifecycle.inference_session', session)
    sys.modules['marker.output'].text_from_rendered.return_value = ('marker text', {}, {})
    sid, job = start(stack)
    add(stack, sid, text='', images=[SHOT])
    finish(stack, sid)
    with patch.object(tasks, 'get_model_dict', return_value={}):
        work(stack)
    session.assert_called()
    options = sys.modules['marker.converters.pdf'].PdfConverter.call_args.kwargs
    assert options['renderer'] == 'tasks.marker_renderer.CaptureRenderer'
    assert options['config']['IgnoreTextProcessor_common_element_min_blocks'] > web_app.app_settings.max_capture_pages
    assert 'marker text' in output(stack, job)


# ── assembly waits for batches ────────────────────────────────────────────────

def test_assembly_waits_for_a_batch_on_another_worker(stack, tesseract):
    sid, job = start(stack)
    add(stack, sid, text='', images=[SHOT])
    finish(stack, sid)
    batch, assemble = stack.sent
    stack.sent.clear()

    tasks.assemble_capture_session(*assemble['args'])
    assert [t['name'] for t in stack.sent] == ['tasks.assemble_capture_session']
    assert stack.sent[0]['countdown'] > 0
    assert stack.redis.hget(f'job:{job}', 'status') == 'PROCESSING'

    tasks.process_capture_batch(*batch['args'])
    work(stack)
    assert 'ocr text 1' in output(stack, job)


def test_assembly_keeps_waiting_as_long_as_batches_are_finishing(stack, tesseract, monkeypatch):
    monkeypatch.setattr('tasks.capture.BATCH_WAIT_ATTEMPTS', 2)
    monkeypatch.setattr(web_app.app_settings, 'capture_batch_size', 1)
    sid, job = start(stack)
    for n in range(1, 6):
        add(stack, sid, page_sequence=n, text='', images=[SHOT])
    finish(stack, sid)
    batches, assemble = stack.sent[:-1], stack.sent[-1]
    for batch in batches:            # each takes nearly as long as assembly will wait for one
        for _ in range(2):
            stack.sent.clear()
            tasks.assemble_capture_session(*assemble['args'], **assemble['kwargs'])
            assemble, = stack.sent
        tasks.process_capture_batch(*batch['args'])
    stack.sent.clear()
    tasks.assemble_capture_session(*assemble['args'], **assemble['kwargs'])
    assert 'failed' not in output(stack, job) and 'ocr text 5' in output(stack, job)


def test_assembly_gives_up_on_a_lost_batch_and_says_so(stack, tesseract, monkeypatch):
    monkeypatch.setattr('tasks.capture.BATCH_WAIT_ATTEMPTS', 2)
    monkeypatch.setattr(web_app.app_settings, 'capture_batch_size', 1)
    sid, job = start(stack)
    add(stack, sid, page_sequence=1, text='', images=[SHOT])
    add(stack, sid, page_sequence=2, text='', images=[SHOT])
    finish(stack, sid)
    stack.sent.pop(0)  # the first batch vanishes
    work(stack)
    assert 'Batch 0 failed' in output(stack, job)
    assert '1 batch' in stack.redis.hget(f'job:{job}', 'batch_warnings')


def test_the_header_survives_any_title(stack):
    import yaml
    title = 'Unbundling: APIs, "Optionality" & #1 – a \\ Café'
    sid, job = start(stack, title=title, source_url='https://a.test/?q=1#x')
    add(stack, sid, text='Typed text that is long enough to be used as it is. ' * 2)
    finish(stack, sid)
    work(stack)
    name, = [f for f in stack.storage.list_files(job, folder='output') if f.endswith('.md')]
    header = yaml.safe_load(output(stack, job, name).split('---')[1])
    # The route escapes HTML in titles, so compare with what the session holds.
    stored = stack.redis.hget(f'capture:session:{sid}', 'title')
    assert header == {'title': stored, 'source': 'https://a.test/?q=1#x', 'pages': 1}


# ── order, duplicates, concurrency ────────────────────────────────────────────

def test_pages_follow_capture_sequence_not_arrival_or_hint(stack):
    sid, job = start(stack)
    for seq, hint in ((12, 0), (10, 7), (11, 0)):
        add(stack, sid, page_sequence=seq, page_hint=hint, text=f'page-{seq} ' + 'word ' * 20)
    finish(stack, sid)
    work(stack)
    text = output(stack, job)
    assert text.index('page-10') < text.index('page-11') < text.index('page-12')


def test_concurrent_submits_lose_and_duplicate_nothing(stack):
    sid, _ = start(stack)

    def submit(seq):
        with web_app.app.test_client() as c:
            r = c.post(f'/api/v1/capture/sessions/{sid}/pages',
                       json={'page_sequence': seq, 'text': f'p{seq}'})
            assert r.status_code == 200

    threads = [threading.Thread(target=submit, args=(s,)) for s in list(range(10)) * 2]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert status(stack, sid)['page_count'] == 10
    assert stack.redis.llen(f'capture:session:{sid}:pages') == 10


def test_resending_the_last_page_at_the_limit_is_a_duplicate_not_an_error(stack, monkeypatch):
    monkeypatch.setattr(web_app.app_settings, 'max_capture_pages', 1)
    sid, _ = start(stack)
    add(stack, sid, page_sequence=1, text='only')
    assert add(stack, sid, page_sequence=1, text='only').get_json()['status'] == 'duplicate'
    assert add(stack, sid, page_sequence=2, text='more').status_code == 422


def test_malformed_images_are_refused(stack):
    sid, _ = start(stack)
    assert add(stack, sid, text='x', images='nope').status_code == 400
    assert add(stack, sid, text='x', images=[1]).status_code == 400


# ── retry after failure ───────────────────────────────────────────────────────

def _run_expecting_failure(stack):
    with pytest.raises(Exception):
        work(stack)
    stack.sent.clear()


def test_a_failed_conversion_can_be_finished_again(stack, tesseract):
    sid, job = start(stack, to_format='docx')
    add(stack, sid, page_sequence=1, text='', images=[SHOT])
    finish(stack, sid)
    with patch('subprocess.run', side_effect=subprocess.CalledProcessError(1, 'pandoc')):
        _run_expecting_failure(stack)
    state = status(stack, sid)
    assert (state['status'], state['job_status']) == ('failed', 'failure')
    assert state['error']
    assert add(stack, sid, text='late').status_code == 409

    assert finish(stack, sid).status_code == 202
    state = status(stack, sid)
    assert state['job_status'] == 'processing' and 'error' not in state
    assert stack.redis.ttl(f'job:{job}') > 3600

    def pandoc(cmd, **_):
        with open(cmd[-1], 'wb') as f:
            f.write(b'docx')
    with patch('subprocess.run', side_effect=pandoc):
        work(stack)
    assert status(stack, sid)['job_status'] == 'success'
    assert not stack.redis.exists(f'capture:session:{sid}:pages')


def test_finishing_again_reruns_only_the_failed_batches(stack, tesseract, monkeypatch):
    monkeypatch.setattr(web_app.app_settings, 'capture_batch_size', 1)
    sid, job = start(stack)
    add(stack, sid, page_sequence=1, text='', images=[SHOT])
    tesseract.image_to_string.side_effect = RuntimeError('no')
    _run_expecting_failure(stack)
    finish(stack, sid)
    _run_expecting_failure(stack)       # every batch failed: a failure, not an empty document
    assert status(stack, sid)['status'] == 'failed'

    tesseract.image_to_string.side_effect = lambda *a, **k: 'second time lucky'
    finish(stack, sid)
    assert [t['name'] for t in stack.sent] == [
        'tasks.process_capture_batch', 'tasks.assemble_capture_session']
    work(stack)
    assert 'second time lucky' in output(stack, job)
    assert 'batch_warnings' not in stack.redis.hgetall(f'job:{job}')


def test_redelivered_assembly_does_not_fail_a_finished_job(stack):
    sid, job = start(stack)
    add(stack, sid, text='enough text on this page to count as a page of text, yes')
    finish(stack, sid)
    task = stack.sent[-1]
    work(stack)
    tasks.assemble_capture_session(*task['args'])
    assert stack.redis.hget(f'job:{job}', 'status') == 'SUCCESS'


# ── status and health ─────────────────────────────────────────────────────────

def test_status_carries_everything_the_extension_needs(stack):
    sid, job = start(stack)
    assert status(stack, sid)['job_status'] == 'capturing'
    add(stack, sid, text='enough text on this page to count as a page of text, yes')
    finish(stack, sid)
    work(stack)
    s = status(stack, sid)
    assert (s['status'], s['job_status'], s['progress']) == ('finished', 'success', 100)
    # /api/v1/download needs an API key, which the extension does not have.
    assert s['download_url'] == f'/download/{job}'
    assert stack.client.get(s['download_url']).status_code == 200


def test_health_and_status_are_readable_cross_origin(stack):
    sid, _ = start(stack)
    for path in ('/api/v1/capture/health', f'/api/v1/capture/sessions/{sid}/status'):
        r = stack.client.get(path, headers={'Origin': 'chrome-extension://abcdef'})
        assert r.status_code == 200
        assert r.headers['Access-Control-Allow-Origin'] == 'chrome-extension://abcdef'
    assert r.get_json()['page_count'] == 0


def test_capture_files_are_tracked_for_cleanup(stack):
    _, job = start(stack)
    assert stack.redis.zscore('jobs:active', job) is not None
    assert stack.redis.ttl(f'job:{job}') > 0


def test_failed_capture_files_survive_long_enough_to_retry():
    now = time.time()
    meta = {'status': 'FAILURE', 'completed_at': str(now - 1200), 'from': 'capture'}
    args = (now, '/x', '/y', 300, 600, 3600, 3600, False)
    assert tasks._job_retention_decision('j', meta, *args)[0] is False
    assert tasks._job_retention_decision('j', {**meta, 'from': 'pdf'}, *args)[0] is True


# ── removing a page ───────────────────────────────────────────────────────────

LONG = ' and enough other words to count as a page of ordinary text.'


def remove(stack, sid, sequence):
    return stack.client.delete(f'/api/v1/capture/sessions/{sid}/pages/{sequence}')


def test_removed_page_is_left_out_of_the_document(stack):
    sid, job = start(stack)
    for n in (4, 5, 6):
        add(stack, sid, page_sequence=n, text=f'Page {n}' + LONG)
    resp = remove(stack, sid, 5)
    assert (resp.status_code, resp.get_json()) == (200, {'status': 'removed', 'page_count': 2})
    finish(stack, sid)
    work(stack)
    text = output(stack, job)
    assert 'Page 4' in text and 'Page 6' in text and 'Page 5' not in text


def test_removing_a_page_twice_or_before_it_arrives_is_harmless(stack):
    """A page whose delivery is still in doubt must not turn up after being removed."""
    sid, _ = start(stack)
    add(stack, sid, page_sequence=1, text='Page 1' + LONG)
    assert remove(stack, sid, 2).get_json() == {'status': 'absent', 'page_count': 1}
    assert add(stack, sid, page_sequence=2, text='Page 2' + LONG).get_json()['status'] == 'duplicate'
    assert remove(stack, sid, 1).get_json()['page_count'] == 0
    assert remove(stack, sid, 1).get_json() == {'status': 'absent', 'page_count': 0}


def test_page_already_sent_for_ocr_cannot_be_removed(stack, monkeypatch, tesseract):
    monkeypatch.setattr(web_app.app_settings, 'capture_batch_size', 2)
    sid, job = start(stack)
    for n in (1, 2, 3):
        add(stack, sid, page_sequence=n, text='', images=[SHOT])
    assert remove(stack, sid, 2).status_code == 409
    assert remove(stack, sid, 3).status_code == 200
    finish(stack, sid)
    work(stack)
    assert output(stack, job).count('ocr text') == 2


def test_page_cannot_be_removed_after_finishing(stack):
    sid, _ = start(stack)
    add(stack, sid, page_sequence=1, text='Page 1' + LONG)
    finish(stack, sid)
    assert remove(stack, sid, 1).status_code == 409


def test_extension_may_send_delete_requests(stack):
    resp = stack.client.options(
        '/api/v1/capture/sessions/x/pages/1',
        headers={'Origin': 'chrome-extension://abcdefghijklmnopabcdefghijklmnop',
                 'Access-Control-Request-Method': 'DELETE',
                 'Access-Control-Request-Headers': 'X-Client-ID'})
    assert 'DELETE' in resp.headers.get('Access-Control-Allow-Methods', '')
