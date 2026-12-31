"""
Conversion tasks: Pandoc, Marker AI, Marker+SLM, and Hybrid.
"""

import os
import re
import subprocess
import tempfile
import time
import logging
import json

from celery.exceptions import SoftTimeLimitExceeded
from werkzeug.utils import secure_filename

import tasks as _pkg
from tasks import surya_lifecycle as _surya
from batch_join import join_parts, relevel_headings, unlink_dangling
from conversion_check import analyse, correct_table_numbers, read_pages, track
from docx_tables import repair_table_grids
from flow_postprocess import join_split_ligatures, link_footnotes, repair_flow
from outline import apply_outline
from pdf_tables import read_tables, recover_tables
from pandoc_options import build_pandoc_cmd
from quality import add_number_check, score_markdown
from table_postprocess import normalize_tables

# Output formats whose content is Markdown (eligible for quality scoring, 1.1).
_MARKDOWN_OUTPUT_FORMATS = {"markdown", "gfm"}

_MARKER_TIME_LIMIT = _pkg.app_settings.marker_time_limit_seconds


class _AlreadyHandledFailure(Exception):
    """Marks a failure whose metadata/webhook/metrics accounting has already
    run, so the outer generic `except Exception` must re-raise it as-is
    rather than repeating that accounting a second time."""


_MISSING_INPUT_ERROR = 'Input file missing'


class _MissingInput(FileNotFoundError):
    """Input file absent, with the job already marked FAILURE at the raise site.

    Subclasses FileNotFoundError so callers and tests that expect that type still
    work, while letting the generic handler skip the metadata write without
    overwriting the clean 'Input file missing' message with a path that exposes the
    container's layout. The other engines get the clean message for free because
    their generic handler sits in an inner try that begins after the existence check;
    convert_with_ocr uses a single try, so it needs the marker."""


def _score_quality(job_id, markdown_text):
    """Score Markdown output quality and return (quality_meta, report).

    Shared by every engine's SUCCESS path (Story 1.1/1.3) so quality is
    visible in job metadata, /api/v1/status, and SUCCESS webhooks regardless
    of which engine produced the Markdown. Best-effort — a scorer error must
    never fail an otherwise-good job.
    """
    quality_meta = {}
    report = None
    try:
        page_count_raw = _pkg.redis_client.hget(f"job:{job_id}", 'page_count')
        try:
            page_count = int(page_count_raw) if page_count_raw else None
        except (TypeError, ValueError):
            page_count = None
        report = score_markdown(markdown_text, page_count=page_count)
        check = _pkg.redis_client.hget(f"job:{job_id}", 'number_check')
        counts = json.loads(check) if isinstance(check, (str, bytes)) and check else None
        if isinstance(counts, dict):
            add_number_check(report, counts)
        quality_meta = report.to_metadata()
        logging.info(
            f"Quality for job {job_id}: grade={report.grade} "
            f"score={report.score} reasons={report.reason_codes}"
        )
    except Exception as qe:  # pragma: no cover - defensive
        logging.warning(f"Quality scoring failed for job {job_id}: {qe}")
    return quality_meta, report


# ── Marker helpers (shared by marker, marker_slm, hybrid) ──────────────────

model_dict = None


def get_model_dict():
    """Lazily load and cache Marker AI model artifacts."""
    if _pkg.model_dict is None:
        # No INFERENCE_RAM: marker 2 sets model devices server-side, and
        # create_model_dict() accepts device/dtype only for call-site
        # compatibility. The value here never reached the models.
        from marker.models import create_model_dict
        logging.info("Initializing Marker models...")
        _pkg.model_dict = create_model_dict()
        logging.info("Marker models initialized.")
    return _pkg.model_dict


def _record_pdf_page_count(job_id, input_path):
    """Store the PDF's page count in the job metadata, if it can be read."""
    try:
        import pypdfium2 as pdfium
        pdf_doc = pdfium.PdfDocument(input_path)
        page_count = len(pdf_doc)
        pdf_doc.close()
        _pkg.update_job_metadata(job_id, {'page_count': str(page_count)})
        logging.info(f"PDF page count: {page_count}")
        return page_count
    except Exception as e:
        logging.warning(f"Could not check PDF page count: {e}")


# Longer PDFs are converted this many pages per task run, so that the Marker time
# limit applies to each batch and not to the whole document.
MARKER_BATCH_PAGES = 25
BATCH_RETRY_DELAY = 30  # seconds


# An image reference as _save_marker_output writes it.
_BATCH_IMAGE = re.compile(r'!\[[^\]]*\]\(images/[^)\s]*\)')


def _convert_pages(job_id, input_path, output_path, images_dir, options,
                   page_count, start_page, refine=None):
    """Convert the whole PDF, or for a long one the batch starting at start_page.

    Returns (markdown, file_count) once output_path is written, or None while
    pages remain.
    """
    batched = bool(page_count) and page_count > MARKER_BATCH_PAGES
    include_images = options.get('include_images', True)
    md_path, md_images_dir = output_path, images_dir
    if batched:
        end = min(start_page + MARKER_BATCH_PAGES, page_count)
        options = {**options, 'page_range': list(range(start_page, end))}
        part = f'batches/{start_page:06d}'
        part_dir = os.path.join(os.path.dirname(output_path), part)
        md_path = os.path.join(part_dir, 'part.md')
        md_images_dir = os.path.join(part_dir, 'images')
        os.makedirs(md_images_dir, exist_ok=True)
        _pkg.update_job_metadata(job_id, {
            'progress': str(15 + 75 * start_page // page_count),
            'stage': f'Converting PDF with AI (pages {start_page + 1}-{end} of {page_count})',
        })

    with _surya.inference_session(job_id, job_id):
        converter, rendered = _pkg._run_marker(input_path, options)
    text, images, _, file_count = _pkg._save_marker_output(
        rendered, md_path, md_images_dir, include_images=include_images, job_id=job_id,
        part_of_batches=batched,
    )
    _pkg._cleanup_marker_memory(converter, rendered)

    if refine:
        # Story 1.4: the SLM pass can re-mangle table structure, so repair again.
        text = _pkg._postprocess_tables(refine(text, report_progress=not batched), job_id)
        with open(md_path, 'w', encoding='utf-8') as f:
            f.write(text)

    if not batched:
        return _finish_from_pdf(job_id, input_path, output_path, text, options), file_count

    # Through the storage API: a local stage is wiped between task runs.
    if include_images:
        for name in images:
            with open(os.path.join(md_images_dir, name), 'rb') as f:
                _pkg.storage.save_file(job_id, f'images/{name}', f.read())
    _pkg.storage.save_file(job_id, f'{part}/part.md', text.encode('utf-8'))
    # Written last: it marks the batch as complete for a resume.
    with open(os.path.join(part_dir, 'metadata.json'), 'rb') as f:
        _pkg.storage.save_file(job_id, f'{part}/metadata.json', f.read())

    if end < page_count:
        return None
    text, file_count = _join_batches(job_id, output_path, images_dir, page_count, include_images)
    return _finish_from_pdf(job_id, input_path, output_path, text, options), file_count


def _finish_from_pdf(job_id, input_path, output_path, text, options):
    """Correct the finished Markdown with what the PDF itself records."""
    # force_ocr says the text layer is not to be trusted.
    trusted = not options.get('force_ocr')
    check = ''
    if trusted:
        text = _recover_table_text(job_id, input_path, output_path, text)
        # After the tables, which are rebuilt from the same split text layer.
        text = _join_split_words(job_id, output_path, text)
        text, check = _check_numbers(job_id, input_path, output_path, text)
    _pkg.update_job_metadata(job_id, {'number_check': check})
    text = _apply_bookmarks(job_id, input_path, output_path, text)
    text, unlinked = unlink_dangling(text)
    if unlinked:
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(text)
        logging.info(f"Unlinked {unlinked} internal links of job {job_id} that had no anchor")
    # Last: table recovery, number correction and bookmark matching all read the
    # text with its markers as printed.
    linked = _pkg._link_footnotes(text, job_id)
    if linked != text:
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(linked)
    return linked


# One line per checked conversion, kept after the job's own files are removed.
CONVERSION_LOG = 'data/conversion_errors.jsonl'


def _check_numbers(job_id, input_path, output_path, text):
    """Correct misread table numbers and record what still differs from the PDF.

    Returns (markdown, JSON counts for the quality report, or '' if unchecked).
    """
    try:
        pages = read_pages(input_path)
        corrected_text, fixed = correct_table_numbers(text, pages)
        if fixed:
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(corrected_text)
            text = corrected_text
            logging.info(f"Corrected {len(fixed)} table numbers of job {job_id} from the PDF's text layer")
        result = analyse(pages, text)
    except Exception as e:
        logging.warning(f"Could not check numbers of job {job_id}: {e}")
        return text, ''
    if result['coverage'] is None:  # no usable text layer to compare with
        check = ''
    else:
        check = json.dumps({'misread': len(result['likely_misreads']),
                            'missing': len(result['missing_numbers']),
                            'corrected': len(fixed)})
    try:
        track(CONVERSION_LOG, os.path.basename(input_path), result, job_id=job_id,
              mode=_pkg.app_settings.marker_mode, corrected=fixed,
              misreads=result['likely_misreads'])
    except Exception as e:
        logging.warning(f"Could not log the check of job {job_id}: {e}")
    return text, check


def _recover_table_text(job_id, input_path, output_path, text):
    """Restore table text Marker dropped, from the PDF's text layer."""
    if not any(line.startswith('|') for line in text.split('\n')):
        return text
    try:
        recovered, count = recover_tables(text, read_tables(input_path))
        if count:
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(recovered)
            logging.info(f"Rebuilt {count} tables of job {job_id} from the PDF's text layer")
        return recovered
    except Exception as e:
        logging.warning(f"Could not recover table text for job {job_id}: {e}")
        return text


def _join_split_words(job_id, output_path, text):
    """Join words the PDF's text layer splits after a ligature. Best-effort."""
    try:
        joined, count = join_split_ligatures(text)
        if count:
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(joined)
            logging.info(f"Joined {count} words of job {job_id} split after a ligature")
        return joined
    except Exception as e:
        logging.warning(f"Could not join split words for job {job_id}: {e}")
        return text


def _apply_bookmarks(job_id, input_path, output_path, text):
    """Take heading levels from the PDF's outline, if it has a matching one."""
    try:
        import pypdfium2 as pdfium
        pdf_doc = pdfium.PdfDocument(input_path)
        bookmarks = [(b.level, b.get_title()) for b in pdf_doc.get_toc()]
        pdf_doc.close()
        relevelled, matched = apply_outline(text, bookmarks)
        if matched:
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(relevelled)
            logging.info(f"Heading levels of job {job_id} set from {matched} of {len(bookmarks)} bookmarks")
        return relevelled
    except Exception as e:
        logging.warning(f"Could not apply PDF bookmarks for job {job_id}: {e}")
        return text


def _join_batches(job_id, output_path, images_dir, page_count, include_images=True):
    """Write the final Markdown and metadata from the stored batches,
    repairing what was split at the batch boundaries."""
    texts, metas, first_pages = [], [], []
    for start in range(0, page_count, MARKER_BATCH_PAGES):
        part = f'batches/{start:06d}'
        texts.append(_pkg.storage.read_file(job_id, f'{part}/part.md').decode('utf-8'))
        metas.append(json.loads(_pkg.storage.read_file(job_id, f'{part}/metadata.json')))
        first_pages.append(start + 1)

    relevelled = 0
    try:
        from marker.processors.sectionheader import SectionHeaderProcessor
        texts, relevelled = relevel_headings(texts, metas, SectionHeaderProcessor().bucket_headings)
    except Exception as e:
        logging.warning(f"Could not rank headings across batches for job {job_id}: {e}")

    text, findings = join_parts(list(zip(texts, first_pages)))
    # Only here: a hyphenated word is judged against the whole document.
    text = _pkg._repair_flow(text, job_id)
    if not include_images:
        # The parts kept their references to show where a figure split a sentence.
        text = _BATCH_IMAGE.sub('', text)
    text = _pkg._postprocess_tables(text, job_id)

    metadata = {}
    for meta in metas:
        for key, value in meta.items():
            if isinstance(value, list):
                metadata.setdefault(key, []).extend(value)
            else:
                metadata.setdefault(key, value)
    metadata['batch_boundaries'] = {'findings': findings, 'headings_relevelled': relevelled}
    logging.info(f"Batch boundaries for job {job_id}: {metadata['batch_boundaries']}")
    unrepaired = [f"Page {f['page']}: {f['note']}" for f in findings if 'not merged' in f['note']]
    if unrepaired:
        _pkg.update_job_metadata(job_id, {'batch_warnings': '. '.join(unrepaired)})

    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(text)
    with open(os.path.join(os.path.dirname(output_path), 'metadata.json'), 'w', encoding='utf-8') as f:
        json.dump(metadata, f, indent=2)

    images = [n for n in _pkg.storage.list_files(job_id) if n.startswith('images/')]
    for name in images:
        data = _pkg.storage.read_file(job_id, name)
        with open(os.path.join(images_dir, os.path.basename(name)), 'wb') as f:
            f.write(data)
    _pkg.storage.delete_subpath(job_id, 'batches')
    return text, 1 + len(images)


def _queue_batch(task, job_id, task_args, start_page, start_time, attempt=0):
    """Queue a batch under the same task id, so that cancel still reaches it."""
    status = _pkg.redis_client.hget(f"job:{job_id}", 'status')
    if status in ('FAILURE', 'REVOKED'):
        return {"status": "skipped", "reason": status}
    # Tells cleanup that a job running for hours is not stale.
    _pkg.update_job_metadata(job_id, {'last_batch_at': str(time.time())})
    task.apply_async(args=task_args,
                     kwargs={'start_page': start_page, 'start_time': start_time, 'attempt': attempt},
                     task_id=job_id, queue='gpu', countdown=BATCH_RETRY_DELAY if attempt else 0)
    return {"status": "retrying" if attempt else "continuing", "next_page": start_page}


def _convert_step(task, job_id, task_args, input_path, output_path, images_dir, options,
                  page_count, start_page, start_time, attempt, refine=None):
    """Run one step of a conversion.

    Returns ((markdown, file_count), None) once the document is written, or
    (None, response) after queueing what comes next. A failed batch is tried once
    more before the job fails; running out of time is not, as it would again.
    """
    try:
        result = _convert_pages(job_id, input_path, output_path, images_dir,
                                options, page_count, start_page, refine)
    except Exception as e:
        timed_out = isinstance(e, SoftTimeLimitExceeded) or isinstance(e.__cause__, SoftTimeLimitExceeded)
        if attempt or timed_out or not page_count or page_count <= MARKER_BATCH_PAGES:
            raise
        logging.warning(f"Batch at page {start_page + 1} of job {job_id} failed, retrying: {e}")
        _pkg.update_job_metadata(job_id, {'stage': f'Retrying after an error (page {start_page + 1})'})
        return None, _queue_batch(task, job_id, task_args, start_page, start_time, attempt=1)
    if result is None:
        return None, _queue_batch(task, job_id, task_args, start_page + MARKER_BATCH_PAGES, start_time)
    return result, None


def _resume_page(job_id, page_count):
    """First page that still needs converting, given the batches already saved."""
    start = 0
    # The last batch is redone if all are saved, so that the join runs again.
    while (page_count and start + MARKER_BATCH_PAGES < page_count
           and _pkg.storage.file_exists(job_id, f'batches/{start:06d}/metadata.json')):
        start += MARKER_BATCH_PAGES
    if start:
        logging.info(f"Resuming job {job_id} at page {start + 1}")
    return start


def _run_marker(input_path, options):
    """Load Marker models and run PDF conversion."""
    from marker.converters.pdf import PdfConverter
    artifacts = _pkg.get_model_dict()
    config = dict(options)
    # pdftext would otherwise start a process pool for 20 pages or more, which
    # Celery's prefork children, being daemonic, are not allowed to do.
    config['pdftext_workers'] = 1
    # Marker leaves this off, and saves a blank page as a white picture.
    config['filter_blank_pages'] = True
    if _pkg.app_settings.marker_mode:
        config['mode'] = _pkg.app_settings.marker_mode
    converter = PdfConverter(artifact_dict=artifacts, config=config,
                             renderer='tasks.marker_renderer.FigureRenderer')
    logging.info(f"Running Marker conversion on {input_path}")
    try:
        rendered = converter(input_path)
    except SoftTimeLimitExceeded as e:
        raise RuntimeError('Conversion stopped: it exceeded the time limit.') from e
    return converter, rendered


_JPEG_SUFFIXES = ('.jpg', '.jpeg')


def _save_extracted_image(image, path):
    """Write one Marker-extracted image, converting modes JPEG cannot hold.

    Marker names its crops from settings.OUTPUT_IMAGE_FORMAT, which defaults to
    JPEG, and hands back whatever mode the crop happens to be — a page with
    transparency yields RGBA. PIL then raises OSError("cannot write mode RGBA as
    JPEG") and, since this runs inside the conversion task, takes the whole job
    down with it. Marker's own save_output() guards the same call with
    convert_if_not_rgb(); this is that guard, scoped to the formats that need it
    so a PNG keeps its alpha channel.
    """
    if path.lower().endswith(_JPEG_SUFFIXES) and image.mode != 'RGB':
        image = image.convert('RGB')
    image.save(path)


def _save_marker_output(rendered, output_path, images_dir, include_images=True, job_id=None,
                        part_of_batches=False):
    """Extract text and images from a Marker result and write to disk.

    Story 1.5: when include_images is False (a text-only consumer doesn't
    want the extracted images), images are not written to disk at all and
    their references are stripped from the Markdown entirely — never left
    as broken links pointing at files that don't exist in the archive.

    A part of a batched conversion is left for _join_batches to repair, with
    its image references even when the images are not wanted.
    """
    from marker.output import text_from_rendered

    text, _, images = text_from_rendered(rendered)

    saved_images_count = 0
    if include_images:
        for filename, image in images.items():
            _pkg._save_extracted_image(image, os.path.join(images_dir, filename))
            saved_images_count += 1
        logging.info(f"Saved {saved_images_count} images to {images_dir}")
    elif images:
        logging.info(f"Omitted {len(images)} images (include_images=False)")
    if include_images or part_of_batches:
        for filename in images:
            text = text.replace(f"({filename})", f"(images/{filename})")

    if not part_of_batches:
        # Before unwanted images go: they show where a sentence was split.
        text = _pkg._repair_flow(text, job_id)
        if not include_images:
            for filename in images:
                text = re.sub(rf'!\[[^\]]*\]\({re.escape(filename)}\)', '', text)

    # Story 1.4: repair ragged tables in Marker's Markdown output too.
    text = _pkg._postprocess_tables(text, job_id)

    with open(output_path, "w", encoding='utf-8') as f:
        f.write(text)

    metadata_path = os.path.join(os.path.dirname(output_path), "metadata.json")
    with open(metadata_path, "w", encoding='utf-8') as f:
        json.dump(rendered.metadata, f, indent=2, default=str)

    file_count = 1 + saved_images_count  # Don't count metadata.json as user-facing
    return text, images, saved_images_count, file_count


def _cleanup_marker_memory(*objects):
    """Release this task's local Marker objects.

    Under marker 2 the model weights live in a shared surya inference server
    process, not here, so torch.cuda.empty_cache() would free nothing and the
    old "GPU memory freed" figure described the wrong process. Only the local
    rendered/images objects are ours to drop.

    This runs after EVERY conversion, so it must never touch the shared
    server — see shutdown_marker_models() for that, which is bound to
    worker shutdown instead.
    """
    import gc
    for obj in objects:
        try:
            del obj
        except Exception:
            pass
    gc.collect()
    logging.info("Marker task cleanup complete (local objects released; "
                 "model weights live in the inference server process)")


def shutdown_marker_models():
    """Stop the shared inference server, if this process started it.

    marker.models.shutdown_models() stops the server only when this process
    was the one that spawned it. With the SURYA_INFERENCE_URL topology the
    worker attaches to a server it does not own, so this is expected to be a
    no-op — but it is still the correct call to make at shutdown, and it
    matters for any deployment that does let the worker spawn its own.
    """
    if _pkg.model_dict is None:
        return
    try:
        from marker.models import shutdown_models
        shutdown_models(_pkg.model_dict)
        logging.info("Marker inference server shutdown requested.")
    except Exception as e:
        logging.warning(f"Marker model shutdown failed: {e}")
    finally:
        _pkg.model_dict = None


def _slm_refine_markdown(text, job_id, report_progress=True):
    """Run the SLM over Marker output in ~600-word chunks to fix OCR artifacts."""
    from warmup import get_slm_model
    slm = get_slm_model()
    if slm is None:
        logging.warning(f"[{job_id}] SLM not loaded; skipping OCR refinement")
        return text

    SYSTEM = (
        "You are a document editor. The text below was extracted from a PDF by OCR. "
        "Fix ONLY: character confusion (l/1/I, O/0), broken hyphen-ation across lines, "
        "and page numbers or running headers that leaked into body text. "
        "Do NOT change meaning, content, or Markdown structure. "
        "Return only the corrected text.\n\nText:\n"
    )
    CHUNK_WORDS = 600

    words = text.split()
    chunks = [words[i:i + CHUNK_WORDS] for i in range(0, len(words), CHUNK_WORDS)]
    refined_chunks = []
    for i, chunk in enumerate(chunks):
        chunk_text = " ".join(chunk)
        prompt = SYSTEM + chunk_text + "\n\nCorrected text:\n"
        try:
            out = slm.create_completion(prompt, max_tokens=800, temperature=0.1,
                                        top_p=0.9, stop=["---"])
            refined_chunks.append(out['choices'][0]['text'].strip())
        except Exception as e:
            logging.warning(f"[{job_id}] SLM chunk {i} failed: {e}; using original")
            refined_chunks.append(chunk_text)
        if report_progress:
            _pkg.update_job_metadata(job_id, {'progress': str(50 + int(40 * (i + 1) / len(chunks))), 'stage': 'Refining text with language model'})

    return "\n\n".join(refined_chunks)


def _repair_flow(text, job_id=None):
    """Rejoin sentences split by floats and fix doubled list markers. Best-effort."""
    try:
        result = repair_flow(text)
        if result.sentences_rejoined or result.list_markers_fixed:
            logging.info(
                f"Flow repair for job {job_id}: sentences_rejoined={result.sentences_rejoined} "
                f"list_markers_fixed={result.list_markers_fixed}"
            )
        return result.text
    except Exception as e:
        logging.warning(f"Flow repair failed for job {job_id}: {e}")
        return text


def _link_footnotes(text, job_id=None):
    """Link footnotes to their markers. Takes a whole document. Best-effort."""
    try:
        result = link_footnotes(text)
        if result.linked:
            logging.info(f"Footnotes for job {job_id}: linked={result.linked}")
        return result.text
    except Exception as e:
        logging.warning(f"Footnote linking failed for job {job_id}: {e}")
        return text


def _postprocess_tables(text, job_id=None):
    """Repair ragged Markdown tables (Story 1.4) before scoring/persisting.

    Runs on every Pandoc/Marker/OCR Markdown output. Best-effort — a
    postprocess error must never fail an otherwise-good job, so falls back
    to the original text on any exception.
    """
    try:
        result = normalize_tables(text)
        if result.tables_found:
            logging.info(
                f"Table postprocess for job {job_id}: found={result.tables_found} "
                f"repaired={result.tables_repaired} unrepairable={result.tables_unrepairable}"
            )
        return result.text
    except Exception as e:
        logging.warning(f"Table postprocess failed for job {job_id}: {e}")
        return text


def _assess_pandoc_quality(output_path, page_count):
    """Return True if Pandoc's PDF->markdown output meets the configured
    hybrid quality threshold.

    Story 1.2: routing is driven by the Story 1.1 quality scorer (word
    density, headings, table well-formedness, garbage ratio, empty-page
    ratio) instead of a fixed 50-words/page check, so the same signal used
    to grade every conversion also decides the hybrid engine fallback.
    """
    try:
        with open(output_path, encoding='utf-8', errors='replace') as f:
            text = f.read()
        report = score_markdown(text, page_count=page_count)
        threshold = _pkg.app_settings.hybrid_quality_threshold
        passed = report.score >= threshold
        logging.info(
            f"Pandoc quality: score={report.score} grade={report.grade} "
            f"threshold={threshold} reasons={report.reason_codes} -> "
            f"{'pass' if passed else 'fallback to Marker'}"
        )
        return passed
    except Exception as e:
        logging.warning(f"Quality assessment failed: {e}")
        return False


# ── Celery tasks ────────────────────────────────────────────────────────────

@_pkg.celery.task(
    name='tasks.convert_document',
    time_limit=600,
    soft_time_limit=540,
    acks_late=True,
    reject_on_worker_lost=True
)
def convert_document(job_id, input_filename, output_filename, from_format, to_format, pandoc_options=None):
    """Convert a document using Pandoc."""
    from metrics import worker_tasks_active, conversion_total, conversion_failures_total, conversion_duration_seconds

    worker_tasks_active.inc()
    start_time = time.time()

    try:
        if not _pkg.is_valid_uuid(job_id):
            logging.error(f"Invalid job_id received: {job_id}")
            return {"status": "error", "message": "Invalid job ID"}

        current_status = _pkg.redis_client.hget(f"job:{job_id}", 'status')
        if current_status in ('FAILURE', 'REVOKED'):
            logging.warning(f"Skipping re-queued task for already-{current_status} job {job_id}")
            worker_tasks_active.dec()
            return {"status": "skipped", "reason": current_status}

        safe_job_id = secure_filename(job_id)
        safe_input_filename = secure_filename(input_filename)
        safe_output_filename = secure_filename(output_filename)

        input_path = _pkg.storage.get_local_path(safe_job_id, safe_input_filename, folder='upload')
        output_path = _pkg.storage.get_local_path(safe_job_id, safe_output_filename, folder='output')

        logging.info(f"Starting conversion for job {job_id}: {from_format} -> {to_format}")
        _pkg.update_job_metadata(job_id, {
            'status': 'PROCESSING',
            'started_at': str(time.time()),
            'progress': '10',
            'stage': 'Preparing conversion'
        })
    except Exception:
        worker_tasks_active.dec()
        raise

    try:
        if not _pkg.storage.file_exists(safe_job_id, safe_input_filename, folder='upload'):
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': 'Input file missing'})
            raise FileNotFoundError(f"Input file not found: {input_path}")

        _pkg.storage.makedirs(safe_job_id, folder='output')
        _pkg.update_job_metadata(job_id, {'progress': '20', 'stage': 'Converting document'})

        try:
            with tempfile.TemporaryDirectory() as scratch:
                source_path = input_path
                if from_format == 'docx':
                    # The upload itself is left as the user sent it.
                    repaired_path = os.path.join(scratch, safe_input_filename)
                    if repair_table_grids(input_path, repaired_path):
                        source_path = repaired_path
                cmd = build_pandoc_cmd(from_format, to_format, source_path, output_path, pandoc_options)
                process = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=500)
            logging.info(f"Conversion successful: {output_path}")

            # Story 3.1: Pandoc can exit 0 yet write an empty / near-empty file
            # (e.g. a malformed source). Detect that and fail loudly rather than
            # shipping a half-converted document as success.
            try:
                output_size = os.path.getsize(output_path) if os.path.exists(output_path) else 0
            except OSError:
                output_size = 0
            if output_size == 0:
                error_msg = "Conversion produced empty output"
                logging.error(f"Empty output for job {job_id}: {error_msg}")
                _pkg.update_job_metadata(job_id, {
                    'status': 'FAILURE', 'completed_at': str(time.time()),
                    'error': error_msg, 'reason_code': 'empty_output',
                    'progress': '0', 'stage': 'Failed',
                })
                _pkg.redis_client.expire(f"job:{job_id}", 600)
                _pkg.fire_webhook(job_id, 'FAILURE', {'error': error_msg, 'reason_code': 'empty_output'})

                duration = time.time() - start_time
                conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
                conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='empty_output').inc()
                conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
                worker_tasks_active.dec()
                raise _AlreadyHandledFailure(error_msg)

            # Story 1.1: Score Markdown output quality and persist the report so
            # degraded conversions are detectable before users see them. Scoring is
            # best-effort — a scorer error must never fail an otherwise-good job.
            quality_meta = {}
            report = None
            if to_format in _MARKDOWN_OUTPUT_FORMATS:
                try:
                    with open(output_path, 'r', encoding='utf-8', errors='replace') as fh:
                        md_text = fh.read()
                    md_text = _pkg._postprocess_tables(md_text, job_id)
                    with open(output_path, 'w', encoding='utf-8') as fh:
                        fh.write(md_text)
                    quality_meta, report = _score_quality(job_id, md_text)
                except Exception as qe:  # pragma: no cover - defensive
                    logging.warning(f"Quality scoring failed for job {job_id}: {qe}")

            _pkg.update_job_metadata(job_id, {
                'status': 'SUCCESS',
                'completed_at': str(time.time()),
                'progress': '100',
                'encrypted': 'false',
                'file_count': '1',
                'stage': 'Complete',
                **quality_meta,
            })
            _pkg.redis_client.expire(f"job:{job_id}", 7200)
            # Story 1.3: quality object in the webhook payload, same shape as
            # api_v1_status's response — never omitted just because it's a webhook.
            webhook_extra = {'download_url': f'/api/v1/download/{job_id}'}
            if report is not None:
                webhook_extra['quality'] = report.to_summary()
            _pkg.fire_webhook(job_id, 'SUCCESS', webhook_extra)

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='success').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            import gc
            gc.collect()

            return {"status": "success", "output_file": os.path.basename(output_path)}
        except subprocess.TimeoutExpired:
            error_msg = "Conversion timed out after 500 seconds"
            logging.error(f"Timeout for job {job_id}: {error_msg}")
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': error_msg, 'progress': '0', 'stage': 'Failed'})
            _pkg.redis_client.expire(f"job:{job_id}", 600)
            _pkg.fire_webhook(job_id, 'FAILURE', {'error': error_msg})

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
            conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='timeout').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            raise Exception(error_msg)
        except subprocess.CalledProcessError as e:
            error_msg = e.stderr or e.stdout or "Unknown error"
            logging.error(f"Pandoc error for job {job_id}: {error_msg}")
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': str(error_msg)[:500], 'progress': '0', 'stage': 'Failed'})
            _pkg.redis_client.expire(f"job:{job_id}", 600)
            _pkg.fire_webhook(job_id, 'FAILURE', {'error': str(error_msg)[:500]})

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
            conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='pandoc_error').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            raise Exception(f"Pandoc failed: {error_msg}")
        except _AlreadyHandledFailure:
            # Metadata/webhook/metrics accounting already ran at the raise
            # site (e.g. the empty-output check above) — don't repeat it.
            raise
        except Exception as e:
            logging.error(f"Unexpected error for job {job_id}: {str(e)}")
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': str(e)[:500], 'progress': '0', 'stage': 'Failed'})
            _pkg.redis_client.expire(f"job:{job_id}", 600)
            _pkg.fire_webhook(job_id, 'FAILURE', {'error': str(e)[:500]})

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
            conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='unknown').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            raise
    finally:
        # Story 3.3: always release the locally-staged input/output copies
        # (no-op for LocalStorageBackend; frees S3StorageBackend's temp
        # staging dir even on soft-timeout or any exception above).
        _pkg.storage.cleanup_local_stage(safe_job_id)


@_pkg.celery.task(
    name='tasks.convert_with_marker',
    bind=True,
    time_limit=_MARKER_TIME_LIMIT,
    soft_time_limit=_MARKER_TIME_LIMIT - 60,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=3
)
def convert_with_marker(self, job_id, input_filename, output_filename, from_format, to_format, options=None,
                        start_page=0, start_time=None, attempt=0):
    """Convert a PDF to Markdown using Marker AI (GPU-accelerated deep learning)."""
    from metrics import worker_tasks_active, conversion_total, conversion_failures_total, conversion_duration_seconds

    worker_tasks_active.inc()
    start_time = start_time or time.time()

    if not _pkg.is_valid_uuid(job_id):
        logging.error(f"Invalid job_id received: {job_id}")
        worker_tasks_active.dec()
        return {"status": "error", "message": "Invalid job ID"}

    current_status = _pkg.redis_client.hget(f"job:{job_id}", 'status')
    if current_status in ('SUCCESS', 'FAILURE', 'REVOKED'):
        logging.warning(f"Skipping re-queued task for already-{current_status} job {job_id}")
        worker_tasks_active.dec()
        return {"status": "skipped", "reason": current_status}

    safe_job_id = secure_filename(job_id)
    safe_input = secure_filename(input_filename)
    safe_output = secure_filename(output_filename)
    input_path = _pkg.storage.get_local_path(safe_job_id, safe_input, folder='upload')
    output_path = _pkg.storage.get_local_path(safe_job_id, safe_output, folder='output')

    logging.info(f"Starting Marker conversion for job {job_id} (Attempt {self.request.retries + 1}) with options: {options}")
    if not start_page:
        _pkg.update_job_metadata(job_id, {'status': 'PROCESSING', 'started_at': str(time.time()), 'progress': '5', 'stage': 'Preparing conversion'})

    try:
        if not _pkg.storage.file_exists(safe_job_id, safe_input, folder='upload'):
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': 'Input file missing'})
            raise FileNotFoundError(f"Input file not found: {input_path}")

        page_count = _pkg._record_pdf_page_count(job_id, input_path)
        start_page = start_page or _resume_page(job_id, page_count)

        _pkg.storage.makedirs(safe_job_id, folder='output')
        images_dir = _pkg.storage.get_local_path(safe_job_id, 'images', folder='output')
        _pkg.storage.makedirs(safe_job_id, 'images', folder='output')

        try:
            if not start_page:
                _pkg.update_job_metadata(job_id, {'progress': '15', 'stage': 'Converting PDF with AI'})
            result, response = _convert_step(
                self, job_id, [job_id, input_filename, output_filename, from_format, to_format, options],
                input_path, output_path, images_dir, options or {},
                page_count, start_page, start_time, attempt)
            if result is None:
                worker_tasks_active.dec()
                return response
            text, file_count = result

            _pkg.update_job_metadata(job_id, {'progress': '90', 'file_count': str(file_count), 'stage': 'Finalizing output'})
            logging.info(f"Marker conversion successful: {output_path}")

            quality_meta = {}
            report = None
            if to_format in _MARKDOWN_OUTPUT_FORMATS:
                quality_meta, report = _score_quality(job_id, text)

            _pkg.update_job_metadata(job_id, {
                'status': 'SUCCESS', 'completed_at': str(time.time()),
                'progress': '100', 'encrypted': 'false', 'stage': 'Complete',
                **quality_meta,
            })
            _pkg.redis_client.expire(f"job:{job_id}", 7200)
            webhook_extra = {'download_url': f'/api/v1/download/{job_id}'}
            if report is not None:
                webhook_extra['quality'] = report.to_summary()
            _pkg.fire_webhook(job_id, 'SUCCESS', webhook_extra)
            _pkg.extract_slm_metadata.delay(job_id, output_path)

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='success').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            return {"status": "success", "output_file": os.path.basename(output_path)}

        except Exception as e:
            logging.error(f"Marker error for job {job_id}: {e}")
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': str(e)[:500], 'progress': '0', 'stage': 'Failed'})
            _pkg.redis_client.expire(f"job:{job_id}", 600)
            _pkg.keep_for_resume(job_id)
            _pkg.fire_webhook(job_id, 'FAILURE', {'error': str(e)[:500]})

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
            conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='marker_error').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            raise
    finally:
        _pkg.storage.cleanup_local_stage(safe_job_id)


@_pkg.celery.task(
    name='tasks.convert_with_marker_slm',
    bind=True,
    time_limit=_MARKER_TIME_LIMIT + 300,  # the SLM pass runs after Marker
    soft_time_limit=_MARKER_TIME_LIMIT + 180,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=1,
)
def convert_with_marker_slm(self, job_id, input_filename, output_filename,
                             from_format, to_format, options=None, start_page=0, start_time=None, attempt=0):
    """Convert a PDF via Marker AI then run an SLM pass to fix OCR artifacts."""
    from metrics import worker_tasks_active, conversion_total, conversion_failures_total, conversion_duration_seconds

    worker_tasks_active.inc()
    start_time = start_time or time.time()

    if not _pkg.is_valid_uuid(job_id):
        logging.error(f"Invalid job_id received: {job_id}")
        worker_tasks_active.dec()
        return {"status": "error", "message": "Invalid job ID"}

    current_status = _pkg.redis_client.hget(f"job:{job_id}", 'status')
    if current_status in ('SUCCESS', 'FAILURE', 'REVOKED'):
        logging.warning(f"Skipping re-queued task for already-{current_status} job {job_id}")
        worker_tasks_active.dec()
        return {"status": "skipped", "reason": current_status}

    safe_job_id = secure_filename(job_id)
    safe_input = secure_filename(input_filename)
    safe_output = secure_filename(output_filename)
    input_path = _pkg.storage.get_local_path(safe_job_id, safe_input, folder='upload')
    output_path = _pkg.storage.get_local_path(safe_job_id, safe_output, folder='output')

    logging.info(f"Starting Marker+SLM conversion for job {job_id} with options: {options}")
    if not start_page:
        _pkg.update_job_metadata(job_id, {'status': 'PROCESSING', 'started_at': str(time.time()), 'progress': '5', 'stage': 'Preparing conversion'})

    try:
        if not _pkg.storage.file_exists(safe_job_id, safe_input, folder='upload'):
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': 'Input file missing'})
            raise FileNotFoundError(f"Input file not found: {input_path}")

        page_count = _pkg._record_pdf_page_count(job_id, input_path)
        start_page = start_page or _resume_page(job_id, page_count)

        _pkg.storage.makedirs(safe_job_id, folder='output')
        images_dir = _pkg.storage.get_local_path(safe_job_id, 'images', folder='output')
        _pkg.storage.makedirs(safe_job_id, 'images', folder='output')

        try:
            if not start_page:
                _pkg.update_job_metadata(job_id, {'progress': '15', 'stage': 'Converting PDF with AI'})

            def refine(text, report_progress):
                logging.info(f"[{job_id}] Starting SLM refinement pass")
                return _pkg._slm_refine_markdown(text, job_id, report_progress)

            result, response = _convert_step(
                self, job_id, [job_id, input_filename, output_filename, from_format, to_format, options],
                input_path, output_path, images_dir, options or {},
                page_count, start_page, start_time, attempt, refine)
            if result is None:
                worker_tasks_active.dec()
                return response
            refined_text, file_count = result

            _pkg.update_job_metadata(job_id, {'progress': '95', 'file_count': str(file_count), 'stage': 'Finalizing output'})
            logging.info(f"Marker+SLM conversion successful: {output_path}")

            quality_meta = {}
            report = None
            if to_format in _MARKDOWN_OUTPUT_FORMATS:
                quality_meta, report = _score_quality(job_id, refined_text)

            _pkg.update_job_metadata(job_id, {
                'status': 'SUCCESS', 'completed_at': str(time.time()),
                'progress': '100', 'encrypted': 'false', 'stage': 'Complete',
                **quality_meta,
            })
            _pkg.redis_client.expire(f"job:{job_id}", 7200)
            webhook_extra = {'download_url': f'/api/v1/download/{job_id}'}
            if report is not None:
                webhook_extra['quality'] = report.to_summary()
            _pkg.fire_webhook(job_id, 'SUCCESS', webhook_extra)
            _pkg.extract_slm_metadata.delay(job_id, output_path)

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='success').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            return {"status": "success", "output_file": os.path.basename(output_path)}

        except Exception as e:
            logging.error(f"Marker+SLM error for job {job_id}: {e}")
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': str(e)[:500], 'progress': '0', 'stage': 'Failed'})
            _pkg.redis_client.expire(f"job:{job_id}", 600)
            _pkg.keep_for_resume(job_id)
            _pkg.fire_webhook(job_id, 'FAILURE', {'error': str(e)[:500]})

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
            conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='marker_slm_error').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()

            raise
    finally:
        _pkg.storage.cleanup_local_stage(safe_job_id)


@_pkg.celery.task(
    name='tasks.convert_with_hybrid',
    bind=True,
    time_limit=_MARKER_TIME_LIMIT,
    soft_time_limit=_MARKER_TIME_LIMIT - 60,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=3
)
def convert_with_hybrid(self, job_id, input_filename, output_filename, from_format, to_format, options=None,
                        start_page=0, start_time=None, attempt=0):
    """Convert a PDF using Pandoc first, falling back to Marker AI if quality is poor."""
    from metrics import worker_tasks_active, conversion_total, conversion_failures_total, conversion_duration_seconds

    worker_tasks_active.inc()
    start_time = start_time or time.time()

    if not _pkg.is_valid_uuid(job_id):
        logging.error(f"Invalid job_id received: {job_id}")
        worker_tasks_active.dec()
        return {"status": "error", "message": "Invalid job ID"}

    current_status = _pkg.redis_client.hget(f"job:{job_id}", 'status')
    if current_status in ('SUCCESS', 'FAILURE', 'REVOKED'):
        logging.warning(f"Skipping re-queued task for already-{current_status} job {job_id}")
        worker_tasks_active.dec()
        return {"status": "skipped", "reason": current_status}

    safe_job_id = secure_filename(job_id)
    safe_input = secure_filename(input_filename)
    safe_output = secure_filename(output_filename)
    input_path = _pkg.storage.get_local_path(safe_job_id, safe_input, folder='upload')
    output_path = _pkg.storage.get_local_path(safe_job_id, safe_output, folder='output')

    logging.info(f"Starting hybrid conversion for job {job_id}")
    if not start_page:
        _pkg.update_job_metadata(job_id, {'status': 'PROCESSING', 'started_at': str(time.time()), 'progress': '5', 'stage': 'Preparing conversion'})

    try:
        if not _pkg.storage.file_exists(safe_job_id, safe_input, folder='upload'):
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': 'Input file missing'})
            worker_tasks_active.dec()
            raise FileNotFoundError(f"Input file not found: {input_path}")

        _pkg.storage.makedirs(safe_job_id, folder='output')

        # Get PDF page count
        page_count = 1
        try:
            import pypdfium2 as pdfium
            pdf_doc = pdfium.PdfDocument(input_path)
            page_count = len(pdf_doc)
            pdf_doc.close()
            _pkg.update_job_metadata(job_id, {'page_count': str(page_count)})
        except Exception as e:
            logging.warning(f"Could not get page count: {e}")

        if not start_page:
            start_page = _resume_page(job_id, page_count)
            if start_page:  # Pandoc was rejected on the run being resumed
                _pkg.update_job_metadata(job_id, {'hybrid_engine_used': 'marker'})

        pandoc_ok = False
        if not start_page:
            # Try Pandoc fast path
            _pkg.update_job_metadata(job_id, {'progress': '15', 'hybrid_engine_used': 'pandoc', 'stage': 'Trying fast conversion'})
            try:
                cmd = ['pandoc', '-f', 'pdf', '-t', 'markdown', input_path, '-o', output_path]
                subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=120)
                pandoc_ok = _pkg._assess_pandoc_quality(output_path, page_count)
                if pandoc_ok:
                    logging.info(f"Hybrid job {job_id}: Pandoc output is high quality, done.")
            except Exception as e:
                logging.info(f"Hybrid job {job_id}: Pandoc attempt failed ({e}), trying Marker.")

            _pkg.update_job_metadata(job_id, {'progress': '40', 'stage': 'Checking conversion quality'})

        if pandoc_ok:
            # Story 1.1/1.2: persist the same quality report that decided the
            # routing, so the accepted engine's grade/reasons are visible too.
            quality_meta = {}
            report = None
            try:
                with open(output_path, 'r', encoding='utf-8', errors='replace') as fh:
                    pandoc_text = fh.read()
                pandoc_text = _pkg._postprocess_tables(pandoc_text, job_id)
                with open(output_path, 'w', encoding='utf-8') as fh:
                    fh.write(pandoc_text)
                quality_meta, report = _score_quality(job_id, pandoc_text)
            except Exception as qe:  # pragma: no cover - defensive
                logging.warning(f"Quality metadata persistence failed for job {job_id}: {qe}")

            _pkg.update_job_metadata(job_id, {
                'status': 'SUCCESS', 'completed_at': str(time.time()),
                'progress': '100', 'encrypted': 'false', 'file_count': '1',
                'hybrid_engine_used': 'pandoc', 'stage': 'Complete',
                **quality_meta,
            })
            _pkg.redis_client.expire(f"job:{job_id}", 7200)
            # Story 1.3: quality object in the webhook payload, same shape as
            # api_v1_status's response.
            webhook_extra = {'download_url': f'/api/v1/download/{job_id}'}
            if report is not None:
                webhook_extra['quality'] = report.to_summary()
            _pkg.fire_webhook(job_id, 'SUCCESS', webhook_extra)
            _pkg.extract_slm_metadata.delay(job_id, output_path)

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='success').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()
            import gc; gc.collect()
            return {"status": "success", "output_file": os.path.basename(output_path), "engine": "pandoc"}

        # Fall back to Marker AI
        images_dir = _pkg.storage.get_local_path(safe_job_id, 'images', folder='output')
        _pkg.storage.makedirs(safe_job_id, 'images', folder='output')

        try:
            if not start_page:
                _pkg.update_job_metadata(job_id, {'progress': '50', 'hybrid_engine_used': 'marker', 'stage': 'Converting PDF with AI'})
            result, response = _convert_step(
                self, job_id, [job_id, input_filename, output_filename, from_format, to_format, options],
                input_path, output_path, images_dir, options or {},
                page_count, start_page, start_time, attempt)
            if result is None:
                worker_tasks_active.dec()
                return response
            text, file_count = result

            quality_meta = {}
            report = None
            if to_format in _MARKDOWN_OUTPUT_FORMATS:
                quality_meta, report = _score_quality(job_id, text)

            _pkg.update_job_metadata(job_id, {
                'status': 'SUCCESS', 'completed_at': str(time.time()),
                'progress': '100', 'encrypted': 'false', 'file_count': str(file_count),
                'hybrid_engine_used': 'marker', 'stage': 'Complete',
                **quality_meta,
            })
            _pkg.redis_client.expire(f"job:{job_id}", 7200)
            webhook_extra = {'download_url': f'/api/v1/download/{job_id}'}
            if report is not None:
                webhook_extra['quality'] = report.to_summary()
            _pkg.fire_webhook(job_id, 'SUCCESS', webhook_extra)
            _pkg.extract_slm_metadata.delay(job_id, output_path)

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='success').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()
            return {"status": "success", "output_file": os.path.basename(output_path), "engine": "marker"}

        except Exception as e:
            logging.error(f"Hybrid Marker fallback error for job {job_id}: {e}")
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': str(e)[:500], 'progress': '0', 'stage': 'Failed'})
            _pkg.redis_client.expire(f"job:{job_id}", 600)
            _pkg.keep_for_resume(job_id)
            _pkg.fire_webhook(job_id, 'FAILURE', {'error': str(e)[:500]})

            duration = time.time() - start_time
            conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
            conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='hybrid_error').inc()
            conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
            worker_tasks_active.dec()
            raise
    finally:
        _pkg.storage.cleanup_local_stage(safe_job_id)


@_pkg.celery.task(
    name='tasks.convert_with_ocr',
    time_limit=900,
    soft_time_limit=840,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=1,
)
def convert_with_ocr(job_id, input_filename, output_filename, from_format, to_format, options=None):
    """Convert a scanned PDF to Markdown via Tesseract OCR (Story 2.1b).

    CPU-only path: rasterizes each page (pdf2image/poppler) and runs
    Tesseract over it, so scanned documents convert without a GPU or
    Marker AI. Routed to the CPU queues, never 'gpu'.
    """
    from metrics import worker_tasks_active, conversion_total, conversion_failures_total, conversion_duration_seconds

    worker_tasks_active.inc()
    start_time = time.time()

    if not _pkg.is_valid_uuid(job_id):
        logging.error(f"Invalid job_id received: {job_id}")
        worker_tasks_active.dec()
        return {"status": "error", "message": "Invalid job ID"}

    current_status = _pkg.redis_client.hget(f"job:{job_id}", 'status')
    if current_status in ('FAILURE', 'REVOKED'):
        logging.warning(f"Skipping re-queued task for already-{current_status} job {job_id}")
        worker_tasks_active.dec()
        return {"status": "skipped", "reason": current_status}

    safe_job_id = secure_filename(job_id)
    safe_input = secure_filename(input_filename)
    safe_output = secure_filename(output_filename)
    input_path = _pkg.storage.get_local_path(safe_job_id, safe_input, folder='upload')
    output_path = _pkg.storage.get_local_path(safe_job_id, safe_output, folder='output')

    logging.info(f"Starting OCR conversion for job {job_id}")
    _pkg.update_job_metadata(job_id, {'status': 'PROCESSING', 'started_at': str(time.time()), 'progress': '5', 'stage': 'Preparing OCR'})

    try:
        if not _pkg.storage.file_exists(safe_job_id, safe_input, folder='upload'):
            _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': _MISSING_INPUT_ERROR})
            raise _MissingInput(f"Input file not found: {input_path}")

        _pkg.storage.makedirs(safe_job_id, folder='output')

        import pytesseract
        from pdf2image import convert_from_path

        lang = (options or {}).get('ocr_lang', 'eng')

        _pkg.update_job_metadata(job_id, {'progress': '15', 'stage': 'Rasterizing pages'})
        pages = convert_from_path(input_path)
        _pkg.update_job_metadata(job_id, {'page_count': str(len(pages))})

        page_texts = []
        for i, page in enumerate(pages):
            _pkg.update_job_metadata(job_id, {
                'progress': str(15 + int(70 * (i + 1) / max(len(pages), 1))),
                'stage': f'OCR page {i + 1}/{len(pages)}',
            })
            page_texts.append(pytesseract.image_to_string(page, lang=lang).strip())

        markdown_text = "\n\n---\n\n".join(page_texts)
        markdown_text = _pkg._postprocess_tables(markdown_text, job_id)

        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(markdown_text)

        # Story 1.1: score OCR output the same way as every other engine —
        # OCR is especially prone to garbage/empty pages, so this is where
        # the scorer earns its keep most.
        report = score_markdown(markdown_text, page_count=len(pages))
        quality_meta = report.to_metadata()
        logging.info(
            f"OCR quality for job {job_id}: grade={report.grade} "
            f"score={report.score} reasons={report.reason_codes}"
        )

        _pkg.update_job_metadata(job_id, {
            'status': 'SUCCESS', 'completed_at': str(time.time()),
            'progress': '100', 'encrypted': 'false', 'file_count': '1',
            'stage': 'Complete',
            **quality_meta,
        })
        _pkg.redis_client.expire(f"job:{job_id}", 7200)
        # Story 1.3: quality object in the webhook payload, same shape as
        # api_v1_status's response.
        _pkg.fire_webhook(job_id, 'SUCCESS', {
            'download_url': f'/api/v1/download/{job_id}',
            'quality': report.to_summary(),
        })
        _pkg.extract_slm_metadata.delay(job_id, output_path)

        duration = time.time() - start_time
        conversion_total.labels(format_from=from_format, format_to=to_format, status='success').inc()
        conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
        worker_tasks_active.dec()

        return {"status": "success", "output_file": os.path.basename(output_path)}

    except _MissingInput:
        # The job metadata is already FAILURE with a clean message, so skip the write
        # that would overwrite it with the input path — but do everything else the
        # generic handler does. A caller with a registered webhook has to learn that
        # its job failed, and a missing input has to show up in the failure counters,
        # or the engine simply stops reporting one of its failure modes.
        logging.error(f"OCR error for job {job_id}: {_MISSING_INPUT_ERROR}")
        _pkg.redis_client.expire(f"job:{job_id}", 600)
        _pkg.fire_webhook(job_id, 'FAILURE', {'error': _MISSING_INPUT_ERROR})

        duration = time.time() - start_time
        conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
        conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='missing_input').inc()
        conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
        worker_tasks_active.dec()
        raise
    except Exception as e:
        logging.error(f"OCR error for job {job_id}: {e}")
        _pkg.update_job_metadata(job_id, {'status': 'FAILURE', 'completed_at': str(time.time()), 'error': str(e)[:500], 'progress': '0', 'stage': 'Failed'})
        _pkg.redis_client.expire(f"job:{job_id}", 600)
        _pkg.fire_webhook(job_id, 'FAILURE', {'error': str(e)[:500]})

        duration = time.time() - start_time
        conversion_total.labels(format_from=from_format, format_to=to_format, status='failure').inc()
        conversion_failures_total.labels(format_from=from_format, format_to=to_format, error_type='ocr_error').inc()
        conversion_duration_seconds.labels(format_from=from_format, format_to=to_format).observe(duration)
        worker_tasks_active.dec()
        raise
    finally:
        _pkg.storage.cleanup_local_stage(safe_job_id)
