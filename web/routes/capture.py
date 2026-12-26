"""Browser extension capture session route handlers."""

import hashlib
import os
import re
import uuid
import time
import json

from flask import Blueprint, request, jsonify
from redis.exceptions import LockError

import surya_state
import web.app as _app_mod
from formats import FORMATS
from web.captures import (
    GLOBAL_INDEX_KEY, INDEX_TTL, capture_download_url, capture_owners, client_id_from_request, owner_index_key,
)
from web.validation import require_valid_uuid, sanitize_string
from job_metadata import build_job_metadata

capture_bp = Blueprint('capture', __name__)

# A page with less text than this and a screenshot is one the extension could not read
# (canvas readers such as Kindle), so its screenshot has to be OCR'd. Mirrors
# MIN_PAGE_TEXT in worker/tasks/capture.py.
MIN_PAGE_TEXT = 50

# auto: the GPU where there is one. basic: Tesseract, which reads text but keeps no figures.
OCR_ENGINES = ('auto', 'gpu', 'basic')

# A dense page takes up to 28 s on an M1 Max and a batch is stopped after 14 minutes, part
# of which may go on starting the engine. The Mac also reads this many pages at a time.
GPU_BATCH_PAGES = 8


def _session_lock(session_id):
    """Serialize changes to one session.

    Page count, the seen-pages set and the batch cursor are read, then written; two
    requests interleaving would lose a count or queue the same batch twice.
    """
    return _app_mod.redis_client.lock(
        f"capture:session:{session_id}:lock", timeout=30, blocking_timeout=10)


@capture_bp.errorhandler(LockError)
def _session_busy(_error):
    return jsonify({'error': 'Session is busy, please retry'}), 503


def _needs_ocr(text, images):
    return len(text.strip()) < MIN_PAGE_TEXT and any(i.get('is_screenshot') for i in images)


def _is_true(value):
    return str(value).lower() == 'true'


def _gpu_ocr_available():
    r = _app_mod.redis_client
    mode = surya_state.get_ocr_settings(r, _app_mod.app_settings)['mode']
    # In 'error' the engine will not start, and each batch would wait ten minutes for it.
    return mode != 'cpu_only' and surya_state.surya_supported(r) and surya_state.get_state(r) != 'error'


def _ocr_queue(session_id, session_meta):
    """The queue whose worker can OCR a batch, waking the AI engine if it is used.

    Marker only exists on the 'gpu' worker. Without a usable GPU the batch goes to the
    light worker, which falls back to Tesseract.
    """
    r = _app_mod.redis_client
    engine = session_meta.get('ocr_engine', 'auto')
    if engine == 'basic':
        return 'default'
    if not _gpu_ocr_available():
        if engine == 'gpu':
            # Pages read without figures beat pages not read, but the user should know.
            r.hset(f"capture:session:{session_id}", 'gpu_lost', 'true')
        return 'default'
    surya_state.set_desired(r, 'running')
    surya_state.touch_last_used(r)
    return 'gpu'


def _batch_pages(session_meta):
    """How many pages to OCR in one task."""
    size = _app_mod.app_settings.capture_batch_size
    if session_meta.get('ocr_engine', 'auto') != 'basic' and _gpu_ocr_available():
        return min(size, GPU_BATCH_PAGES)
    return size


def _send_batch(session_id, session_meta, batch_index, page_start, page_end):
    """Mark a batch queued and dispatch it."""
    batch_key = f"capture:batch:{session_id}:{batch_index}"
    _app_mod.redis_client.hset(batch_key, mapping={
        'status': 'queued',
        'page_start': str(page_start),
        'page_end': str(page_end),
    })
    _app_mod.redis_client.expire(batch_key, _app_mod.app_settings.capture_session_ttl)
    _app_mod.celery.send_task(
        'tasks.process_capture_batch',
        args=[session_id, session_meta.get('job_id'), batch_index, page_start, page_end,
              _is_true(session_meta.get('force_ocr'))],
        queue=_ocr_queue(session_id, session_meta),
    )


def _queue_next_batch(session_id, session_meta, page_end):
    """Dispatch every page not yet covered by a batch, up to page_end."""
    batch_index = int(session_meta.get('batches_queued', 0))
    page_start = int(session_meta.get('next_batch_start', 0))
    _app_mod.redis_client.hset(f"capture:session:{session_id}", mapping={
        'batches_queued': str(batch_index + 1),
        'next_batch_start': str(page_end),
    })
    _send_batch(session_id, session_meta, batch_index, page_start, page_end)


@capture_bp.route('/api/v1/capture/health', methods=['GET'])
@_app_mod.csrf.exempt
@_app_mod.limiter.limit("600 per hour")
def capture_health():
    """Reachability check for the extension; inside the capture CORS rule, unlike /healthz."""
    return jsonify({
        'status': 'ok',
        'max_pages': _app_mod.app_settings.max_capture_pages,
        'gpu_ocr': _gpu_ocr_available(),
    }), 200


@capture_bp.route('/api/v1/capture/sessions', methods=['POST'])
@_app_mod.csrf.exempt
@_app_mod.limiter.limit("200 per hour")
def capture_create_session():
    """Create a new capture session for the browser extension."""
    data = request.get_json(silent=True) or {}
    title = sanitize_string(data.get('title', 'Captured Document'), max_length=200)
    to_format = data.get('to_format', 'markdown')
    source_url = sanitize_string(data.get('source_url', ''), max_length=500)
    force_ocr = data.get('force_ocr', False)
    ocr_engine = data.get('ocr_engine')
    if ocr_engine not in OCR_ENGINES:
        ocr_engine = 'auto'
    if ocr_engine == 'gpu' and not _gpu_ocr_available():
        return jsonify({'error': 'GPU text recognition is not available on this server. '
                                 'Choose another engine in the side panel.'}), 409
    # Validated rather than taken raw: it lands in a Redis key name below, and an
    # unbounded header would let any caller mint arbitrarily long keys.
    client_id = client_id_from_request() or 'unknown'

    if to_format not in [f['key'] for f in FORMATS]:
        to_format = 'markdown'

    session_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    now = str(time.time())

    _app_mod.storage.makedirs(job_id, 'batches', folder='output')

    _app_mod.update_job_metadata(job_id, build_job_metadata(
        title, 'capture', to_format,
        status='CAPTURING', created_at=now, progress='0',
        session_id=session_id,
    ))

    # Same retention as every other job. An abandoned session's metadata expires, after
    # which cleanup treats its files as orphans.
    session_ttl = _app_mod.app_settings.capture_session_ttl
    _app_mod.redis_client.expire(f"job:{job_id}", session_ttl + 3600)
    _app_mod.redis_client.zadd('jobs:active', {job_id: time.time()})

    _app_mod.redis_client.lpush(GLOBAL_INDEX_KEY, job_id)
    _app_mod.redis_client.ltrim(GLOBAL_INDEX_KEY, 0, 99)
    _app_mod.redis_client.expire(GLOBAL_INDEX_KEY, INDEX_TTL)

    # Per-owner index so GET /api/captures can scope its response to the caller. Indexed
    # under every identity the creator presented, matching what the listing reads.
    for owner in capture_owners():
        owner_key = owner_index_key(owner)
        _app_mod.redis_client.lpush(owner_key, job_id)
        _app_mod.redis_client.ltrim(owner_key, 0, 99)
        _app_mod.redis_client.expire(owner_key, INDEX_TTL)

    session_key = f"capture:session:{session_id}"
    _app_mod.redis_client.hset(session_key, mapping={
        'status': 'active',
        'created_at': now,
        'title': title,
        'to_format': to_format,
        'source_url': source_url,
        'force_ocr': str(force_ocr),
        'ocr_engine': ocr_engine,
        'page_count': '0',
        'client_id': client_id,
        'job_id': job_id,
        'batches_queued': '0',
        'batches_done': '0',
        'batches_failed': '0',
        'next_batch_start': '0',
    })
    _app_mod.redis_client.expire(session_key, _app_mod.app_settings.capture_session_ttl)

    client_sessions_key = f"capture:sessions:{client_id}"
    _app_mod.redis_client.lpush(client_sessions_key, session_id)
    _app_mod.redis_client.expire(client_sessions_key, _app_mod.app_settings.capture_session_ttl)

    return jsonify({
        'session_id': session_id,
        'job_id': job_id,
        'status': 'active',
        'max_pages': _app_mod.app_settings.max_capture_pages,
    }), 201


@capture_bp.route('/api/v1/capture/sessions/<session_id>/pages', methods=['POST'])
@_app_mod.csrf.exempt
@_app_mod.limiter.limit("1000 per hour")
@require_valid_uuid('session_id')
def capture_add_page(session_id):
    """Submit a captured page to an existing session."""
    data = request.get_json(silent=True) or {}
    images = data.get('images') or []
    if not isinstance(images, list) or not all(isinstance(i, dict) for i in images):
        return jsonify({'error': 'images must be a list of objects'}), 400
    page_sequence = data.get('page_sequence')
    if page_sequence is not None and not isinstance(page_sequence, int):
        return jsonify({'error': 'page_sequence must be an integer'}), 400

    with _session_lock(session_id):
        return _add_page(session_id, data, images, page_sequence)


def _add_page(session_id, data, images, page_sequence):
    r = _app_mod.redis_client
    ttl = _app_mod.app_settings.capture_session_ttl
    session_key = f"capture:session:{session_id}"
    pages_key = f"{session_key}:pages"
    seen_key = f"{session_key}:seen_pages"

    session_meta = r.hgetall(session_key)
    if not session_meta:
        return jsonify({'error': 'Session not found or expired'}), 404
    if session_meta.get('status') != 'active':
        return jsonify({'error': 'Session is not active'}), 409

    page_count = int(session_meta.get('page_count', 0))
    # Before the limit check: a client re-sending the last allowed page because it never
    # saw the response must be told it arrived, not that there is no room for it.
    if page_sequence is not None and r.sismember(seen_key, str(page_sequence)):
        return jsonify({'status': 'duplicate', 'page_count': page_count}), 200
    if page_count >= _app_mod.app_settings.max_capture_pages:
        return jsonify({'error': f'Maximum pages ({_app_mod.app_settings.max_capture_pages}) reached'}), 422

    page_data = {
        'url': sanitize_string(data.get('url', ''), max_length=500),
        'title': sanitize_string(data.get('title', ''), max_length=200),
        'text': sanitize_string(data.get('text', ''), max_length=500000, allow_newlines=True),
        'images': images,
        'extraction_method': data.get('extraction_method', 'generic'),
        'page_hint': data.get('page_hint', page_count),
        'page_sequence': page_sequence,
    }

    needs_ocr = (_is_true(session_meta.get('force_ocr'))
                 or _is_true(session_meta.get('needs_ocr'))
                 or _needs_ocr(page_data['text'], images))
    new_count = page_count + 1
    session_update = {'page_count': str(new_count)}
    if needs_ocr:
        session_update['needs_ocr'] = 'true'

    # All or nothing: marking a page seen without storing it would make the client's
    # retry look like a duplicate, and the page would be gone.
    pipe = r.pipeline(transaction=True)
    pipe.rpush(pages_key, json.dumps(page_data))
    pipe.expire(pages_key, ttl)
    pipe.hset(session_key, mapping=session_update)
    if page_sequence is not None:
        pipe.sadd(seen_key, str(page_sequence))
        pipe.expire(seen_key, ttl)
    pipe.execute()

    pending = new_count - int(session_meta.get('next_batch_start', 0))
    if needs_ocr and pending >= _batch_pages(session_meta):
        _queue_next_batch(session_id, session_meta, new_count)

    return jsonify({'status': 'accepted', 'page_count': new_count}), 200


@capture_bp.route('/api/v1/capture/sessions/<session_id>/pages/<int:page_sequence>', methods=['DELETE'])
@_app_mod.csrf.exempt
@_app_mod.limiter.limit("1000 per hour")
@require_valid_uuid('session_id')
def capture_remove_page(session_id, page_sequence):
    """Remove a captured page, unless it has already been sent for OCR."""
    with _session_lock(session_id):
        return _remove_page(session_id, page_sequence)


def _remove_page(session_id, page_sequence):
    r = _app_mod.redis_client
    session_key = f"capture:session:{session_id}"
    pages_key = f"{session_key}:pages"
    seen_key = f"{session_key}:seen_pages"

    session_meta = r.hgetall(session_key)
    if not session_meta:
        return jsonify({'error': 'Session not found or expired'}), 404
    if session_meta.get('status') != 'active':
        return jsonify({'error': 'Session is not active'}), 409

    page_count = int(session_meta.get('page_count', 0))
    # Batches refer to pages by position, so only those after the last batch can move.
    batched = int(session_meta.get('next_batch_start', 0))
    found = next(((i, raw) for i, raw in enumerate(r.lrange(pages_key, 0, -1))
                  if json.loads(raw).get('page_sequence') == page_sequence), None)
    if found and found[0] < batched:
        return jsonify({'error': 'This page is already being read and can no longer be removed'}), 409

    # The sequence stays marked as seen: a delayed copy of the page must not bring it back.
    pipe = r.pipeline(transaction=True)
    pipe.sadd(seen_key, str(page_sequence))
    pipe.expire(seen_key, _app_mod.app_settings.capture_session_ttl)
    if found:
        page_count -= 1
        pipe.lrem(pages_key, -1, found[1])
        pipe.hset(session_key, 'page_count', str(page_count))
    pipe.execute()
    return jsonify({'status': 'removed' if found else 'absent', 'page_count': page_count}), 200


@capture_bp.route('/api/v1/capture/sessions/<session_id>/images', methods=['POST'])
@_app_mod.csrf.exempt
@_app_mod.limiter.limit("2000 per hour")
@require_valid_uuid('session_id')
def capture_upload_image(session_id):
    """Upload a large image separately from a page submission."""

    session_key = f"capture:session:{session_id}"
    session_meta = _app_mod.redis_client.hgetall(session_key)
    if not session_meta:
        return jsonify({'error': 'Session not found or expired'}), 404
    if session_meta.get('status') != 'active':
        return jsonify({'error': 'Session is not active'}), 409

    if 'image' not in request.files:
        return jsonify({'error': 'No image file provided'}), 400

    image_file = request.files['image']
    alt = request.form.get('alt', '')
    is_screenshot = request.form.get('is_screenshot', 'false').lower() == 'true'

    job_id = session_meta.get('job_id')
    if not job_id:
        return jsonify({'error': 'Session missing job_id — please start a new session'}), 500

    # Content-addressed, so re-sending an image is harmless. Stored under the job, where
    # the worker reads it (worker/tasks/capture.py::_image_bytes) and cleanup finds it.
    content = image_file.read()
    ext = re.sub(r'[^a-zA-Z0-9]', '', os.path.splitext(image_file.filename or '')[1])[:8] or 'jpg'
    image_ref = f"images/{hashlib.sha256(content).hexdigest()[:16]}.{ext}"
    _app_mod.storage.save_file(job_id, image_ref, content, folder='upload')

    # Store image reference in Redis for assembly
    images_key = f"capture:session:{session_id}:image_refs"
    image_meta = json.dumps({
        'ref': image_ref,
        'filename': image_file.filename,
        'alt': sanitize_string(alt, max_length=500),
        'is_screenshot': is_screenshot,
    })
    _app_mod.redis_client.hset(images_key, image_ref, image_meta)
    _app_mod.redis_client.expire(images_key, _app_mod.app_settings.capture_session_ttl)

    return jsonify({'image_ref': image_ref, 'status': 'uploaded'}), 200


@capture_bp.route('/api/v1/capture/sessions/<session_id>/finish', methods=['POST'])
@_app_mod.csrf.exempt
@_app_mod.limiter.limit("200 per hour")
@require_valid_uuid('session_id')
def capture_finish_session(session_id):
    """Finalize a session and queue assembly into a document.

    Also accepts a session whose assembly failed: the pages are kept until a document
    exists, so finishing again retries without capturing anything twice.
    """
    with _session_lock(session_id):
        return _finish_session(session_id)


def _finish_session(session_id):
    r = _app_mod.redis_client
    session_key = f"capture:session:{session_id}"
    session_meta = r.hgetall(session_key)
    if not session_meta:
        return jsonify({'error': 'Session not found or expired'}), 404
    retrying = session_meta.get('status') == 'failed'
    if session_meta.get('status') != 'active' and not retrying:
        return jsonify({'error': 'Session already finished'}), 409

    page_count = int(session_meta.get('page_count', 0))
    if page_count == 0:
        return jsonify({'error': 'No pages captured in session'}), 422

    job_id = session_meta.get('job_id')
    if not job_id:
        return jsonify({'error': 'Session missing job_id — please start a new session'}), 500

    if retrying:
        r.hdel(f"job:{job_id}", 'error', 'completed_at', 'started_at', 'batch_warnings')
        r.expire(f"job:{job_id}", _app_mod.app_settings.capture_session_ttl)
        _app_mod.update_job_metadata(job_id, {'status': 'PROCESSING', 'progress': '0'})
        for index in range(int(session_meta.get('batches_queued', 0))):
            batch = r.hgetall(f"capture:batch:{session_id}:{index}")
            if batch.get('status') == 'failed':
                _send_batch(session_id, session_meta, index,
                            int(batch['page_start']), int(batch['page_end']))

    needs_ocr = _is_true(session_meta.get('force_ocr')) or _is_true(session_meta.get('needs_ocr'))
    if needs_ocr and int(session_meta.get('next_batch_start', 0)) < page_count:
        _queue_next_batch(session_id, session_meta, page_count)

    r.hset(session_key, 'status', 'assembling')

    _app_mod.celery.send_task(
        'tasks.assemble_capture_session',
        args=[session_id, job_id],
        queue='default'
    )

    return jsonify({
        'job_id': job_id,
        'status': 'assembling',
        'status_url': f'/api/v1/status/{job_id}',
    }), 202


@capture_bp.route('/api/v1/capture/sessions/<session_id>/status', methods=['GET'])
@_app_mod.csrf.exempt
@_app_mod.limiter.limit("3600 per hour")
@require_valid_uuid('session_id')
def capture_session_status(session_id):
    """Poll a capture session and the job assembling it.

    The extension's only status source: /api/v1/status is outside the capture CORS rule
    and /api/v1/download needs an API key the extension does not have.
    """

    session_key = f"capture:session:{session_id}"
    session_meta = _app_mod.redis_client.hgetall(session_key)
    if not session_meta:
        return jsonify({'error': 'Session not found or expired'}), 404

    response = {
        'session_id': session_id,
        'status': session_meta.get('status', 'unknown'),
        'page_count': int(session_meta.get('page_count', 0)),
        'title': session_meta.get('title', ''),
        'to_format': session_meta.get('to_format', 'markdown'),
        'batches_queued': int(session_meta.get('batches_queued', 0)),
        'batches_done': int(session_meta.get('batches_done', 0)),
    }

    job_id = session_meta.get('job_id')
    if job_id:
        response['job_id'] = job_id
        response['status_url'] = f'/api/v1/status/{job_id}'
        job = _app_mod.get_job_metadata(job_id) or {}
        # 'expired' once retention has removed the job, so a client stops waiting for it.
        response['job_status'] = job.get('status', 'expired').lower()
        response['progress'] = int(job.get('progress', 0))
        if job.get('status') == 'FAILURE' and job.get('error'):
            response['error'] = job['error']
        if job.get('batch_warnings'):
            response['batch_warnings'] = job['batch_warnings']
        if job.get('status') == 'SUCCESS':
            response['download_url'] = capture_download_url(job_id, job)

    return jsonify(response), 200
