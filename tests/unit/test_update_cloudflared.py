"""The cloudflared updater, against a fake Docker."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'update-cloudflared.py'
spec = importlib.util.spec_from_file_location('update_cloudflared', SCRIPT)
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)

NAME, OLD, IMAGE = 'tunnel', 'tunnel-old', 'cloudflare/cloudflared:latest'
DAY = 86400
NOW = 100 * DAY


def container(image, running=True, **host):
    return {
        'Name': f'/{NAME}', 'Image': image,
        'Config': {'Cmd': ['tunnel', 'run', '--token', 'SECRET'], 'User': '65532:65532',
                   'Env': ['PATH=/bin'], 'Labels': {}},
        'HostConfig': {'NetworkMode': 'net', 'Memory': 128, 'NanoCpus': 0,
                       'RestartPolicy': {'Name': 'unless-stopped'}, **host},
        'NetworkSettings': {'Networks': {'net': {}}},
        'State': {'Running': running, 'Restarting': False},
    }


class FakeDocker:
    def __init__(self, latest='new', queued='0', active=None, registers=True, keeps_old_image=True):
        self.containers = {NAME: container('old')}
        self.local, self.remote = 'old', latest
        self.queued, self.registers = queued, registers
        self.active = {'worker': [], 'worker-light': []} if active is None else active
        self.keeps_old_image = keeps_old_image
        self.calls = []

    def __call__(self, *args, check=True):
        self.calls.append(args)
        code, out = 0, ''
        verb = args[0]
        if args[1:2] == ('inspect',):
            found = ({'Id': self.local if args[2] == IMAGE else args[2], 'Config': {'Env': ['PATH=/bin']}}
                     if verb == 'image' else self.containers.get(args[2]))
            if verb == 'image' and args[2] == 'old' and not self.keeps_old_image:
                found = None
            code, out = (0, json.dumps([found])) if found else (1, '')
        elif verb == 'pull':
            self.local = self.remote
        elif verb == 'exec':
            if 'web' in args[1]:
                out = self.queued
            else:
                tasks = self.active.get(args[1].split('-', 1)[1].rsplit('-', 1)[0])
                code, out = (1, '') if tasks is None else (0, json.dumps({'celery@x': tasks}))
        elif verb == 'rename':
            self.containers[args[2]] = self.containers.pop(args[1])
        elif verb == 'run':
            self.containers[NAME] = container(self.local)
        elif verb == 'rm':
            self.containers.pop(args[-1], None)
        elif verb == 'stop':
            self.containers[args[-1]]['State']['Running'] = False
        elif verb == 'logs':
            out = f'{updater.REGISTERED}\n' * (4 if self.registers else 0)
        return subprocess.CompletedProcess(args, code, out, '')


@pytest.fixture
def state(tmp_path):
    return tmp_path / 'state.json'


def run(monkeypatch, fake, state, **kwargs):
    monkeypatch.setattr(updater, 'docker', fake)
    return updater.update(NAME, IMAGE, 'docuflux', state, now=kwargs.pop('now', NOW),
                          sleep=lambda _: None, **kwargs)


def test_an_idle_stack_is_upgraded_and_the_old_connector_kept_stopped(monkeypatch, state):
    fake = FakeDocker()
    assert run(monkeypatch, fake, state) == 'upgraded'
    assert fake.containers[NAME]['Image'] == 'new'
    assert not fake.containers[OLD]['State']['Running']
    started = next(c for c in fake.calls if c[0] == 'run')
    assert started[-5:] == (IMAGE, 'tunnel', 'run', '--token', 'SECRET')
    assert '--env' not in started


@pytest.mark.parametrize('keeps_old_image', [True, False])
def test_only_variables_the_operator_added_are_carried_over(monkeypatch, state, keeps_old_image):
    fake = FakeDocker(keeps_old_image=keeps_old_image)
    fake.containers[NAME]['Config']['Env'] = ['PATH=/bin', 'TUNNEL_METRICS=:2000']
    assert run(monkeypatch, fake, state) == 'upgraded'
    started = next(c for c in fake.calls if c[0] == 'run')
    assert [started[i + 1] for i, a in enumerate(started) if a == '--env'] == ['TUNNEL_METRICS=:2000']


def test_the_image_is_pulled_only_every_fifteen_days(monkeypatch, state):
    fake = FakeDocker(latest='old')
    for days in (0, 14, 15):
        run(monkeypatch, fake, state, now=NOW + days * DAY)
    assert sum(c[0] == 'pull' for c in fake.calls) == 2


@pytest.mark.parametrize('busy, reason', [
    ({'queued': '2'}, '2 job(s) waiting'),
    ({'active': {'worker': [{}], 'worker-light': []}}, 'worker is running 1 job(s)'),
    ({'active': {'worker-light': []}}, 'worker did not answer'),
])
def test_a_busy_stack_defers_until_it_is_idle_without_pulling_again(monkeypatch, state, busy, reason):
    fake = FakeDocker(**busy)
    assert run(monkeypatch, fake, state) == f'upgrade deferred: {reason}'
    assert fake.containers[NAME]['Image'] == 'old'
    fake.queued, fake.active = '0', {'worker': [], 'worker-light': []}
    assert run(monkeypatch, fake, state, now=NOW + 3600) == 'upgraded'
    assert sum(c[0] == 'pull' for c in fake.calls) == 1


def test_a_connector_that_never_registers_is_rolled_back_and_not_retried(monkeypatch, state):
    fake = FakeDocker(registers=False)
    with pytest.raises(updater.UpdateError):
        run(monkeypatch, fake, state)
    assert fake.containers[NAME]['Image'] == 'old'
    assert fake.containers[NAME]['State']['Running']
    assert OLD not in fake.containers
    assert 'newer than the one that failed' in run(monkeypatch, fake, state, now=NOW + 3600)


def test_an_interrupted_swap_is_repaired(monkeypatch, state):
    fake = FakeDocker(latest='old')
    fake.containers = {OLD: container('old', running=False)}
    assert run(monkeypatch, fake, state) == 'up to date'
    assert ('start', NAME) in fake.calls


def test_a_dry_run_replaces_nothing(monkeypatch, state):
    fake = FakeDocker()
    assert run(monkeypatch, fake, state, dry_run=True) == 'would upgrade'
    assert not {'run', 'rename', 'stop', 'rm'} & {c[0] for c in fake.calls}


def test_a_connector_with_settings_that_would_be_lost_is_left_alone(monkeypatch, state):
    fake = FakeDocker()
    fake.containers[NAME] = container('old', CapDrop=['ALL'])
    with pytest.raises(updater.UpdateError, match='CapDrop'):
        run(monkeypatch, fake, state)
    assert list(fake.containers) == [NAME]


def test_docker_errors_do_not_print_the_token(monkeypatch):
    monkeypatch.setattr(updater.subprocess, 'run',
                        lambda *a, **k: subprocess.CompletedProcess(a, 125, '', 'no such network'))
    with pytest.raises(updater.UpdateError) as error:
        updater.docker('run', '--token', 'SECRET')
    assert 'SECRET' not in str(error.value)
