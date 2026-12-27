"""Long PDF uploads are converted in page batches, one task run per batch."""

import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import tasks
from storage import LocalStorageBackend
from tasks import conversion
from tasks.maintenance import _job_retention_decision

TASKS = ['convert_with_marker', 'convert_with_marker_slm', 'convert_with_hybrid']


def _run_chain(name, tmp_path, pages, status=lambda run: None, fail=lambda run, first: False, job_id=None):
    """Run a task and every batch it queues. Returns (job dir, page ranges, results, redis)."""
    job_id = job_id or str(uuid.uuid4())
    storage = LocalStorageBackend(str(tmp_path / 'up'), str(tmp_path / 'out'))
    storage.save_file(job_id, 'doc.pdf', b'%PDF', folder='upload')
    ranges, queued, results = [], [], []

    def fake_marker(input_path, options):
        ranges.append(options.get('page_range'))
        first = (options.get('page_range') or [0])[0]
        if fail(len(ranges), first):
            raise RuntimeError('engine went away')
        image = MagicMock()
        image.save.side_effect = lambda path: open(path, 'wb').close()
        return MagicMock(), SimpleNamespace(
            text=f'# Batch at {first}\n\n![](_page_{first}_Picture_0.png)',
            images={f'_page_{first}_Picture_0.png': image},
            metadata={'page_stats': [{'page_id': first}]})

    task = getattr(tasks, name)
    redis = MagicMock()
    redis.hget.side_effect = lambda key, field: status(len(ranges)) if field == 'status' else None
    with patch.object(tasks, 'storage', storage), patch.object(tasks, 'redis_client', redis), \
            patch.object(tasks, 'socketio'), patch.object(tasks, 'extract_slm_metadata'), \
            patch.object(tasks, '_run_marker', side_effect=fake_marker), \
            patch.object(tasks, '_record_pdf_page_count', return_value=pages), \
            patch.object(tasks, '_slm_refine_markdown', side_effect=lambda t, j, p=True: t), \
            patch.object(tasks, '_assess_pandoc_quality', return_value=False), \
            patch.object(conversion.subprocess, 'run'), \
            patch.dict('sys.modules', {
                'pypdfium2': MagicMock(PdfDocument=lambda _: MagicMock(__len__=lambda s: pages)),
                'marker.output': MagicMock(text_from_rendered=lambda r: (r.text, 'md', r.images))}), \
            patch.object(task, 'apply_async', side_effect=lambda **kw: queued.append(kw)):
        args, kwargs = [job_id, 'doc.pdf', 'doc.md', 'pdf_marker', 'markdown', {}], {}
        while True:
            try:
                results.append(task(*args, **kwargs))
            except RuntimeError as e:
                results.append({'status': 'failed', 'error': str(e)})
            if not queued:
                break
            message = queued.pop()
            assert message['task_id'] == job_id and message['queue'] == 'gpu'
            args, kwargs = message['args'], message['kwargs']
    return tmp_path / 'out' / job_id, ranges, results, redis


def _written(redis):
    return [c.kwargs['mapping'] for c in redis.hset.call_args_list if 'mapping' in c.kwargs]


@pytest.mark.parametrize('name', TASKS)
def test_long_pdf_is_converted_batch_by_batch_into_one_document(name, tmp_path):
    out, ranges, results, redis = _run_chain(name, tmp_path, pages=60)

    assert ranges == [list(range(0, 25)), list(range(25, 50)), list(range(50, 60))]
    assert [r['status'] for r in results] == ['continuing', 'continuing', 'success']
    text = (out / 'doc.md').read_text()
    assert text.index('Batch at 0') < text.index('Batch at 25') < text.index('Batch at 50')
    assert '(images/_page_50_Picture_0.png)' in text
    assert len(list((out / 'images').iterdir())) == 3
    assert [p['page_id'] for p in json.loads((out / 'metadata.json').read_text())['page_stats']] == [0, 25, 50]
    assert not (out / 'batches').exists()
    written = _written(redis)
    assert [m['file_count'] for m in written if 'file_count' in m][-1] == '4'
    assert sum('started_at' in m for m in written) == 1


@pytest.mark.parametrize('name', TASKS)
def test_short_pdf_is_converted_in_one_run(name, tmp_path):
    out, ranges, results, _ = _run_chain(name, tmp_path, pages=25)

    assert ranges == [None]
    assert [r['status'] for r in results] == ['success']
    assert (out / 'doc.md').exists() and not (out / 'batches').exists()


def test_cancelling_stops_the_remaining_batches(tmp_path):
    out, ranges, results, _ = _run_chain(
        'convert_with_marker', tmp_path, pages=60,
        status=lambda batches_run: 'REVOKED' if batches_run else None)

    assert len(ranges) == 1
    assert results == [{'status': 'skipped', 'reason': 'REVOKED'}]
    assert not (out / 'doc.md').exists()


@pytest.mark.parametrize('last_batch_age, deleted', [(60, False), (3 * 3600, True)])
def test_cleanup_keeps_a_long_job_that_is_still_finishing_batches(tmp_path, last_batch_age, deleted):
    now = time.time()
    meta = {'status': 'PROCESSING', 'started_at': str(now - 5 * 3600),
            'last_batch_at': str(now - last_batch_age)}

    should_delete, _, _ = _job_retention_decision(
        'job', meta, now, str(tmp_path), str(tmp_path), 300, 600, 3600, 3600, False)

    assert should_delete is deleted


@pytest.mark.parametrize('name', TASKS)
def test_a_batch_that_fails_once_is_retried(name, tmp_path):
    out, ranges, results, _ = _run_chain(name, tmp_path, pages=60, fail=lambda run, first: run == 2)

    assert [r[0] for r in ranges] == [0, 25, 25, 50]
    assert [r['status'] for r in results] == ['continuing', 'retrying', 'continuing', 'success']
    assert (out / 'doc.md').read_text().count('Batch at 25') == 1


@pytest.mark.parametrize('name', TASKS)
def test_a_failed_job_is_kept_and_resumes_where_it_stopped(name, tmp_path):
    job_id = str(uuid.uuid4())
    out, ranges, results, redis = _run_chain(
        name, tmp_path, pages=60, job_id=job_id, fail=lambda run, first: first == 50)

    assert [r['status'] for r in results] == ['continuing', 'continuing', 'retrying', 'failed']
    assert {'resumable': 'true'}.items() <= {k: v for m in _written(redis) for k, v in m.items()}.items()
    assert not (out / 'doc.md').exists()

    # The same saved batches, as the Retry route copies them to a new job.
    out, ranges, results, _ = _run_chain(name, tmp_path, pages=60, job_id=job_id)

    assert [r[0] for r in ranges] == [50]
    text = (out / 'doc.md').read_text()
    assert all(f'Batch at {n}' in text for n in (0, 25, 50))
    assert len(list((out / 'images').iterdir())) == 3


@pytest.mark.parametrize('age, deleted', [(3600, False), (25 * 3600, True)])
def test_cleanup_keeps_a_resumable_failure_for_a_day(tmp_path, age, deleted):
    now = time.time()
    meta = {'status': 'FAILURE', 'completed_at': str(now - age), 'resumable': 'true'}

    should_delete, _, _ = _job_retention_decision(
        'job', meta, now, str(tmp_path), str(tmp_path), 300, 600, 3600, 3600, False)

    assert should_delete is deleted


def test_retry_route_copies_the_saved_batches(client, tmp_path):
    import web.app as web_app
    old = str(uuid.uuid4())
    storage = LocalStorageBackend(str(tmp_path / 'up'), str(tmp_path / 'out'))
    storage.save_file(old, 'doc.pdf', b'%PDF', folder='upload')
    storage.save_file(old, 'batches/000000/metadata.json', b'{}')
    storage.save_file(old, 'images/_page_0_Picture_0.png', b'png')
    job = {'filename': 'doc.pdf', 'from': 'pdf_marker', 'to': 'markdown'}

    with patch.object(web_app, 'storage', storage), patch.object(web_app, 'redis_client') as redis, \
            patch.object(web_app, 'celery'), patch.object(web_app, 'update_job_metadata'), \
            patch('web.routes.conversion.ensure_ocr_allowed', return_value=None):
        redis.hgetall.return_value = job
        new = client.post(f'/api/retry/{old}').get_json()['new_job_id']

    assert storage.list_files(new) == ['batches/000000/metadata.json', 'images/_page_0_Picture_0.png']


def test_marker_extracts_text_without_child_processes():
    """Celery's prefork children are daemonic, and pdftext's process pool fails there."""
    converter = MagicMock()
    with patch.dict('sys.modules', {'marker.converters.pdf': converter}), \
            patch.object(tasks, 'get_model_dict', return_value={}):
        conversion._run_marker('doc.pdf', {'page_range': list(range(25))})

    assert converter.PdfConverter.call_args.kwargs['config']['pdftext_workers'] == 1
