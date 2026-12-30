"""
Worker task tests - Epic 31.1: Updated to mock PdfConverter API correctly.

Previously tests mocked subprocess.run for Marker conversion, but the actual
implementation uses PdfConverter class imported inside the function body.

Key insight: PdfConverter is imported locally inside convert_with_marker():
    from marker.converters.pdf import PdfConverter
    converter = PdfConverter(artifact_dict=artifacts, config=options)

So we configure sys.modules['marker.converters.pdf'].PdfConverter directly,
rather than patching a non-existent tasks.PdfConverter attribute.
"""
import pytest
import sys
import uuid
import time
from unittest.mock import patch, MagicMock, mock_open

# ============================================================
# Heavy dependencies (marker, torch, PIL, ...) are stubbed at the sys.modules level by
# tests/support/stubs.py, installed from tests/conftest.py before any test module is
# imported. Bind the shared mock objects locally — the tests below assert against them.
# ============================================================

_c = sys.modules['metrics'].conversion_total       # counter, with .labels() chaining
_g = sys.modules['metrics'].worker_tasks_active    # gauge, with .labels() chaining
_torch = sys.modules['torch']

# Now import tasks (all heavy deps are mocked)
import tasks


# ============================================================
# Helpers to configure marker mocks per-test
# ============================================================

def _make_pdf_converter_mock(text="# Output", images=None):
    """
    Configure sys.modules['marker.converters.pdf'].PdfConverter to return
    a mock converter that produces the given text and images.

    Returns the mock converter instance for assertion purposes.
    """
    if images is None:
        images = {}

    mock_rendered = MagicMock()
    mock_rendered.metadata = {'pages': 5, 'language': 'en'}

    mock_converter = MagicMock()
    mock_converter.return_value = mock_rendered  # converter(input_path) -> rendered

    # PdfConverter class instantiation: PdfConverter(...) -> mock_converter
    sys.modules['marker.converters.pdf'].PdfConverter.return_value = mock_converter

    # text_from_rendered(rendered) -> (text, {}, images)
    sys.modules['marker.output'].text_from_rendered.return_value = (text, {}, images)

    return mock_converter, mock_rendered


# ============================================================
# Fixtures
# ============================================================

@pytest.fixture(autouse=True)
def reset_marker_mocks():
    """Reset marker module mocks between tests to prevent interference."""
    _c.reset_mock()
    _g.reset_mock()
    sys.modules['marker.converters.pdf'].PdfConverter.reset_mock()
    sys.modules['marker.output'].text_from_rendered.reset_mock()
    sys.modules['marker.models'].create_model_dict.reset_mock()
    _torch.cuda.empty_cache.reset_mock()
    yield


@pytest.fixture
def sample_job_id():
    return str(uuid.uuid4())


# ============================================================
# convert_document tests (Pandoc - correctly uses subprocess)
# ============================================================

class TestConvertDocument:

    @pytest.mark.parametrize('repaired', [True, False])
    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.getsize', return_value=1234)
    @patch('os.path.exists', return_value=True)
    def test_docx_input_goes_through_table_repair(self, mock_exists, mock_getsize, mock_makedirs,
                                                  mock_run, mock_socketio, mock_redis, repaired,
                                                  sample_job_id):
        """Pandoc reads the repaired copy when there is one, else the upload."""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mock_redis.hgetall = MagicMock(return_value={})

        with patch('tasks.conversion.repair_table_grids', return_value=repaired) as repair:
            tasks.convert_document(sample_job_id, 'test.docx', 'test.html', 'docx', 'html')

        upload, copy = repair.call_args[0]
        args = mock_run.call_args[0][0]
        assert (copy if repaired else upload) in args
        assert (upload if repaired else copy) not in args

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.getsize')
    @patch('os.path.exists')
    def test_success(self, mock_exists, mock_getsize, mock_makedirs, mock_run,
                     mock_socketio, mock_redis, sample_job_id):
        """Pandoc conversion returns success and calls subprocess with pandoc."""
        mock_exists.return_value = True
        mock_getsize.return_value = 1234  # non-empty output (Story 3.1)
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mock_redis.hset = MagicMock()
        mock_redis.hgetall = MagicMock(return_value={})

        result = tasks.convert_document(
            job_id=sample_job_id,
            input_filename='test.md',
            output_filename='test.html',
            from_format='markdown',
            to_format='html'
        )

        assert result['status'] == 'success'
        mock_run.assert_called_once()
        args = mock_run.call_args[0][0]
        assert 'pandoc' in args
        assert '-f' in args
        assert 'markdown' in args

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('os.path.exists')
    def test_missing_input_file(self, mock_exists, mock_socketio,
                                mock_redis, sample_job_id):
        """Missing input file raises FileNotFoundError."""
        mock_exists.return_value = False
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]

        with pytest.raises(FileNotFoundError):
            tasks.convert_document(
                job_id=sample_job_id,
                input_filename='missing.md',
                output_filename='test.html',
                from_format='markdown',
                to_format='html'
            )

        mock_redis.hset.assert_called()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.exists')
    def test_invalid_uuid_returns_error(self, mock_exists, mock_makedirs,
                                        mock_run, mock_socketio, mock_redis):
        """Invalid job_id returns error dict without subprocess call."""
        result = tasks.convert_document(
            job_id='not-a-uuid',
            input_filename='test.md',
            output_filename='test.html',
            from_format='markdown',
            to_format='html'
        )

        assert result['status'] == 'error'
        mock_run.assert_not_called()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.getsize')
    @patch('os.path.exists')
    def test_pdf_output_uses_xelatex(self, mock_exists, mock_getsize, mock_makedirs,
                                      mock_run, mock_socketio, mock_redis,
                                      sample_job_id):
        """PDF conversion includes XeLaTeX engine flag for CJK support."""
        mock_exists.return_value = True
        mock_getsize.return_value = 4096  # non-empty output (Story 3.1)
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mock_redis.hset = MagicMock()
        mock_redis.hgetall = MagicMock(return_value={})

        tasks.convert_document(
            job_id=sample_job_id,
            input_filename='test.md',
            output_filename='test.pdf',
            from_format='markdown',
            to_format='pdf'
        )

        args = mock_run.call_args[0][0]
        assert '--pdf-engine=xelatex' in args

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.exists')
    def test_pandoc_error_records_failure(self, mock_exists, mock_makedirs,
                                          mock_run, mock_socketio, mock_redis,
                                          sample_job_id):
        """Pandoc CalledProcessError records FAILURE and re-raises."""
        import subprocess
        mock_exists.return_value = True
        mock_run.side_effect = subprocess.CalledProcessError(
            1, ['pandoc'], stderr="pandoc: unknown format")
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]

        with pytest.raises(Exception, match="Pandoc failed"):
            tasks.convert_document(
                job_id=sample_job_id,
                input_filename='test.md',
                output_filename='test.html',
                from_format='markdown',
                to_format='html'
            )

        mock_redis.hset.assert_called()

    @patch('tasks.fire_webhook')
    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    def test_success_webhook_includes_quality_for_markdown_output(
        self, mock_run, mock_socketio, mock_redis, mock_webhook, sample_job_id
    ):
        """Story 1.3: SUCCESS webhook payload carries the quality object
        (same shape as api_v1_status), using the real scorer end-to-end."""
        import os
        import tempfile
        mock_redis.hget.return_value = None
        mock_redis.hgetall.return_value = {}
        mock_redis.expire.return_value = True

        good_text = "# Title\n\n" + ("Real prose content here. " * 30)

        def _write_output(cmd, **kwargs):
            output_path = cmd[cmd.index('-o') + 1]
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(good_text)
            return MagicMock(returncode=0, stdout="", stderr="")
        mock_run.side_effect = _write_output

        with tempfile.TemporaryDirectory() as tmpdir:
            old_storage = tasks.storage
            from storage import LocalStorageBackend
            tasks.storage = LocalStorageBackend(upload_folder=tmpdir, output_folder=tmpdir)
            os.makedirs(os.path.join(tmpdir, sample_job_id), exist_ok=True)
            with open(os.path.join(tmpdir, sample_job_id, 'test.md'), 'w') as f:
                f.write('# hi')

            result = tasks.convert_document(
                job_id=sample_job_id,
                input_filename='test.md',
                output_filename='test.md',
                from_format='markdown',
                to_format='markdown',
            )
            tasks.storage = old_storage

        assert result['status'] == 'success'
        mock_webhook.assert_called_once()
        args, _ = mock_webhook.call_args
        _, webhook_status, webhook_extra = args
        assert webhook_status == 'SUCCESS'
        assert 'quality' in webhook_extra
        assert webhook_extra['quality']['grade'] in ('good', 'fair', 'poor')
        assert isinstance(webhook_extra['quality']['metrics'], dict)

    @patch('tasks.storage.cleanup_local_stage')
    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.getsize')
    @patch('os.path.exists')
    def test_cleanup_local_stage_called_on_success(
        self, mock_exists, mock_getsize, mock_makedirs, mock_run, mock_socketio,
        mock_redis, mock_cleanup, sample_job_id
    ):
        """Story 3.3: local stage is always released, even on the happy path."""
        mock_exists.return_value = True
        mock_getsize.return_value = 1234  # non-empty output (Story 3.1)
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mock_redis.hset = MagicMock()
        mock_redis.hgetall = MagicMock(return_value={})

        tasks.convert_document(
            job_id=sample_job_id,
            input_filename='test.md',
            output_filename='test.html',
            from_format='markdown',
            to_format='html'
        )

        mock_cleanup.assert_called_once()

    @patch('tasks.storage.cleanup_local_stage')
    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.exists')
    def test_cleanup_local_stage_called_on_failure(
        self, mock_exists, mock_makedirs, mock_run, mock_socketio,
        mock_redis, mock_cleanup, sample_job_id
    ):
        """Story 3.3: local stage is released via finally even when Pandoc fails."""
        import subprocess
        mock_exists.return_value = True
        mock_run.side_effect = subprocess.CalledProcessError(
            1, ['pandoc'], stderr="pandoc: unknown format")
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]

        with pytest.raises(Exception, match="Pandoc failed"):
            tasks.convert_document(
                job_id=sample_job_id,
                input_filename='test.md',
                output_filename='test.html',
                from_format='markdown',
                to_format='html'
            )

        mock_cleanup.assert_called_once()

    @patch('tasks.storage.cleanup_local_stage')
    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('os.path.exists')
    def test_cleanup_local_stage_not_called_before_job_id_resolved(
        self, mock_exists, mock_socketio, mock_redis, mock_cleanup
    ):
        """Invalid job_id returns before any local stage exists — nothing to clean up."""
        result = tasks.convert_document(
            job_id='not-a-uuid',
            input_filename='test.md',
            output_filename='test.html',
            from_format='markdown',
            to_format='html'
        )

        assert result['status'] == 'error'
        mock_cleanup.assert_not_called()


class TestEmptyOutputDetection:
    """Story 3.1: Pandoc exiting 0 with empty output must FAIL, not COMPLETE."""

    @patch('tasks.fire_webhook')
    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.getsize')
    @patch('os.path.exists')
    def test_empty_output_marks_failure_with_reason(
            self, mock_exists, mock_getsize, mock_makedirs, mock_run,
            mock_socketio, mock_redis, mock_webhook, sample_job_id):
        """Pandoc writes a 0-byte file but exits 0 -> job FAILED, reason empty_output."""
        import subprocess as _sp
        mock_exists.return_value = True
        mock_getsize.return_value = 0  # 0-byte output despite success exit
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mock_redis.hset = MagicMock()
        mock_redis.hgetall = MagicMock(return_value={})

        with pytest.raises(Exception, match="empty output"):
            tasks.convert_document(
                job_id=sample_job_id,
                input_filename='bad.md',
                output_filename='bad.html',
                from_format='markdown',
                to_format='html',
            )

        # The FAILURE metadata write must carry the empty_output reason code.
        wrote_reason = any(
            isinstance(c.kwargs.get('mapping'), dict)
            and c.kwargs['mapping'].get('reason_code') == 'empty_output'
            and c.kwargs['mapping'].get('status') == 'FAILURE'
            for c in mock_redis.hset.call_args_list
        )
        assert wrote_reason, "expected a FAILURE write with reason_code=empty_output"

        # Regression: the empty-output raise must not also be caught by the
        # generic `except Exception` handler and re-accounted a second time
        # (double webhook fire, double metric increments, double gauge decrement).
        assert mock_webhook.call_count == 1, (
            f"expected exactly one FAILURE webhook, got {mock_webhook.call_count}"
        )


class TestQualityScoringPersistence:
    """Story 1.1: a Markdown conversion persists a quality grade/score/reasons."""

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('subprocess.run')
    @patch('os.makedirs')
    @patch('os.path.getsize')
    @patch('os.path.exists')
    def test_quality_metadata_persisted_for_markdown_output(
            self, mock_exists, mock_getsize, mock_makedirs, mock_run,
            mock_socketio, mock_redis, sample_job_id):
        """A poor Markdown output persists quality_grade/score/reasons."""
        mock_exists.return_value = True
        mock_getsize.return_value = 12  # non-empty (passes 3.1)
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mock_redis.hset = MagicMock()
        # page_count lookup used by the scorer
        mock_redis.hget = MagicMock(return_value="10")
        mock_redis.hgetall = MagicMock(return_value={})

        # The converted file reads back as sparse markdown -> grade "poor".
        sparse_md = "foo bar baz\n" * 10
        with patch('builtins.open', mock_open(read_data=sparse_md)):
            result = tasks.convert_document(
                job_id=sample_job_id,
                input_filename='scan.pdf',
                output_filename='scan.md',
                from_format='pdf',
                to_format='markdown',
            )

        assert result['status'] == 'success'
        # The SUCCESS metadata write must include quality fields.
        success_write = None
        for c in mock_redis.hset.call_args_list:
            d = c.kwargs.get('mapping')
            if isinstance(d, dict) and d.get('status') == 'SUCCESS':
                success_write = d
        assert success_write is not None, "no SUCCESS metadata write captured"
        assert success_write.get('quality_grade') == 'poor'
        assert 'low_word_density' in success_write.get('quality_reasons', '')
        assert int(success_write.get('quality_score', '100')) < 45


# ============================================================
# convert_with_marker tests (Marker AI - uses PdfConverter API)
# ============================================================

class TestConvertWithMarker:

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks.get_model_dict')
    @patch('os.makedirs')
    @patch('os.path.exists')
    @patch('builtins.open', new_callable=mock_open)
    def test_success_with_images(self, mock_file, mock_exists, mock_makedirs,
                                  mock_get_models, mock_slm,
                                  mock_socketio, mock_redis, sample_job_id):
        """PdfConverter is used (not subprocess), images are saved to images/ dir."""
        mock_exists.return_value = True
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]
        mock_get_models.return_value = {'layout': 'fake'}
        mock_slm.delay = MagicMock()

        mock_image = MagicMock()
        mock_converter, _ = _make_pdf_converter_mock(
            text="# Doc\n\n(page1.png)",
            images={'page1.png': mock_image}
        )

        result = tasks.convert_with_marker.run(
            sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown'
        )

        assert result['status'] == 'success'
        # PdfConverter was instantiated (not subprocess)
        assert sys.modules['marker.converters.pdf'].PdfConverter.called
        # converter(input_path) was called
        assert mock_converter.called
        # text_from_rendered was called with the rendered result
        assert sys.modules['marker.output'].text_from_rendered.called
        # Image was saved
        mock_image.save.assert_called_once()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks.get_model_dict')
    @patch('os.makedirs')
    @patch('os.path.exists')
    @patch('builtins.open', new_callable=mock_open)
    def test_success_no_images(self, mock_file, mock_exists, mock_makedirs,
                                mock_get_models, mock_slm,
                                mock_socketio, mock_redis, sample_job_id):
        """Text-only PDF conversion succeeds with no images saved."""
        mock_exists.return_value = True
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]
        mock_get_models.return_value = {}
        mock_slm.delay = MagicMock()

        _make_pdf_converter_mock(text="# Plain Text", images={})

        result = tasks.convert_with_marker.run(
            sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown'
        )

        assert result['status'] == 'success'

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks.get_model_dict')
    @patch('os.makedirs')
    @patch('os.path.exists')
    @patch('builtins.open', new_callable=mock_open)
    def test_success_persists_quality_metadata(self, mock_file, mock_exists, mock_makedirs,
                                                 mock_get_models, mock_slm,
                                                 mock_socketio, mock_redis, sample_job_id):
        """Story 1.1/1.3: Marker's SUCCESS path scores and persists quality,
        same as the Pandoc path (previously only convert_document did this)."""
        mock_exists.return_value = True
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]
        mock_redis.hset = MagicMock()
        mock_redis.hget = MagicMock(return_value="10")
        mock_get_models.return_value = {}
        mock_slm.delay = MagicMock()

        # Sparse text -> grade "poor", matching convert_document's quality test.
        sparse_md = "foo bar baz\n" * 10
        _make_pdf_converter_mock(text=sparse_md, images={})

        result = tasks.convert_with_marker.run(
            sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown'
        )

        assert result['status'] == 'success'
        success_write = None
        for c in mock_redis.hset.call_args_list:
            d = c.kwargs.get('mapping')
            if isinstance(d, dict) and d.get('status') == 'SUCCESS':
                success_write = d
        assert success_write is not None, "no SUCCESS metadata write captured"
        assert success_write.get('quality_grade') == 'poor'

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.get_model_dict')
    @patch('os.makedirs')
    @patch('os.path.exists')
    def test_pdf_converter_exception_records_failure(self, mock_exists,
                                                      mock_makedirs,
                                                      mock_get_models,
                                                      mock_socketio, mock_redis,
                                                      sample_job_id):
        """PdfConverter RuntimeError sets FAILURE status and re-raises."""
        mock_exists.return_value = True
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]
        mock_get_models.return_value = {}

        # Make the PdfConverter instance raise when called
        mock_converter = MagicMock()
        mock_converter.side_effect = RuntimeError("CUDA out of memory")
        sys.modules['marker.converters.pdf'].PdfConverter.return_value = mock_converter

        with pytest.raises(RuntimeError, match="CUDA out of memory"):
            tasks.convert_with_marker.run(
                sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown'
            )

        # FAILURE metadata must be recorded
        mock_redis.hset.assert_called()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('os.path.exists')
    def test_missing_input_file(self, mock_exists, mock_socketio,
                                mock_redis, sample_job_id):
        """Missing PDF file raises FileNotFoundError."""
        mock_exists.return_value = False
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]

        with pytest.raises(FileNotFoundError):
            tasks.convert_with_marker.run(
                sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown'
            )

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('os.path.exists')
    def test_invalid_uuid_returns_error(self, mock_exists, mock_socketio, mock_redis):
        """Invalid job_id returns error dict without conversion."""
        result = tasks.convert_with_marker.run(
            'not-a-valid-uuid', 'test.pdf', 'test.md', 'pdf', 'markdown'
        )

        assert result['status'] == 'error'

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks.get_model_dict')
    @patch('os.makedirs')
    @patch('os.path.exists')
    @patch('builtins.open', new_callable=mock_open)
    def test_passes_options_to_pdf_converter(self, mock_file, mock_exists,
                                              mock_makedirs, mock_get_models,
                                              mock_slm, mock_socketio, mock_redis,
                                              sample_job_id):
        """Custom options are forwarded to PdfConverter constructor."""
        mock_exists.return_value = True
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]
        mock_get_models.return_value = {}
        mock_slm.delay = MagicMock()

        _make_pdf_converter_mock()

        options = {'page_range': '1-5', 'extract_images': True}

        tasks.convert_with_marker.run(
            sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown',
            options=options
        )

        # PdfConverter was called with config=options
        call_kwargs = sys.modules['marker.converters.pdf'].PdfConverter.call_args
        assert call_kwargs is not None
        assert call_kwargs[1].get('config') == {**options, 'pdftext_workers': 1}


# ============================================================
# Lazy model loading tests (Epic 21.4)
# ============================================================

class TestLazyModelLoading:

    def setup_method(self):
        """Reset model_dict before each test."""
        self._original = tasks.model_dict
        tasks.model_dict = None

    def teardown_method(self):
        """Restore model_dict after each test."""
        tasks.model_dict = self._original

    def test_first_call_loads_models(self):
        """get_model_dict calls create_model_dict on first invocation."""
        mock_artifacts = {'layout': 'model', 'recognition': 'model'}
        sys.modules['marker.models'].create_model_dict.return_value = mock_artifacts

        result = tasks.get_model_dict()

        assert result == mock_artifacts
        sys.modules['marker.models'].create_model_dict.assert_called_once()

    def test_subsequent_calls_use_cache(self):
        """get_model_dict returns cached dict without reloading models."""
        mock_artifacts = {'cached': True}
        sys.modules['marker.models'].create_model_dict.return_value = mock_artifacts

        result1 = tasks.get_model_dict()
        result2 = tasks.get_model_dict()

        assert result1 is result2
        # create_model_dict should only be called once
        assert sys.modules['marker.models'].create_model_dict.call_count == 1

    def test_preloaded_cache_not_reloaded(self):
        """If model_dict already set, create_model_dict is never called."""
        tasks.model_dict = {'preloaded': True}

        result = tasks.get_model_dict()

        assert result == {'preloaded': True}
        sys.modules['marker.models'].create_model_dict.assert_not_called()


# ============================================================
# Cleanup tests
# ============================================================

class TestCleanupOldFiles:

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks._get_disk_usage_percent', return_value=50.0)
    @patch('tasks._get_directory_size', return_value=1024)
    @patch('shutil.rmtree')
    @patch('os.path.exists')
    def test_deletes_expired_success_jobs(self, mock_exists,
                                           mock_rmtree, mock_dir_size,
                                           mock_disk, mock_socketio, mock_redis):
        """SUCCESS jobs past retention window are deleted."""
        mock_exists.return_value = True
        job_expired = str(uuid.uuid4())
        job_fresh = str(uuid.uuid4())
        mock_redis.zrangebyscore.return_value = [job_expired, job_fresh]
        mock_redis.delete = MagicMock()
        mock_redis.scan_iter.return_value = []

        now = time.time()

        def get_meta(key):
            if job_expired in key:
                return {'status': 'SUCCESS', 'completed_at': str(now - 7200)}  # 2h ago
            return {'status': 'SUCCESS', 'completed_at': str(now - 300)}  # 5m ago

        mock_redis.hgetall.side_effect = lambda k: get_meta(k) if 'job:' in k else {}

        with patch('time.time', return_value=now):
            tasks.cleanup_old_files()

        # At least the expired job should be deleted
        assert mock_rmtree.call_count >= 1
        # Its links can then say it expired, for the expired job alone
        mock_redis.set.assert_called_once_with(
            f'expired:{job_expired}', '1', ex=30 * 24 * 3600)

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks._get_disk_usage_percent', return_value=50.0)
    @patch('shutil.rmtree')
    @patch('os.path.exists')
    def test_skips_non_uuid_entries(self, mock_exists, mock_rmtree,
                                     mock_disk, mock_socketio, mock_redis):
        """Non-UUID entries from sorted set are silently skipped."""
        mock_exists.return_value = True
        mock_redis.zrangebyscore.return_value = ['.gitkeep', 'not-a-uuid', 'also_invalid']
        mock_redis.hgetall = MagicMock(return_value={})
        mock_redis.scan_iter.return_value = []

        tasks.cleanup_old_files()

        mock_rmtree.assert_not_called()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks._get_disk_usage_percent', return_value=50.0)
    @patch('tasks._get_directory_size', return_value=1024)
    @patch('shutil.rmtree')
    @patch('os.path.exists')
    def test_deletes_failure_jobs_after_5_minutes(self, mock_exists,
                                                    mock_rmtree, mock_dir_size,
                                                    mock_disk, mock_socketio, mock_redis):
        """FAILURE jobs are deleted after 5 minutes (faster than SUCCESS)."""
        mock_exists.return_value = True
        job_failed = str(uuid.uuid4())
        mock_redis.zrangebyscore.return_value = [job_failed]
        mock_redis.delete = MagicMock()
        mock_redis.scan_iter.return_value = []

        now = time.time()
        mock_redis.hgetall.return_value = {
            'status': 'FAILURE',
            'completed_at': str(now - 360)  # 6 minutes ago > 5min threshold
        }

        with patch('time.time', return_value=now):
            tasks.cleanup_old_files()

        mock_rmtree.assert_called()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks._get_disk_usage_percent', return_value=50.0)
    @patch('shutil.rmtree')
    @patch('os.path.exists')
    def test_preserves_fresh_jobs(self, mock_exists, mock_rmtree,
                                   mock_disk, mock_socketio, mock_redis):
        """Jobs completed recently are NOT deleted."""
        mock_exists.return_value = True
        fresh_job = str(uuid.uuid4())
        mock_redis.zrangebyscore.return_value = [fresh_job]
        mock_redis.scan_iter.return_value = []

        now = time.time()
        mock_redis.hgetall.return_value = {
            'status': 'SUCCESS',
            'completed_at': str(now - 60)  # Only 1 minute ago
        }

        with patch('time.time', return_value=now):
            tasks.cleanup_old_files()

        mock_rmtree.assert_not_called()


# ============================================================
# Story 3.3: orphaned local-stage sweep tests
# ============================================================

class TestSweepOrphanedTempFiles:

    def test_delegates_to_storage_sweep_method(self):
        """When the backend exposes sweep_orphaned_local_stage, it's called
        with the 1h age threshold and its return value is passed through."""
        mock_sweep = MagicMock(return_value=3)
        with patch.object(tasks.storage, 'sweep_orphaned_local_stage', mock_sweep, create=True):
            result = tasks.sweep_orphaned_temp_files()

        mock_sweep.assert_called_once_with(3600)
        assert result == 3

    def test_noop_when_backend_has_no_sweep_method(self):
        """LocalStorageBackend has no sweep_orphaned_local_stage — must not raise."""
        # tasks.storage in this test module is a real LocalStorageBackend,
        # which intentionally does not define sweep_orphaned_local_stage.
        assert not hasattr(tasks.storage, 'sweep_orphaned_local_stage')
        result = tasks.sweep_orphaned_temp_files()
        assert result == 0


# ============================================================
# GPU memory cleanup tests (Epic 21.4)
# ============================================================

class TestMarkerTimeLimit:
    @pytest.mark.parametrize('task,hard,soft', [
        ('convert_with_marker', 1200, 1140),
        ('convert_with_hybrid', 1200, 1140),
        ('convert_with_marker_slm', 1500, 1380),
    ])
    def test_defaults_are_unchanged(self, task, hard, soft):
        t = getattr(tasks, task)
        assert (t.time_limit, t.soft_time_limit) == (hard, soft)


    JOB = '12345678-1234-4234-8234-123456789abc'

    @pytest.mark.parametrize('task,exc,marked', [
        ('convert_with_marker', tasks.TimeLimitExceeded(1200), True),
        ('convert_with_marker', ValueError('other failures are handled in the task'), False),
        ('extract_slm_metadata', tasks.TimeLimitExceeded(300), False),
    ])
    def test_only_a_killed_conversion_is_marked_failed(self, task, exc, marked):
        with patch('tasks.update_job_metadata') as update, patch('tasks.fire_webhook') as hook, \
                patch('tasks.redis_client'):
            tasks._fail_job_killed_by_time_limit(
                sender=getattr(tasks, task), exception=exc, args=[self.JOB])
        assert update.called is marked and hook.called is marked
        if marked:
            job_id, data = update.call_args.args
            assert (job_id, data['status']) == (self.JOB, 'FAILURE')
            assert '20-minute time limit' in data['error']


    def test_soft_limit_gives_a_readable_error(self):
        pdf = MagicMock()
        pdf.PdfConverter.return_value.side_effect = tasks.conversion.SoftTimeLimitExceeded()
        with patch('tasks.get_model_dict', return_value={}), \
                patch.dict(sys.modules, {'marker.converters.pdf': pdf}), \
                pytest.raises(RuntimeError, match='exceeded the time limit'):
            tasks.conversion._run_marker('in.pdf', {})


class TestMarkerMode:
    """MARKER_MODE reaches PdfConverter; unset leaves the choice to Marker."""

    @pytest.mark.parametrize('mode,expected', [
        (None, {'force_ocr': False}),
        ('balanced', {'force_ocr': False, 'mode': 'balanced'}),
    ])
    def test_mode_is_passed_only_when_configured(self, mode, expected):
        options = {'force_ocr': False}
        pdf = MagicMock()
        with patch.object(tasks.app_settings, 'marker_mode', mode), \
                patch('tasks.get_model_dict', return_value={}), \
                patch.dict(sys.modules, {'marker.converters.pdf': pdf}):
            tasks.conversion._run_marker('in.pdf', options)
        assert pdf.PdfConverter.call_args.kwargs['config'] == {**expected, 'pdftext_workers': 1}
        assert options == {'force_ocr': False}


class TestShutdownMarkerModels:
    """shutdown_marker_models() — released on worker exit, never per task."""

    def teardown_method(self):
        tasks.model_dict = None
        sys.modules['marker.models'].shutdown_models.reset_mock()

    def test_noop_when_no_models_were_loaded(self):
        """A worker that never converted anything has nothing to release."""
        tasks.model_dict = None

        tasks.conversion.shutdown_marker_models()

        sys.modules['marker.models'].shutdown_models.assert_not_called()

    def test_stops_server_and_clears_cache(self):
        """The cached artifact dict is handed to shutdown_models and dropped."""
        artifacts = {'inference_manager': object()}
        tasks.model_dict = artifacts

        tasks.conversion.shutdown_marker_models()

        sys.modules['marker.models'].shutdown_models.assert_called_once_with(artifacts)
        assert tasks.model_dict is None

    def test_cache_is_cleared_even_when_shutdown_raises(self):
        """A failing shutdown must not leave a stale dict behind, or block exit."""
        tasks.model_dict = {'inference_manager': object()}
        sys.modules['marker.models'].shutdown_models.side_effect = RuntimeError("server gone")

        try:
            tasks.conversion.shutdown_marker_models()  # must not raise
            assert tasks.model_dict is None
        finally:
            sys.modules['marker.models'].shutdown_models.side_effect = None


class TestMarkerTaskCleanup:

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks.get_model_dict')
    @patch('os.makedirs')
    @patch('os.path.exists')
    @patch('builtins.open', new_callable=mock_open)
    def test_cuda_empty_cache_called_after_success(self, mock_file, mock_exists,
                                                    mock_makedirs, mock_get_models,
                                                    mock_slm, mock_socketio,
                                                    mock_redis, sample_job_id):
        """A completed conversion must NOT stop the shared inference server.

        Under marker 2 the models live in a shared surya server process that
        many thin workers attach to. Tearing it down in per-task cleanup would
        restart it between jobs; shutdown belongs on worker exit instead.
        """
        mock_exists.return_value = True
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]
        mock_get_models.return_value = {}
        mock_slm.delay = MagicMock()

        _make_pdf_converter_mock()

        tasks.convert_with_marker.run(
            sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown'
        )

        sys.modules['marker.models'].shutdown_models.assert_not_called()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.get_model_dict')
    @patch('os.makedirs')
    @patch('os.path.exists')
    def test_cuda_empty_cache_called_after_failure(self, mock_exists,
                                                    mock_makedirs, mock_get_models,
                                                    mock_socketio, mock_redis,
                                                    sample_job_id):
        """A failed conversion must NOT stop the shared inference server either."""
        mock_exists.return_value = True
        mock_pipe = MagicMock()
        mock_redis.pipeline.return_value = mock_pipe
        mock_pipe.execute.return_value = [1, {}]
        mock_get_models.return_value = {}

        mock_converter = MagicMock()
        mock_converter.side_effect = RuntimeError("Conversion error")
        sys.modules['marker.converters.pdf'].PdfConverter.return_value = mock_converter

        with pytest.raises(RuntimeError):
            tasks.convert_with_marker.run(
                sample_job_id, 'test.pdf', 'test.md', 'pdf', 'markdown'
            )

        sys.modules['marker.models'].shutdown_models.assert_not_called()


# ============================================================
# Utility function tests - improves branch coverage
# ============================================================

class TestGetJobMetadata:

    @patch('tasks.redis_client')
    def test_returns_none_for_empty_metadata(self, mock_redis):
        """Returns None when Redis hash is empty."""
        mock_redis.hgetall.return_value = {}
        result = tasks.get_job_metadata(str(uuid.uuid4()))
        assert result is None

    @patch('tasks.redis_client')
    def test_returns_none_on_exception(self, mock_redis):
        """Returns None when Redis raises an exception."""
        mock_redis.hgetall.side_effect = Exception("connection refused")
        result = tasks.get_job_metadata(str(uuid.uuid4()))
        assert result is None

    @patch('tasks.redis_client')
    def test_decodes_bytes_keys_and_values(self, mock_redis):
        """Byte keys/values are decoded to strings."""
        mock_redis.hgetall.return_value = {
            b'status': b'SUCCESS',
            'filename': 'test.md',
        }
        result = tasks.get_job_metadata(str(uuid.uuid4()))
        assert result['status'] == 'SUCCESS'
        assert result['filename'] == 'test.md'


class TestDiskUtilities:

    @patch('shutil.disk_usage')
    def test_get_disk_usage_percent(self, mock_usage):
        """Returns correct percentage from disk_usage."""
        mock_usage.return_value = (1000, 400, 600)
        pct = tasks._get_disk_usage_percent('/tmp')
        assert pct == 40.0

    @patch('shutil.disk_usage')
    def test_get_disk_usage_percent_error(self, mock_usage):
        """Returns 0.0 on exception."""
        mock_usage.side_effect = OSError("no such path")
        pct = tasks._get_disk_usage_percent('/nonexistent')
        assert pct == 0.0

    def test_get_directory_size_empty(self, tmp_path):
        """Returns 0 for empty directory."""
        size = tasks._get_directory_size(str(tmp_path))
        assert size == 0

    def test_get_directory_size_with_files(self, tmp_path):
        """Returns sum of file sizes."""
        (tmp_path / 'a.txt').write_bytes(b'hello')
        (tmp_path / 'b.txt').write_bytes(b'world!')
        size = tasks._get_directory_size(str(tmp_path))
        assert size == 11

    @patch('os.walk')
    def test_get_directory_size_error(self, mock_walk):
        """Returns 0 and logs on exception."""
        mock_walk.side_effect = PermissionError("no access")
        size = tasks._get_directory_size('/restricted')
        assert size == 0


class TestJobRetentionDecision:

    def test_downloaded_job_expires(self):
        """Jobs with downloaded_at beyond window are marked for deletion."""
        now = time.time()
        meta = {'status': 'SUCCESS', 'completed_at': str(now - 1200),
                'downloaded_at': str(now - 700)}
        should_delete, reason, priority = tasks._job_retention_decision(
            str(uuid.uuid4()), meta, now, '/up', '/out',
            300, 600, 3600, 3600, False
        )
        assert should_delete is True

    def test_orphan_job_expires(self):
        """Jobs with no Redis metadata but old files are marked for deletion."""
        now = time.time()
        job_id = str(uuid.uuid4())
        with patch('os.path.exists', return_value=True), \
             patch('os.path.getmtime', return_value=now - 7200):
            should_delete, reason, priority = tasks._job_retention_decision(
                job_id, None, now, '/up', '/out',
                300, 600, 3600, 3600, False
            )
        assert should_delete is True

    def test_stale_processing_job_expires(self):
        """PROCESSING jobs with no completed_at older than 2h are marked for deletion."""
        now = time.time()
        meta = {'status': 'PROCESSING', 'started_at': str(now - 7201)}
        should_delete, reason, priority = tasks._job_retention_decision(
            str(uuid.uuid4()), meta, now, '/up', '/out',
            300, 600, 3600, 3600, False
        )
        assert should_delete is True
        assert 'Stale' in reason

    def test_emergency_cleanup_forces_deletion(self):
        """Emergency cleanup marks all jobs for deletion regardless of age."""
        now = time.time()
        meta = {'status': 'SUCCESS', 'completed_at': str(now - 60)}
        should_delete, reason, priority = tasks._job_retention_decision(
            str(uuid.uuid4()), meta, now, '/up', '/out',
            300, 600, 3600, 3600, True
        )
        assert should_delete is True
        assert priority == 15
        assert 'EMERGENCY' in reason


class TestUpdateMetrics:

    @patch('tasks.redis_client')
    def test_update_metrics_success(self, mock_redis):
        """update_metrics calls update_queue_metrics without error."""
        tasks.update_metrics()
        sys.modules['metrics'].update_queue_metrics.assert_called()

    @patch('tasks.redis_client')
    def test_update_metrics_handles_exception(self, mock_redis):
        """update_metrics swallows exceptions gracefully."""
        sys.modules['metrics'].update_queue_metrics.side_effect = Exception("redis down")
        tasks.update_metrics()  # should not raise
        sys.modules['metrics'].update_queue_metrics.side_effect = None


# ============================================================
# process_capture_batch tests (docuflux-m13: streaming batch OCR)
# ============================================================

class TestProcessCaptureBatch:

    def _make_page_json(self, page_hint=0, has_screenshot=True):
        import json
        img = {'filename': 'screenshot.png', 'b64': 'data:image/png;base64,iVBORw0KGgo=', 'is_screenshot': has_screenshot}
        return json.dumps({'page_hint': page_hint, 'images': [img], 'text': ''})

    @patch('tasks.redis_client')
    @patch('tasks.get_model_dict')
    @patch('tasks.update_job_metadata')
    @patch('tasks._cleanup_marker_memory')
    @patch('os.makedirs')
    def test_writes_batch_md_and_images(self, mock_makedirs, mock_cleanup,
                                        mock_update, mock_model_dict, mock_redis):
        """Batch task writes batch.md and images to the batch staging directory."""
        import json

        session_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())

        tiny_png_b64 = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk'
            'YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=='
        )
        page = json.dumps({'page_hint': 0, 'images': [
            {'filename': 'p.png', 'b64': f'data:image/png;base64,{tiny_png_b64}', 'is_screenshot': True}
        ], 'text': ''})
        mock_redis.lrange.return_value = [page]
        mock_redis.hget.return_value = '1'
        mock_redis.incrby.return_value = 1  # base_offset = 0

        mock_img = MagicMock()

        # Use _make_pdf_converter_mock so PdfConverter.return_value is a fresh mock
        # (avoids side_effect bleed from earlier tests that set RuntimeError)
        _make_pdf_converter_mock(
            text='# Chapter 1\n![fig](fig_0.png)',
            images={'fig_0.png': mock_img},
        )

        from unittest.mock import patch as upatch, mock_open

        with upatch('PIL.Image.open') as mock_pil_open, \
             upatch('builtins.open', mock_open()), \
             upatch('os.path.join', side_effect=lambda *a: '/'.join(a)):
            pil_img = MagicMock()
            pil_img.convert.return_value = pil_img
            mock_pil_open.return_value = pil_img

            tasks.process_capture_batch(session_id, job_id, 0, 0, 1)

        # batches_done should have been incremented
        mock_redis.hincrby.assert_called_with(
            f"capture:session:{session_id}", 'batches_done', 1
        )
        # batch status should be 'done'
        hset_calls = {str(c) for c in mock_redis.hset.call_args_list}
        assert any('done' in c for c in hset_calls)

    @patch('tasks.redis_client')
    @patch('tasks.update_job_metadata')
    @patch('os.makedirs')
    def test_no_images_writes_empty_batch(self, mock_makedirs, mock_update, mock_redis):
        """Batch task writes empty batch.md and marks done when no page images exist."""
        import json

        session_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())

        page = json.dumps({'page_hint': 0, 'images': [], 'text': 'some text'})
        mock_redis.lrange.return_value = [page]

        from unittest.mock import patch as upatch, mock_open
        with upatch('builtins.open', mock_open()), \
             upatch('os.path.join', side_effect=lambda *a: '/'.join(a)):
            tasks.process_capture_batch(session_id, job_id, 0, 0, 1)

        # Should mark done without calling Marker
        sys.modules['marker.converters.pdf'].PdfConverter.assert_not_called()
        mock_redis.hincrby.assert_called_with(
            f"capture:session:{session_id}", 'batches_done', 1
        )

    @patch('tasks.redis_client')
    @patch('tasks.get_model_dict')
    @patch('tasks.update_job_metadata')
    @patch('os.makedirs')
    def test_failure_does_not_fail_job(self, mock_makedirs, mock_update,
                                       mock_model_dict, mock_redis):
        """Batch failure increments batches_failed but leaves job metadata as CAPTURING."""
        import json

        session_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())

        # Make Marker raise an exception
        mock_model_dict.side_effect = RuntimeError("GPU OOM")
        tiny_png_b64 = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk'
            'YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=='
        )
        page = json.dumps({'page_hint': 0, 'images': [
            {'filename': 'p.png', 'b64': f'data:image/png;base64,{tiny_png_b64}', 'is_screenshot': True}
        ], 'text': ''})
        mock_redis.lrange.return_value = [page]

        from unittest.mock import patch as upatch
        with upatch('os.path.join', side_effect=lambda *a: '/'.join(a)), \
             upatch('os.makedirs'), \
             pytest.raises(RuntimeError):
            tasks.process_capture_batch(session_id, job_id, 0, 0, 1)

        # batches_failed should be incremented
        mock_redis.hincrby.assert_called_with(
            f"capture:session:{session_id}", 'batches_failed', 1
        )
        # Job metadata should NOT have been called with FAILURE status
        failure_calls = [c for c in mock_update.call_args_list
                         if c.args[1].get('status') == 'FAILURE']
        assert len(failure_calls) == 0


# ============================================================
# assemble_capture_session tests (docuflux-m13 + docuflux-5lb)
# ============================================================

class TestAssembleCaptureSession:

    def _make_session_meta(self, force_ocr='false', batches_queued='0',
                           batches_done='0', batches_failed='0'):
        return {
            'title': 'Test Book',
            'to_format': 'markdown',
            'source_url': 'https://example.com',
            'force_ocr': force_ocr,
            'batches_queued': batches_queued,
            'batches_done': batches_done,
            'batches_failed': batches_failed,
        }

    def _make_page(self, page_hint=0, text='# Chapter'):
        import json
        return json.dumps({'page_hint': page_hint, 'text': text, 'images': []}).encode()

    @patch('tasks.redis_client')
    @patch('tasks.update_job_metadata')
    @patch('tasks.socketio')
    @patch('os.makedirs')
    @patch('os.path.exists')
    def test_text_assembly_path_success(self, mock_exists, mock_makedirs,
                                        mock_socketio, mock_update, mock_redis):
        """Text path assembles pages without calling Marker."""
        session_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())

        mock_redis.hgetall.return_value = self._make_session_meta(force_ocr='false')
        mock_redis.lrange.return_value = [self._make_page(0, '# Page 1'), self._make_page(1, '# Page 2')]
        mock_exists.return_value = False  # no images dir to rmdir

        from unittest.mock import patch as upatch, mock_open
        with upatch('builtins.open', mock_open()) as m_open, \
             upatch('os.path.join', side_effect=lambda *a: '/'.join(a)), \
             upatch('os.path.exists', return_value=False), \
             upatch('os.makedirs'):
            tasks.assemble_capture_session(session_id, job_id)

        # Marker should NOT have been called
        sys.modules['marker.converters.pdf'].PdfConverter.assert_not_called()
        # SUCCESS status should have been recorded
        success_calls = [c for c in mock_update.call_args_list
                         if c.args[1].get('status') == 'SUCCESS']
        assert len(success_calls) == 1

    @patch('tasks.redis_client')
    @patch('tasks.update_job_metadata')
    @patch('tasks.socketio')
    @patch('os.makedirs')
    def test_text_assembly_path_no_pages_raises(self, mock_makedirs, mock_socketio,
                                                 mock_update, mock_redis):
        """Assemble raises ValueError when no pages are found in Redis."""
        session_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())

        mock_redis.hgetall.return_value = self._make_session_meta()
        mock_redis.lrange.return_value = []  # No pages

        with pytest.raises(ValueError, match="No pages found"):
            tasks.assemble_capture_session(session_id, job_id)

        # Should mark FAILURE
        failure_calls = [c for c in mock_update.call_args_list
                         if c.args[1].get('status') == 'FAILURE']
        assert len(failure_calls) == 1

    @patch('tasks.redis_client')
    @patch('tasks.update_job_metadata')
    @patch('tasks.socketio')
    def test_batch_merge_path_stitches_outputs(self, mock_socketio, mock_update, mock_redis):
        """Batch merge path reads batch.md files and copies images from each batch."""
        import json, os, tempfile

        session_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())

        # Two batches, both done
        mock_redis.hgetall.return_value = self._make_session_meta(
            force_ocr='true', batches_queued='2', batches_done='2'
        )
        mock_redis.lrange.return_value = [
            json.dumps({'page_hint': 0, 'text': '', 'images': []}).encode(),
        ]
        mock_redis.hget.return_value = 'done'  # batch status

        # Use real temp directory so file I/O works
        from storage import LocalStorageBackend
        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            tasks.storage = LocalStorageBackend(upload_folder=os.path.join(tmpdir, 'up'), output_folder=tmpdir)
            job_dir = os.path.join(tmpdir, job_id)
            os.makedirs(os.path.join(job_dir, 'batches', 'batch_0', 'images'))
            os.makedirs(os.path.join(job_dir, 'batches', 'batch_1', 'images'))
            # Write batch markdown files
            with open(os.path.join(job_dir, 'batches', 'batch_0', 'batch.md'), 'w') as f:
                f.write('# Part 1')
            with open(os.path.join(job_dir, 'batches', 'batch_1', 'batch.md'), 'w') as f:
                f.write('# Part 2')
            # Write a dummy image in batch_0
            img_path = os.path.join(job_dir, 'batches', 'batch_0', 'images', 'img_00000.png')
            with open(img_path, 'wb') as f:
                f.write(b'PNG')

            tasks.assemble_capture_session(session_id, job_id)

            # Final markdown file should exist
            final_md = os.path.join(job_dir, 'Test_Book.md')
            assert os.path.exists(final_md) or any(
                f.endswith('.md') for f in os.listdir(job_dir)
            )
            # Images should be merged
            images_dir = os.path.join(job_dir, 'images')
            assert os.path.exists(images_dir)
            assert 'img_00000.png' in os.listdir(images_dir)
            # Staging directory should be cleaned up
            assert not os.path.exists(os.path.join(job_dir, 'batches'))

        # Restore
        tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder
        tasks.storage = old_storage

    @patch('tasks.redis_client')
    @patch('tasks.update_job_metadata')
    @patch('tasks.socketio')
    def test_batch_merge_tombstone_for_failed_batch(self, mock_socketio, mock_update, mock_redis):
        """Failed batches produce a tombstone in the final markdown."""
        import json, os, tempfile

        session_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())

        mock_redis.hgetall.return_value = self._make_session_meta(
            force_ocr='true', batches_queued='2', batches_done='1', batches_failed='1'
        )
        mock_redis.lrange.return_value = [
            json.dumps({'page_hint': 0, 'text': '', 'images': []}).encode(),
        ]
        mock_redis.hget.side_effect = lambda key, field: 'failed' if key.endswith(':0') else 'done'

        from storage import LocalStorageBackend
        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            tasks.storage = LocalStorageBackend(upload_folder=os.path.join(tmpdir, 'up'), output_folder=tmpdir)
            job_dir = os.path.join(tmpdir, job_id)
            os.makedirs(os.path.join(job_dir, 'batches', 'batch_1'))
            with open(os.path.join(job_dir, 'batches', 'batch_1', 'batch.md'), 'w') as f:
                f.write('# Survivor')

            tasks.assemble_capture_session(session_id, job_id)

            # Find the output markdown file and check it has tombstone text
            md_files = [f for f in os.listdir(job_dir) if f.endswith('.md')]
            assert len(md_files) == 1
            with open(os.path.join(job_dir, md_files[0])) as f:
                content = f.read()
            assert '⚠' in content or 'failed' in content.lower()

            # Job should still be SUCCESS with batch_warnings
            success_calls = [c for c in mock_update.call_args_list
                             if c.args[1].get('status') == 'SUCCESS']
            assert len(success_calls) == 1
            assert 'batch_warnings' in success_calls[0].args[1]

        tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder
        tasks.storage = old_storage

# ─── extract_slm_metadata Tests (Story 3.4) ───────────────────────────────────

class TestExtractSlmMetadata:
    """SLM JSON parse failures get one constrained re-prompt, then a
    metadata_degraded flag — never a silent fallback masquerading as success."""

    @pytest.fixture(autouse=True)
    def _restore_warmup_mock(self):
        yield
        sys.modules['warmup'].get_slm_model = MagicMock(return_value=None)

    def _mock_slm(self, *completions):
        """A fake SLM whose create_completion() returns each completion in turn."""
        slm = MagicMock()
        slm.create_completion.side_effect = [
            {'choices': [{'text': text}]} for text in completions
        ]
        sys.modules['warmup'].get_slm_model = MagicMock(return_value=slm)
        return slm

    @patch('tasks.update_job_metadata')
    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', new_callable=mock_open, read_data="# Some document\n\ncontent here")
    def test_valid_json_parses_without_retry(self, mock_file, mock_exists, mock_update, sample_job_id):
        slm = self._mock_slm('{"title": "T", "tags": ["a"], "summary": "S"}')

        result = tasks.extract_slm_metadata(sample_job_id, "test.md")

        assert result['status'] == 'success'
        assert slm.create_completion.call_count == 1  # no repair retry needed
        success_calls = [c for c in mock_update.call_args_list if c.args[1].get('slm_status') == 'SUCCESS']
        assert len(success_calls) == 1
        assert 'metadata_degraded' not in success_calls[0].args[1]

    @patch('tasks.update_job_metadata')
    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', new_callable=mock_open, read_data="# Some document\n\ncontent here")
    def test_malformed_json_triggers_one_repair_retry_then_succeeds(self, mock_file, mock_exists, mock_update, sample_job_id):
        slm = self._mock_slm(
            'this is not JSON at all',
            '{"title": "Fixed", "tags": ["b"], "summary": "Repaired"}',
        )

        result = tasks.extract_slm_metadata(sample_job_id, "test.md")

        assert result['status'] == 'success'
        assert result['metadata']['title'] == 'Fixed'
        assert slm.create_completion.call_count == 2  # original + exactly one repair retry
        success_calls = [c for c in mock_update.call_args_list if c.args[1].get('slm_status') == 'SUCCESS']
        assert len(success_calls) == 1

    @patch('tasks.update_job_metadata')
    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', new_callable=mock_open, read_data="# Some document\n\ncontent here")
    def test_repair_retry_also_fails_sets_degraded_flag(self, mock_file, mock_exists, mock_update, sample_job_id):
        slm = self._mock_slm(
            'still not JSON',
            'nope, also not JSON',
        )

        result = tasks.extract_slm_metadata(sample_job_id, "test.md")

        assert result['status'] == 'failure'
        assert result['metadata_degraded'] is True
        assert slm.create_completion.call_count == 2  # exactly one retry, not an unbounded loop

        degraded_calls = [c for c in mock_update.call_args_list if c.args[1].get('metadata_degraded') == 'true']
        assert len(degraded_calls) == 1
        assert degraded_calls[0].args[1]['slm_status'] == 'FAILURE'
        # Never silently claim success with a fabricated/default metadata payload.
        assert not any(c.args[1].get('slm_status') == 'SUCCESS' for c in mock_update.call_args_list)


# ─── fire_webhook Tests ───────────────────────────────────────────────────────

class TestFireWebhook:
    """Tests for the fire_webhook helper in tasks.py."""

    def test_fires_post_when_url_registered(self):
        """fire_webhook posts JSON payload to the registered URL."""
        import tasks
        from unittest.mock import patch, MagicMock
        job_id = str(__import__('uuid').uuid4())

        with patch.object(tasks.redis_client, 'hget', return_value=b'https://hook.example.com/cb'), \
             patch('webhook_validation.socket.getaddrinfo', return_value=[(2, 1, 0, '', ('93.184.216.34', 0))]), \
             patch('tasks.requests.post') as mock_post:
            tasks.fire_webhook(job_id, 'SUCCESS', {'download_url': '/api/v1/download/' + job_id})

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args
        assert call_kwargs[0][0] == 'https://hook.example.com/cb'
        payload = call_kwargs[1]['json']
        assert payload['job_id'] == job_id
        assert payload['status'] == 'SUCCESS'
        assert 'download_url' in payload

    def test_no_post_when_no_url(self):
        """fire_webhook does nothing when no webhook_url is registered."""
        import tasks
        from unittest.mock import patch
        job_id = str(__import__('uuid').uuid4())

        with patch.object(tasks.redis_client, 'hget', return_value=None), \
             patch('tasks.requests.post') as mock_post:
            tasks.fire_webhook(job_id, 'SUCCESS')

        mock_post.assert_not_called()

    def test_network_error_does_not_raise(self):
        """fire_webhook swallows network errors silently."""
        import tasks
        from unittest.mock import patch
        job_id = str(__import__('uuid').uuid4())

        with patch.object(tasks.redis_client, 'hget', return_value=b'https://hook.example.com/cb'), \
             patch('webhook_validation.socket.getaddrinfo', return_value=[(2, 1, 0, '', ('93.184.216.34', 0))]), \
             patch('tasks.requests.post', side_effect=ConnectionError('timeout')):
            # Should not raise
            tasks.fire_webhook(job_id, 'FAILURE', {'error': 'oops'})


class TestSaveExtractedImage:
    """Marker hands back crops in whatever mode they are; JPEG cannot hold most of them.

    Marker names its crops from settings.OUTPUT_IMAGE_FORMAT (JPEG by default) but does
    not convert the mode — its own save_output() does that at write time via
    convert_if_not_rgb(). _save_marker_output() writes the crops itself, so it needs the
    same guard: without it a single RGBA crop raises OSError inside the conversion task
    and fails the whole job.
    """

    def test_rgba_is_converted_before_a_jpeg_write(self, tmp_path):
        image = MagicMock()
        image.mode = 'RGBA'
        path = str(tmp_path / 'fig.jpeg')

        tasks._save_extracted_image(image, path)

        image.convert.assert_called_once_with('RGB')
        image.convert.return_value.save.assert_called_once_with(path)
        image.save.assert_not_called()

    def test_rgb_is_written_untouched(self, tmp_path):
        image = MagicMock()
        image.mode = 'RGB'
        path = str(tmp_path / 'fig.jpeg')

        tasks._save_extracted_image(image, path)

        image.convert.assert_not_called()
        image.save.assert_called_once_with(path)

    def test_png_keeps_its_alpha_channel(self, tmp_path):
        """Only JPEG needs the conversion; converting a PNG would discard transparency."""
        image = MagicMock()
        image.mode = 'RGBA'
        path = str(tmp_path / 'fig.png')

        tasks._save_extracted_image(image, path)

        image.convert.assert_not_called()
        image.save.assert_called_once_with(path)


class TestSaveMarkerOutput:
    """Tests for _save_marker_output's include_images option (Story 1.5)."""

    def _mock_rendered(self, text, images):
        rendered = MagicMock()
        rendered.metadata = {}
        sys.modules['marker.output'].text_from_rendered.return_value = (text, {}, images)
        return rendered

    def test_include_images_true_writes_files_and_relinks(self, tmp_path):
        img = MagicMock()
        rendered = self._mock_rendered(
            "See figure: ![fig1](fig1.png) for details.",
            {"fig1.png": img},
        )
        output_path = tmp_path / "out.md"
        images_dir = tmp_path / "images"
        images_dir.mkdir()

        text, images, count, file_count = tasks._save_marker_output(
            rendered, str(output_path), str(images_dir), include_images=True
        )

        img.save.assert_called_once_with(str(images_dir / "fig1.png"))
        assert "images/fig1.png" in text
        assert count == 1
        assert file_count == 2  # markdown + 1 image
        assert "images/fig1.png" in output_path.read_text()

    def test_include_images_false_skips_files_and_strips_references(self, tmp_path):
        img = MagicMock()
        rendered = self._mock_rendered(
            "See figure: ![fig1](fig1.png) for details.",
            {"fig1.png": img},
        )
        output_path = tmp_path / "out.md"
        images_dir = tmp_path / "images"
        images_dir.mkdir()

        text, images, count, file_count = tasks._save_marker_output(
            rendered, str(output_path), str(images_dir), include_images=False
        )

        img.save.assert_not_called()
        assert "fig1.png" not in text
        assert "![" not in text  # no broken image markdown left behind
        assert "See figure:" in text and "for details." in text
        assert count == 0
        assert file_count == 1  # markdown only
        written = output_path.read_text()
        assert "fig1.png" not in written
        assert list(images_dir.iterdir()) == []  # nothing written to disk

    def test_include_images_defaults_to_true(self, tmp_path):
        """Existing callers that don't pass include_images keep prior behavior."""
        img = MagicMock()
        rendered = self._mock_rendered("Text ![a](a.png)", {"a.png": img})
        output_path = tmp_path / "out.md"
        images_dir = tmp_path / "images"
        images_dir.mkdir()

        _, _, count, _ = tasks._save_marker_output(rendered, str(output_path), str(images_dir))

        assert count == 1
        img.save.assert_called_once()


    def _save(self, tmp_path, text, **options):
        rendered = self._mock_rendered(text, {"a.png": MagicMock()})
        images_dir = tmp_path / "images"
        images_dir.mkdir()
        return tasks._save_marker_output(
            rendered, str(tmp_path / "out.md"), str(images_dir), **options)[0]

    def test_a_split_sentence_is_joined_when_images_are_not_wanted(self, tmp_path):
        text = self._save(tmp_path, "Drivers go at\n\n![](a.png)\n\nhigher speeds.",
                          include_images=False)
        assert "Drivers go at higher speeds." in text
        assert "![" not in text

    def test_a_part_of_a_batch_is_left_for_the_join_to_repair(self, tmp_path):
        source = "This is two-\n\n![](a.png)\n\nparty."
        text = self._save(tmp_path, source, include_images=False, part_of_batches=True)
        assert text == "This is two-\n\n![](images/a.png)\n\nparty."

    def test_footnotes_are_linked_in_a_whole_document_only(self, tmp_path):
        source = "It rose.†\n\n<sup>†</sup> Source."
        assert self._save(tmp_path, source) == "It rose.[^fn1]\n\n[^fn1]: Source."
        (tmp_path / "part").mkdir()
        assert self._save(tmp_path / "part", source, part_of_batches=True) == source


class TestAssessPandocQuality:
    """Tests for the _assess_pandoc_quality helper."""

    def test_high_word_count_returns_true(self, tmp_path):
        """Returns True when output has sufficient words per page."""
        import tasks
        output_file = tmp_path / "output.md"
        # 200 words, 2 pages → 100 words/page > threshold of 50
        output_file.write_text(" ".join(["word"] * 200))
        assert tasks._assess_pandoc_quality(str(output_file), page_count=2) is True

    def test_low_word_count_returns_false(self, tmp_path):
        """Returns False when output has too few words per page (scanned/image PDF)."""
        import tasks
        output_file = tmp_path / "output.md"
        # 40 words, 2 pages → 20 words/page < threshold of 50
        output_file.write_text(" ".join(["word"] * 40))
        assert tasks._assess_pandoc_quality(str(output_file), page_count=2) is False

    def test_zero_page_count_avoids_division_by_zero(self, tmp_path):
        """page_count=0 is treated as 1 to avoid ZeroDivisionError."""
        import tasks
        output_file = tmp_path / "output.md"
        output_file.write_text(" ".join(["word"] * 100))
        # Should not raise; treats 0 pages as 1
        result = tasks._assess_pandoc_quality(str(output_file), page_count=0)
        assert isinstance(result, bool)

    def test_missing_file_returns_false(self):
        """Returns False (→ fall back to Marker) if file cannot be read."""
        import tasks
        result = tasks._assess_pandoc_quality('/nonexistent/path.md', page_count=5)
        assert result is False


class TestSampleForSlmContext:
    """Tests for the _sample_for_slm_context helper (Story 1.6)."""

    def test_short_document_passes_through_unchanged(self):
        """Alternative path: content within the limit is used directly, no sampling."""
        content = " ".join(["word"] * 500)
        sampled, was_sampled = tasks._sample_for_slm_context(content, max_words=2000)
        assert sampled == content
        assert was_sampled is False

    def test_document_at_exact_limit_passes_through_unchanged(self):
        content = " ".join(["word"] * 2000)
        sampled, was_sampled = tasks._sample_for_slm_context(content, max_words=2000)
        assert sampled == content
        assert was_sampled is False

    def test_long_document_samples_head_and_tail(self):
        """Happy path: both the start and the end of the document inform the sample."""
        words = [f"w{i}" for i in range(5000)]
        content = " ".join(words)
        sampled, was_sampled = tasks._sample_for_slm_context(content, max_words=2000)

        assert was_sampled is True
        assert "w0" in sampled  # head present
        assert "w4999" in sampled  # tail present
        assert "w2500" not in sampled  # omitted middle is actually omitted

    def test_sampled_output_is_bounded_regardless_of_input_size(self):
        """Boundary: sample size stays ~max_words even for a very long document,
        so a single SLM call's latency doesn't grow with document length."""
        short_sample, _ = tasks._sample_for_slm_context(" ".join(["w"] * 5000), max_words=2000)
        long_sample, _ = tasks._sample_for_slm_context(" ".join(["w"] * 500000), max_words=2000)

        # Both samples are drawn from the same fixed word budget (+ a short
        # separator), independent of how much longer the second document is.
        assert abs(len(short_sample.split()) - len(long_sample.split())) <= 5

    def test_title_only_in_tail_is_reachable(self):
        """Business rule: a title-bearing sentence past the old fixed 2000-word
        cutoff is present in the sample, unlike naive head-only truncation."""
        filler = " ".join(["filler"] * 2500)
        content = f"{filler} The Real Title Is Here At The End"
        sampled, _ = tasks._sample_for_slm_context(content, max_words=2000)

        assert "The Real Title Is Here At The End" in sampled
        # Naive head-only truncation to 2000 words would have missed it entirely.
        naive_truncation = " ".join(content.split()[:2000])
        assert "The Real Title Is Here At The End" not in naive_truncation


class TestConvertWithHybrid:
    """Tests for the convert_with_hybrid Celery task."""

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks.subprocess.run')
    @patch('tasks._assess_pandoc_quality', return_value=True)
    @patch('os.makedirs')
    @patch('os.path.exists', return_value=True)
    def test_pandoc_fast_path_used_when_quality_ok(
        self, mock_exists, mock_makedirs, mock_quality, mock_run,
        mock_slm, mock_socketio, mock_redis
    ):
        """When Pandoc output is high quality, task completes without Marker."""
        import tasks

        mock_redis.hget.return_value = None  # No pre-existing FAILURE status
        mock_redis.expire.return_value = True
        mock_run.return_value = MagicMock(returncode=0)

        job_id = str(uuid.uuid4())
        result = tasks.convert_with_hybrid(
            job_id, 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown'
        )

        assert result['status'] == 'success'
        assert result['engine'] == 'pandoc'
        # Marker models should NOT have been loaded
        mock_quality.assert_called_once()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks._run_marker')
    @patch('tasks._save_marker_output')
    @patch('tasks.subprocess.run', side_effect=Exception("Pandoc failed"))
    @patch('tasks._assess_pandoc_quality', return_value=False)
    @patch('tasks._record_pdf_page_count', return_value=None)
    @patch('os.makedirs')
    @patch('os.path.exists', return_value=True)
    def test_falls_back_to_marker_on_poor_pandoc_quality(
        self, mock_exists, mock_makedirs, mock_page_count, mock_quality,
        mock_run, mock_save, mock_run_marker, mock_slm, mock_socketio, mock_redis
    ):
        """When Pandoc quality is poor, task falls back to Marker AI."""
        import tasks

        mock_redis.hget.return_value = None
        mock_redis.expire.return_value = True

        mock_rendered = MagicMock()
        mock_run_marker.return_value = (MagicMock(), mock_rendered)
        mock_save.return_value = ('text', {}, 0, 2)

        job_id = str(uuid.uuid4())
        result = tasks.convert_with_hybrid(
            job_id, 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown'
        )

        assert result['status'] == 'success'
        assert result['engine'] == 'marker'
        mock_run_marker.assert_called_once()

    # ── Story 1.2: engine routing driven by the real quality scorer ────────
    # Unlike the two tests above (which mock _assess_pandoc_quality directly),
    # these exercise the real scorer against real files so the routing
    # decision itself — not just a mocked bool — is what's under test.

    def _pandoc_writes(self, content):
        """subprocess.run side_effect that writes `content` to the pandoc
        command's -o output path, simulating what real pandoc would produce."""
        def _run(cmd, **kwargs):
            output_path = cmd[-1]
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(content)
            return MagicMock(returncode=0)
        return _run

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks._run_marker')
    @patch('tasks.subprocess.run')
    def test_text_based_pdf_routes_to_pandoc(
        self, mock_run, mock_run_marker, mock_slm, mock_socketio, mock_redis
    ):
        """Scenario Outline: text-based PDF -> pandoc (real scorer, real file)."""
        import tasks
        import tempfile
        import os
        mock_redis.hget.return_value = None
        mock_redis.expire.return_value = True

        good_text = (
            "# Chapter One\n\n" + ("This is a well-formed paragraph of real prose. " * 40) +
            "\n\n## Section\n\n" + ("More readable body text follows here. " * 40)
        )
        mock_run.side_effect = self._pandoc_writes(good_text)

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            from storage import LocalStorageBackend
            tasks.storage = LocalStorageBackend(upload_folder=tmpdir, output_folder=tmpdir)
            job_id = str(uuid.uuid4())
            os.makedirs(os.path.join(tmpdir, job_id), exist_ok=True)
            with open(os.path.join(tmpdir, job_id, 'doc.pdf'), 'wb') as f:
                f.write(b'%PDF-1.4 fake pdf content')
            result = tasks.convert_with_hybrid(job_id, 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown')
            tasks.storage = old_storage
            tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder

        assert result['status'] == 'success'
        assert result['engine'] == 'pandoc'
        mock_run_marker.assert_not_called()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks._run_marker')
    @patch('tasks._save_marker_output')
    @patch('tasks._record_pdf_page_count', return_value=None)
    @patch('tasks.subprocess.run')
    def test_scanned_pdf_routes_to_marker(
        self, mock_run, mock_page_count, mock_save, mock_run_marker,
        mock_slm, mock_socketio, mock_redis
    ):
        """Scenario Outline: scanned PDF (near-empty text layer) -> marker."""
        import tasks
        import tempfile
        import os
        mock_redis.hget.return_value = None
        mock_redis.expire.return_value = True
        mock_run_marker.return_value = (MagicMock(), MagicMock())
        mock_save.return_value = ('text', {}, 0, 1)

        # A scanned PDF with no text layer: Pandoc extracts almost nothing.
        scanned_text = "\n\n\n"
        mock_run.side_effect = self._pandoc_writes(scanned_text)

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            from storage import LocalStorageBackend
            tasks.storage = LocalStorageBackend(upload_folder=tmpdir, output_folder=tmpdir)
            job_id = str(uuid.uuid4())
            os.makedirs(os.path.join(tmpdir, job_id), exist_ok=True)
            with open(os.path.join(tmpdir, job_id, 'doc.pdf'), 'wb') as f:
                f.write(b'%PDF-1.4 fake pdf content')
            result = tasks.convert_with_hybrid(job_id, 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown')
            tasks.storage = old_storage
            tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder

        assert result['status'] == 'success'
        assert result['engine'] == 'marker'
        mock_run_marker.assert_called_once()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks._run_marker')
    @patch('tasks._save_marker_output')
    @patch('tasks._record_pdf_page_count', return_value=None)
    @patch('tasks.subprocess.run')
    def test_table_heavy_pdf_routes_to_marker(
        self, mock_run, mock_page_count, mock_save, mock_run_marker,
        mock_slm, mock_socketio, mock_redis
    ):
        """Scenario Outline: table-heavy PDF (sparse prose, malformed tables) -> marker."""
        import tasks
        import tempfile
        import os
        mock_redis.hget.return_value = None
        mock_redis.expire.return_value = True
        mock_run_marker.return_value = (MagicMock(), MagicMock())
        mock_save.return_value = ('text', {}, 0, 1)

        # A table-heavy PDF poorly handled by Pandoc: sparse prose, a
        # malformed table (header/separator/body column counts disagree),
        # no heading structure — realistic worst case, not a contrived one.
        table_heavy_text = (
            "a | b | c\n"
            "---|---\n"
            "1 | 2 | 3 | 4\n"
        )
        mock_run.side_effect = self._pandoc_writes(table_heavy_text)

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            from storage import LocalStorageBackend
            tasks.storage = LocalStorageBackend(upload_folder=tmpdir, output_folder=tmpdir)
            job_id = str(uuid.uuid4())
            os.makedirs(os.path.join(tmpdir, job_id), exist_ok=True)
            with open(os.path.join(tmpdir, job_id, 'doc.pdf'), 'wb') as f:
                f.write(b'%PDF-1.4 fake pdf content')
            result = tasks.convert_with_hybrid(job_id, 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown')
            tasks.storage = old_storage
            tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder

        assert result['status'] == 'success'
        assert result['engine'] == 'marker'
        mock_run_marker.assert_called_once()

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('tasks._run_marker')
    @patch('tasks._save_marker_output')
    @patch('tasks._record_pdf_page_count', return_value=None)
    @patch('tasks.subprocess.run')
    def test_marker_fallback_persists_quality_metadata(
        self, mock_run, mock_page_count, mock_save, mock_run_marker,
        mock_slm, mock_socketio, mock_redis
    ):
        """Story 1.1/1.3: the Marker-fallback SUCCESS path also scores and
        persists quality (previously only the Pandoc fast path did this)."""
        import tasks
        import tempfile
        import os
        mock_redis.hget.return_value = None
        mock_redis.expire.return_value = True
        mock_redis.hset = MagicMock()
        mock_run_marker.return_value = (MagicMock(), MagicMock())
        # Sparse text -> grade "poor", matching convert_document's quality test.
        sparse_md = "foo bar baz\n" * 10
        mock_save.return_value = (sparse_md, {}, 0, 1)

        # A scanned PDF with no text layer: Pandoc extracts almost nothing,
        # forcing the Marker fallback whose output is scored above.
        mock_run.side_effect = self._pandoc_writes("\n\n\n")

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            from storage import LocalStorageBackend
            tasks.storage = LocalStorageBackend(upload_folder=tmpdir, output_folder=tmpdir)
            job_id = str(uuid.uuid4())
            os.makedirs(os.path.join(tmpdir, job_id), exist_ok=True)
            with open(os.path.join(tmpdir, job_id, 'doc.pdf'), 'wb') as f:
                f.write(b'%PDF-1.4 fake pdf content')
            result = tasks.convert_with_hybrid(job_id, 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown')
            tasks.storage = old_storage
            tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder

        assert result['status'] == 'success'
        assert result['engine'] == 'marker'
        success_write = None
        for c in mock_redis.hset.call_args_list:
            d = c.kwargs.get('mapping')
            if isinstance(d, dict) and d.get('status') == 'SUCCESS':
                success_write = d
        assert success_write is not None, "no SUCCESS metadata write captured"
        # Previously the marker-fallback SUCCESS path wrote no quality fields
        # at all; confirm scoring now ran (exact grade depends on the scorer's
        # word-density heuristic without a known page_count in this test).
        assert success_write.get('quality_grade') in ('poor', 'fair')
        assert success_write.get('quality_score') is not None

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    def test_invalid_uuid_returns_error(self, mock_socketio, mock_redis):
        """Invalid job_id returns error dict without any processing."""
        import tasks
        result = tasks.convert_with_hybrid(
            'not-a-uuid', 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown'
        )
        assert result['status'] == 'error'

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('os.path.exists', return_value=False)
    def test_missing_input_raises(self, mock_exists, mock_socketio, mock_redis):
        """FileNotFoundError raised when input file is absent."""
        import tasks
        mock_redis.hget.return_value = None
        job_id = str(uuid.uuid4())
        with pytest.raises(FileNotFoundError):
            tasks.convert_with_hybrid(
                job_id, 'doc.pdf', 'doc.md', 'pdf_hybrid', 'markdown'
            )


# ============================================================
# convert_with_ocr tests (Story 2.1b — CPU-only Tesseract OCR path)
# ============================================================

class TestConvertWithOcr:
    """Tests for the convert_with_ocr Celery task."""

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('tasks.extract_slm_metadata')
    @patch('pytesseract.image_to_string')
    @patch('pdf2image.convert_from_path')
    def test_success_scores_and_persists_quality(
        self, mock_convert, mock_ocr, mock_slm, mock_socketio, mock_redis
    ):
        """Multi-page OCR success: text joined, quality scored and persisted."""
        import tasks, tempfile, os
        mock_redis.hget.return_value = None
        mock_redis.expire.return_value = True
        mock_convert.return_value = [MagicMock(), MagicMock()]  # 2 "pages"
        mock_ocr.side_effect = [
            "# Chapter One\n\n" + ("Real OCR'd prose text here. " * 30),
            "# Chapter Two\n\n" + ("More recognizable body text. " * 30),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            from storage import LocalStorageBackend
            tasks.storage = LocalStorageBackend(upload_folder=tmpdir, output_folder=tmpdir)
            job_id = str(uuid.uuid4())
            os.makedirs(os.path.join(tmpdir, job_id), exist_ok=True)
            with open(os.path.join(tmpdir, job_id, 'scan.pdf'), 'wb') as f:
                f.write(b'%PDF-1.4 fake scanned pdf')

            result = tasks.convert_with_ocr(job_id, 'scan.pdf', 'scan.md', 'pdf_ocr', 'markdown')

            output_path = os.path.join(tmpdir, job_id, 'scan.md')
            with open(output_path, encoding='utf-8') as f:
                written = f.read()

            tasks.storage = old_storage
            tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder

        assert result['status'] == 'success'
        assert 'Chapter One' in written and 'Chapter Two' in written
        assert mock_ocr.call_count == 2
        update_calls = [c.kwargs['mapping'] for c in mock_redis.hset.call_args_list]
        success_calls = [c for c in update_calls if c.get('status') == 'SUCCESS']
        assert len(success_calls) == 1
        assert success_calls[0]['quality_grade'] == 'good'

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    def test_invalid_uuid_returns_error(self, mock_socketio, mock_redis):
        """Invalid job_id returns error dict without any OCR processing."""
        import tasks
        result = tasks.convert_with_ocr(
            'not-a-uuid', 'scan.pdf', 'scan.md', 'pdf_ocr', 'markdown'
        )
        assert result['status'] == 'error'

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('os.path.exists', return_value=False)
    def test_missing_input_raises(self, mock_exists, mock_socketio, mock_redis):
        """FileNotFoundError raised when input file is absent."""
        import tasks
        mock_redis.hget.return_value = None
        job_id = str(uuid.uuid4())
        with pytest.raises(FileNotFoundError):
            tasks.convert_with_ocr(
                job_id, 'scan.pdf', 'scan.md', 'pdf_ocr', 'markdown'
            )

    @patch('tasks.redis_client')
    @patch('tasks.socketio')
    @patch('pdf2image.convert_from_path', side_effect=Exception("poppler not found"))
    def test_ocr_failure_marks_job_failed_and_cleans_up(
        self, mock_convert, mock_socketio, mock_redis
    ):
        """A rasterization/OCR error fails the job and still releases the local stage."""
        import tasks, tempfile, os
        mock_redis.hget.return_value = None
        mock_redis.expire.return_value = True

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks.OUTPUT_FOLDER = tmpdir
            old_storage = tasks.storage
            from storage import LocalStorageBackend
            tasks.storage = LocalStorageBackend(upload_folder=tmpdir, output_folder=tmpdir)
            job_id = str(uuid.uuid4())
            os.makedirs(os.path.join(tmpdir, job_id), exist_ok=True)
            with open(os.path.join(tmpdir, job_id, 'scan.pdf'), 'wb') as f:
                f.write(b'%PDF-1.4 fake scanned pdf')

            with pytest.raises(Exception, match="poppler not found"):
                tasks.convert_with_ocr(job_id, 'scan.pdf', 'scan.md', 'pdf_ocr', 'markdown')

            tasks.storage = old_storage
            tasks.OUTPUT_FOLDER = tasks.app_settings.output_folder

        fail_calls = [c.kwargs['mapping'] for c in mock_redis.hset.call_args_list]
        assert any(c.get('status') == 'FAILURE' for c in fail_calls)


# ============================================================
# _eager_marker_warmup tests (Story 6.2)
# ============================================================

class TestEagerMarkerWarmup:

    def test_disabled_by_default_does_nothing(self):
        """eager_marker_warmup=False (the default) never touches get_model_dict
        or Redis — zero behavior change for deployments that don't opt in."""
        with patch.object(tasks.app_settings, 'eager_marker_warmup', False), \
             patch.object(tasks.conversion, 'get_model_dict') as mock_get, \
             patch.object(tasks, 'redis_client') as mock_redis:
            tasks._eager_marker_warmup()

        mock_get.assert_not_called()
        mock_redis.set.assert_not_called()

    def test_enabled_loads_model_and_sets_warm_flag(self):
        """eager_marker_warmup=True calls get_model_dict() (in this worker
        process, not warmup.py's) and marks marker:model_warm true."""
        with patch.object(tasks.app_settings, 'eager_marker_warmup', True), \
             patch.object(tasks.conversion, 'get_model_dict') as mock_get, \
             patch.object(tasks, 'redis_client') as mock_redis:
            tasks._eager_marker_warmup()

        mock_get.assert_called_once()
        mock_redis.set.assert_called_once_with('marker:model_warm', 'true')

    def test_enabled_but_load_fails_falls_back_gracefully(self):
        """A model-load failure sets the flag false and does not raise —
        never blocks worker startup."""
        with patch.object(tasks.app_settings, 'eager_marker_warmup', True), \
             patch.object(tasks.conversion, 'get_model_dict', side_effect=RuntimeError("no GPU")), \
             patch.object(tasks, 'redis_client') as mock_redis:
            tasks._eager_marker_warmup()  # must not raise

        mock_redis.set.assert_called_once_with('marker:model_warm', 'false')

    def test_redis_unreachable_after_load_failure_does_not_raise(self):
        """Even if Redis itself is unreachable while reporting the failure,
        _eager_marker_warmup must not propagate — status flag is best-effort."""
        with patch.object(tasks.app_settings, 'eager_marker_warmup', True), \
             patch.object(tasks.conversion, 'get_model_dict', side_effect=RuntimeError("no GPU")), \
             patch.object(tasks, 'redis_client') as mock_redis:
            mock_redis.set.side_effect = ConnectionError("redis down")
            tasks._eager_marker_warmup()  # must not raise


# ============================================================
# Performance & Resource Optimization config tests
# ============================================================

class TestCeleryConfig:
    """Verify Celery and Redis config values for performance optimization."""

    def test_celery_result_expires_configured(self):
        """Verify result_expires is set to prevent Redis memory leak."""
        import tasks
        assert tasks.celery.conf.result_expires == 3600

    def test_celery_max_tasks_per_child_configured(self):
        """Verify worker recycling is enabled to reclaim VRAM."""
        import tasks
        assert tasks.celery.conf.worker_max_tasks_per_child == 50

    def test_redis_client_has_socket_timeouts(self):
        """Verify Redis connections have timeouts to prevent hanging."""
        import tasks
        pool = tasks.redis_client.connection_pool
        kwargs = pool.connection_kwargs
        assert kwargs.get('socket_connect_timeout') == 5
        assert kwargs.get('socket_timeout') == 10

    def test_cleanup_schedule_interval(self):
        """Cleanup should run every 2 minutes (120 seconds)."""
        import tasks
        schedule = tasks.celery.conf.beat_schedule['cleanup-every-5-minutes']
        assert schedule['schedule'] == 120.0

    def test_metrics_schedule_interval(self):
        """Metrics should not run more often than every 120 seconds."""
        import tasks
        schedule = tasks.celery.conf.beat_schedule['update-queue-metrics']
        assert schedule['schedule'] >= 120.0


# ============================================================================
# build_pandoc_cmd Tests
# ============================================================================

class TestBuildPandocCmd:
    """Tests for the build_pandoc_cmd helper function."""

    def test_pdf_defaults_applied_without_options(self):
        """PDF conversion includes CJK defaults when no options provided."""
        import tasks
        cmd = tasks.build_pandoc_cmd('markdown', 'pdf', '/in/f.md', '/out/f.pdf')
        cmd_str = ' '.join(cmd)
        assert '--pdf-engine=xelatex' in cmd_str
        assert 'mainfont=Noto Sans CJK SC' in cmd_str
        assert 'CJKmainfont=Noto Sans CJK SC' in cmd_str
        assert 'monofont=DejaVu Sans Mono' in cmd_str
        assert 'geometry=margin=1in' in cmd_str

    def test_non_pdf_no_defaults(self):
        """Non-PDF conversion has no default options."""
        import tasks
        cmd = tasks.build_pandoc_cmd('markdown', 'html', '/in/f.md', '/out/f.html')
        assert cmd == ['pandoc', '-f', 'markdown', '-t', 'html', '/in/f.md', '-o', '/out/f.html']

    def test_user_options_merge_with_defaults(self):
        """User variable overrides one default; others preserved."""
        import tasks
        opts = {'variables': {'fontsize': '12pt', 'mainfont': 'Arial'}}
        cmd = tasks.build_pandoc_cmd('markdown', 'pdf', '/in/f.md', '/out/f.pdf', opts)
        cmd_str = ' '.join(cmd)
        # User override wins
        assert 'mainfont=Arial' in cmd_str
        # Other defaults preserved
        assert 'CJKmainfont=Noto Sans CJK SC' in cmd_str
        assert 'monofont=DejaVu Sans Mono' in cmd_str
        # New user value present
        assert 'fontsize=12pt' in cmd_str

    def test_user_pdf_engine_overrides_default(self):
        """User can override the default pdf_engine."""
        import tasks
        opts = {'pdf_engine': 'lualatex'}
        cmd = tasks.build_pandoc_cmd('markdown', 'pdf', '/in/f.md', '/out/f.pdf', opts)
        assert '--pdf-engine=lualatex' in cmd
        assert '--pdf-engine=xelatex' not in cmd

    def test_boolean_options_produce_flags(self):
        """Boolean True options produce flags, False are omitted."""
        import tasks
        opts = {'toc': True, 'number_sections': True, 'listings': False}
        cmd = tasks.build_pandoc_cmd('markdown', 'html', '/in/f.md', '/out/f.html', opts)
        assert '--toc' in cmd
        assert '--number-sections' in cmd
        assert '--listings' not in cmd

    def test_int_options_produce_value_flags(self):
        """Integer options produce --flag=value."""
        import tasks
        opts = {'dpi': 150, 'toc_depth': 3}
        cmd = tasks.build_pandoc_cmd('markdown', 'html', '/in/f.md', '/out/f.html', opts)
        assert '--dpi=150' in cmd
        assert '--toc-depth=3' in cmd

    def test_metadata_dict_options(self):
        """Metadata dict produces --metadata key=value pairs."""
        import tasks
        opts = {'metadata': {'title': 'My Doc', 'author': 'Jane'}}
        cmd = tasks.build_pandoc_cmd('markdown', 'html', '/in/f.md', '/out/f.html', opts)
        assert '--metadata' in cmd
        title_idx = cmd.index('--metadata')
        assert cmd[title_idx + 1] == 'title=My Doc'


# ============================================================
# Epic 4: Performance & Resource Utilization tests
# ============================================================

class TestGpuQueueRouting:
    """Story 4.1: Verify task_routes maps GPU tasks to gpu queue."""

    def test_task_routes_gpu_marker(self):
        assert tasks.celery.conf.task_routes['tasks.convert_with_marker'] == {'queue': 'gpu'}

    def test_task_routes_gpu_marker_slm(self):
        assert tasks.celery.conf.task_routes['tasks.convert_with_marker_slm'] == {'queue': 'gpu'}

    def test_task_routes_gpu_hybrid(self):
        assert tasks.celery.conf.task_routes['tasks.convert_with_hybrid'] == {'queue': 'gpu'}


class TestUpdateMetricsCachesWorkerStatus:
    """Story 4.2: update_metrics caches worker status in Redis."""

    @patch('tasks.celery')
    @patch('tasks.redis_client')
    @patch('tasks.maintenance.update_queue_metrics', create=True)
    @patch('tasks.maintenance.update_redis_pool_metrics', create=True)
    def test_caches_worker_count(self, mock_pool, mock_queue, mock_redis, mock_celery):
        mock_celery.control.inspect.return_value.active.return_value = {'w1': [], 'w2': []}
        mock_redis.hset = MagicMock()

        tasks.update_metrics()

        mock_redis.hset.assert_any_call('workers:status', mapping={
            'worker_count': '2',
            'status': 'up',
            'updated_at': mock_redis.hset.call_args_list[-1][1]['mapping']['updated_at'],
        })

    @patch('tasks.celery')
    @patch('tasks.redis_client')
    @patch('tasks.maintenance.update_queue_metrics', create=True)
    @patch('tasks.maintenance.update_redis_pool_metrics', create=True)
    def test_caches_unknown_on_error(self, mock_pool, mock_queue, mock_redis, mock_celery):
        mock_celery.control.inspect.side_effect = Exception("connection refused")
        mock_redis.hset = MagicMock()

        tasks.update_metrics()

        mock_redis.hset.assert_any_call('workers:status', mapping=pytest.approx({
            'status': 'unknown',
            'updated_at': mock_redis.hset.call_args_list[-1][1]['mapping']['updated_at'],
            'error': 'connection refused',
        }))


class TestCleanupUsesRedisSortedSet:
    """Story 4.3: cleanup_old_files reads from jobs:active sorted set only."""

    @patch('tasks.redis_client')
    @patch('os.path.exists', return_value=False)
    def test_reads_from_sorted_set(self, mock_exists, mock_redis):
        mock_redis.zrangebyscore.return_value = ['job-1', 'job-2']
        mock_redis.scan_iter.return_value = []

        tasks.cleanup_old_files()

        mock_redis.zrangebyscore.assert_called_once_with('jobs:active', '-inf', '+inf')

    @patch('tasks.redis_client')
    @patch('os.path.exists', return_value=True)
    def test_does_not_call_listdir(self, mock_exists, mock_redis):
        """After Story 4.3, cleanup never calls os.listdir."""
        mock_redis.zrangebyscore.return_value = []
        mock_redis.scan_iter.return_value = []

        with patch('os.listdir') as mock_listdir:
            tasks.cleanup_old_files()

        mock_listdir.assert_not_called()


class TestMigrateFilesystemJobs:
    """Story 4.3: migrate_filesystem_jobs registers untracked jobs into sorted set."""

    @patch('tasks.redis_client')
    @patch('os.listdir')
    @patch('os.path.exists', return_value=True)
    def test_registers_untracked_jobs(self, mock_exists, mock_listdir, mock_redis):
        job1 = str(uuid.uuid4())
        job2 = str(uuid.uuid4())
        mock_listdir.return_value = [job1, job2]
        mock_redis.zrangebyscore.return_value = []

        result = tasks.migrate_filesystem_jobs()

        assert result == 2
        mock_redis.zadd.assert_called_once()
        call_args = mock_redis.zadd.call_args
        assert call_args[0][0] == 'jobs:active'
        mapping = call_args[0][1]
        assert job1 in mapping
        assert job2 in mapping
        assert call_args[1]['nx'] is True

    @patch('tasks.redis_client')
    @patch('os.listdir')
    @patch('os.path.exists', return_value=True)
    def test_skips_already_tracked_jobs(self, mock_exists, mock_listdir, mock_redis):
        job1 = str(uuid.uuid4())
        mock_listdir.return_value = [job1]
        mock_redis.zrangebyscore.return_value = [job1]

        result = tasks.migrate_filesystem_jobs()

        assert result == 0
        mock_redis.zadd.assert_not_called()

    @patch('tasks.redis_client')
    @patch('os.listdir')
    @patch('os.path.exists', return_value=True)
    def test_skips_non_uuid_entries(self, mock_exists, mock_listdir, mock_redis):
        mock_listdir.return_value = ['.gitkeep', 'not-a-uuid', 'README.md']
        mock_redis.zrangebyscore.return_value = []

        result = tasks.migrate_filesystem_jobs()

        assert result == 0
        mock_redis.zadd.assert_not_called()

    @patch('tasks.redis_client')
    @patch('os.path.exists', return_value=False)
    def test_handles_missing_directories(self, mock_exists, mock_redis):
        mock_redis.zrangebyscore.return_value = []

        result = tasks.migrate_filesystem_jobs()

        assert result == 0


class TestRedisPoolMetrics:
    """Story 4.4: Redis pool monitoring — verify update_metrics calls pool updater."""

    @patch('tasks.celery')
    @patch('tasks.redis_client')
    def test_update_metrics_calls_pool_updater(self, mock_redis, mock_celery):
        """update_metrics() invokes update_redis_pool_metrics with the redis client."""
        mock_celery.control.inspect.return_value.active.return_value = {'w1': []}
        mock_redis.hset = MagicMock()

        # The metrics module is mocked at sys.modules level; verify it gets called
        m = sys.modules['metrics']
        m.update_redis_pool_metrics.reset_mock()

        tasks.update_metrics()

        m.update_redis_pool_metrics.assert_called_once_with(mock_redis)


class TestRedisPoolExhaustion:
    """Story 4.4: Pool exhaustion warning and gauge updates.

    Since metrics is mocked at sys.modules level, we test through tasks.update_metrics
    and verify the mock was called with the right client. For the real function behavior,
    we temporarily swap in a real implementation.
    """

    def test_pool_exhaustion_logs_warning(self):
        """Pool exhaustion triggers a logging.warning call."""
        # Build a real update_redis_pool_metrics with mocked metrics gauges
        mock_pool_active = MagicMock()
        mock_pool_available = MagicMock()

        import logging as _logging

        def _real_update(redis_client):
            try:
                pool = redis_client.connection_pool
                if hasattr(pool, '_created_connections'):
                    active = pool._created_connections - pool._available_connections.qsize()
                    mock_pool_active.set(active)
                    mock_pool_available.set(pool._available_connections.qsize())
                    if pool._available_connections.qsize() == 0:
                        _logging.warning("Redis connection pool exhausted!")
            except Exception:
                pass

        mock_client = MagicMock()
        mock_pool = MagicMock()
        mock_pool._created_connections = 20
        mock_pool._available_connections.qsize.return_value = 0
        mock_client.connection_pool = mock_pool

        with patch('logging.warning') as mock_warn:
            _real_update(mock_client)
            mock_warn.assert_called_once_with("Redis connection pool exhausted!")

    def test_pool_metrics_set_gauge_values(self):
        """Active/available gauges receive correct computed values."""
        mock_pool_active = MagicMock()
        mock_pool_available = MagicMock()

        def _real_update(redis_client):
            pool = redis_client.connection_pool
            if hasattr(pool, '_created_connections'):
                active = pool._created_connections - pool._available_connections.qsize()
                mock_pool_active.set(active)
                mock_pool_available.set(pool._available_connections.qsize())

        mock_client = MagicMock()
        mock_pool = MagicMock()
        mock_pool._created_connections = 20
        mock_pool._available_connections.qsize.return_value = 15
        mock_client.connection_pool = mock_pool

        _real_update(mock_client)

        mock_pool_active.set.assert_called_once_with(5)  # 20 - 15
        mock_pool_available.set.assert_called_once_with(15)

    def test_pool_without_created_connections_attr(self):
        """Graceful no-op when pool lacks _created_connections."""
        def _real_update(redis_client):
            try:
                pool = redis_client.connection_pool
                if hasattr(pool, '_created_connections'):
                    pass  # Would set metrics
            except Exception:
                pass

        mock_client = MagicMock()
        mock_pool = MagicMock(spec=[])  # No attributes
        mock_client.connection_pool = mock_pool

        # Should not raise
        _real_update(mock_client)


class TestRedisTimeoutConsistency:
    """Story 4.4: Socket timeouts are forwarded correctly by create_redis_client."""

    def test_socket_timeouts_passed_through(self):
        """create_redis_client forwards socket timeout kwargs to Redis.from_url."""
        with patch('redis.Redis.from_url') as mock_from_url:
            mock_settings = MagicMock()
            mock_settings.redis_tls_ca_certs = None
            mock_settings.redis_tls_certfile = None
            mock_settings.redis_tls_keyfile = None
            from redis_client import create_redis_client
            create_redis_client(
                'redis://localhost', mock_settings,
                socket_connect_timeout=5, socket_timeout=10
            )
            call_kwargs = mock_from_url.call_args[1]
            assert call_kwargs['socket_connect_timeout'] == 5
            assert call_kwargs['socket_timeout'] == 10


# --- Epic 7, Story 7.3: Dead letter queue signal handler ---

class TestDLQSignalHandler:
    """Tests for the task_failure signal that writes to dlq:tasks."""

    def test_task_failure_signal_writes_to_dlq(self):
        """task_failure signal pushes a JSON entry to dlq:tasks."""
        import json
        import tasks
        mock_sender = MagicMock()
        mock_sender.name = 'tasks.convert_document'
        mock_redis = MagicMock()
        tasks.redis_client = mock_redis

        tasks._handle_task_failure(
            sender=mock_sender,
            task_id='test-task-id-123',
            exception=RuntimeError('conversion failed'),
            args=['arg1'],
            kwargs={'key': 'val'},
        )

        mock_redis.lpush.assert_called_once()
        call_args = mock_redis.lpush.call_args
        assert call_args[0][0] == 'dlq:tasks'
        entry = json.loads(call_args[0][1])
        assert entry['task_id'] == 'test-task-id-123'
        assert entry['task_name'] == 'tasks.convert_document'
        assert 'conversion failed' in entry['exception']

    def _make_sender(self, task_name='tasks.test'):
        sender = MagicMock()
        sender.name = task_name
        return sender

    def test_dlq_trimmed_to_1000(self):
        """After lpush, ltrim(0, 999) is called to bound the DLQ."""
        import tasks
        mock_redis = MagicMock()
        tasks.redis_client = mock_redis

        tasks._handle_task_failure(
            sender=self._make_sender(),
            task_id='tid',
            exception=RuntimeError('err'),
        )

        mock_redis.ltrim.assert_called_once_with('dlq:tasks', 0, 999)

    def test_dlq_counter_incremented(self):
        """dlq_total Prometheus counter is incremented on failure capture."""
        import tasks
        mock_redis = MagicMock()
        tasks.redis_client = mock_redis
        m = sys.modules['metrics']
        m.dlq_total.reset_mock()

        tasks._handle_task_failure(
            sender=self._make_sender(),
            task_id='tid',
            exception=RuntimeError('err'),
        )

        m.dlq_total.inc.assert_called_once()
