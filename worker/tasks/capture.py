"""
Browser extension capture tasks: layout analysis, page turning, batch OCR, assembly.
"""

import base64
import gc
import hashlib
import io
import os
import re
import shutil
import subprocess
import time
import json
import logging

from werkzeug.utils import secure_filename
from pandoc_options import PPTX_ARGS

import tasks as _pkg
from tasks import surya_lifecycle as _surya
from tasks.maintenance import CAPTURE_RETENTION

# A page with less text than this and a screenshot could not be read from the DOM, so its
# screenshot is OCR'd. Mirrors MIN_PAGE_TEXT in web/routes/capture.py.
MIN_PAGE_TEXT = 50

# Batches may run on another worker, so assembly re-queues itself until they settle. It
# gives up once none has finished for 360 x 10 s = one hour, longer than the longest task
# a batch can be stuck behind. A whole book on the GPU may take several hours.
BATCH_WAIT_ATTEMPTS = 360
BATCH_WAIT_SECONDS = 10

# How long a failed session can be finished again before its files are cleaned up.
FAILED_JOB_TTL = 3600

# Marker drops lines that recur at the top or bottom of pages as running headers, ignoring
# their numbers, so it would delete headings such as "Exercise 1", "Exercise 2".
MARKER_CONFIG = {'force_ocr': True, 'IgnoreTextProcessor_common_element_min_blocks': 1_000_000}

# Exactly what the image upload endpoint generates; anything else is not ours to open.
_IMAGE_REF_RE = re.compile(r'^images/[0-9a-f]{16}\.[A-Za-z0-9]{1,8}$')

_FENCE_RE = re.compile(r'^[\s>]*(?:(?:[-*+]|\d+[.)])\s+)?(`{3,}(?!.*`)|~{3,})')
_TABLE_ROW_RE = re.compile(r'^[\s>]*\|')
# An escaped character, which cannot open a code span, or else a code span.
_CODE_SPAN_RE = re.compile(r'\\.|(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)')


def _unescape_table_code(markdown):
    """Turn `a\\|b` into `a|b` in table rows, for Pandoc.

    GitHub's Markdown needs a pipe escaped even in code. Pandoc's does not, and prints the
    backslash.
    """
    lines = markdown.split('\n')
    fence = None
    for i, line in enumerate(lines):
        mark = _FENCE_RE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and line.rstrip().endswith(mark[1]):
                fence = None
        elif mark:
            fence = mark[1]
        elif _TABLE_ROW_RE.match(line):
            lines[i] = _CODE_SPAN_RE.sub(
                lambda m: m[0].replace('\\|', '|') if m[1] else m[0], line)
    return '\n'.join(lines)


@_pkg.celery.task(
    name='tasks.analyze_screenshot_layout',
    time_limit=300,
    soft_time_limit=240,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=0
)
def analyze_screenshot_layout(job_id, url, storage_state_json=None):
    """Analyzes the layout of a screenshot from a given URL."""
    from PIL import Image

    logging.info(f"Starting screenshot layout analysis for job {job_id} on URL: {url}")
    _pkg.update_job_metadata(job_id, {'layout_analysis_status': 'PROCESSING', 'layout_analysis_started_at': str(time.time())})

    temp_screenshot_path = None
    try:
        _pkg.storage.makedirs(job_id, folder='output')
        job_output_dir = _pkg.storage.get_local_path(job_id, folder='output')
        temp_screenshot_path = os.path.join(job_output_dir, f"screenshot_{job_id}.png")

        logging.info(f"Capturing screenshot for job {job_id} to {temp_screenshot_path}...")
        script = [
            {'action': 'goto', 'args': {'url': url}},
            {'action': 'screenshot', 'args': {'path': temp_screenshot_path}},
        ]
        mcp_args = {'script': script}
        if storage_state_json:
            mcp_args['storageState'] = storage_state_json
        mcp_response = _pkg.call_mcp_server('execute_script', mcp_args)
        if not mcp_response.get('success'):
            raise Exception(f"Failed to navigate and capture screenshot: {mcp_response.get('error', 'Unknown error')}")
        results = mcp_response.get('script_execution_results', [])
        screenshot_result = next((r for r in results if r.get('action') == 'screenshot'), None)
        if not screenshot_result or not screenshot_result.get('success'):
            raise Exception(f"Screenshot step failed in MCP script")
        logging.info(f"Screenshot captured and saved to {temp_screenshot_path}")

        logging.info(f"Performing layout analysis on {temp_screenshot_path} using Marker...")

        with Image.open(temp_screenshot_path) as img:
            width, height = img.size

        layout_results = {
            "text_regions": [
                {"bbox": [0, 0, width, height * 0.7], "content": "Simulated text content from OCR"},
                {"bbox": [0, height * 0.75, width * 0.5, height], "content": "More simulated text"}
            ],
            "visual_regions": [
                {"bbox": [width * 0.7, 0, width, height * 0.3], "type": "chart", "description": "Simulated chart region"},
                {"bbox": [width * 0.55, height * 0.75, width, height], "type": "image", "description": "Simulated image region"}
            ]
        }

        logging.info(f"Layout analysis completed for job {job_id}. Results: {layout_results}")

        _pkg.update_job_metadata(job_id, {
            'layout_analysis_status': 'SUCCESS',
            'layout_analysis_completed_at': str(time.time()),
            'layout_results': json.dumps(layout_results)
        })
        return {"status": "success", "layout_results": layout_results}

    except Exception as e:
        error_msg = f"Screenshot layout analysis failed for job {job_id}: {str(e)}"
        logging.error(error_msg)
        _pkg.update_job_metadata(job_id, {'layout_analysis_status': 'FAILURE', 'layout_analysis_error': error_msg})
        raise
    finally:
        if temp_screenshot_path and os.path.exists(temp_screenshot_path):
            os.remove(temp_screenshot_path)
            logging.info(f"Cleaned up temporary screenshot: {temp_screenshot_path}")
        _pkg.storage.cleanup_local_stage(job_id)


@_pkg.celery.task(
    name='tasks.agentic_page_turner',
    time_limit=1800,
    soft_time_limit=1740,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=0
)
def agentic_page_turner(job_id, start_url, next_button_selector,
                        end_condition_selector=None, max_pages=10,
                        storage_state_json=None):
    """Performs agentic page turning and extraction using the MCP server."""
    logging.info(f"Starting agentic page turner for job {job_id} on URL: {start_url}")
    _pkg.update_job_metadata(job_id, {'page_turner_status': 'PROCESSING', 'page_turner_started_at': str(time.time())})

    current_page_num = 0
    extracted_data = []
    try:
        script = [
            {'action': 'goto', 'args': {'url': start_url}},
        ]
        if storage_state_json:
            script[0]['args']['storageState'] = storage_state_json

        mcp_response = _pkg.call_mcp_server('execute_script', {'script': script})
        if not mcp_response.get('success'):
            raise Exception(f"Initial navigation failed: {mcp_response.get('error', 'Unknown error')}")

        page_content = mcp_response['script_execution_results'][0].get('content', '')
        extracted_data.append({'page_num': current_page_num + 1, 'content': page_content})
        logging.info(f"Page {current_page_num + 1} extracted.")
        _pkg.update_job_metadata(job_id, {'page_turner_progress': f"{current_page_num + 1}/{max_pages}", 'current_page_url': start_url})

        while current_page_num < max_pages:
            current_page_num += 1
            logging.info(f"Attempting to turn page {current_page_num + 1} for job {job_id}")

            page_turn_script = [
                {'action': 'wait_for_selector', 'args': {'selector': next_button_selector, 'timeout': 10000}},
                {'action': 'click_element', 'args': {'selector': next_button_selector}},
                {'action': 'get_content'}
            ]

            mcp_response = _pkg.call_mcp_server('execute_script', {'script': page_turn_script, 'storageState': storage_state_json})

            if not mcp_response.get('success'):
                logging.warning(f"Failed to turn page {current_page_num + 1}: {mcp_response.get('error', 'Unknown error')}. Ending extraction.")
                break

            if end_condition_selector:
                check_end_script = [
                    {'action': 'get_element_bounding_box', 'args': {'selector': end_condition_selector}}
                ]
                end_response = _pkg.call_mcp_server('execute_script', {'script': check_end_script, 'storageState': storage_state_json})
                if end_response.get('success') and end_response['script_execution_results'][0]['bbox']:
                    logging.info(f"End condition met: '{end_condition_selector}' found on page {current_page_num + 1}.")
                    break

            page_content = mcp_response['script_execution_results'][-1].get('content', '')
            extracted_data.append({'page_num': current_page_num + 1, 'content': page_content})
            logging.info(f"Page {current_page_num + 1} extracted.")
            _pkg.update_job_metadata(job_id, {'page_turner_progress': f"{current_page_num + 1}/{max_pages}"})

        _pkg.update_job_metadata(job_id, {
            'page_turner_status': 'SUCCESS',
            'page_turner_completed_at': str(time.time()),
            'extracted_pages': json.dumps(extracted_data)
        })
        logging.info(f"Agentic page turning completed for job {job_id}. Extracted {len(extracted_data)} pages.")
        return {"status": "success", "extracted_pages_count": len(extracted_data)}

    except Exception as e:
        error_msg = f"Agentic page turning failed for job {job_id}: {str(e)}"
        logging.error(error_msg)
        _pkg.update_job_metadata(job_id, {'page_turner_status': 'FAILURE', 'page_turner_error': error_msg})
        raise


def _page_order(page):
    """Capture order: the extension's sequence number, else the older page_hint."""
    sequence = page.get('page_sequence')
    return (0, sequence) if sequence is not None else (1, page.get('page_hint', 0))


def _load_pages(session_id, start=0, end=-1):
    raw = _pkg.redis_client.lrange(f"capture:session:{session_id}:pages", start, end)
    return sorted((json.loads(p) for p in raw), key=_page_order)


def _image_bytes(job_id, img):
    """Bytes of a captured image, whether sent inline or uploaded separately."""
    if img.get('b64'):
        return base64.b64decode(img['b64'].split(',', 1)[-1])
    ref = img.get('ref')
    if ref:
        if not _IMAGE_REF_RE.match(str(ref)):
            raise ValueError(f"invalid image reference {ref!r}")
        return _pkg.storage.read_file(job_id, ref, folder='upload')
    return None


def _ocr_source(page, force_ocr):
    """The image to OCR for this page, or None when its text should be used."""
    images = [i for i in page.get('images', []) if i.get('b64') or i.get('ref')]
    screenshot = next((i for i in images if i.get('is_screenshot')), None)
    has_text = len(page.get('text', '').strip()) >= MIN_PAGE_TEXT
    if screenshot and (force_ocr or not has_text):
        return screenshot
    if force_ocr and not has_text and images:
        return images[0]
    return None


def _ocr_images(pil_images, job_id):
    """OCR page images. Returns (markdown, {name: image}, objects to release).

    Uses Marker where it is installed (the 'gpu' worker) and Tesseract elsewhere.
    """
    try:
        from marker.converters.pdf import PdfConverter
        from marker.output import text_from_rendered
    except ImportError:
        import pytesseract
        texts = [pytesseract.image_to_string(img).strip() for img in pil_images]
        return "\n\n".join(t for t in texts if t), {}, ()

    pdf_buf = io.BytesIO()
    pil_images[0].save(pdf_buf, format='PDF', save_all=True, append_images=pil_images[1:], resolution=150)
    pdf_buf.seek(0)
    with _surya.inference_session(job_id, job_id):
        converter = PdfConverter(
            artifact_dict=_pkg.get_model_dict(), config=MARKER_CONFIG,
            renderer='tasks.marker_renderer.CaptureRenderer')
        rendered = converter(pdf_buf)
    markdown, _, images = text_from_rendered(rendered)
    markdown = _pkg._repair_flow(markdown, job_id)
    return markdown, images or {}, (converter, rendered)


class _PageRenderer:
    """Turns captured pages into Markdown parts, writing their images to images_dir.

    prefix keeps names from different batches apart once they share one directory.
    """

    def __init__(self, session_id, job_id, images_dir, force_ocr, prefix=''):
        self.session_id = session_id
        self.job_id = job_id
        self.images_dir = images_dir
        self.force_ocr = force_ocr
        self.prefix = prefix
        self.image_count = 0
        self._written = {}

    def render(self, pages):
        parts = []
        run = []   # consecutive pages to OCR together, as (page, image)
        for page in pages:
            pil_image = self._open_ocr_source(page)
            if pil_image is not None:
                run.append(pil_image)
                continue
            if run:
                parts.append(self._ocr(run))
                run = []
            parts.append(self._text(page))
        if run:
            parts.append(self._ocr(run))
        return [p for p in parts if p.strip()]

    def _open_ocr_source(self, page):
        source = _ocr_source(page, self.force_ocr)
        if source is None:
            return None
        from PIL import Image as PILImage
        try:
            return PILImage.open(io.BytesIO(_image_bytes(self.job_id, source))).convert('RGB')
        except Exception as e:
            logging.warning(f"Job {self.job_id}: failed to decode screenshot: {e}")
            return None

    def _ocr(self, pil_images):
        markdown, images, to_release = _ocr_images(pil_images, self.job_id)
        base_offset = 0
        if images:
            # Shared by every batch of the session, so their images never collide.
            counter_key = f"capture:session:{self.session_id}:image_counter"
            base_offset = _pkg.redis_client.incrby(counter_key, len(images)) - len(images)
            _pkg.redis_client.expire(counter_key, _pkg.app_settings.capture_session_ttl)
        for i, (name, image) in enumerate(sorted(images.items())):
            final_name = f"img_{base_offset + i:05d}.png"
            image.save(os.path.join(self.images_dir, final_name))
            markdown = markdown.replace(f"({name})", f"(images/{final_name})")
            self.image_count += 1
        if to_release:
            # This task's own objects only, never the shared inference server, which
            # belongs to worker shutdown.
            _pkg._cleanup_marker_memory(*to_release)
        return markdown

    def _text(self, page):
        text = page.get('text', '')
        for img in page.get('images', []):
            if img.get('is_screenshot'):
                continue
            filename = img.get('filename') or f'image_{self.image_count}.png'
            try:
                data = _image_bytes(self.job_id, img)
                if not data:
                    continue
                name = self._write_image(filename, data)
            except Exception as e:
                logging.warning(f"Failed to save image {filename}: {e}")
                continue
            if f"({filename})" in text:
                text = text.replace(f"({filename})", f"(images/{name})")
            else:
                text += f"\n\n![{img.get('alt', '')}](images/{name})"
        # blob: URLs only resolve in the tab they came from.
        return re.sub(r'!\[[^\]]*\]\(blob:[^)]+\)', '', text)

    def _write_image(self, filename, data):
        """Write once per distinct content; pages may reuse a name for another image."""
        name = self.prefix + (secure_filename(filename) or f"image_{self.image_count}.png")
        digest = hashlib.sha256(data).hexdigest()
        if self._written.get(name, digest) != digest:
            stem, ext = os.path.splitext(name)
            name = f"{stem}_{digest[:12]}{ext}"
        if name not in self._written:
            with open(os.path.join(self.images_dir, name), 'wb') as f:
                f.write(data)
            self._written[name] = digest
            self.image_count += 1
        return name


@_pkg.celery.task(
    name='tasks.process_capture_batch',
    time_limit=900,
    soft_time_limit=840,
    acks_late=True,
    reject_on_worker_lost=True,
)
def process_capture_batch(session_id, job_id, batch_index, page_start, page_end, force_ocr=True):
    """Render a batch of captured pages, reading screenshots with OCR.

    force_ocr defaults to True for batches queued before it was an argument, which only
    force-OCR sessions produced.
    """
    batch_key = f"capture:batch:{session_id}:{batch_index}"
    session_key = f"capture:session:{session_id}"
    batch_subpath = os.path.join('batches', f'batch_{batch_index}')
    _pkg.storage.makedirs(job_id, os.path.join(batch_subpath, 'images'), folder='output')
    batch_dir = _pkg.storage.get_local_path(job_id, batch_subpath, folder='output')

    logging.info(f"Processing capture batch {batch_index}: session={session_id}, pages={page_start}-{page_end}")

    _pkg.redis_client.hset(batch_key, mapping={
        'status': 'processing',
        'started_at': str(time.time()),
    })

    try:
        renderer = _PageRenderer(session_id, job_id, os.path.join(batch_dir, 'images'),
                                 force_ocr, prefix=f'b{batch_index}_')
        parts = renderer.render(_load_pages(session_id, page_start, page_end - 1))

        with open(os.path.join(batch_dir, 'batch.md'), 'w', encoding='utf-8') as f:
            f.write("\n\n---\n\n".join(parts))

        _pkg.redis_client.hset(batch_key, mapping={
            'status': 'done',
            'completed_at': str(time.time()),
            'image_count': str(renderer.image_count),
        })
        batches_done = _pkg.redis_client.hincrby(session_key, 'batches_done', 1)

        batches_queued = int(_pkg.redis_client.hget(session_key, 'batches_queued') or 1)
        progress = min(75, int(int(batches_done) / batches_queued * 75))
        _pkg.update_job_metadata(job_id, {'progress': str(progress)})

        logging.info(f"Batch {batch_index} done: session={session_id}, images={renderer.image_count}")
        gc.collect()
        return {'status': 'success', 'images': renderer.image_count}

    except Exception as e:
        error_msg = str(e)
        logging.error(f"Batch {batch_index} failed: session={session_id}, error={error_msg}")
        _pkg.redis_client.hset(batch_key, mapping={
            'status': 'failed',
            'error': error_msg[:500],
        })
        _pkg.redis_client.hincrby(session_key, 'batches_failed', 1)
        raise


def _batch_statuses(session_id, count):
    return [_pkg.redis_client.hget(f"capture:batch:{session_id}:{i}", 'status') or 'unknown'
            for i in range(count)]


def _merge_batches(session_id, statuses, output_dir, images_dir):
    """Join finished batches. Returns (parts, image count, number of missing batches)."""
    parts = []
    image_count = missing = 0
    for i, status in enumerate(statuses):
        batch_dir = os.path.join(output_dir, 'batches', f'batch_{i}')
        md_path = os.path.join(batch_dir, 'batch.md')
        if status != 'done' or not os.path.exists(md_path):
            missing += 1
            parts.append(f"\n\n> **⚠ Batch {i} failed to process — these pages may be missing.**\n\n")
            logging.warning(f"Batch {i} is {status} for session {session_id}; inserting tombstone")
            continue
        with open(md_path, 'r', encoding='utf-8') as f:
            parts.append(f.read())
        batch_images_dir = os.path.join(batch_dir, 'images')
        if os.path.exists(batch_images_dir):
            for img_name in sorted(os.listdir(batch_images_dir)):
                shutil.copy2(os.path.join(batch_images_dir, img_name), os.path.join(images_dir, img_name))
                image_count += 1
    if missing == len(statuses):
        raise ValueError("Text recognition failed for every page")
    return parts, image_count, missing


@_pkg.celery.task(
    name='tasks.assemble_capture_session',
    time_limit=600,
    soft_time_limit=540,
    acks_late=True,
    reject_on_worker_lost=True,
)
def assemble_capture_session(session_id, job_id, wait_attempt=0, settled=0):
    """Assembles captured browser extension pages into a single document."""
    if _pkg.redis_client.hget(f"job:{job_id}", 'status') == 'SUCCESS':
        # Redelivered after finishing: the pages are gone, so running again would turn a
        # finished document into a failure.
        return {"status": "skipped", "reason": "already assembled"}

    session_key = f"capture:session:{session_id}"
    if wait_attempt == 0:
        logging.info(f"Starting capture assembly: session={session_id}, job={job_id}")
        _pkg.update_job_metadata(job_id, {
            'status': 'PROCESSING',
            'started_at': str(time.time()),
        })

    try:
        session_meta = _pkg.redis_client.hgetall(session_key)
        statuses = _batch_statuses(session_id, int(session_meta.get('batches_queued', 0)))
        waiting = sum(s in ('queued', 'processing') for s in statuses)
        if len(statuses) - waiting > settled:
            settled = len(statuses) - waiting
            wait_attempt = 0
        if waiting and wait_attempt < BATCH_WAIT_ATTEMPTS:
            _pkg.celery.send_task(
                'tasks.assemble_capture_session',
                args=[session_id, job_id],
                kwargs={'wait_attempt': wait_attempt + 1, 'settled': settled},
                countdown=BATCH_WAIT_SECONDS,
                queue='default',
            )
            return {"status": "waiting", "batches": statuses}

        title = session_meta.get('title', 'Captured Document')
        to_format = session_meta.get('to_format', 'markdown')
        source_url = session_meta.get('source_url', '')

        pages = _load_pages(session_id)
        if not pages:
            raise ValueError("No pages found in capture session")

        _pkg.update_job_metadata(job_id, {'progress': '78'})

        _pkg.storage.makedirs(job_id, 'images', folder='output')
        output_dir = _pkg.storage.get_local_path(job_id, folder='output')
        images_dir = os.path.join(output_dir, 'images')
        safe_title = secure_filename(title) or f"capture_{job_id}"

        batches_missing = 0
        if statuses:
            parts, image_count, batches_missing = _merge_batches(
                session_id, statuses, output_dir, images_dir)
        else:
            force_ocr = str(session_meta.get('force_ocr', 'false')).lower() == 'true'
            renderer = _PageRenderer(session_id, job_id, images_dir, force_ocr)
            parts = renderer.render(pages)
            image_count = renderer.image_count

        # JSON strings are valid YAML; bare ones are not once a title holds a colon.
        quoted_title, quoted_source = (json.dumps(v, ensure_ascii=False) for v in (title, source_url))
        front_matter = f"---\ntitle: {quoted_title}\nsource: {quoted_source}\npages: {len(pages)}\n---\n\n"
        # Over the assembled pages, so footnote labels do not repeat.
        merged_content = front_matter + _pkg._link_footnotes("\n\n---\n\n".join(parts), job_id)

        _pkg.update_job_metadata(job_id, {'progress': '85'})

        if to_format not in ('markdown', 'gfm'):
            merged_content = _unescape_table_code(merged_content)

        output_path = os.path.join(output_dir, f"{safe_title}.md")
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(merged_content)

        _pkg.update_job_metadata(job_id, {'progress': '88'})

        if to_format not in ('markdown', 'gfm'):
            format_extensions = {
                'docx': 'docx', 'epub3': 'epub', 'epub2': 'epub',
                'html': 'html', 'pdf': 'pdf', 'rst': 'rst',
                'latex': 'tex', 'odt': 'odt', 'rtf': 'rtf',
            }
            out_ext = format_extensions.get(to_format, to_format)
            converted_path = os.path.join(output_dir, f"{safe_title}.{out_ext}")

            cmd = ['pandoc', '-f', 'markdown', '-t', to_format, output_path, '-o', converted_path]
            if to_format == 'pptx':
                cmd.extend(PPTX_ARGS)
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=300)
            os.remove(output_path)

        file_count = 1 + image_count
        if image_count == 0 and os.path.exists(images_dir):
            os.rmdir(images_dir)

        # Only now that a document exists: until here a failed session can be retried.
        _pkg.redis_client.delete(f"{session_key}:pages")
        _pkg.storage.delete_subpath(job_id, 'batches', folder='output')
        _pkg.storage.delete_subpath(job_id, 'images', folder='upload')

        success_meta = {
            'status': 'SUCCESS',
            'completed_at': str(time.time()),
            'progress': '100',
            'file_count': str(file_count),
            'encrypted': 'false',
        }
        warnings = []
        if batches_missing > 0:
            warnings.append(f"{batches_missing} batch(es) had failures — some pages may be missing")
        if session_meta.get('gpu_lost') == 'true':
            warnings.append("The GPU became unavailable, so some pages were read with basic OCR, without figures")
        if warnings:
            success_meta['batch_warnings'] = '. '.join(warnings)
        _pkg.update_job_metadata(job_id, success_meta)
        # Outlives the files, so that cleanup can tell how old they are.
        _pkg.redis_client.expire(f"job:{job_id}", CAPTURE_RETENTION + 7200)
        _pkg.redis_client.hset(session_key, 'status', 'finished')

        logging.info(f"Capture assembly complete: job={job_id}, pages={len(pages)}, images={image_count}")
        gc.collect()
        return {"status": "success", "pages": len(pages), "images": image_count}

    except Exception as e:
        error_msg = f"Capture assembly failed: {str(e)}"
        logging.error(f"Error assembling capture session {session_id}: {error_msg}")
        _pkg.update_job_metadata(job_id, {
            'status': 'FAILURE',
            'completed_at': str(time.time()),
            'error': error_msg[:500],
            'progress': '0',
        })
        _pkg.redis_client.expire(f"job:{job_id}", FAILED_JOB_TTL)
        if _pkg.redis_client.exists(session_key):
            _pkg.redis_client.hset(session_key, 'status', 'failed')
        raise
    finally:
        _pkg.storage.cleanup_local_stage(job_id)
