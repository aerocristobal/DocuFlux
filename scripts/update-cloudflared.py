#!/usr/bin/env python3
"""Keep the hand-run cloudflared connector up to date.

Run it often (deploy/cloudflare/systemd/ does so hourly). It pulls the image at
most once every CHECK_DAYS, and replaces the connector only when a newer image
is waiting and DocuFlux has no job queued or running.

The new connector is started next to the old one, which keeps serving until the
new one has registered with Cloudflare. Standard library only; runs on the host
and needs access to Docker.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

CHECK_DAYS = 15
QUEUES = ('gpu', 'high_priority', 'default')
WORKERS = ('worker', 'worker-light')
REGISTERED = 'Registered tunnel connection'
REGISTER_TIMEOUT = 60
# cloudflared finishes in-flight requests for 30 s after SIGTERM.
STOP_TIMEOUT = 40

# Runs inside the web container, which has redis-py and the broker URL.
PENDING_JOBS = (
    'import os,redis;'
    'r=redis.from_url(os.environ["CELERY_BROKER_URL"]);'
    f'print(sum(r.llen(q) for q in {QUEUES!r})+r.hlen("unacked"))'
)


class UpdateError(Exception):
    pass


def docker(*args, check=True):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=600)
    if check and result.returncode != 0:
        # Never echo args: a connector's command line holds the tunnel token.
        raise UpdateError(f'docker {args[0]} failed: {result.stderr.strip()[-300:]}')
    return result


def inspect(name, kind='container'):
    result = docker(kind, 'inspect', name, check=False)
    return json.loads(result.stdout)[0] if result.returncode == 0 else None


def load_state(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))


def busy_reason(project):
    """Why DocuFlux is not idle, or None. Anything unanswered counts as busy."""
    result = docker('exec', f'{project}-web-1', 'python', '-c', PENDING_JOBS, check=False)
    if result.returncode != 0:
        return 'cannot read the job queues'
    if result.stdout.strip() != '0':
        return f'{result.stdout.strip()} job(s) waiting'
    for service in WORKERS:
        # A solo-pool worker does not answer while it runs a task.
        result = docker(
            'exec', f'{project}-{service}-1', 'sh', '-c',
            'celery -A tasks inspect active --json -t 10 -d celery@$HOSTNAME', check=False)
        try:
            replies = json.loads(result.stdout.strip().splitlines()[-1])
            active = sum(len(tasks) for tasks in replies.values())
        except (ValueError, IndexError, AttributeError, TypeError):
            replies, active = None, 0
        if result.returncode != 0 or not replies:
            return f'{service} did not answer'
        if active:
            return f'{service} is running {active} job(s)'
    return None


def added_env(container, image):
    """The variables given to `docker run`, as opposed to the image's own."""
    env = container['Config'].get('Env') or []
    old = inspect(container['Image'], 'image')
    if old:
        return [v for v in env if v not in (old['Config'].get('Env') or [])]
    # Docker may drop the old image's record once the tag moves to a new one.
    names = {v.split('=')[0] for v in inspect(image, 'image')['Config'].get('Env') or []}
    return [v for v in env if v.split('=')[0] not in names]


def run_args(container, env, image):
    """`docker run` arguments that reproduce the connector on a new image."""
    host, config = container['HostConfig'], container['Config']
    unsupported = [key for key in (
        'Privileged', 'PortBindings', 'CapAdd', 'CapDrop', 'SecurityOpt', 'ReadonlyRootfs',
        'Devices', 'Tmpfs', 'ExtraHosts', 'Dns') if host.get(key)]
    if 'com.docker.compose.project' in (config.get('Labels') or {}):
        unsupported.append('managed by Compose')
    if unsupported:
        raise UpdateError(f'cannot recreate this connector safely: {", ".join(unsupported)}')

    args = ['run', '-d', '--name', container['Name'].lstrip('/')]
    networks = list(container['NetworkSettings']['Networks']) or [host['NetworkMode']]
    for network in networks:
        args += ['--network', network]
    policy = host.get('RestartPolicy') or {}
    if policy.get('Name') not in (None, '', 'no'):
        retries = policy.get('MaximumRetryCount')
        args += ['--restart', f'{policy["Name"]}:{retries}' if retries else policy['Name']]
    if config.get('User'):
        args += ['--user', config['User']]
    if host.get('Memory'):
        args += ['--memory', str(host['Memory'])]
    if host.get('NanoCpus'):
        args += ['--cpus', str(host['NanoCpus'] / 1e9)]
    for bind in host.get('Binds') or []:
        args += ['--volume', bind]
    for variable in env:
        args += ['--env', variable]
    return args + [image, *(config.get('Cmd') or [])]


def recover(name):
    """Put back the old connector if an earlier swap stopped half way."""
    old = f'{name}-old'
    current = inspect(name)
    if inspect(old) is None:
        return
    if current is None:
        docker('rename', old, name)
        docker('start', name)
        print(f'restored {name} after an interrupted upgrade')


def wait_until_registered(name, sleep=time.sleep):
    for _ in range(REGISTER_TIMEOUT // 2):
        sleep(2)
        logs = docker('logs', name, check=False)
        state = (inspect(name) or {}).get('State', {})
        if state.get('Running') and not state.get('Restarting') \
                and (logs.stdout + logs.stderr).count(REGISTERED) >= 2:
            return True
    return False


def swap(name, image, sleep=time.sleep):
    old = f'{name}-old'
    container = inspect(name)
    args = run_args(container, added_env(container, image), image)
    if inspect(old) is not None:
        docker('rm', '-f', old)  # the rollback copy from the previous upgrade
    docker('rename', name, old)
    try:
        docker(*args)
        if not wait_until_registered(name, sleep):
            raise UpdateError('the new connector did not register with Cloudflare')
    except BaseException:
        docker('rm', '-f', name, check=False)
        docker('rename', old, name)
        raise
    docker('stop', '-t', str(STOP_TIMEOUT), old)


def update(name, image, project, state_path, force_check=False, dry_run=False,
           now=None, sleep=time.sleep):
    now = time.time() if now is None else now
    state = load_state(state_path)
    recover(name)
    container = inspect(name)
    if container is None:
        raise UpdateError(f'no container named {name}')

    if force_check or now - state.get('last_check', 0) >= CHECK_DAYS * 86400:
        docker('pull', '--quiet', image)
        state['last_check'] = now
        save_state(state_path, state)
        print(f'checked {image}')

    latest = inspect(image, 'image')
    if latest is None or latest['Id'] == container['Image']:
        return 'up to date'
    if latest['Id'] == state.get('failed_image'):
        return 'waiting for a release newer than the one that failed'
    reason = busy_reason(project)
    if reason:
        return f'upgrade deferred: {reason}'
    if dry_run:
        run_args(container, added_env(container, image), image)
        return 'would upgrade'
    try:
        swap(name, image, sleep)
    except UpdateError:
        state['failed_image'] = latest['Id']
        save_state(state_path, state)
        raise
    return 'upgraded'


def main(argv=None):
    default_state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--container', default='docuflux-cloudflare-tunnel-1')
    parser.add_argument('--image', default='cloudflare/cloudflared:latest')
    parser.add_argument('--project', default='docuflux', help='Compose project that must be idle')
    parser.add_argument('--state', type=Path, default=default_state / 'docuflux/cloudflared-update.json')
    parser.add_argument('--force-check', action='store_true', help='check now, whatever the last check')
    parser.add_argument('--dry-run', action='store_true', help='check and report, but replace nothing')
    args = parser.parse_args(argv)
    try:
        print(update(args.container, args.image, args.project, args.state,
                     force_check=args.force_check, dry_run=args.dry_run))
    except (UpdateError, subprocess.TimeoutExpired) as error:
        # TimeoutExpired's text includes the command, and with it the token.
        message = 'docker timed out' if isinstance(error, subprocess.TimeoutExpired) else error
        print(f'error: {message}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
