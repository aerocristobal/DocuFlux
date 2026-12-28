"""Conversion route handlers: Web UI and REST API v1."""

import os
import uuid
import time
import io
import json
import zipfile
import logging

from flask import Blueprint, render_template, request, jsonify, session, Response
from markupsafe import escape
from werkzeug.utils import secure_filename
from datetime import datetime

import web.app as _app_mod
from formats import FORMATS, detect_format_from_extension
from pandoc_options import validate_pandoc_options
from web.captures import GLOBAL_INDEX_KEY, capture_owners, read_owner_indexes, render_capture_jobs
from web.validation import require_valid_uuid, validate_file_content_type
from job_metadata import build_job_metadata
import surya_state

# Default-closed allowlist: only these keys may reach PdfConverter config.
# use_llm is intentionally excluded to prevent outbound LLM calls in self-hosted deployments.
ALLOWED_MARKER_OPTIONS = frozenset({'force_ocr', 'include_images'})

conversion_bp = Blueprint('conversion', __name__)


@conversion_bp.route('/api')
@_app_mod.csrf.exempt
def api_agent_docs():
    """Machine-readable API reference for AI coding agents."""
    base_url = request.host_url.rstrip('/')
    formats_in = [f"{f['key']} ({f['extension']})" for f in FORMATS if f['direction'] in ('Both', 'Input Only')]
    formats_out = [f"{f['key']} ({f['extension']})" for f in FORMATS if f['direction'] in ('Both', 'Output Only')]
    return Response(
        render_template('api_agent_docs.md', base_url=base_url, formats_in=formats_in, formats_out=formats_out),
        mimetype='text/plain; charset=utf-8'
    )


@conversion_bp.route('/')
def index():
    if 'session_id' not in session:
        session['session_id'] = str(uuid.uuid4())
        session.permanent = True
    return render_template('index.html', formats=FORMATS)


def _validate_convert_request(files, from_format, to_format):
    """Validate the /convert (Web UI) request's top-level fields.

    Returns (error_response, from_info, to_info). error_response is None on
    success; otherwise a (jsonify(...), status_code) tuple to return as-is.
    """
    if not files or all(f.filename == '' for f in files):
        return (jsonify({'error': 'No selected file'}), 400), None, None
    if not from_format or not to_format:
        return (jsonify({'error': "Missing format selection"}), 400), None, None
    from_info = next((f for f in FORMATS if f['key'] == from_format), None)
    to_info = next((f for f in FORMATS if f['key'] == to_format), None)
    if not from_info or not to_info:
        return (jsonify({'error': "Invalid format selection"}), 400), None, None
    return None, from_info, to_info


def _validate_convert_file(file, from_info):
    """Validate a single uploaded file's extension and content against from_info.

    Returns error_response, or None on success.
    """
    file_ext = os.path.splitext(file.filename)[1].lower()
    if file_ext != from_info['extension']:
        if not (from_info['key'] == 'markdown' and file_ext in ['.md', '.markdown']):
            return jsonify({'error': f"Extension {escape(file_ext)} mismatch."}), 400

    is_valid_content, content_error = validate_file_content_type(file, file_ext)
    if not is_valid_content:
        return jsonify({'error': content_error}), 400
    return None


def _validate_marker_options(form):
    """Validate marker form options against the default-closed allowlist.

    Returns (options_dict, error_tuple) where error_tuple is None on success
    or (jsonify({'error': '...'}), 400) on failure. Caller unpacks as:
      options, err = _validate_marker_options(form)
      if err is not None: return err   # return the (response, status_code) tuple

    Only the three known marker config keys (force_ocr, use_llm, include_images)
    are examined; all other form fields (file, from_format, to_format, etc.) are
    ignored by this function — they are validated earlier in the pipeline.

    use_llm is intentionally excluded from ALLOWED_MARKER_OPTIONS so that a
    request including use_llm is rejected with a clear 400 rather than silently
    passing an outbound LLM call through to PdfConverter.

    The form is iterated by known marker option keys only — not all submitted
    fields — so normal conversion fields (file, from_format, to_format, etc.)
    do not trigger false rejections.

    Note: the BDD test submission sends only file/from_format/to_format without
    force_ocr/include_images, so we always seed the options dict with these keys
    defaulting to their conventional defaults (force_ocr=False, include_images=True)
    so that downstream step assertions like 'force_ocr in options' remain valid.
    """
    # Known marker config keys that the UI / API may submit.
    marker_option_keys = {'force_ocr', 'use_llm', 'include_images'}

    # Seed options with conventional defaults so that callers can always rely on
    # force_ocr and include_images being present (the original code always built
    # them, and the BDD _submit helper sends only file/from_format/to_format).
    options = {
        'force_ocr': form.get('force_ocr') == 'on' if 'force_ocr' in form else False,
        'include_images': form.get('include_images') == 'on' if 'include_images' in form else True,
    }

    # Reject use_llm if present: it is not in ALLOWED_MARKER_OPTIONS and must
    # not reach PdfConverter.  Any other key (file, from_format, to_format, etc.)
    # is ignored by this function since those are handled earlier in the pipeline.
    if 'use_llm' in form:
        return ({
        }, (jsonify({'error': 'Unrecognized marker config key: use_llm'}), 400))

    # Default-posture safety net: if the allowlist is ever widened and use_llm
    # ends up in options, refuse silently-coerced outbound calls.
    if options.get('use_llm') and not _app_mod.app_settings.llm_service:
        return ({
        }, (jsonify({'error': 'use_llm requires a configured local LLM service'}), 400))

    return (options, None)


_OCR_AI_FORMATS = ('pdf_marker', 'pdf_hybrid', 'pdf_marker_slm')


def ensure_ocr_allowed(from_format):
    """Enforce the OCR mode for Surya-backed (AI) conversions.

    Returns None when the request may proceed, else a (response, 409) tuple.
    In on_demand mode, flags the Surya VLM as desired so the controller loads it.
    Call before saving uploads or creating job metadata so a rejection leaves
    no orphaned files or jobs.
    """
    if from_format not in _OCR_AI_FORMATS:
        return None
    mode = surya_state.get_ocr_settings(
        _app_mod.redis_client, _app_mod.app_settings)['mode']
    if mode == 'cpu_only':
        return jsonify({'error': 'AI engine disabled (OCR mode is cpu_only); '
                                 'use the OCR engine instead'}), 409
    if mode == 'on_demand':
        surya_state.set_desired(_app_mod.redis_client, 'running')
        # Restart the idle clock so a request arriving just before the idle
        # timeout cannot be unloaded out from under the queued job.
        surya_state.touch_last_used(_app_mod.redis_client)
    return None


def _enqueue_convert_job(file, from_format, to_format, to_info, form):
    """Save an uploaded file, record job metadata, and dispatch its Celery task.

    Returns (error, job_id) — the same shape as _enqueue_v1_convert_job, so a
    rejected request is signalled in-band rather than by returning a value of a
    different type. error is None on success; on failure it is a
    (response, status_code) tuple for the caller to return as-is, and job_id is
    None.
    """
    ocr_error = ensure_ocr_allowed(from_format)
    if ocr_error:
        return ocr_error, None

    job_id = str(uuid.uuid4())
    _app_mod.storage.makedirs(job_id, folder='upload')
    input_filename = secure_filename(file.filename) or f"file_{job_id}"
    input_path = _app_mod.storage.get_local_path(job_id, input_filename, folder='upload')
    file.save(input_path)

    _app_mod.storage.makedirs(job_id, folder='output')
    base_name = os.path.splitext(input_filename)[0]
    output_filename = f"{base_name}.{to_info['extension'].lstrip('.')}"

    _app_mod.update_job_metadata(job_id, build_job_metadata(
        file.filename, from_format, to_format,
        force_ocr=str(form.get('force_ocr') == 'on'),
        use_llm=str(form.get('use_llm') == 'on'),
    ))
    _app_mod.redis_client.zadd('jobs:active', {job_id: time.time()})

    file_size = _app_mod.storage.get_file_size(job_id, input_filename, folder='upload')

    if from_format == 'pdf_marker':
        task_name = 'tasks.convert_with_marker'
    elif from_format == 'pdf_hybrid':
        task_name = 'tasks.convert_with_hybrid'
    elif from_format == 'pdf_marker_slm':
        task_name = 'tasks.convert_with_marker_slm'
    elif from_format == 'pdf_ocr':
        task_name = 'tasks.convert_with_ocr'
    else:
        task_name = 'tasks.convert_document'
    task_args = [job_id, input_filename, output_filename, from_format, to_format]

    if from_format in ('pdf_marker', 'pdf_hybrid', 'pdf_marker_slm'):
        options, err = _validate_marker_options(form)
        if err is not None:
            return err, None
        task_args.append(options)

    # GPU tasks go to gpu queue; CPU tasks use size-based routing
    if task_name in ('tasks.convert_with_marker', 'tasks.convert_with_marker_slm', 'tasks.convert_with_hybrid'):
        target_queue = 'gpu'
    else:
        target_queue = 'high_priority' if file_size < 5 * 1024 * 1024 else 'default'

    _app_mod.celery.send_task(task_name, args=task_args, task_id=job_id, queue=target_queue)
    return None, job_id


def _respond_convert_success(job_ids):
    return jsonify({'job_ids': job_ids, 'status': 'queued'})


@conversion_bp.route('/convert', methods=['POST'])
def convert():
    """Handle multi-file document conversion submissions from the Web UI."""
    if not _app_mod.check_disk_space():
        return jsonify({'error': 'Server storage is full.'}), 507
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    files = request.files.getlist('file')
    from_format = request.form.get('from_format')
    to_format = request.form.get('to_format')

    error, from_info, to_info = _validate_convert_request(files, from_format, to_format)
    if error:
        return error

    session_id = session.get('session_id')
    if not session_id:
        session_id = str(uuid.uuid4())
        session['session_id'] = session_id
        session.permanent = True

    job_ids = []
    for file in files:
        if file.filename == '': continue

        error = _validate_convert_file(file, from_info)
        if error:
            return error

        enqueue_error, job_id = _enqueue_convert_job(
            file, from_format, to_format, to_info, request.form)
        if enqueue_error:
            return enqueue_error

        history_key = f"history:{session_id}"
        _app_mod.redis_client.lpush(history_key, job_id)
        _app_mod.redis_client.expire(history_key, 86400)
        job_ids.append(job_id)

    return _respond_convert_success(job_ids)


@conversion_bp.route('/api/jobs')
@_app_mod.limiter.exempt
def list_jobs():
    """Return the current session's job list with status and download URLs."""
    session_id = session.get('session_id')
    if not session_id: return jsonify([])
    history_key = f"history:{session_id}"
    job_ids = _app_mod.redis_client.lrange(history_key, 0, 49)
    if not job_ids: return jsonify([])

    pipe = _app_mod.redis_client.pipeline()
    for jid in job_ids: pipe.hgetall(f"job:{jid}")
    results = pipe.execute()

    stale_ids = [jid for jid, meta in zip(job_ids, results) if not meta]
    if stale_ids:
        prune_pipe = _app_mod.redis_client.pipeline()
        for jid in stale_ids:
            prune_pipe.lrem(history_key, 0, jid)
        prune_pipe.execute()

    jobs_data = []
    for jid, meta in zip(job_ids, results):
        if not meta: continue

        file_count = 0
        if meta.get('status') == 'SUCCESS':
            cached = meta.get('file_count')
            if cached is not None:
                file_count = int(cached)
            else:
                file_count = len([f for f in _app_mod.storage.list_files(jid, folder='output')
                                     if os.path.basename(f) != 'metadata.json'])

        is_zip = file_count > 1
        download_url = None
        if meta.get('status') == 'SUCCESS':
            download_url = f"/download_zip/{jid}" if is_zip else f"/download/{jid}"

        slm = None
        if meta.get('slm_status') == 'SUCCESS':
            try:
                tags = json.loads(meta.get('slm_tags', '[]'))
            except Exception:
                tags = []
            slm = {
                'title': meta.get('slm_title', ''),
                'tags': tags,
                'summary': meta.get('slm_summary', ''),
            }

        jobs_data.append({
            'id': jid, 'filename': meta.get('filename'), 'from': meta.get('from'),
            'to': meta.get('to'), 'created_at': float(meta.get('created_at', 0)),
            'status': meta.get('status', 'PENDING'), 'progress': meta.get('progress', '0'),
            'result': meta.get('error') if meta.get('status') == 'FAILURE' else None,
            'download_url': download_url,
            'is_zip': is_zip,
            'file_count': file_count,
            'slm': slm,
            'stage': meta.get('stage', ''),
            'page_count': meta.get('page_count', ''),
            'started_at': meta.get('started_at', ''),
        })
    jobs_data.sort(key=lambda x: x['created_at'], reverse=True)
    return jsonify(jobs_data)


@conversion_bp.route('/api/captures')
@_app_mod.limiter.exempt
def list_captures():
    """Return the caller's own recent capture jobs.

    Scoped to the caller: the extension is identified by X-Client-ID, same-origin UI
    callers by their Flask session. This endpoint previously returned the global
    `capture:all_jobs` index to any unauthenticated caller, exposing every user's
    captured document titles and source URLs. The global view now lives on
    GET /api/v1/admin/captures behind the admin secret.

    A caller presenting both identities — the web UI, which has a session and also sends
    the client id the extension published into the page — sees the union, so neither
    view hides the other's captures.

    CAPTURE_LIST_SCOPE=global restores the legacy behaviour for single-user self-hosts
    where the capture list is not sensitive.
    """
    if _app_mod.app_settings.capture_list_scope == 'global':
        return render_capture_jobs(_app_mod.redis_client.lrange(GLOBAL_INDEX_KEY, 0, 49))

    owners = capture_owners()
    if not owners:
        return jsonify([])
    return render_capture_jobs(read_owner_indexes(owners, 50), limit=50)


@conversion_bp.route('/api/cancel/<job_id>', methods=['POST'])
@require_valid_uuid('job_id')
def cancel_job(job_id):
    """Revoke a queued or running Celery task and mark the job REVOKED."""
    _app_mod.celery.control.revoke(job_id, terminate=True)
    _app_mod.update_job_metadata(job_id, {'status': 'REVOKED', 'progress': '0'})
    _app_mod.redis_client.expire(f"job:{job_id}", 600)
    return jsonify({'status': 'cancelled'})


@conversion_bp.route('/api/delete/<job_id>', methods=['POST'])
@require_valid_uuid('job_id')
def delete_job(job_id):
    """Delete a job's files from disk and remove its metadata from Redis."""
    session_id = session.get('session_id')
    if session_id: _app_mod.redis_client.lrem(f"history:{session_id}", 0, job_id)

    _app_mod.storage.delete_job(job_id)
    _app_mod.redis_client.delete(f"job:{job_id}")
    return jsonify({'status': 'deleted'})


@conversion_bp.route('/api/retry/<job_id>', methods=['POST'])
@require_valid_uuid('job_id')
def retry_job(job_id):
    """Clone a failed/revoked job and re-queue it with the same parameters."""
    job_data = _app_mod.redis_client.hgetall(f"job:{job_id}")
    if not job_data: return jsonify({'error': 'Not found'}), 404
    input_filename = job_data.get('filename')
    if not _app_mod.storage.file_exists(job_id, input_filename, folder='upload'):
        return jsonify({'error': 'Cleaned up'}), 400

    ocr_error = ensure_ocr_allowed(job_data.get('from'))
    if ocr_error:
        return ocr_error

    new_job_id = str(uuid.uuid4())
    _app_mod.storage.makedirs(new_job_id, folder='upload')
    _app_mod.storage.makedirs(new_job_id, folder='output')
    file_data = _app_mod.storage.read_file(job_id, input_filename, folder='upload')
    _app_mod.storage.save_file(new_job_id, input_filename, file_data, folder='upload')

    # Batches already converted are not converted again.
    saved = _app_mod.storage.list_files(job_id, folder='output')
    if any(name.startswith('batches/') for name in saved):
        for name in saved:
            if name.startswith(('batches/', 'images/')):
                data = _app_mod.storage.read_file(job_id, name, folder='output')
                _app_mod.storage.save_file(new_job_id, name, data, folder='output')

    to_info = next((f for f in FORMATS if f['key'] == job_data.get('to')), None)
    output_filename = f"{os.path.splitext(input_filename)[0]}.{to_info['extension'].lstrip('.')}"

    _app_mod.update_job_metadata(new_job_id, build_job_metadata(
        input_filename, job_data.get('from'), job_data.get('to'),
        force_ocr=job_data.get('force_ocr'),
        use_llm=job_data.get('use_llm'),
    ))
    _app_mod.redis_client.zadd('jobs:active', {new_job_id: time.time()})

    original_from = job_data.get('from')
    if original_from == 'pdf_marker':
        task_name = 'tasks.convert_with_marker'
    elif original_from == 'pdf_hybrid':
        task_name = 'tasks.convert_with_hybrid'
    elif original_from == 'pdf_marker_slm':
        task_name = 'tasks.convert_with_marker_slm'
    elif original_from == 'pdf_ocr':
        task_name = 'tasks.convert_with_ocr'
    else:
        task_name = 'tasks.convert_document'
    task_args = [new_job_id, input_filename, output_filename, original_from, job_data.get('to')]

    # Validate marker options against the allowlist before retry.
    # Build a form-like dict from the stored job data so _validate_marker_options
    # can reject unrecognised keys (e.g. use_llm) with a 400 rather than silently
    # passing them through to PdfConverter on retry.
    # _validate_marker_options reads form values with the HTML checkbox
    # convention ("on" means set), so a synthesised form must use it too —
    # any other truthy string reads as False and silently drops the option.
    # job_data stores these as the strings 'True'/'False', so compare explicitly —
    # a bare truthiness check treats the string 'False' as set.
    _form = {
        'force_ocr': 'on' if job_data.get('force_ocr') == 'True' else 'off',
        'include_images': 'on',  # default for retry
    }
    # Only surface use_llm when the stored job actually requested it: the
    # validator rejects on the key being present at all, so an unconditional
    # key would 400 every retry.
    if job_data.get('use_llm') == 'True':
        _form['use_llm'] = 'on'
    if original_from in ('pdf_marker', 'pdf_hybrid', 'pdf_marker_slm'):
        options, err = _validate_marker_options(_form)
        if err is not None:
            return err
    else:
        options = {
            'force_ocr': job_data.get('force_ocr') == 'True',
            'use_llm': job_data.get('use_llm') == 'True',
            'include_images': True,
        }

    # GPU tasks go to gpu queue; CPU tasks go to default
    if task_name in ('tasks.convert_with_marker', 'tasks.convert_with_marker_slm', 'tasks.convert_with_hybrid'):
        retry_queue = 'gpu'
    else:
        retry_queue = 'default'
    _app_mod.celery.send_task(task_name, args=task_args, task_id=new_job_id, queue=retry_queue)

    session_id = session.get('session_id')
    _app_mod.redis_client.lpush(f"history:{session_id}", new_job_id)
    return jsonify({'status': 'retried', 'new_job_id': new_job_id})


def _file_missing(job_id):
    """Say whether a missing file was deleted by cleanup or never existed."""
    if _app_mod.redis_client.exists(f"expired:{job_id}") == 1:
        return "This file has expired and was deleted. Please convert or capture it again.", 410
    return "Not found", 404


@conversion_bp.route('/download/<job_id>')
@require_valid_uuid('job_id')
def download_file(job_id):
    """Serve the converted output file for download, decrypting if necessary."""
    if not _app_mod.storage.job_dir_exists(job_id, folder='output'):
        return _file_missing(job_id)
    all_files = _app_mod.storage.list_files(job_id, folder='output')
    if not all_files: return "Not found", 404

    # Exclude internal metadata from user-facing downloads
    user_files = [f for f in all_files if os.path.basename(f) != 'metadata.json']
    if not user_files: return "Not found", 404

    # Check for subdirectories (e.g., images/)
    has_subdirs = any('/' in f for f in user_files)
    if has_subdirs:
        return download_zip(job_id)

    top_files = [f for f in user_files if not f.startswith('.')]
    if not top_files: return "Not found", 404
    target_file = top_files[0]

    job_meta = _app_mod.redis_client.hgetall(f"job:{job_id}")
    is_encrypted = job_meta.get('encrypted') == 'true'

    if is_encrypted:
        encrypted_path = _app_mod.storage.get_local_path(job_id, target_file, folder='output')
        decrypted_path = _app_mod.decrypt_file_to_temp(encrypted_path, job_id)
        if decrypted_path is None:
            return "Decryption failed", 500

        current_time = str(time.time())
        _app_mod.update_job_metadata(job_id, {
            'downloaded_at': str(time.time()),
            'last_viewed': current_time
        })

        try:
            return _app_mod.send_file(
                decrypted_path,
                as_attachment=True,
                download_name=target_file
            )
        finally:
            if os.path.exists(decrypted_path):
                os.remove(decrypted_path)
    else:
        current_time = str(time.time())
        _app_mod.update_job_metadata(job_id, {
            'downloaded_at': str(time.time()),
            'last_viewed': current_time
        })
        return _app_mod.storage.serve_download(job_id, target_file, folder='output')


@conversion_bp.route('/download_zip/<job_id>')
@require_valid_uuid('job_id')
def download_zip(job_id):
    """Bundle all output files into an in-memory ZIP and serve for download."""
    if not _app_mod.storage.job_dir_exists(job_id, folder='output'):
        return _file_missing(job_id)

    job_meta = _app_mod.redis_client.hgetall(f"job:{job_id}")
    is_encrypted = job_meta.get('encrypted') == 'true'

    def _generate_zip():
        buf = io.BytesIO()
        temp_files = []
        try:
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                for rel_path in _app_mod.storage.list_files(job_id, folder='output'):
                    if os.path.basename(rel_path) == 'metadata.json':
                        continue
                    if is_encrypted:
                        abs_path = _app_mod.storage.get_local_path(job_id, rel_path, folder='output')
                        decrypted_path = _app_mod.decrypt_file_to_temp(abs_path, job_id)
                        if decrypted_path is None:
                            logging.error(f"Failed to decrypt {rel_path} for zip download")
                            continue
                        zf.write(decrypted_path, rel_path)
                        temp_files.append(decrypted_path)
                    else:
                        file_data = _app_mod.storage.read_file(job_id, rel_path, folder='output')
                        zf.writestr(rel_path, file_data)
            buf.seek(0)
            yield buf.read()
        finally:
            for temp_file in temp_files:
                if os.path.exists(temp_file):
                    os.remove(temp_file)

    current_time = str(time.time())
    _app_mod.update_job_metadata(job_id, {
        'downloaded_at': str(time.time()),
        'last_viewed': current_time
    })

    orig = job_meta.get('filename', '')
    if orig:
        stem = os.path.splitext(orig)[0]
        zip_name = secure_filename(stem)[:200] + '.zip'
    else:
        zip_name = f'conversion_{job_id}.zip'

    return Response(
        _generate_zip(),
        mimetype='application/zip',
        headers={
            'Content-Disposition': f'attachment; filename="{zip_name}"',
        }
    )


# ── REST API v1 ─────────────────────────────────────────────────────────────

def _validate_v1_convert_params(to_format, engine, raw_pandoc_options):
    """Validate to_format, engine, and pandoc_options for /api/v1/convert.

    Returns (error_response, cleaned_pandoc_options). error_response is None
    on success.
    """
    if not to_format:
        return (jsonify({'error': 'Missing required field: to_format'}), 400), None

    if to_format not in [f['key'] for f in FORMATS if f['direction'] in ['Both', 'Output Only']]:
        return (jsonify({'error': f'Unsupported output format: {escape(to_format)}'}), 422), None

    if engine not in ['pandoc', 'marker', 'hybrid', 'marker_slm', 'ocr']:
        return (jsonify({'error': f'Invalid engine: {escape(engine)}. Must be "pandoc", "marker", "hybrid", "marker_slm", or "ocr"'}), 422), None

    pandoc_options = None
    if raw_pandoc_options:
        try:
            pandoc_options = json.loads(raw_pandoc_options)
        except (json.JSONDecodeError, ValueError):
            return (jsonify({'error': 'pandoc_options must be valid JSON'}), 400), None
        if not isinstance(pandoc_options, dict):
            return (jsonify({'error': 'pandoc_options must be a JSON object'}), 400), None
        if engine != 'pandoc':
            return (jsonify({'error': 'pandoc_options only valid with engine=pandoc'}), 422), None
        cleaned, errors = validate_pandoc_options(pandoc_options)
        if errors:
            return (jsonify({'error': 'Invalid pandoc_options', 'details': errors}), 422), None
        pandoc_options = cleaned if cleaned else None

    return None, pandoc_options


def _resolve_v1_convert_format(filename, from_format, engine):
    """Auto-detect from_format if omitted, and resolve engine+format to the
    internal from_format key used for task routing (e.g. pdf -> pdf_marker).

    Returns (error_response, from_format, internal_from_format).
    """
    if not from_format:
        ext = os.path.splitext(filename)[1].lower()
        from_format = detect_format_from_extension(ext)
        if not from_format:
            return (jsonify({'error': f'Cannot auto-detect format from extension: {escape(ext)}'}), 422), None, None

    if engine == 'marker' and from_format == 'pdf':
        internal_from_format = 'pdf_marker'
    elif engine == 'hybrid' and from_format == 'pdf':
        internal_from_format = 'pdf_hybrid'
    elif engine == 'marker_slm' and from_format == 'pdf':
        internal_from_format = 'pdf_marker_slm'
    elif engine == 'ocr' and from_format == 'pdf':
        # Story 2.1b: CPU-only Tesseract OCR path for scanned PDFs.
        internal_from_format = 'pdf_ocr'
    else:
        internal_from_format = from_format

    return None, from_format, internal_from_format


def _enqueue_v1_convert_job(file, internal_from_format, to_format, engine,
                             force_ocr, use_llm, include_images, pandoc_options,
                             timestamp):
    """Create the job, save the upload, record metadata, and dispatch the
    Celery task for /api/v1/convert.

    Returns (error_response, job_id). error_response is None on success (a
    422 from content-type validation on failure).
    """
    ocr_error = ensure_ocr_allowed(internal_from_format)
    if ocr_error:
        return ocr_error, None

    job_id = str(uuid.uuid4())

    _app_mod.storage.makedirs(job_id, folder='upload')
    _app_mod.storage.makedirs(job_id, folder='output')

    safe_filename = secure_filename(file.filename)
    file_ext = os.path.splitext(safe_filename)[1].lower()
    is_valid_content, content_error = validate_file_content_type(file, file_ext)
    if not is_valid_content:
        return (jsonify({'error': content_error}), 422), None

    input_path = _app_mod.storage.get_local_path(job_id, safe_filename, folder='upload')
    file.save(input_path)

    output_filename = os.path.splitext(safe_filename)[0]
    format_info = next((f for f in FORMATS if f['key'] == to_format), None)
    if format_info:
        output_filename += format_info['extension']

    metadata = build_job_metadata(
        safe_filename, internal_from_format, to_format,
        created_at=timestamp, progress='0', engine=engine,
    )

    if engine == 'marker':
        metadata['force_ocr'] = str(force_ocr)
        metadata['use_llm'] = str(use_llm)

    _app_mod.update_job_metadata(job_id, metadata)
    _app_mod.redis_client.zadd('jobs:active', {job_id: time.time()})

    # GPU tasks go to gpu queue; CPU tasks use size-based routing
    file_size = _app_mod.storage.get_file_size(job_id, safe_filename, folder='upload')

    # Validate marker options against the allowlist before dispatch.
    # We build a form-like dict from the parsed parameters so _validate_marker_options
    # can reject unrecognised keys (e.g. use_llm) with a 400 rather than silently
    # passing them through to PdfConverter.
    # Checkbox convention, and conditional use_llm — see the retry path above.
    _form = {
        'force_ocr': 'on' if force_ocr else 'off',
        'include_images': 'on' if include_images else 'off',
    }
    if use_llm:
        _form['use_llm'] = 'on'
    if internal_from_format in ('pdf_marker', 'pdf_hybrid', 'pdf_marker_slm'):
        options, err = _validate_marker_options(_form)
        if err is not None:
            return err
    else:
        options = {'force_ocr': force_ocr, 'use_llm': use_llm, 'include_images': include_images}

    if internal_from_format == 'pdf_marker':
        _app_mod.celery.send_task(
            'tasks.convert_with_marker',
            args=[job_id, safe_filename, output_filename, internal_from_format, to_format, options],
            queue='gpu'
        )
    elif internal_from_format == 'pdf_hybrid':
        _app_mod.celery.send_task(
            'tasks.convert_with_hybrid',
            args=[job_id, safe_filename, output_filename, internal_from_format, to_format, options],
            queue='gpu'
        )
    elif internal_from_format == 'pdf_marker_slm':
        _app_mod.celery.send_task(
            'tasks.convert_with_marker_slm',
            args=[job_id, safe_filename, output_filename, internal_from_format, to_format, options],
            queue='gpu'
        )
    elif internal_from_format == 'pdf_ocr':
        # Story 2.1b: CPU-only OCR — size-routed like Pandoc, never 'gpu'.
        queue_name = 'high_priority' if file_size < 5 * 1024 * 1024 else 'default'
        _app_mod.celery.send_task(
            'tasks.convert_with_ocr',
            args=[job_id, safe_filename, output_filename, internal_from_format, to_format],
            queue=queue_name
        )
    else:
        task_kwargs = {}
        if pandoc_options:
            task_kwargs['pandoc_options'] = pandoc_options
        queue_name = 'high_priority' if file_size < 5 * 1024 * 1024 else 'default'
        _app_mod.celery.send_task(
            'tasks.convert_document',
            args=[job_id, safe_filename, output_filename, internal_from_format, to_format],
            kwargs=task_kwargs,
            queue=queue_name
        )

    return None, job_id


def _respond_v1_convert_success(job_id, timestamp):
    return jsonify({
        'job_id': job_id,
        'status': 'queued',
        'status_url': f'/api/v1/status/{job_id}',
        'created_at': datetime.fromtimestamp(float(timestamp)).isoformat() + 'Z'
    }), 202


@conversion_bp.route('/api/v1/convert', methods=['POST'])
@_app_mod.csrf.exempt
@_app_mod.require_api_key
# Story 4.2: Rate limit is configurable via CONVERT_RATE_LIMIT (config.py),
# not hardcoded. The callable is evaluated per-request so env overrides apply.
@_app_mod.limiter.limit(lambda: _app_mod.app_settings.convert_rate_limit)
def api_v1_convert():
    """REST API endpoint for document conversion submission."""
    if not _app_mod.check_disk_space():
        return jsonify({'error': 'Server storage full'}), 507

    if 'file' not in request.files:
        return jsonify({'error': 'Missing required field: file'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    to_format = request.form.get('to_format')
    from_format = request.form.get('from_format')
    engine = request.form.get('engine', 'pandoc')
    force_ocr = request.form.get('force_ocr', 'false').lower() == 'true'
    use_llm = request.form.get('use_llm', 'false').lower() == 'true'
    # Story 1.5: text-only consumers can skip extracted images entirely.
    include_images = request.form.get('include_images', 'true').lower() == 'true'
    raw_pandoc = request.form.get('pandoc_options')

    error, pandoc_options = _validate_v1_convert_params(to_format, engine, raw_pandoc)
    if error:
        return error

    error, from_format, internal_from_format = _resolve_v1_convert_format(file.filename, from_format, engine)
    if error:
        return error

    timestamp = str(time.time())
    error, job_id = _enqueue_v1_convert_job(
        file, internal_from_format, to_format, engine, force_ocr, use_llm,
        include_images, pandoc_options, timestamp
    )
    if error:
        return error

    return _respond_v1_convert_success(job_id, timestamp)


@conversion_bp.route('/api/v1/status/<job_id>', methods=['GET'])
@_app_mod.csrf.exempt
@require_valid_uuid('job_id')
def api_v1_status(job_id):
    """REST API endpoint for job status retrieval."""
    metadata = _app_mod.get_job_metadata(job_id)
    if not metadata:
        return jsonify({'error': 'Job not found'}), 404

    # Story 1.3: surface the Story 1.1/1.2 quality report, if this job has one.
    quality = None
    if metadata.get('quality_grade'):
        quality = {
            'grade': metadata['quality_grade'],
            'score': int(metadata.get('quality_score', 0)),
            'reasons': [r for r in metadata.get('quality_reasons', '').split(',') if r],
        }
        raw_metrics = metadata.get('quality_metrics')
        if raw_metrics:
            try:
                quality['metrics'] = json.loads(raw_metrics)
            except (json.JSONDecodeError, ValueError):
                pass

    status_value = metadata.get('status', 'unknown').lower()
    if metadata.get('status') == 'SUCCESS' and quality and quality['grade'] == 'poor':
        # Degraded output completes as completed-with-warnings, never silently
        # as plain success — the underlying Redis status stays SUCCESS
        # (retention/cleanup logic elsewhere keys off it unchanged).
        status_value = 'completed-with-warnings'

    response = {
        'job_id': job_id,
        'status': status_value,
        'progress': int(metadata.get('progress', 0)),
        'filename': metadata.get('filename'),
        'from_format': metadata.get('from'),
        'to_format': metadata.get('to'),
        'engine': metadata.get('engine', 'pandoc'),
        'created_at': datetime.fromtimestamp(float(metadata.get('created_at', 0))).isoformat() + 'Z'
    }
    if quality:
        response['quality'] = quality

    if 'started_at' in metadata:
        response['started_at'] = datetime.fromtimestamp(float(metadata['started_at'])).isoformat() + 'Z'

    if metadata.get('batch_warnings'):
        response['batch_warnings'] = metadata['batch_warnings']

    if metadata.get('status') == 'SUCCESS':
        if 'completed_at' in metadata:
            response['completed_at'] = datetime.fromtimestamp(float(metadata['completed_at'])).isoformat() + 'Z'

        if _app_mod.storage.job_dir_exists(job_id, folder='output'):
            all_files = _app_mod.storage.list_files(job_id, folder='output')
            files = [f for f in all_files if os.path.basename(f) != 'metadata.json']
            has_images_dir = any(f.startswith('images/') for f in all_files)
            is_multifile = len(files) > 1 or has_images_dir

            response['download_url'] = f'/api/v1/download/{job_id}'
            response['is_multifile'] = is_multifile
            response['file_count'] = len(files)

            if _app_mod.storage.file_exists(job_id, 'metadata.json', folder='output'):
                try:
                    meta_bytes = _app_mod.storage.read_file(job_id, 'metadata.json', folder='output')
                    marker_meta = json.loads(meta_bytes)
                    # Marker reports blocks per page, not totals.
                    page_stats = marker_meta.get('page_stats', [])
                    response['metadata'] = {
                        'pages': len(page_stats),
                        'images_extracted': sum(f.startswith('images/') for f in all_files),
                        'tables_detected': sum(
                            count for page in page_stats
                            for block_type, count in page.get('block_counts', [])
                            if block_type == 'Table')
                    }
                except Exception as e:
                    logging.error(f"Error reading Marker metadata for job {job_id}: {e}")

    if metadata.get('status') == 'FAILURE':
        if 'completed_at' in metadata:
            response['completed_at'] = datetime.fromtimestamp(float(metadata['completed_at'])).isoformat() + 'Z'
        if 'error' in metadata:
            response['error'] = metadata['error']

    slm_status = metadata.get('slm_status')
    if slm_status:
        slm_info = {'status': slm_status}
        if metadata.get('slm_title'):
            slm_info['title'] = metadata['slm_title']
        if metadata.get('slm_tags'):
            try:
                slm_info['tags'] = json.loads(metadata['slm_tags'])
            except Exception:
                slm_info['tags'] = []
        if metadata.get('slm_summary'):
            slm_info['summary'] = metadata['slm_summary']
        response['slm_metadata'] = slm_info

    return jsonify(response), 200


@conversion_bp.route('/api/v1/download/<job_id>', methods=['GET'])
@_app_mod.csrf.exempt
@_app_mod.require_api_key
@require_valid_uuid('job_id')
def api_v1_download(job_id):
    """REST API endpoint for downloading converted files."""
    metadata = _app_mod.get_job_metadata(job_id)
    if not metadata:
        return jsonify({'error': 'Job not found'}), 404

    if metadata.get('status') != 'SUCCESS':
        return jsonify({'error': 'Job not completed yet'}), 404

    if not _app_mod.storage.job_dir_exists(job_id, folder='output'):
        return jsonify({'error': 'Output files not found or expired'}), 410

    all_files = _app_mod.storage.list_files(job_id, folder='output')
    files = [f for f in all_files if os.path.basename(f) != 'metadata.json']
    if not files:
        return jsonify({'error': 'No output files found'}), 404

    _app_mod.update_job_metadata(job_id, {'last_viewed': str(time.time())})

    has_images_dir = any(f.startswith('images/') for f in all_files)
    is_multifile = len(files) > 1 or has_images_dir

    if is_multifile:
        return download_zip(job_id)
    else:
        return download_file(job_id)


@conversion_bp.route('/api/v1/formats', methods=['GET'])
@_app_mod.csrf.exempt
def api_v1_formats():
    """REST API endpoint to list supported formats and conversions."""
    input_formats = []
    output_formats = []

    for fmt in FORMATS:
        if fmt['direction'] in ['Both', 'Input Only']:
            input_formats.append({
                'name': fmt['name'],
                'key': fmt['key'],
                'extension': fmt['extension'],
                'mime_types': fmt.get('mime_types', []),
                'supports_marker': fmt['key'] in ['pdf_marker', 'pdf_hybrid'],
                'supports_pandoc': True
            })
        if fmt['direction'] in ['Both', 'Output Only']:
            output_formats.append({
                'name': fmt['name'],
                'key': fmt['key'],
                'extension': fmt['extension']
            })

    conversions = [
        {'from': 'pdf', 'to': 'markdown', 'engines': ['pandoc', 'marker'], 'recommended_engine': 'marker'},
        {'from': 'docx', 'to': 'markdown', 'engines': ['pandoc'], 'recommended_engine': 'pandoc'},
        {'from': 'markdown', 'to': 'pdf', 'engines': ['pandoc'], 'recommended_engine': 'pandoc'},
        {'from': 'markdown', 'to': 'docx', 'engines': ['pandoc'], 'recommended_engine': 'pandoc'},
    ]

    return jsonify({
        'input_formats': input_formats,
        'output_formats': output_formats,
        'conversions': conversions
    }), 200


@conversion_bp.route('/api/v1/jobs/<job_id>/extract-metadata', methods=['POST'])
@_app_mod.csrf.exempt
@_app_mod.require_api_key
@require_valid_uuid('job_id')
def api_v1_extract_metadata(job_id):
    """Manually trigger SLM metadata extraction for a completed job."""
    metadata = _app_mod.get_job_metadata(job_id)
    if not metadata:
        return jsonify({'error': 'Job not found'}), 404

    if metadata.get('status') != 'SUCCESS':
        return jsonify({'error': 'Job must be in SUCCESS state'}), 409

    md_file = None
    if _app_mod.storage.job_dir_exists(job_id, folder='output'):
        for f in _app_mod.storage.list_files(job_id, folder='output'):
            if f.endswith('.md'):
                md_file = _app_mod.storage.get_local_path(job_id, f, folder='output')
                break

    if not md_file:
        return jsonify({'error': 'No markdown output found for this job'}), 404

    _app_mod.celery.send_task('tasks.extract_slm_metadata', args=[job_id, md_file], queue='default')
    _app_mod.update_job_metadata(job_id, {'slm_status': 'PENDING'})

    return jsonify({'job_id': job_id, 'status': 'queued', 'message': 'SLM extraction queued'}), 202
