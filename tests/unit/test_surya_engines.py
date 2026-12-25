"""Native Apple Silicon engines, engine selection and host GPU publishing."""
import signal
import socket
import subprocess
import sys
import urllib.error
from unittest.mock import MagicMock, patch

import engines
import fakeredis
import pytest
from engines import EngineError, LlamaServerEngine, OmlxEngine

from shared import surya_state as st
from tests.support.fake_omlx import FakeOmlx

pytestmark = pytest.mark.unit

ENV = {"OMLX_API_KEY": "k", "OMLX_MODEL": "m"}


@pytest.fixture
def ctl():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(__file__), "../../surya-controller/main.py")
    spec = importlib.util.spec_from_file_location("surya_controller_main_native", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def r():
    return fakeredis.FakeStrictRedis(decode_responses=True)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def llama(tmp_path):
    """Engine whose 'server' is a real, harmless child process."""
    e = LlamaServerEngine("m.gguf", "p.gguf", port=free_port(), log_path=str(tmp_path / "log"))
    e.command = lambda: [sys.executable, "-c", "import time; time.sleep(60)"]
    yield e
    e.stop()


class TestLlamaServer:
    def test_command_offloads_to_gpu_on_loopback_with_the_name_surya_expects(self):
        cmd = LlamaServerEngine("m.gguf", "p.gguf", port=9, parallel=4).command()
        opts = dict(zip(cmd, cmd[1:]))
        assert opts["--host"] == "127.0.0.1"
        assert opts["-ngl"] == "99"
        assert opts["--alias"] == "datalab-to/surya-ocr-2"
        assert opts["--ctx-size"] == str(4 * 16384)
        assert opts["--cache-ram"] == "0"

    def test_start_and_stop_own_the_process(self, llama):
        assert llama.state() == "exited"
        llama.start()
        proc = llama._proc
        assert llama.state() == "running"
        llama.start()
        assert llama._proc is proc
        llama.stop()
        assert proc.returncode is not None
        assert llama.state() == "exited"

    def test_crash_is_noticed(self, llama):
        llama.start()
        llama._proc.kill()
        llama._proc.wait()
        assert llama.state() == "exited"

    def test_stubborn_server_is_killed(self, llama):
        llama._proc = proc = MagicMock()
        proc.wait.side_effect = [subprocess.TimeoutExpired("x", 1), 0]
        llama.stop(grace_seconds=1)
        proc.kill.assert_called_once()

    def test_refuses_a_port_someone_else_holds(self, llama):
        with socket.socket() as s:
            s.bind(("127.0.0.1", llama.port))
            s.listen()
            with pytest.raises(EngineError, match="already used"):
                llama.start()

    def test_missing_binary_is_reported(self, llama):
        llama.command = lambda: ["/nonexistent/llama-server"]
        with pytest.raises(EngineError, match="could not start"):
            llama.start()


def omlx():
    return OmlxEngine("http://127.0.0.1:8000/v1", "k", "m")


def serving(fake):
    return patch.object(engines.urllib.request, "urlopen", fake)


class TestOmlx:
    def test_loads_and_unloads_only_its_model(self):
        fake = FakeOmlx()
        with serving(fake):
            e = omlx()
            assert e.state() == "exited"
            e.start()
            assert e.state() == "running"
            e.stop()
            assert e.state() == "exited"
        assert ("POST", "/v1/models/m/load") in fake.calls
        assert ("POST", "/v1/models/m/unload") in fake.calls

    def test_unloading_an_unloaded_model_is_fine(self):
        with serving(FakeOmlx(fail={"/unload": 400})):
            omlx().stop()

    @pytest.mark.parametrize("fail,call,message", [
        ({"/status": 401}, "state", "rejected OMLX_API_KEY"),
        ({"/status": 500}, "state", "HTTP 500"),
        ({"/status": urllib.error.URLError("refused")}, "state", "unreachable"),
        ({"/load": 507}, "start", "could not load"),
        ({"/unload": 500}, "stop", "could not unload"),
        ({"/completions": 500}, "check_accents", "HTTP 500"),
    ])
    def test_failures_are_engine_errors(self, fail, call, message):
        with serving(FakeOmlx(fail=fail)), pytest.raises(EngineError, match=message):
            getattr(omlx(), call)()

    def test_missing_model(self):
        with serving(FakeOmlx(models=("other",))), pytest.raises(EngineError, match="not installed"):
            omlx().state()

    # "" is what a decoder failure looks like once Marker drops the block.
    @pytest.mark.parametrize("text", ["Le caf\ufffd de Z\ufffdrich", "", None])
    def test_accent_check_rejects_bad_output(self, text):
        with serving(FakeOmlx(text=text)), pytest.raises(EngineError):
            omlx().check_accents()


class TestResolve:
    def test_llamacpp_never_contacts_omlx(self):
        with serving(MagicMock(side_effect=AssertionError)):
            assert engines.resolve_engine("llamacpp", ENV) == "llamacpp"

    @pytest.mark.parametrize("requested", ["auto", "omlx"])
    def test_working_omlx_is_used_and_left_unloaded(self, requested):
        fake = FakeOmlx()
        with serving(fake):
            assert engines.resolve_engine(requested, ENV) == "omlx"
        assert fake.loaded is False

    def test_model_the_user_had_loaded_stays_loaded(self):
        fake = FakeOmlx(loaded=True)
        with serving(fake):
            engines.resolve_engine("auto", ENV)
        assert fake.loaded is True

    def test_garbled_accents(self):
        fake = FakeOmlx(text="caf\ufffd")
        with serving(fake):
            assert engines.resolve_engine("auto", ENV) == "llamacpp"
            assert fake.loaded is False
            with pytest.raises(EngineError, match="accented"):
                engines.resolve_engine("omlx", ENV)

    def test_no_key(self):
        assert engines.resolve_engine("auto", {}) == "llamacpp"
        with pytest.raises(EngineError, match="OMLX_API_KEY"):
            engines.resolve_engine("omlx", {})

    def test_unknown(self):
        with pytest.raises(EngineError):
            engines.resolve_engine("vllm", ENV)
        with pytest.raises(EngineError):
            engines.build_engine("vllm", ENV)

    def test_build(self):
        assert isinstance(engines.build_engine("omlx", ENV), OmlxEngine)
        e = engines.build_engine("llamacpp", {
            "SURYA_GGUF_MODEL": "a", "SURYA_GGUF_MMPROJ": "b", "LLAMA_PORT": "9", "SURYA_INFERENCE_PARALLEL": "2"})
        assert (e.model, e.mmproj, e.port, e.parallel) == ("a", "b", 9, 2)


VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                   100000.
Pages active:                                 637867.
Pages inactive:                               200000.
Pages speculative:                                10.
"""


def fake_output(*cmd):
    return {"hw.memsize": "34359738368\n", "machdep.cpu.brand_string": "Apple M1 Max\n"}.get(cmd[-1], VM_STAT)


class TestController:
    def test_publishes_the_macs_gpu_with_an_expiry(self, ctl, r):
        with patch.object(engines, "_output", fake_output):
            ctl.publish_host_gpu(r)
        info = r.hgetall(st.GPU_INFO_KEY)
        assert info["model"] == "Apple M1 Max"
        assert info["vram_total"] == "34.36"
        assert info["vram_available"] == "4.92"
        assert st.surya_supported(r)
        assert 0 < r.ttl(st.GPU_STATUS_KEY) <= 120
        assert 0 < r.ttl(st.GPU_INFO_KEY) <= 120

    def test_job_starts_engine_and_idle_stops_it(self, ctl, r, llama):
        st.set_ocr_settings(r, mode="on_demand", idle_timeout_min=1)
        st.set_desired(r, "running")
        ctl.reconcile_once(llama, r, now=1000)
        assert llama.state() == "running"
        ctl.reconcile_once(llama, r, now=1061)
        assert llama.state() == "exited"
        assert st.get_desired(r) == "stopped"

    def test_engine_error_becomes_error_state(self, ctl, r):
        engine = MagicMock()
        engine.state.side_effect = EngineError("x")
        ctl.reconcile_once(engine, r)
        assert st.get_state(r) == "error"

    def test_exit_releases_the_engine(self, ctl, r):
        engine = MagicMock()
        st.set_state(r, "running")
        st.set_desired(r, "running")
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            with patch.object(ctl, "run", side_effect=SystemExit(0)), pytest.raises(SystemExit):
                ctl.run_native(engine, r, 1, None)
        finally:
            for s, h in old.items():
                signal.signal(s, h)
        engine.stop.assert_called_once()
        assert (st.get_state(r), st.get_desired(r)) == ("stopped", "stopped")

    @pytest.mark.parametrize("engine,code,out", [("llamacpp", 0, "llamacpp\n"), ("omlx", 1, "")])
    def test_resolve_flag_prints_only_the_engine(self, ctl, monkeypatch, capsys, engine, code, out):
        monkeypatch.setenv("SURYA_ENGINE", engine)
        monkeypatch.delenv("OMLX_API_KEY", raising=False)
        assert ctl.main(["--resolve-engine"]) == code
        assert capsys.readouterr().out == out

    def test_native_loop_publishes_gpu_and_reconciles(self, ctl, r, tmp_path, monkeypatch):
        monkeypatch.setattr(ctl, "HEARTBEAT_FILE", str(tmp_path / "hb"))
        engine = MagicMock()
        engine.state.return_value = "exited"
        with patch.object(engines, "_output", fake_output), \
                patch.object(ctl.time, "sleep", side_effect=KeyboardInterrupt), \
                pytest.raises(KeyboardInterrupt):
            ctl.run(engine, r, native=True)
        assert r.get(st.GPU_STATUS_KEY) == "available"
        assert st.get_state(r) == "stopped"

    @pytest.mark.parametrize("name,native", [("", False), ("docker", False), ("llamacpp", True)])
    def test_main_picks_docker_unless_told_otherwise(self, ctl, r, tmp_path, monkeypatch, name, native):
        monkeypatch.setattr(ctl, "HEARTBEAT_FILE", str(tmp_path / "hb"))
        for key, value in {"SURYA_ENGINE": name, "REDIS_METADATA_URL": "redis://x/1",
                           "SURYA_GGUF_MODEL": "a", "SURYA_GGUF_MMPROJ": "b"}.items():
            monkeypatch.setenv(key, value)
        with patch("redis.Redis.from_url", return_value=r), \
                patch.object(ctl, "run") as run, patch.object(ctl, "run_native") as run_native:
            assert ctl.main([]) == 0
        assert (run.called, run_native.called) == (not native, native)
        started = (run_native if native else run).call_args.args[0]
        assert isinstance(started, LlamaServerEngine if native else ctl.DockerClient)
