"""
Testes do encerramento e da limpeza de query engines órfãos do Prisma
(branch fix/worker-engines-orfaos).

Verifica o contrato de:
- `db_client.shutdown_db_connection()`: encerra o query engine do próprio
  processo no desligamento do worker enviando SIGTERM + `wait` (com escalada
  para `kill` + `wait(1.0)` em `TimeoutExpired`) antes de chamar
  `db.disconnect(timeout=...)`, ignora quando já está desconectado, não
  derruba exceções (registra warning) e nunca encosta em `_inherited_clients`;
- `db_client.reap_orphan_query_engines()`: varre um `/proc` falso em `tmp_path`
  e envia SIGTERM (com escalada para SIGKILL apenas se o processo continuar
  sendo um engine órfão com o mesmo PPid esperado) para binários
  `query-engine*` ou `prisma-query-engine*` adotados pelo processo pai atual,
  preservando engines de outros pais, processos comuns, nomes parecidos sem o
  prefixo, engines protegidos em `_inherited_clients`, o próprio processo,
  zumbis e PIDs reutilizados;
- Handlers do Celery em `worker_tasks`: registro e ordem de execução em
  `worker_process_init` e `worker_process_shutdown`.

Nenhum teste chama `os.kill` real nem lê `/proc` real, rodando tanto em Linux
quanto em Windows.
"""

from datetime import timedelta
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from execution import db_client

PRISMA_ENGINE_BIN = (
    "/root/.cache/prisma-python/binaries/5.4.2/"
    "ac9d7041ed77bcc8a8dbd2ab6616b39013829574/node_modules/prisma/"
    "query-engine-debian-openssl-3.0.x"
)
PRISMA_ENGINE_BIN_PREFIXADO = (
    "/root/.cache/prisma-python/binaries/5.17.0/abc/"
    "prisma-query-engine-debian-openssl-3.0.x"
)


class FakePopen:
    """Subprocesso Popen falso que registra eventos na lista compartilhada."""

    def __init__(
        self,
        events: list[tuple],
        *,
        pid: int = 4321,
        returncode: int | None = None,
    ):
        self.events = events
        self.pid = pid
        self.returncode = returncode
        self.terminate_error: Exception | None = None
        self.kill_error: Exception | None = None
        self.wait_side_effects: list = []

    def poll(self) -> int | None:
        self.events.append(("poll",))
        return self.returncode

    def terminate(self) -> None:
        self.events.append(("terminate",))
        if self.terminate_error is not None:
            raise self.terminate_error

    def kill(self) -> None:
        self.events.append(("kill",))
        if self.kill_error is not None:
            raise self.kill_error

    def wait(self, timeout=None) -> int:
        self.events.append(("wait", timeout))
        if self.wait_side_effects:
            efeito = self.wait_side_effects.pop(0)
            if isinstance(efeito, BaseException):
                raise efeito
            self.returncode = efeito
            return efeito
        self.returncode = 0
        return 0


class FakePrisma:
    """Cliente Prisma falso com estado real de conexão, `_engine.process` e eventos."""

    def __init__(
        self,
        connected: bool = True,
        *,
        with_process: bool = True,
        process_returncode: int | None = None,
    ):
        self._connected = connected
        self.events: list[tuple] = []
        self.disconnect_calls = 0
        self.disconnect_timeouts: list = []
        self.is_connected_error: Exception | None = None
        self.disconnect_error: Exception | None = None
        self.engine_error: Exception | None = None
        self.process: FakePopen | None = (
            FakePopen(self.events, returncode=process_returncode)
            if with_process
            else None
        )
        self._engine_obj = SimpleNamespace(process=self.process)

    @property
    def _engine(self):
        if self.engine_error is not None:
            raise self.engine_error
        return self._engine_obj

    def is_connected(self) -> bool:
        if self.is_connected_error is not None:
            raise self.is_connected_error
        return self._connected

    def disconnect(self, timeout=None) -> None:
        self.disconnect_calls += 1
        self.disconnect_timeouts.append(timeout)
        self.events.append(("disconnect", timeout))
        self._connected = False
        if self.disconnect_error is not None:
            raise self.disconnect_error


@pytest.fixture
def fake_prisma(monkeypatch):
    """Instala um FakePrisma em `db_client.db` e zera `_inherited_clients`."""

    def install(
        connected: bool = True,
        *,
        with_process: bool = True,
        process_returncode: int | None = None,
    ) -> FakePrisma:
        fake = FakePrisma(
            connected=connected,
            with_process=with_process,
            process_returncode=process_returncode,
        )
        monkeypatch.setattr(db_client, "db", fake)
        monkeypatch.setattr(db_client, "_inherited_clients", [])
        return fake

    return install


def _criar_proc_falso(
    proc_root: Path,
    pid: int,
    *,
    argv: list[str] | None,
    ppid: int,
    state: str = "S (sleeping)",
    name: str = "prisma-query-en",
) -> Path:
    """Cria uma entrada `<proc_root>/<pid>` com `cmdline` e `status` falsos."""
    proc_dir = proc_root / str(pid)
    proc_dir.mkdir(parents=True, exist_ok=True)
    cmdline_bytes = b"".join(f"{arg}\0".encode("utf-8") for arg in argv) if argv else b""
    (proc_dir / "cmdline").write_bytes(cmdline_bytes)
    status_texto = f"Name: {name}\nState: {state}\nPPid: {ppid}\n"
    (proc_dir / "status").write_text(status_texto, encoding="utf-8")
    return proc_dir


def _cliente_herdado_com_pid(pid: int | None):
    """Cria um cliente falso no formato esperado (`_engine.process.pid`)."""
    process = SimpleNamespace(pid=pid) if pid is not None else None
    return SimpleNamespace(_engine=SimpleNamespace(process=process))


class _ClienteHerdadoSemEngine:
    """Simula um cliente herdado cujo `_engine` levanta ClientNotConnectedError."""

    @property
    def _engine(self):
        raise db_client.ClientNotConnectedError("não conectado")


class TestShutdownDbConnection:
    """Encerramento limpo do query engine do processo filho no shutdown."""

    def test_conectado_chama_disconnect_com_timeout_padrao(self, fake_prisma, caplog):
        fake = fake_prisma(connected=True)

        with caplog.at_level(logging.INFO, logger="execution.db_client"):
            db_client.shutdown_db_connection()

        assert ("poll",) in fake.events
        assert fake.events.index(("poll",)) < fake.events.index(("terminate",))
        acoes = [e for e in fake.events if e[0] != "poll"]
        assert acoes == [
            ("terminate",),
            ("wait", 5.0),
            ("disconnect", timedelta(seconds=5.0)),
        ]
        assert fake.disconnect_calls == 1
        assert fake.disconnect_timeouts == [timedelta(seconds=5.0)]
        assert not fake.is_connected()
        assert any(
            r.levelno == logging.INFO and str(os.getpid()) in r.getMessage()
            for r in caplog.records
        )

    def test_conectado_chama_disconnect_com_timeout_informado(self, fake_prisma):
        fake = fake_prisma(connected=True)

        db_client.shutdown_db_connection(timeout_s=2.5)

        acoes = [e for e in fake.events if e[0] != "poll"]
        assert acoes == [
            ("terminate",),
            ("wait", 2.5),
            ("disconnect", timedelta(seconds=2.5)),
        ]
        assert fake.disconnect_calls == 1
        assert fake.disconnect_timeouts == [timedelta(seconds=2.5)]
        assert not fake.is_connected()

    def test_wait_com_timeout_escala_para_kill_e_wait_de_1s(self, fake_prisma):
        fake = fake_prisma(connected=True)
        fake.process.wait_side_effects = [
            subprocess.TimeoutExpired(cmd="query-engine", timeout=5.0),
            0,
        ]

        db_client.shutdown_db_connection()

        acoes = [e for e in fake.events if e[0] != "poll"]
        assert acoes == [
            ("terminate",),
            ("wait", 5.0),
            ("kill",),
            ("wait", 1.0),
            ("disconnect", timedelta(seconds=5.0)),
        ]
        assert fake.disconnect_calls == 1

    def test_processo_ja_morto_nao_chama_terminate_nem_kill(self, fake_prisma):
        fake = fake_prisma(connected=True, process_returncode=0)

        db_client.shutdown_db_connection()

        assert ("poll",) in fake.events
        acoes = [e for e in fake.events if e[0] != "poll"]
        assert acoes == [("disconnect", timedelta(seconds=5.0))]
        assert fake.disconnect_calls == 1

    @pytest.mark.parametrize(
        "caso",
        ["engine_levanta_erro", "process_none"],
        ids=["engine_levanta_erro", "process_none"],
    )
    def test_cliente_sem_processo_chama_apenas_disconnect(self, fake_prisma, caso):
        if caso == "engine_levanta_erro":
            fake = fake_prisma(connected=True)
            fake.engine_error = db_client.ClientNotConnectedError("sem engine")
        else:
            fake = fake_prisma(connected=True, with_process=False)

        db_client.shutdown_db_connection()

        assert fake.events == [("disconnect", timedelta(seconds=5.0))]
        assert fake.disconnect_calls == 1

    def test_excecao_no_terminate_registra_warning_e_chama_disconnect(
        self, fake_prisma, caplog
    ):
        fake = fake_prisma(connected=True)
        fake.process.terminate_error = OSError("sem permissão")

        with caplog.at_level(logging.WARNING, logger="execution.db_client"):
            db_client.shutdown_db_connection()

        acoes = [e for e in fake.events if e[0] != "poll"]
        assert acoes == [
            ("terminate",),
            ("disconnect", timedelta(seconds=5.0)),
        ]
        assert fake.disconnect_calls == 1
        assert any(
            r.levelno == logging.WARNING
            and "OSError" in r.getMessage()
            and "sem permissão" in r.getMessage()
            for r in caplog.records
        )

    def test_desconectado_nao_chama_disconnect(self, fake_prisma):
        fake = fake_prisma(connected=False)

        db_client.shutdown_db_connection()

        assert fake.events == []
        assert fake.disconnect_calls == 0
        assert fake.disconnect_timeouts == []

    def test_excecao_no_disconnect_nao_levanta_e_registra_warning(
        self, fake_prisma, caplog
    ):
        fake = fake_prisma(connected=True)
        fake.disconnect_error = RuntimeError("falha ao parar engine")

        with caplog.at_level(logging.WARNING, logger="execution.db_client"):
            db_client.shutdown_db_connection()

        assert fake.disconnect_calls == 1
        assert any(
            r.levelno == logging.WARNING
            and "RuntimeError" in r.getMessage()
            and "falha ao parar engine" in r.getMessage()
            for r in caplog.records
        )

    def test_excecao_no_is_connected_nao_levanta_e_registra_warning(
        self, fake_prisma, caplog
    ):
        fake = fake_prisma(connected=True)
        fake.is_connected_error = RuntimeError("estado inválido")

        with caplog.at_level(logging.WARNING, logger="execution.db_client"):
            db_client.shutdown_db_connection()

        assert fake.events == []
        assert fake.disconnect_calls == 0
        assert any(
            r.levelno == logging.WARNING
            and "RuntimeError" in r.getMessage()
            and "estado inválido" in r.getMessage()
            for r in caplog.records
        )

    def test_nao_desconecta_clientes_herdados(self, fake_prisma, monkeypatch):
        fake = fake_prisma(connected=True)
        herdado_1 = FakePrisma(connected=True)
        herdado_2 = FakePrisma(connected=True)
        monkeypatch.setattr(db_client, "_inherited_clients", [herdado_1, herdado_2])

        db_client.shutdown_db_connection()

        assert fake.disconnect_calls == 1
        assert herdado_1.events == []
        assert herdado_2.events == []
        assert herdado_1.disconnect_calls == 0
        assert herdado_2.disconnect_calls == 0
        assert herdado_1.is_connected()
        assert herdado_2.is_connected()
        assert db_client._inherited_clients == [herdado_1, herdado_2]


class TestReapOrphanQueryEngines:
    """Varredura de `/proc` falso para encerrar apenas engines órfãos do pai atual."""

    def test_mata_apenas_engine_orfao_com_ppid_esperado(
        self, tmp_path, monkeypatch, caplog
    ):
        ppid_esperado = 1
        pid_atual = 500
        pid_orfao = 1001
        pid_outro_pai = 1002
        pid_python = 1003
        pid_herdado = 1004
        pid_zumbi = 1005
        pid_orfao_prefixado = 1006
        pid_decoy = 1007

        # Entradas não numéricas no /proc devem ser ignoradas sem erro.
        (tmp_path / "self").mkdir()
        (tmp_path / "uptime").write_text("1234.56 7890.12\n", encoding="utf-8")

        # 1) Engine órfão (nome real sem prefixo "prisma-") -> DEVE morrer.
        _criar_proc_falso(
            tmp_path,
            pid_orfao,
            argv=[PRISMA_ENGINE_BIN, "--enable-raw-queries"],
            ppid=ppid_esperado,
            state="S (sleeping)",
        )
        # 1b) Engine órfão (nome com prefixo "prisma-") -> DEVE morrer.
        _criar_proc_falso(
            tmp_path,
            pid_orfao_prefixado,
            argv=[PRISMA_ENGINE_BIN_PREFIXADO, "--enable-raw-queries"],
            ppid=ppid_esperado,
            state="S (sleeping)",
        )
        # 2) Engine com outro PPid (pertence a outro worker vivo) -> NÃO morre.
        _criar_proc_falso(
            tmp_path,
            pid_outro_pai,
            argv=[PRISMA_ENGINE_BIN],
            ppid=777,
            state="S (sleeping)",
        )
        # 3) Processo comum com o mesmo PPid -> NÃO morre.
        _criar_proc_falso(
            tmp_path,
            pid_python,
            argv=["/usr/local/bin/python", "-m", "celery", "worker"],
            ppid=ppid_esperado,
            state="S (sleeping)",
            name="python",
        )
        # 3b) Processo "decoy" cujo basename contém "query-engine" mas não no prefixo -> NÃO morre.
        _criar_proc_falso(
            tmp_path,
            pid_decoy,
            argv=["/usr/bin/my-query-engine-tool"],
            ppid=ppid_esperado,
            state="S (sleeping)",
            name="my-query-engine",
        )
        # 4) Engine do cliente herdado do pai -> protegido, NÃO morre.
        _criar_proc_falso(
            tmp_path,
            pid_herdado,
            argv=[PRISMA_ENGINE_BIN],
            ppid=ppid_esperado,
            state="S (sleeping)",
        )
        # 5) Engine zumbi (State: Z, cmdline vazio) -> NÃO morre.
        _criar_proc_falso(
            tmp_path,
            pid_zumbi,
            argv=[],
            ppid=ppid_esperado,
            state="Z (zombie)",
        )

        monkeypatch.setattr(db_client.sys, "platform", "linux")
        monkeypatch.setattr(db_client.os, "getppid", lambda: ppid_esperado)
        monkeypatch.setattr(db_client.os, "getpid", lambda: pid_atual)
        monkeypatch.setattr(
            db_client,
            "_inherited_clients",
            [
                _cliente_herdado_com_pid(pid_herdado),
                _cliente_herdado_com_pid(None),
                _ClienteHerdadoSemEngine(),
            ],
        )

        sinais: list[tuple[int, int]] = []

        def fake_kill(pid: int, sig: int) -> None:
            sinais.append((pid, sig))
            if sig == signal.SIGTERM:
                pasta = tmp_path / str(pid)
                if pasta.exists():
                    shutil.rmtree(pasta)

        monkeypatch.setattr(db_client.os, "kill", fake_kill)

        with caplog.at_level(logging.WARNING, logger="execution.db_client"):
            encerrados = db_client.reap_orphan_query_engines(
                proc_root=str(tmp_path), kill_timeout_s=0
            )

        assert encerrados == 2
        assert len(sinais) == 2
        assert set(sinais) == {
            (pid_orfao, signal.SIGTERM),
            (pid_orfao_prefixado, signal.SIGTERM),
        }
        assert any(
            r.levelno == logging.WARNING
            and str(pid_orfao) in r.getMessage()
            and str(pid_orfao_prefixado) in r.getMessage()
            for r in caplog.records
        )

    def test_engine_que_sobrevive_ao_sigterm_recebe_sigkill(
        self, tmp_path, monkeypatch
    ):
        ppid_esperado = 1
        pid_atual = 500
        pid_teimoso = 2001

        _criar_proc_falso(
            tmp_path,
            pid_teimoso,
            argv=[PRISMA_ENGINE_BIN],
            ppid=ppid_esperado,
            state="S (sleeping)",
        )

        monkeypatch.setattr(db_client.sys, "platform", "linux")
        monkeypatch.setattr(db_client.os, "getppid", lambda: ppid_esperado)
        monkeypatch.setattr(db_client.os, "getpid", lambda: pid_atual)
        monkeypatch.setattr(db_client, "_inherited_clients", [])

        sinais: list[tuple[int, int]] = []

        # Não apaga a pasta no SIGTERM: o processo continua parecendo vivo.
        def fake_kill(pid: int, sig: int) -> None:
            sinais.append((pid, sig))

        monkeypatch.setattr(db_client.os, "kill", fake_kill)

        encerrados = db_client.reap_orphan_query_engines(
            proc_root=str(tmp_path), kill_timeout_s=0
        )

        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        assert encerrados == 1
        assert sinais == [
            (pid_teimoso, signal.SIGTERM),
            (pid_teimoso, sigkill),
        ]

    def test_pid_reutilizado_com_outro_cmdline_nao_recebe_sigkill(
        self, tmp_path, monkeypatch
    ):
        ppid_esperado = 1
        pid_atual = 500
        pid_reusado = 2002

        _criar_proc_falso(
            tmp_path,
            pid_reusado,
            argv=[PRISMA_ENGINE_BIN],
            ppid=ppid_esperado,
            state="S (sleeping)",
        )

        monkeypatch.setattr(db_client.sys, "platform", "linux")
        monkeypatch.setattr(db_client.os, "getppid", lambda: ppid_esperado)
        monkeypatch.setattr(db_client.os, "getpid", lambda: pid_atual)
        monkeypatch.setattr(db_client, "_inherited_clients", [])

        sinais: list[tuple[int, int]] = []

        # No SIGTERM não apaga a pasta, mas simula outro processo pegando o mesmo PID.
        def fake_kill(pid: int, sig: int) -> None:
            sinais.append((pid, sig))
            if sig == signal.SIGTERM:
                (tmp_path / str(pid) / "cmdline").write_bytes(
                    b"/usr/local/bin/python\0app.py\0"
                )

        monkeypatch.setattr(db_client.os, "kill", fake_kill)

        encerrados = db_client.reap_orphan_query_engines(
            proc_root=str(tmp_path), kill_timeout_s=0
        )

        assert encerrados == 1
        assert sinais == [(pid_reusado, signal.SIGTERM)]

    def test_pid_sobrevivente_com_ppid_trocado_nao_recebe_sigkill(
        self, tmp_path, monkeypatch
    ):
        ppid_esperado = 1
        pid_atual = 500
        pid_outro_ppid = 2003

        _criar_proc_falso(
            tmp_path,
            pid_outro_ppid,
            argv=[PRISMA_ENGINE_BIN],
            ppid=ppid_esperado,
            state="S (sleeping)",
        )

        monkeypatch.setattr(db_client.sys, "platform", "linux")
        monkeypatch.setattr(db_client.os, "getppid", lambda: ppid_esperado)
        monkeypatch.setattr(db_client.os, "getpid", lambda: pid_atual)
        monkeypatch.setattr(db_client, "_inherited_clients", [])

        sinais: list[tuple[int, int]] = []

        # No SIGTERM não apaga a pasta, mas troca o PPid no status.
        def fake_kill(pid: int, sig: int) -> None:
            sinais.append((pid, sig))
            if sig == signal.SIGTERM:
                status_texto = "Name: prisma-query-en\nState: S (sleeping)\nPPid: 999\n"
                (tmp_path / str(pid) / "status").write_text(
                    status_texto, encoding="utf-8"
                )

        monkeypatch.setattr(db_client.os, "kill", fake_kill)

        encerrados = db_client.reap_orphan_query_engines(
            proc_root=str(tmp_path), kill_timeout_s=0
        )

        assert encerrados == 1
        assert sinais == [(pid_outro_ppid, signal.SIGTERM)]

    def test_sem_proc_devolve_zero_sem_chamar_kill(self, tmp_path, monkeypatch):
        proc_inexistente = tmp_path / "proc_que_nao_existe"
        kill_mock = MagicMock()

        monkeypatch.setattr(db_client.sys, "platform", "linux")
        monkeypatch.setattr(db_client.os, "kill", kill_mock)

        encerrados = db_client.reap_orphan_query_engines(
            proc_root=str(proc_inexistente), kill_timeout_s=0
        )

        assert encerrados == 0
        assert kill_mock.call_count == 0

    def test_em_windows_devolve_zero_sem_chamar_kill(self, tmp_path, monkeypatch):
        _criar_proc_falso(
            tmp_path,
            3001,
            argv=[PRISMA_ENGINE_BIN],
            ppid=1,
            state="S (sleeping)",
        )
        kill_mock = MagicMock()

        monkeypatch.setattr(db_client.sys, "platform", "win32")
        monkeypatch.setattr(db_client.os, "getppid", lambda: 1)
        monkeypatch.setattr(db_client.os, "getpid", lambda: 500)
        monkeypatch.setattr(db_client.os, "kill", kill_mock)

        encerrados = db_client.reap_orphan_query_engines(
            proc_root=str(tmp_path), kill_timeout_s=0
        )

        assert encerrados == 0
        assert kill_mock.call_count == 0


class TestWorkerLifecycleHandlers:
    """Handlers de ciclo de vida do processo filho registrados no Celery."""

    def test_shutdown_chama_shutdown_db_connection_e_esta_registrado(
        self, monkeypatch
    ):
        from execution import worker_tasks

        chamadas: list[str] = []
        monkeypatch.setattr(
            worker_tasks,
            "shutdown_db_connection",
            lambda: chamadas.append("shutdown"),
        )

        worker_tasks._close_db_engine_on_process_shutdown(sender=None)

        assert chamadas == ["shutdown"]
        connect = sys.modules["celery.signals"].worker_process_shutdown.connect
        registrados = [c.args[0] for c in connect.call_args_list if c.args]
        assert worker_tasks._close_db_engine_on_process_shutdown in registrados

    def test_init_descarta_depois_limpa_orfaos_e_esta_registrado(self, monkeypatch):
        from execution import worker_tasks

        ordem: list[str] = []
        monkeypatch.setattr(
            worker_tasks,
            "discard_inherited_connection",
            lambda: ordem.append("discard"),
        )
        monkeypatch.setattr(
            worker_tasks,
            "reap_orphan_query_engines",
            lambda: ordem.append("reap") or 0,
        )

        worker_tasks._fresh_db_client_per_process(sender=None)

        assert ordem == ["discard", "reap"]
        connect = sys.modules["celery.signals"].worker_process_init.connect
        registrados = [c.args[0] for c in connect.call_args_list if c.args]
        assert worker_tasks._fresh_db_client_per_process in registrados
