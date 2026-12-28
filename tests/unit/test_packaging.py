"""Static contract tests over the build inputs (Dockerfiles, requirements files).

A fully-mocked test suite cannot observe a missing apt package or an absent `COPY` — the
code under test never runs in the image. These tests parse the build inputs instead, so
they fail in milliseconds on every PR without building anything.

Each test here corresponds to a defect that shipped to production while CI stayed green:

  * poppler-utils absent from the worker image, though pdf2image shells out to pdftoppm
  * build-variant requirements omitting pydantic-settings / boto3 / cryptography
  * shared/ importing web/, which the worker image never copies

Run standalone (no coverage plugin, no app imports):

    pytest tests/unit/test_packaging.py -q -o addopts=""
"""
import ast
import json
import pathlib
import os
import re
import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.packaging

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

# Python import name -> the distribution that provides it.
# A name missing from this table fails the test on purpose: that forces the table to be
# updated when a new dependency appears, instead of silently rotting into a snapshot.
IMPORT_TO_DIST = {
    'PIL': 'Pillow',
    'pdfplumber': 'pdfplumber',
    'boto3': 'boto3',
    'celery': 'celery',
    'cryptography': 'cryptography',
    'flask': 'flask',
    'flask_cors': 'flask-cors',
    'flask_compress': 'flask-compress',
    'flask_limiter': 'flask-limiter',
    'flask_socketio': 'flask-socketio',
    'flask_wtf': 'flask-wtf',
    'eventlet': 'eventlet',
    'gunicorn': 'gunicorn',
    'llama_cpp': 'llama-cpp-python',
    'magic': 'python-magic',
    'markupsafe': 'markupsafe',
    'marker': 'marker-pdf',
    'pdf2image': 'pdf2image',
    'pdftext': 'pdftext',
    'prometheus_client': 'prometheus-client',
    'prometheus_flask_exporter': 'prometheus-flask-exporter',
    'pydantic': 'pydantic',
    'pydantic_settings': 'pydantic-settings',
    'pypdfium2': 'pypdfium2',
    'pytesseract': 'pytesseract',
    'redis': 'redis',
    'requests': 'requests',
    'torch': 'torch',
    'werkzeug': 'werkzeug',
    'wtforms': 'flask-wtf',
}

# Distributions that arrive transitively, so declaring the parent is sufficient.
SATISFIED_BY = {
    'Pillow': {'marker-pdf'},
    'pdftext': {'marker-pdf'},
    'pypdfium2': {'marker-pdf'},
    'torch': {'marker-pdf'},
    'werkzeug': {'flask'},
    'markupsafe': {'flask'},
    'pydantic': {'pydantic-settings'},
    'wtforms': {'flask-wtf'},
}

# Marker and everything it drags in are deliberately absent from the CPU image
# (see the note in worker/requirements-false.txt). Excuse them only when the variant
# genuinely ships no Marker.
MARKER_STACK = {'marker-pdf', 'torch', 'pypdfium2', 'Pillow', 'pdfplumber', 'pdftext'}

# Python import name -> the apt package providing the binary it shells out to.
BINARY_PACKAGES = {
    'pdf2image': 'poppler-utils',   # provides pdftoppm / pdftocairo
    'pytesseract': 'tesseract-ocr',  # provides the tesseract binary
}

# The wheel index the CPU build takes llama-cpp-python from. Matched as a whole
# --extra-index-url argument rather than searched for as a substring: `'host' in cmd`
# would also match a URL that merely contains the host somewhere else, and reads to a
# scanner as URL sanitization (CodeQL py/incomplete-url-substring-sanitization).
LLAMA_CPP_CPU_INDEX = 'https://abetlen.github.io/llama-cpp-python/whl/cpu'


# ── parsing helpers ───────────────────────────────────────────────────────────


def _python_files(*relative_paths):
    """Every .py file under the given repo-relative paths, excluding caches."""
    out = []
    for rel in relative_paths:
        path = REPO_ROOT / rel
        if path.is_file():
            out.append(path)
        else:
            out.extend(p for p in path.rglob('*.py') if '__pycache__' not in p.parts)
    return out


def _first_party_names(*package_dirs):
    """Module names importable as first-party, computed from the tree rather than hardcoded.

    shared/ is copied flat into /app in both images, so `import storage` resolves to
    shared/storage.py — every stem under these directories is a first-party name.
    """
    names = {'config', 'tasks', 'web', 'worker', 'shared', 'tests'}
    for rel in package_dirs:
        for p in (REPO_ROOT / rel).rglob('*.py'):
            if '__pycache__' not in p.parts:
                names.add(p.stem)
    return names


def _top_level_imports(paths):
    """Top-level module name of every import in `paths`, including function-body imports.

    Uses ast.walk rather than iterating tree.body: pdf2image, pytesseract, marker and
    torch are all imported *inside* function bodies, which is exactly how they escaped
    notice in the first place.
    """
    found = {}
    for path in paths:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.setdefault(alias.name.split('.')[0], set()).add(path)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.setdefault(node.module.split('.')[0], set()).add(path)
    return found


def _third_party_imports(source_paths, first_party):
    """Third-party import names -> the files importing them."""
    return {
        name: files
        for name, files in _top_level_imports(source_paths).items()
        if name not in sys.stdlib_module_names and name not in first_party
    }


def _declared_distributions(requirements_path):
    """Normalised distribution names declared in a requirements file."""
    declared = set()
    for raw in requirements_path.read_text(encoding='utf-8').splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or line.startswith('-'):
            continue
        name = re.split(r'[<>=!~\[;]', line, maxsplit=1)[0].strip()
        if name:
            declared.add(name.lower().replace('_', '-'))
    return declared


def _apt_packages(dockerfile_path):
    """Every package named in an `apt-get install` block of a Dockerfile.

    Joins backslash continuations so multi-line install blocks parse, and tokenises so
    that `poppler-utils-extra` cannot satisfy a check for `poppler-utils`.
    """
    text = dockerfile_path.read_text(encoding='utf-8').replace('\\\n', ' ')
    packages = set()
    for line in text.splitlines():
        if 'apt-get install' not in line:
            continue
        tail = line.split('apt-get install', 1)[1]
        for token in re.split(r'[\s;&|]+', tail):
            if token and not token.startswith('-') and token != '$pkgs':
                packages.add(token)
    return packages


def _satisfied(dist, declared):
    normalised = dist.lower().replace('_', '-')
    if normalised in declared:
        return True
    return any(alt.lower().replace('_', '-') in declared for alt in SATISFIED_BY.get(dist, ()))


# ── Bug 1: system binaries backing Python packages ────────────────────────────


class TestSystemBinaries:
    """The worker image must install the binaries its Python dependencies shell out to."""

    def test_worker_dockerfile_installs_poppler_utils(self):
        """pdf2image shells out to pdftoppm; without poppler-utils engine=ocr dies at runtime."""
        packages = _apt_packages(REPO_ROOT / 'worker' / 'Dockerfile')
        assert 'poppler-utils' in packages, (
            "worker/Dockerfile does not install poppler-utils, but "
            "worker/tasks/conversion.py calls pdf2image.convert_from_path, which shells "
            "out to pdftoppm. The engine=ocr path fails in the container with "
            "PDFInfoNotInstalledError. CI installs poppler-utils separately, which masks this."
        )

    def test_every_shellout_dependency_has_an_apt_package(self):
        """Generalises the above: any binary-backed library needs its apt package."""
        first_party = _first_party_names('worker', 'shared')
        imported = _third_party_imports(_python_files('worker'), first_party)
        packages = _apt_packages(REPO_ROOT / 'worker' / 'Dockerfile')

        missing = {
            apt_pkg: sorted(str(p.relative_to(REPO_ROOT)) for p in imported[import_name])
            for import_name, apt_pkg in BINARY_PACKAGES.items()
            if import_name in imported and apt_pkg not in packages
        }
        assert not missing, (
            f"worker/Dockerfile is missing apt packages for binary-backed imports: {missing}"
        )


# ── Bug 2: requirements variants must cover real imports ──────────────────────


class TestRequirementsCoverImports:
    """Every distribution imported by the shipped code must be declared by the image."""

    @pytest.mark.parametrize('variant', ['worker/requirements-true.txt',
                                         'worker/requirements-false.txt',
                                         'worker/requirements-metal.txt'])
    def test_worker_variant_declares_every_import(self, variant):
        first_party = _first_party_names('worker', 'shared')
        imported = _third_party_imports(
            _python_files('worker', 'shared', 'config.py'), first_party
        )

        unmapped = sorted(set(imported) - set(IMPORT_TO_DIST))
        assert not unmapped, (
            f"Imports with no entry in IMPORT_TO_DIST: {unmapped}. "
            "Add them so this test keeps tracking reality."
        )

        declared = _declared_distributions(REPO_ROOT / variant)
        ships_marker = 'marker-pdf' in declared

        missing = {}
        for import_name, files in imported.items():
            dist = IMPORT_TO_DIST[import_name]
            if _satisfied(dist, declared):
                continue
            if dist in MARKER_STACK and not ships_marker:
                continue  # CPU image deliberately ships no Marker stack
            missing[dist] = sorted(str(p.relative_to(REPO_ROOT)) for p in files)[:3]

        assert not missing, (
            f"{variant} does not declare distributions the image's code imports: {missing}"
        )

    def test_web_requirements_declare_every_import(self):
        """Mirror check for the web image; passes today, guards the reverse regression."""
        first_party = _first_party_names('web', 'shared')
        imported = _third_party_imports(
            _python_files('web', 'shared', 'config.py'), first_party
        )
        unmapped = sorted(set(imported) - set(IMPORT_TO_DIST))
        assert not unmapped, f"Imports with no entry in IMPORT_TO_DIST: {unmapped}"

        declared = _declared_distributions(REPO_ROOT / 'web' / 'requirements.txt')
        missing = {
            IMPORT_TO_DIST[name]: sorted(str(p.relative_to(REPO_ROOT)) for p in files)[:3]
            for name, files in imported.items()
            if not _satisfied(IMPORT_TO_DIST[name], declared)
            and IMPORT_TO_DIST[name] not in MARKER_STACK
        }
        assert not missing, (
            f"web/requirements.txt does not declare: {missing}"
        )

    def test_extra_index_urls_are_scoped_to_a_single_package(self):
        """`--extra-index-url` is not per-requirement.

        pip applies it to every package in the file and takes the highest version across
        both indexes, so pointing it at a requirements file changes resolution for
        dependencies that have nothing to do with the package that needed the index —
        and lets any name published there shadow PyPI. The CPU build therefore installs
        llama-cpp-python on its own line and resolves the rest from PyPI alone.

        The GPU branch is exempt: marker-pdf[full] genuinely needs every torch wheel to
        come from the CUDA index.
        """
        text = (REPO_ROOT / 'worker' / 'Dockerfile').read_text(encoding='utf-8')
        # Join continuations, then split on `;` so each pip invocation is examined on
        # its own — a whole `RUN` block joins into one line and would hide the pairing.
        commands = text.replace('\\\n', ' ').replace('\n', ' ').split(';')

        offenders = []
        for cmd in commands:
            tokens = cmd.split()
            indexes = [
                tokens[i + 1] for i, token in enumerate(tokens[:-1])
                if token == '--extra-index-url'
            ]
            if LLAMA_CPP_CPU_INDEX in indexes and '-r' in tokens:
                offenders.append(' '.join(tokens))
        assert not offenders, (
            "the llama-cpp-python wheel index is applied to a whole requirements file, "
            f"which changes resolution for every package in it: {offenders}"
        )

    def test_dockerfile_requirements_files_exist(self):
        """Every requirements file a Dockerfile COPYs must exist on disk."""
        dockerfile = (REPO_ROOT / 'worker' / 'Dockerfile').read_text(encoding='utf-8')
        for build_gpu in ('true', 'false', 'metal'):
            expected = REPO_ROOT / 'worker' / f'requirements-{build_gpu}.txt'
            assert expected.is_file(), f"{expected} is COPYed by worker/Dockerfile but missing"
        assert 'requirements-${BUILD_GPU}.txt' in dockerfile


# ── Bug 4: shared/ must not import anything the worker image lacks ────────────


def test_shared_modules_do_not_import_web():
    """shared/ is copied into the worker image; web/ is not.

    `shared/job_metadata.py` imported `web.validation` inside fire_webhook(). In the
    worker container that raises ModuleNotFoundError, which the function's own
    `except Exception` swallows and logs as "Webhook delivery failed" — so every webhook
    silently failed in production. Tests never saw it because pytest.ini puts web/ on
    sys.path.

    The invariant is "the worker image contains everything shared/ imports", so a
    `COPY web/` in the Dockerfile would also satisfy this.
    """
    dockerfile = (REPO_ROOT / 'worker' / 'Dockerfile').read_text(encoding='utf-8')
    worker_image_has_web = re.search(r'^COPY\s+web/', dockerfile, re.MULTILINE) is not None

    offenders = {
        str(path.relative_to(REPO_ROOT))
        for name, paths in _top_level_imports(_python_files('shared')).items()
        if name == 'web'
        for path in paths
    }

    assert worker_image_has_web or not offenders, (
        f"These shared/ modules import the web package, which worker/Dockerfile never "
        f"COPYs into the image: {sorted(offenders)}. Move the shared code into shared/, "
        f"or make the worker image ship web/."
    )


# ── SURYA_INFERENCE_URL must address the OpenAI-compatible API root ───────────


def _surya_inference_urls():
    """Every SURYA_INFERENCE_URL value declared in a deployment manifest.

    Returns (source, url) pairs. Parsed with regexes rather than a YAML loader so the
    compose files' `${VAR:-default}` interpolation syntax stays untouched.
    """
    found = []

    for name in ('docker-compose.yml', 'docker-compose.gpu.yml', 'docker-compose.cpu.yml',
                 'docker-compose.tls.yml', 'docker-compose.mac.yml'):
        path = REPO_ROOT / name
        if not path.is_file():
            continue
        for match in re.finditer(r'^\s*-\s*SURYA_INFERENCE_URL=(\S+)\s*$',
                                 path.read_text(encoding='utf-8'), re.MULTILINE):
            found.append((name, match.group(1)))

    for path in sorted((REPO_ROOT / 'deploy' / 'k8s').glob('*.yaml')):
        for match in re.finditer(
            r'^\s*-\s*name:\s*SURYA_INFERENCE_URL\s*\n\s*value:\s*["\']?(\S+?)["\']?\s*$',
            path.read_text(encoding='utf-8'), re.MULTILINE,
        ):
            found.append((str(path.relative_to(REPO_ROOT)), match.group(1)))

    return found


def test_surya_inference_url_declared_somewhere():
    """Guards the parser above: a rename that stops matching must not pass vacuously."""
    assert _surya_inference_urls(), (
        "no SURYA_INFERENCE_URL found in any deployment manifest — either the variable "
        "was renamed or _surya_inference_urls() stopped matching"
    )


def test_surya_inference_url_ends_with_v1():
    """The URL is surya's OpenAI base_url, so it must include the /v1 path.

    surya passes SURYA_INFERENCE_URL to the OpenAI client verbatim and derives the
    health probe by stripping a trailing `/v1` (surya/inference/backends/spawn.py).
    Set to `http://surya-vlm:8000`, the health probe still hits `/health` and answers
    200 — so the container reports healthy and the worker starts — but every inference
    request lands on `/chat/completions` instead of `/v1/chat/completions` and 404s.
    Marker logs those as warnings and leaves the page empty, so conversions "succeed"
    with empty Markdown, zero extracted images, file_count 1, and therefore no ZIP
    download for what should be a multi-file result.
    """
    offenders = [(source, url) for source, url in _surya_inference_urls()
                 if not url.rstrip('/').endswith('/v1')]
    assert not offenders, (
        "SURYA_INFERENCE_URL must point at the OpenAI API root (…:8000/v1); without "
        f"the /v1 suffix Marker silently emits empty output: {offenders}"
    )


def test_metal_and_gpu_workers_pin_the_same_marker():
    """Marker pins the Surya client, which must match the model server's protocol."""
    def pin(variant):
        text = (REPO_ROOT / 'worker' / f'requirements-{variant}.txt').read_text(encoding='utf-8')
        return re.search(r'^marker-pdf\S*', text, re.M).group(0)
    assert pin('metal') == pin('true')


def test_surya_controller_image_ships_its_modules():
    dockerfile = (REPO_ROOT / 'surya-controller' / 'Dockerfile').read_text(encoding='utf-8')
    assert 'surya-controller/engines.py' in dockerfile


def test_mcp_playwright_image_matches_library():
    """The Playwright image ships browsers for exactly one library version.

    Dependabot bumps only the image tag, and a mismatched library cannot find the
    browsers, so chromium fails to launch at container start (#162, #173).
    """
    dockerfile = (REPO_ROOT / 'mcp_server' / 'Dockerfile').read_text()
    package = json.loads((REPO_ROOT / 'mcp_server' / 'package.json').read_text())
    image = re.search(r'^FROM mcr\.microsoft\.com/playwright:v([\d.]+)-', dockerfile, re.M)

    assert image, 'mcp_server/Dockerfile no longer uses a versioned Playwright image'
    assert package['dependencies']['playwright'] == image.group(1)


def test_mac_worker_can_enforce_time_limits():
    """The solo pool ignores time limits; reserved jobs age toward redelivery."""
    text = (REPO_ROOT / 'docker-compose.mac.yml').read_text(encoding='utf-8')
    assert '--pool=prefork' in text and '--prefetch-multiplier=1' in text


# ── Compose overlays, as `docker compose` merges them ────────────────────────


def _compose(overlay=None, **variables):
    """The services `docker compose -f base [-f overlay] up` would run."""
    if not shutil.which('docker'):
        pytest.skip('docker is not installed')
    env = {**os.environ, 'REDIS_PASSWORD': 'pw', 'SECRET_KEY': 's', 'MCP_SECRET': 'm'}
    for name in ('COMPOSE_PROFILES', 'OCR_MODE', 'SURYA_IDLE_TIMEOUT_MINUTES',
                 'SURYA_COLD_START_TIMEOUT_SECONDS'):
        env.pop(name, None)
    env.update(variables)
    files = ['-f', 'docker-compose.yml']
    if overlay:
        files += ['-f', f'docker-compose.{overlay}.yml']
    out = subprocess.run(
        ['docker', 'compose', '--env-file', os.devnull, *files, 'config', '--format', 'json'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)['services']


_COMMON = {'redis', 'web', 'worker', 'worker-light', 'beat', 'mcp-server'}
_GPU_ONLY = {'surya-vlm', 'surya-controller', 'docker-socket-proxy'}


@pytest.mark.parametrize('overlay,expected', [
    ('cpu', _COMMON), ('mac', _COMMON), ('gpu', _COMMON | _GPU_ONLY)])
def test_overlay_starts_every_service_without_a_profile_flag(overlay, expected):
    assert set(_compose(overlay)) == expected


@pytest.mark.parametrize('overlay', ['cpu', 'mac', 'gpu'])
def test_overlay_keeps_the_redis_password_and_repo_root_context(overlay):
    for name, service in _compose(overlay).items():
        for key, value in (service.get('environment') or {}).items():
            if str(value).startswith('redis://'):
                assert value.startswith('redis://:pw@'), f'{name}: {key} has no password'
        if 'worker/Dockerfile' in (service.get('build') or {}).get('dockerfile', ''):
            # Not a string compare: compose takes its casing from $PWD, which on a
            # case-insensitive filesystem can differ from the resolved path.
            assert os.path.samefile(service['build']['context'], REPO_ROOT), name


# Which service reads which on-demand OCR setting.
_OCR_SETTINGS = {
    'web': {'OCR_MODE', 'SURYA_IDLE_TIMEOUT_MINUTES'},
    'worker': {'OCR_MODE', 'SURYA_COLD_START_TIMEOUT_SECONDS'},
    'surya-controller': {'OCR_MODE', 'SURYA_IDLE_TIMEOUT_MINUTES'},
}


@pytest.mark.parametrize('overlay', [None, 'gpu', 'mac'])
def test_ocr_settings_reach_the_services_that_read_them(overlay):
    defaults = {'OCR_MODE': 'on_demand', 'SURYA_IDLE_TIMEOUT_MINUTES': '15',
                'SURYA_COLD_START_TIMEOUT_SECONDS': '600'}
    custom = {'OCR_MODE': 'cpu_only', 'SURYA_IDLE_TIMEOUT_MINUTES': '7',
              'SURYA_COLD_START_TIMEOUT_SECONDS': '90'}
    for expected, variables in ((defaults, {}), (custom, custom)):
        services = _compose(overlay, **variables)
        for name, keys in _OCR_SETTINGS.items():
            if name not in services:  # native on a Mac
                continue
            for key in keys:
                assert services[name]['environment'][key] == expected[key], f'{name}: {key}'


def test_cpu_overlay_ignores_an_on_demand_ocr_mode():
    services = _compose('cpu', OCR_MODE='on_demand')
    for name in ('web', 'worker'):
        assert services[name]['environment']['OCR_MODE'] == 'cpu_only', name


def test_cpu_overlay_needs_no_gpu():
    services = _compose('cpu')
    for name, service in services.items():
        resources = (service.get('deploy') or {}).get('resources') or {}
        assert not (resources.get('reservations') or {}).get('devices'), name
    for name in ('worker', 'worker-light', 'beat'):
        assert services[name]['build']['args']['BUILD_GPU'] == 'false', name
    for name in ('web', 'worker', 'worker-light', 'beat'):
        assert services[name]['environment']['OCR_MODE'] == 'cpu_only', name


def test_gpu_overlay_reserves_one_device_and_keeps_the_base_inference_server():
    services = _compose('gpu')
    for name in ('worker', 'surya-vlm'):
        assert len(services[name]['deploy']['resources']['reservations']['devices']) == 1, name
    assert services['surya-vlm']['healthcheck']['test'][1] == 'python3'
    assert services['surya-vlm']['command'][0].startswith('vllm serve')
    assert services['worker']['command'][-2:] == ['-Q', 'gpu']


def test_build_script_is_executable_and_builds_from_the_repo_root():
    script = REPO_ROOT / 'scripts' / 'build.sh'
    assert os.access(script, os.X_OK)
    assert re.search(r'--file worker/Dockerfile \\\n\s+\.\n', script.read_text(encoding='utf-8'))


@pytest.mark.parametrize('dockerfile', ['web/Dockerfile', 'worker/Dockerfile'])
def test_appuser_keeps_uid_and_gid_999(dockerfile):
    """Volumes and ./data files outlive the images that wrote them.

    Left to the base image, the worker's appuser moved from 999 to 994 on
    Ubuntu 26.04: beat could not open its schedule in the old volume, and the
    worker and web containers no longer owned the same files.
    """
    text = (REPO_ROOT / dockerfile).read_text()

    assert re.search(r'groupadd -r -g 999 appuser\b', text)
    assert re.search(r'useradd -r -u 999 -g appuser appuser\b', text)
