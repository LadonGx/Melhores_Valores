"""
Testes da reconexão do Prisma (branch fix/worker-reconexao-banco).

O cliente do banco é trocado por um FakePrisma com estado de conexão de
verdade: `is_connected()` reflete `connect()`/`disconnect()`, porque um
MagicMock puro responde truthy e esconderia o reset. O `connect_db()` usado
aqui é o REAL de db_client (não é substituído).
"""

import logging
import sys
import threading
from unittest.mock import MagicMock

import pytest

from execution import db_client


class FakePrisma:
    """Cliente Prisma falso que guarda o estado da conexão de verdade."""

    def __init__(self, connected: bool = True):
        self._connected = connected
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.connect_error: Exception | None = None
        self.disconnect_error: Exception | None = None
        self.product = MagicMock()
        self.checkattempt = MagicMock()
        self.searchresult = MagicMock()
        self.pricehistory = MagicMock()
        self.productgroup = MagicMock()

    def is_connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        self.connect_calls += 1
        # Como no prisma real: se o engine não sobe, a conexão não fica aberta.
        self._connected = False
        if self.connect_error is not None:
            raise self.connect_error
        self._connected = True

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        # O prisma real zera o engine ANTES de fechar; is_connected() já é False.
        self._connected = False
        if self.disconnect_error is not None:
            raise self.disconnect_error


@pytest.fixture
def fake_prisma(monkeypatch):
    """Instala um FakePrisma em db_client.db e zera as globais de reconexão."""

    def install(connected: bool = True) -> FakePrisma:
        fake = FakePrisma(connected=connected)
        monkeypatch.setattr(db_client, "db", fake)
        monkeypatch.setattr(db_client, "_connection_generation", 0)
        monkeypatch.setattr(db_client, "_inherited_clients", [])
        monkeypatch.setattr(db_client, "_conn_lock", threading.RLock())
        return fake

    return install


class TestConnectDb:
    """Falha no connect(): descarta o cliente meio aberto e relança o erro original."""

    def test_falha_ao_conectar_descarta_o_cliente_e_relanca(self, fake_prisma, caplog):
        fake = fake_prisma(connected=False)
        erro = db_client.EngineConnectionError("engine caiu")
        fake.connect_error = erro

        with caplog.at_level(logging.ERROR, logger="execution.db_client"):
            with pytest.raises(db_client.EngineConnectionError) as excinfo:
                db_client.connect_db()

        assert excinfo.value is erro            # a MESMA exceção, não uma nova
        assert fake.connect_calls == 1
        assert fake.disconnect_calls == 1       # o cliente meio aberto é descartado
        assert not fake.is_connected()

        registro = [r for r in caplog.records if r.levelno == logging.ERROR][-1]
        assert "EngineConnectionError" in registro.getMessage()
        assert registro.exc_info is not None
        assert registro.exc_info[0] is type(erro)

    def test_disconnect_que_tambem_falha_nao_esconde_a_original(self, fake_prisma, caplog):
        fake = fake_prisma(connected=False)
        erro = db_client.EngineConnectionError("engine caiu")
        fake.connect_error = erro
        fake.disconnect_error = RuntimeError("close falhou")

        with caplog.at_level(logging.WARNING, logger="execution.db_client"):
            with pytest.raises(db_client.EngineConnectionError) as excinfo:
                db_client.connect_db()

        assert excinfo.value is erro            # a falha no disconnect vira warning
        assert fake.disconnect_calls == 1
        assert any(
            r.levelno == logging.WARNING and "Falha ao descartar" in r.getMessage()
            for r in caplog.records
        )


class TestReconexaoComRepeticao:
    """Funções decoradas repetem UMA vez depois de reconectar; nunca há laço."""

    def test_quebra_na_busca_reconecta_e_repete(self, fake_prisma, caplog):
        fake = fake_prisma()
        produto = MagicMock(name="produto")
        fake.product.find_unique.side_effect = [
            db_client.HTTPClientClosedError("sessão fechada"),
            produto,
        ]

        with caplog.at_level(logging.WARNING, logger="execution.db_client"):
            resultado = db_client.get_or_create_product("https://loja/produto")

        assert resultado is produto
        assert fake.product.find_unique.call_count == 2
        assert fake.disconnect_calls == 1       # 1 disconnect + 1 connect no reset
        assert fake.connect_calls == 1
        assert any("reconectando e repetindo uma vez" in r.getMessage() for r in caplog.records)

    def test_duas_falhas_sobem_sem_terceira_tentativa(self, fake_prisma):
        fake = fake_prisma()
        fake.product.find_unique.side_effect = db_client.HTTPClientClosedError("sessão fechada")

        with pytest.raises(db_client.HTTPClientClosedError):
            db_client.get_or_create_product("https://loja/produto")

        assert fake.product.find_unique.call_count == 2   # exatamente uma repetição
        assert fake.disconnect_calls == 1
        assert fake.connect_calls == 1

    @pytest.mark.parametrize(
        "erro",
        [
            db_client.ClientNotConnectedError("cliente desconectado"),
            db_client.EngineConnectionError("engine caiu"),
            db_client.NotConnectedError("engine não conectado"),
        ],
        ids=["ClientNotConnectedError", "EngineConnectionError", "NotConnectedError"],
    )
    def test_outras_excecoes_de_conexao_tambem_repetem(self, fake_prisma, erro):
        fake = fake_prisma()
        produto = MagicMock(name="produto")
        fake.product.find_unique.side_effect = [erro, produto]

        assert db_client.get_or_create_product("https://loja/produto") is produto
        assert fake.product.find_unique.call_count == 2
        assert fake.disconnect_calls == 1
        assert fake.connect_calls == 1


class TestExcecoesComunsNaoReconectam:
    """Só as 3 exceções de conexão disparam reset; qualquer outra sobe como antes."""

    def test_unique_violation_no_create_nao_reconecta(self, fake_prisma):
        fake = fake_prisma()
        fake.product.find_unique.return_value = None
        fake.product.create.side_effect = db_client.UniqueViolationError("unique")

        with pytest.raises(db_client.UniqueViolationError):
            db_client.get_or_create_product("https://loja/produto", name="Produto")

        assert fake.product.create.call_count == 1
        assert fake.disconnect_calls == 0
        assert fake.connect_calls == 0

    def test_value_error_nao_reconecta(self, fake_prisma):
        fake = fake_prisma()
        fake.product.find_unique.side_effect = ValueError("valor inválido")

        with pytest.raises(ValueError):
            db_client.get_or_create_product("https://loja/produto")

        assert fake.product.find_unique.call_count == 1
        assert fake.disconnect_calls == 0
        assert fake.connect_calls == 0


class TestFuncaoQueEngoleErro:
    """mark_product_checked continua devolvendo fallback, mas reconecta uma vez."""

    def test_uma_falha_reconecta_e_devolve_o_produto(self, fake_prisma):
        fake = fake_prisma()
        atualizado = MagicMock(name="atualizado")
        fake.product.update.side_effect = [
            db_client.HTTPClientClosedError("sessão fechada"),
            atualizado,
        ]

        assert db_client.mark_product_checked("prod-1", "ok") is atualizado
        assert fake.product.update.call_count == 2
        assert fake.disconnect_calls == 1
        assert fake.connect_calls == 1

    def test_duas_falhas_mantem_o_fallback_none(self, fake_prisma):
        fake = fake_prisma()
        fake.product.update.side_effect = db_client.HTTPClientClosedError("sessão fechada")

        assert db_client.mark_product_checked("prod-1", "ok") is None
        assert fake.product.update.call_count == 2   # o helper repete uma vez; a pública engole
        assert fake.disconnect_calls == 1


class TestResetDbConnection:
    """reset_db_connection respeita a geração vista pelo chamador."""

    def test_geracao_velha_nao_desconecta(self, fake_prisma):
        fake = fake_prisma()
        db_client._connection_generation = 5

        db_client.reset_db_connection(seen_generation=4)   # outra thread já reconectou

        assert fake.disconnect_calls == 0
        assert fake.connect_calls == 0
        assert db_client._connection_generation == 5

    def test_sem_argumento_sempre_reseta_e_incrementa(self, fake_prisma):
        fake = fake_prisma()
        db_client._connection_generation = 0

        db_client.reset_db_connection()

        assert fake.disconnect_calls == 1
        assert fake.connect_calls == 1
        assert db_client._connection_generation == 1
        assert fake.is_connected()


class TestSaveSearchResults:
    """A repetição em save_search_results é POR ITEM, nunca do laço inteiro."""

    def test_reconexao_por_item_nao_reinicia_o_laco(self, fake_prisma):
        fake = fake_prisma()
        fake.searchresult.create.side_effect = [
            None,                                   # item 1
            db_client.HTTPClientClosedError("sessão fechada"),   # item 2, 1ª tentativa
            None,                                   # item 2, repetição após reconectar
            None,                                   # item 3
        ]
        itens = [
            {"store": "amazon", "title": "Item 1", "price": 10.0, "product_url": "https://a/1"},
            {"store": "amazon", "title": "Item 2", "price": 20.0, "product_url": "https://a/2"},
            {"store": "amazon", "title": "Item 3", "price": 30.0, "product_url": "https://a/3"},
        ]

        assert db_client.save_search_results("busca-1", "termo", itens) == 3

        assert fake.searchresult.create.call_count == 4
        assert fake.disconnect_calls == 1
        assert fake.connect_calls == 1
        # O 2º item foi tentado 2x e os demais 1x: o laço NÃO reiniciou (sem duplicar).
        titulos = [c.kwargs["data"]["title"] for c in fake.searchresult.create.call_args_list]
        assert titulos == ["Item 1", "Item 2", "Item 2", "Item 3"]
        assert len(set(titulos)) == 3


class TestDiscardInheritedConnection:
    """No processo filho do Celery: abandona o cliente herdado sem disconnect()."""

    def test_cliente_herdado_e_guardado_sem_desconectar(self, fake_prisma, monkeypatch):
        fake = fake_prisma()
        novo = FakePrisma(connected=False)
        monkeypatch.setattr(db_client, "Prisma", lambda: novo)
        lock_antigo = db_client._conn_lock

        db_client.discard_inherited_connection()

        assert db_client.db is novo
        assert fake.disconnect_calls == 0              # disconnect mataria o engine do PAI
        assert db_client._inherited_clients == [fake]
        assert db_client._conn_lock is not lock_antigo  # lock herdado pode vir travado
        assert not db_client.db.is_connected()          # não conecta: o filho conecta sob demanda

    def test_cliente_desconectado_nao_e_trocado(self, fake_prisma, monkeypatch):
        fake = fake_prisma(connected=False)
        novo = FakePrisma(connected=False)
        monkeypatch.setattr(db_client, "Prisma", lambda: novo)

        db_client.discard_inherited_connection()

        assert db_client.db is fake
        assert db_client._inherited_clients == []
        assert fake.disconnect_calls == 0


class TestDeleteProductLimpezaDeGrupos:
    """Falha na limpeza dos grupos não pode virar 404 com o produto já apagado."""

    def test_falha_temporaria_na_limpeza_reconecta_e_mantem_true(self, fake_prisma):
        fake = fake_prisma()
        fake.pricehistory.delete_many.return_value = MagicMock()
        fake.product.delete.return_value = MagicMock(name="produto_apagado")
        fake.productgroup.find_many.side_effect = [
            db_client.HTTPClientClosedError("sessão fechada"),
            [],
        ]

        assert db_client.delete_product("prod-1") is True

        assert fake.productgroup.find_many.call_count == 2
        assert fake.product.delete.call_count == 1   # a exclusão NÃO é repetida
        assert fake.disconnect_calls == 1
        assert fake.connect_calls == 1

    def test_limpeza_que_falha_de_novo_nao_desfaz_a_exclusao(self, fake_prisma, caplog):
        fake = fake_prisma()
        fake.pricehistory.delete_many.return_value = MagicMock()
        fake.product.delete.return_value = MagicMock(name="produto_apagado")
        fake.productgroup.find_many.side_effect = db_client.HTTPClientClosedError("sessão fechada")

        with caplog.at_level(logging.ERROR, logger="execution.db_client"):
            assert db_client.delete_product("prod-1") is True

        assert fake.productgroup.find_many.call_count == 2
        assert fake.product.delete.call_count == 1
        assert any(
            r.levelno == logging.ERROR and "falhou a limpeza" in r.getMessage().lower()
            for r in caplog.records
        )

    def test_falha_na_exclusao_devolve_false_sem_tentar_limpar(self, fake_prisma):
        fake = fake_prisma()
        fake.pricehistory.delete_many.return_value = MagicMock()
        fake.product.delete.side_effect = ValueError("id inválido")

        assert db_client.delete_product("prod-1") is False

        assert fake.product.delete.call_count == 1
        assert fake.productgroup.find_many.call_count == 0


class TestWorkerProcessInit:
    """O handler do worker_process_init descarta a conexão e fica registrado."""

    def test_handler_descarta_e_esta_registrado_no_celery(self, monkeypatch):
        from execution import worker_tasks

        chamadas = []
        monkeypatch.setattr(
            worker_tasks, "discard_inherited_connection", lambda: chamadas.append(1)
        )
        monkeypatch.setattr(worker_tasks, "reap_orphan_query_engines", lambda: 0)

        worker_tasks._fresh_db_client_per_process(sender=None)

        assert chamadas == [1]
        connect = sys.modules["celery.signals"].worker_process_init.connect
        registrados = [c.args[0] for c in connect.call_args_list if c.args]
        assert worker_tasks._fresh_db_client_per_process in registrados
