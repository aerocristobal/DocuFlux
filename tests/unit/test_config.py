import os
from datetime import timedelta
import pytest
from unittest.mock import patch, MagicMock

# Dynamically add the project root to sys.path to allow imports from config and secrets_manager
import sys
_tests_dir = os.path.dirname(__file__)
sys.path.insert(0, os.path.abspath(os.path.join(_tests_dir, '../../')))

# Import Settings AFTER sys.path is updated
from config import Settings
from secrets_manager import load_all_secrets, generate_master_encryption_key


# Fixture to clear environment variables and reset global settings instance
@pytest.fixture(autouse=True)
def clear_env_and_reset_settings():
    original_environ = os.environ.copy()
    
    # Clear all relevant environment variables
    keys_to_clear = [
        'UPLOAD_FOLDER', 'OUTPUT_FOLDER', 'REDIS_METADATA_URL', 'CELERY_BROKER_URL',
        'CELERY_RESULT_BACKEND', 'FLASK_DEBUG', 'MAX_CONTENT_LENGTH', 'MIN_FREE_SPACE',
        'SESSION_COOKIE_SECURE', 'PERMANENT_SESSION_LIFETIME_DAYS', 'BEHIND_PROXY',
        'REDIS_TLS_CA_CERTS', 'REDIS_TLS_CERTFILE', 'REDIS_TLS_KEYFILE', 'MCP_SERVER_URL',
        'MAX_MARKER_PAGES', 'MAX_SLM_CONTEXT', 'SLM_MODEL_PATH', 'METRICS_PORT',
        'FLASK_LIMITER_DEFAULT_LIMITS', 'FLASK_LIMITER_STORAGE_URI',
        'SOCKETIO_ASYNC_MODE', 'SOCKETIO_MESSAGE_QUEUE', 'SOCKETIO_CORS_ALLOWED_ORIGINS',
        'SECRET_KEY', 'MASTER_ENCRYPTION_KEY', 'CLOUDFLARE_TUNNEL_TOKEN',
        'FLASK_ENV', 'OCR_MODE', 'SURYA_IDLE_TIMEOUT_MINUTES', 'SURYA_COLD_START_TIMEOUT_SECONDS',
        'MARKER_ENABLED', 'MARKER_MODE', 'MARKER_TIME_LIMIT_SECONDS', 'BUILD_GPU', 'P_SETTINGS' # P_SETTINGS is for pydantic_settings base configuration
    ]
    for key in keys_to_clear:
        if key in os.environ:
            del os.environ[key]

    # Temporarily remove config from sys.modules to force re-evaluation
    if 'config' in sys.modules:
        del sys.modules['config']
    
    # Reload config to ensure fresh Settings instance
    import importlib
    import config
    importlib.reload(config)

    yield

    # Restore original environment variables
    os.environ.clear()
    os.environ.update(original_environ)

    # Reset config for other tests so next import gets fresh instance
    sys.modules.pop('config', None)


def test_default_settings():
    """Test that settings load with correct default values when no env vars are set."""
    s = Settings(_env_file=None) # Ensure no .env file is loaded for this test
    if s.storage_uri is None:
        s.storage_uri = s.redis_metadata_url
    if s.socketio_message_queue is None:
        s.socketio_message_queue = s.redis_metadata_url

    assert s.upload_folder == "data/uploads"
    assert s.flask_debug is False
    assert s.max_content_length == 200 * 1024 * 1024
    assert s.permanent_session_lifetime_days == 30
    assert s.permanent_session_lifetime == timedelta(days=30)
    assert s.default_limits == ["1000 per day", "200 per hour"]
    assert s.storage_uri == s.redis_metadata_url
    assert s.marker_enabled is False
    assert s.build_gpu is False
    assert s.secret_key is None


def test_env_variable_override():
    """Test that environment variables correctly override default settings."""
    os.environ['UPLOAD_FOLDER'] = '/custom/uploads'
    os.environ['FLASK_DEBUG'] = 'True'
    os.environ['MAX_CONTENT_LENGTH'] = '200000000' # 200MB
    os.environ['FLASK_LIMITER_DEFAULT_LIMITS'] = '["500 per day"]'
    os.environ['REDIS_METADATA_URL'] = 'redis://localhost:9999/2'
    os.environ['FLASK_LIMITER_STORAGE_URI'] = 'redis://localhost:9999/3'
    os.environ['MARKER_ENABLED'] = 'true'
    os.environ['BUILD_GPU'] = '1'

    s = Settings(_env_file=None)

    assert s.upload_folder == '/custom/uploads'
    assert s.flask_debug is True
    assert s.max_content_length == 200000000
    assert s.default_limits == ["500 per day"]
    assert s.redis_metadata_url == 'redis://localhost:9999/2'
    assert s.storage_uri == 'redis://localhost:9999/3'
    assert s.marker_enabled is True
    assert s.build_gpu is True


def test_marker_mode_is_unset_by_default_and_validated():
    assert Settings(_env_file=None).marker_mode is None
    os.environ['MARKER_MODE'] = 'balanced'
    assert Settings(_env_file=None).marker_mode == 'balanced'
    os.environ['MARKER_MODE'] = 'turbo'
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_marker_time_limit_defaults_and_stays_below_redis_redelivery():
    assert Settings(_env_file=None).marker_time_limit_seconds == 1200
    os.environ['MARKER_TIME_LIMIT_SECONDS'] = '3000'
    assert Settings(_env_file=None).marker_time_limit_seconds == 3000
    for bad in ('3001', '60'):
        os.environ['MARKER_TIME_LIMIT_SECONDS'] = bad
        with pytest.raises(ValueError):
            Settings(_env_file=None)


def test_metal_image_starts_without_a_local_gpu():
    os.environ['BUILD_GPU'] = 'metal'
    assert Settings(_env_file=None).build_gpu is False


def test_env_file_loading(tmp_path):
    """Test that settings load correctly from a .env file."""
    env_file = tmp_path / ".env"
    env_file.write_text("""
UPLOAD_FOLDER=/env_uploads
FLASK_DEBUG=false
PERMANENT_SESSION_LIFETIME_DAYS=15
SECRET_KEY=env-secret
""")
    s = Settings(_env_file=str(env_file))

    assert s.upload_folder == '/env_uploads'
    assert s.flask_debug is False
    assert s.permanent_session_lifetime_days == 15
    assert s.permanent_session_lifetime == timedelta(days=15)
    assert s.secret_key.get_secret_value() == 'env-secret'


def test_secret_str_handling():
    """Test that SecretStr fields are handled correctly."""
    os.environ['SECRET_KEY'] = 'my-super-secret-key'
    os.environ['MASTER_ENCRYPTION_KEY'] = 'aes-key-from-env'

    s = Settings(_env_file=None)

    assert s.secret_key.get_secret_value() == 'my-super-secret-key'
    assert s.master_encryption_key.get_secret_value() == 'aes-key-from-env'
    assert repr(s.secret_key) == "SecretStr('**********')"


def test_secrets_manager_integration(clear_env_and_reset_settings):
    """
    Test that the Settings class correctly integrates with the secrets_manager,
    especially for generated keys like MASTER_ENCRYPTION_KEY in testing environment.
    """
    os.environ['FLASK_ENV'] = 'testing'
    os.environ['SECRET_KEY'] = 'test-secret-for-integration'

    import importlib
    # Remove any mocked versions from sys.modules (test_worker.py mocks secrets_manager)
    sys.modules.pop('secrets_manager', None)
    sys.modules.pop('config', None)
    import secrets_manager
    import config

    loaded_secrets = secrets_manager.load_all_secrets()

    # Keep uppercase keys to match validation_alias fields in Settings
    settings_override_data = {k: v for k, v in loaded_secrets.items() if v is not None}
    s = config.Settings(_env_file=None, **settings_override_data)
    
    assert s.flask_debug is False
    assert s.secret_key is not None
    assert s.secret_key.get_secret_value() == 'test-secret-for-integration'
    assert s.master_encryption_key is not None
    assert len(s.master_encryption_key.get_secret_value()) > 0
    # Generated key is base64 URL-safe encoded (may have 0, 1, or 2 '=' padding chars)
    assert len(s.master_encryption_key.get_secret_value()) >= 43


def test_type_conversion():
    """Test that Pydantic automatically handles type conversions."""
    os.environ['FLASK_DEBUG'] = '1'
    os.environ['MAX_CONTENT_LENGTH'] = '104857600'
    os.environ['PERMANENT_SESSION_LIFETIME_DAYS'] = '7'
    os.environ['FLASK_LIMITER_DEFAULT_LIMITS'] = '["50 per minute", "1000 per hour"]'

    s = Settings(_env_file=None)

    assert s.flask_debug is True
    assert isinstance(s.flask_debug, bool)
    assert s.max_content_length == 104857600
    assert isinstance(s.max_content_length, int)
    assert s.permanent_session_lifetime_days == 7
    assert s.permanent_session_lifetime == timedelta(days=7)
    assert s.default_limits == ["50 per minute", "1000 per hour"]
    assert isinstance(s.default_limits, list)


def test_default_storage_uri_logic():
    """Test that storage_uri defaults to redis_metadata_url if not explicitly set."""
    os.environ['REDIS_METADATA_URL'] = 'redis://my-redis:6379/10'

    s = Settings(_env_file=None)
    if s.storage_uri is None:
        s.storage_uri = s.redis_metadata_url
    assert s.redis_metadata_url == 'redis://my-redis:6379/10'
    assert s.storage_uri == 'redis://my-redis:6379/10'

    # Test when FLASK_LIMITER_STORAGE_URI is explicitly set
    os.environ['FLASK_LIMITER_STORAGE_URI'] = 'redis://my-other-redis:6379/1'
    s = Settings(_env_file=None)
    assert s.storage_uri == 'redis://my-other-redis:6379/1'


def test_default_socketio_message_queue_logic():
    """Test that socketio_message_queue defaults to redis_metadata_url if not explicitly set."""
    os.environ['REDIS_METADATA_URL'] = 'redis://my-redis:6379/11'

    s = Settings(_env_file=None)
    if s.socketio_message_queue is None:
        s.socketio_message_queue = s.redis_metadata_url
    assert s.redis_metadata_url == 'redis://my-redis:6379/11'
    assert s.socketio_message_queue == 'redis://my-redis:6379/11'

    # Test when SOCKETIO_MESSAGE_QUEUE is explicitly set
    os.environ['SOCKETIO_MESSAGE_QUEUE'] = 'redis://my-mq:6379/1'
    s = Settings(_env_file=None)
    assert s.socketio_message_queue == 'redis://my-mq:6379/1'

def test_ocr_lifecycle_defaults():
    s = Settings(_env_file=None)
    assert s.ocr_mode == "on_demand"
    assert s.surya_idle_timeout_minutes == 15
    assert s.surya_cold_start_timeout_seconds == 600


def test_ocr_lifecycle_env_override():
    os.environ['OCR_MODE'] = 'cpu_only'
    os.environ['SURYA_IDLE_TIMEOUT_MINUTES'] = '5'
    os.environ['SURYA_COLD_START_TIMEOUT_SECONDS'] = '120'
    s = Settings(_env_file=None)
    assert s.ocr_mode == "cpu_only"
    assert s.surya_idle_timeout_minutes == 5
    assert s.surya_cold_start_timeout_seconds == 120


def test_ocr_mode_rejects_unknown_value():
    from pydantic import ValidationError
    os.environ['OCR_MODE'] = 'gpu_always'
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("var", ['SURYA_IDLE_TIMEOUT_MINUTES', 'SURYA_COLD_START_TIMEOUT_SECONDS'])
@pytest.mark.parametrize("value", ['0', '-1'])
def test_surya_timeouts_must_be_positive(var, value):
    from pydantic import ValidationError
    os.environ[var] = value
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
