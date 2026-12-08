import functools
import logging
import sys
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from prisma import Prisma
from prisma.engine.errors import EngineConnectionError, NotConnectedError
from prisma.errors import ClientNotConnectedError, HTTPClientClosedError, UniqueViolationError
from prisma.models import Product, PriceHistory

_BRT = ZoneInfo("America/Sao_Paulo")


def _is_same_brt_day(a: datetime, b: datetime) -> bool:
    return a.astimezone(_BRT).date() == b.astimezone(_BRT).date()

load_dotenv()

logger = logging.getLogger(__name__)

db = Prisma()

# Únicas exceções que indicam conexão quebrada e disparam reconexão (qualquer outra sobe como antes).
_CONNECTION_ERRORS = (HTTPClientClosedError, ClientNotConnectedError, EngineConnectionError, NotConnectedError)

_conn_lock = threading.RLock()
# Sobe a cada reset: quem viu uma geração antiga sabe que outra thread já reconectou.
_connection_generation: int = 0
# Clientes herdados do processo pai (fork do Celery): guardados vivos para o __del__ não parar o engine do pai.
_inherited_clients: list = []


# No prisma 0.11, se o connect() falha (ex.: banco fora do ar) o engine continua preenchido e a sessão
# HTTP dele já foi fechada; is_connected() segue True e um novo connect() reaproveita esse engine morto.
# Por isso, ao falhar, disconnect() zera o engine para o próximo connect() criar um novo.
def connect_db():
    """
    Inicializa a conexão com o banco de dados PostgreSQL se necessário.
    Utilizado internamente pelas funções ou pode ser chamado explicitamente no startup da aplicação.
    Se o connect falhar, descarta o cliente meio aberto e relança a exceção original.
    """
    if db.is_connected():
        return
    with _conn_lock:
        if db.is_connected():
            return
        logger.info("Estabelecendo conexão síncrona com o PostgreSQL...")

        # Bugfix: Celery substitui o sys.stdout por um LoggingProxy sem método fileno()
        # O Prisma-Python usa Popen por baixo dos panos e quebra requerendo esse método.
        if not hasattr(sys.stdout, 'fileno'):
            sys.stdout.fileno = lambda: 1
        if not hasattr(sys.stderr, 'fileno'):
            sys.stderr.fileno = lambda: 2

        try:
            db.connect()
        except Exception as e:
            logger.exception("Falha ao conectar ao banco (%s: %s); descartando o cliente", type(e).__name__, e)
            try:
                db.disconnect()
            except Exception as disconnect_error:
                logger.warning(
                    "Falha ao descartar o cliente do banco (%s: %s)",
                    type(disconnect_error).__name__, disconnect_error,
                )
            raise


# Derruba o cliente (o disconnect() zera o engine mesmo se o close() falhar) e conecta de novo.
# Com seen_generation, só reseta se ninguém reconectou desde que o chamador viu aquela geração.
def reset_db_connection(seen_generation: int | None = None) -> None:
    """Descarta a conexão atual e abre outra. A exceção do novo connect (se houver) sobe."""
    global _connection_generation
    with _conn_lock:
        if seen_generation is not None and seen_generation != _connection_generation:
            return
        try:
            db.disconnect()
        except Exception as e:
            logger.warning("Falha ao desconectar do banco durante o reset (%s: %s)", type(e).__name__, e)
        _connection_generation += 1
        connect_db()


def _with_reconnect(fn):
    """Repete a função uma vez, depois de reconectar, se a conexão com o banco estiver quebrada."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        generation = _connection_generation
        try:
            return fn(*args, **kwargs)
        except _CONNECTION_ERRORS as e:
            logger.warning(
                "Conexão com o banco quebrada em %s (%s: %s); reconectando e repetindo uma vez",
                fn.__name__, type(e).__name__, e,
            )
            reset_db_connection(generation)
            return fn(*args, **kwargs)
    return wrapper


def discard_inherited_connection() -> None:
    """
    Para o início de cada processo filho do Celery (fork): abandona o cliente herdado do pai sem
    chamar disconnect() (isso mataria o query engine do pai) e deixa um Prisma() novo, que conecta
    sozinho na primeira função que usar o banco.
    """
    global _conn_lock, db
    _conn_lock = threading.RLock()  # um lock herdado do pai pode ter vindo travado
    if db.is_connected():
        _inherited_clients.append(db)
        db = Prisma()
        logger.info("Conexão herdada do processo pai descartada (sem disconnect); o filho conecta sob demanda.")

# Fragmentos que indicam erro de scraping (rate limit, bloqueio anti-bot, etc.)
# Verificação por substring — qualquer nome que CONTENHA um desses fragmentos é descartado.
_GARBAGE_FRAGMENTS = {
    # Inglês
    "rate limited", "access denied", "forbidden", "captcha",
    "just a moment", "bot detected", "503 service", "429 too many",
    "blocked", "unavailable", "cloudflare",
    # Português
    "acesso negado", "acesso bloqueado", "atenção", "você foi bloqueado",
    "não é possível", "página não encontrada", "erro ao carregar",
    "verificação de segurança", "robô", "bot detectado",
}


def _is_garbage_name(name: str | None) -> bool:
    """Retorna True se o nome parece ser um erro de scraping."""
    if not name or len(name.strip()) < 3:
        return True
    lower = name.strip().lower()
    return any(fragment in lower for fragment in _GARBAGE_FRAGMENTS)


# Public alias — import this in other modules instead of duplicating the logic
is_garbage_name = _is_garbage_name


@_with_reconnect
def get_or_create_product(url: str, name: str | None = None, store: str | None = None, image_url: str | None = None) -> Product:
    """
    Busca um produto na tabela Product pela URL (única).
    Se não existir, cria. Se existir com nome inválido (rate limit, erro), atualiza.

    Args:
        url (str): Link direto do produto no e-commerce.
        name (str, optional): Nome legível do produto.
        store (str, optional): Identificador da loja (amazon, mercadolivre, etc).
        image_url (str, optional): URL da imagem do produto.

    Returns:
        Product: O objeto do produto (existente ou recém-criado).
    """
    connect_db()
    try:
        product = db.product.find_unique(where={"url": url})

        if not product:
            logger.info(f"Novo produto detectado. Cadastrando URL: {url}")
            product = db.product.create(
                data={
                    "url": url,
                    "name": name,
                    "imageUrl": image_url,
                    "store": store or "unknown",
                }
            )
        elif name and not _is_garbage_name(name) and (
            _is_garbage_name(product.name) or product.name is None
        ):
            # Atualiza nome nulo ou com erro (ex: "Rate Limited") para um nome real
            logger.info(f"Atualizando nome '{product.name}' → '{name}' para {url}")
            product = db.product.update(
                where={"id": product.id},
                data={"name": name, "imageUrl": image_url or product.imageUrl},
            )

        return product
    except Exception as e:
        logger.error(f"Falha ao obter ou criar produto para url {url}: {e}")
        raise

@_with_reconnect
def _find_product_by_id(product_id: str) -> Product | None:
    connect_db()
    return db.product.find_unique(where={"id": product_id})


@_with_reconnect
def _update_product(product_id: str, data: dict) -> Product | None:
    connect_db()
    return db.product.update(where={"id": product_id}, data=data)


def get_product_by_id(product_id: str) -> Product | None:
    """Retorna um produto pelo ID, ou None se não existir."""
    connect_db()
    try:
        return _find_product_by_id(product_id)
    except Exception as e:
        logger.error(f"Erro ao buscar produto {product_id}: {e}")
        return None


def update_product_name(product_id: str, name: str) -> Product | None:
    """Atualiza manualmente o nome de um produto pelo ID."""
    connect_db()
    try:
        return _update_product(product_id, {"name": name})
    except Exception as e:
        logger.error(f"Erro ao atualizar nome do produto {product_id}: {e}")
        return None


def update_product_status(product_id: str, status: str) -> Product | None:
    """Atualiza o status de monitoramento de um produto ('active' ou 'paused')."""
    connect_db()
    try:
        return _update_product(product_id, {"status": status})
    except Exception as e:
        logger.error(f"Erro ao atualizar status do produto {product_id}: {e}")
        return None


SUCCESSFUL_CHECK_STATUSES = ("ok", "out_of_stock", "no_offer")
_SUCCESSFUL_CHECK_STATUSES = set(SUCCESSFUL_CHECK_STATUSES)


def mark_product_checked(product_id: str, status: str, error: str | None = None) -> Product | None:
    """
    Registra o resultado de uma checagem real (scraping novo; acerto de cache não conta).

    Sucesso (ok, out_of_stock, no_offer): grava lastCheckedAt e lastAttemptAt = agora e
    zera lastCheckError. Falha (error, blocked): grava só lastAttemptAt, lastCheckStatus
    e lastCheckError — lastCheckedAt continua apontando para a última checagem boa.

    Nunca levanta exceção: o resultado da checagem não pode se perder por falha aqui.

    Returns:
        Product | None: o produto atualizado, ou None se a gravação falhou.
    """
    now = datetime.now(timezone.utc)
    data = {"lastAttemptAt": now, "lastCheckStatus": status}
    if status in _SUCCESSFUL_CHECK_STATUSES:
        data["lastCheckedAt"] = now
        data["lastCheckError"] = None
    else:
        data["lastCheckError"] = error
    try:
        return _update_product(product_id, data)
    except Exception as e:
        logger.error(f"Erro ao registrar checagem ({status}) do produto {product_id}: {e}")
        return None


@_with_reconnect
def _create_check_attempt(data: dict) -> None:
    connect_db()
    db.checkattempt.create(data=data)


def record_check_attempt(
    product_id: str,
    store: str,
    status: str,
    *,
    block_category: str | None = None,
    error: str | None = None,
    level: int | None = None,
    duration_ms: int | None = None,
    trigger: str = "scheduled",
) -> None:
    """
    Grava uma linha em CheckAttempt para cada checagem real (acerto de cache não conta),
    usada por GET /stores/stats para medir a taxa de sucesso por loja.

    Nunca levanta exceção: a medição não pode derrubar a checagem.
    """
    data = {
        "productId": product_id,
        "store": store or "unknown",
        "status": status,
        "blockCategory": block_category,
        "error": error,
        "level": level,
        "durationMs": int(duration_ms) if duration_ms is not None else None,
        "trigger": trigger or "scheduled",
    }
    try:
        _create_check_attempt(data)
    except Exception as e:
        logger.error(f"Erro ao registrar tentativa de checagem ({status}) do produto {product_id}: {e}")


_PRODUCT_FORMATS = {"ebook_kindle", "physical"}


def set_product_format(product_id: str, product_format: str | None) -> None:
    """
    Grava Product.format (ebook_kindle | physical | None) lido na última checagem
    bem-sucedida. Valor fora da lista vira None. Nunca levanta exceção.
    """
    value = product_format if product_format in _PRODUCT_FORMATS else None
    try:
        _update_product(product_id, {"format": value})
    except Exception as e:
        logger.error(f"Erro ao gravar o formato do produto {product_id}: {e}")


@_with_reconnect
def get_check_attempt_counts(days: int, trigger: str | None = None) -> list[dict]:
    """
    Contagem de CheckAttempt dos últimos `days` dias, agrupada por loja, status, motivo
    do bloqueio, origem (trigger) e hora do dia em horário de Brasília.

    Returns:
        list[dict]: {store, status, block_category, trigger, hour, count}
    """
    connect_db()
    sql = '''
        SELECT "store",
               "status",
               "blockCategory" AS block_category,
               "trigger",
               EXTRACT(HOUR FROM ("createdAt" AT TIME ZONE 'UTC') AT TIME ZONE 'America/Sao_Paulo')::int AS hour,
               COUNT(*)::int AS count
        FROM "CheckAttempt"
        WHERE "createdAt" >= (NOW() AT TIME ZONE 'UTC') - make_interval(days => $1::int)'''
    params: list = [int(days)]
    if trigger:
        sql += ' AND "trigger" = $2'
        params.append(trigger)
    sql += "\n        GROUP BY 1, 2, 3, 4, 5"
    rows = db.query_raw(sql, *params)
    return [
        {
            "store": r["store"],
            "status": r["status"],
            "block_category": r.get("block_category"),
            "trigger": r.get("trigger"),
            "hour": int(r["hour"]),
            "count": int(r["count"]),
        }
        for r in rows
    ]


@_with_reconnect
def add_price_history(
    product_id: str,
    price: float | None,
    in_stock: bool = True,
    seller_type: str | None = None,
    seller_name: str | None = None,
) -> PriceHistory | None:
    """
    Registra uma nova entrada de preço para um produto específico, com deduplicação:
    só insere se price/inStock/vendedor mudaram desde o último registro, ou se ainda não
    existe registro para o dia corrente (calendário de America/Sao_Paulo).

    Args:
        product_id (str): ID único (CUID) do produto.
        price (float, optional): Valor numérico do preço capturado. None se esgotado.
        in_stock (bool): Se o produto está disponível para compra.
        seller_type (str, optional): amazon | third_party | third_party_from; None = não identificado.
        seller_name (str, optional): nome do vendedor terceiro, quando a página mostra.

    Returns:
        PriceHistory | None: O registro criado, ou None se a escrita foi deduplicada.
    """
    connect_db()
    try:
        last = db.pricehistory.find_first(
            where={"productId": product_id},
            order={"scrapedAt": "desc"},
        )
        if last is not None:
            changed = (
                last.price != price
                or last.inStock != in_stock
                or last.sellerType != seller_type
                or last.sellerName != seller_name
            )
            same_day = _is_same_brt_day(last.scrapedAt, datetime.now(timezone.utc))
            if not changed and same_day:
                logger.info(f"Dedup: preço inalterado para {product_id}, ignorando insert.")
                return None

        logger.info(
            f"Registrando preço {price} para produto_id: {product_id} "
            f"(Estoque: {in_stock}, vendedor: {seller_type} {seller_name or ''})"
        )
        return db.pricehistory.create(
            data={
                "price": price,
                "inStock": in_stock,
                "sellerType": seller_type,
                "sellerName": seller_name,
                "productId": product_id
            }
        )
    except Exception as e:
        logger.error(f"Erro ao inserir histórico de preço para {product_id}: {e}")
        raise


# Vendedores terceiros: o preço deles fica no histórico (mostra o mercado), mas não entra
# em menor preço / média / mediana / promoções enquanto houver preço da própria loja.
THIRD_PARTY_SELLER_TYPES = ("third_party", "third_party_from")


def _stats_base_cte(where: str) -> str:
    """
    CTE `base` com os preços usados nas estatísticas: os da própria loja (vendedor amazon ou
    não identificado); se não houver nenhum, todos os preços (anúncio só de terceiros).
    """
    third_party = ", ".join(f"'{t}'" for t in THIRD_PARTY_SELLER_TYPES)
    return f'''WITH priced AS (
                   SELECT price, "sellerType" FROM "PriceHistory"
                   WHERE {where} AND price IS NOT NULL
               ), own AS (
                   SELECT price FROM priced
                   WHERE "sellerType" IS NULL OR "sellerType" NOT IN ({third_party})
               ), base AS (
                   SELECT price FROM own
                   UNION ALL
                   SELECT price FROM priced WHERE NOT EXISTS (SELECT 1 FROM own)
               )'''


@_with_reconnect
def get_price_stats(product_id: str) -> dict:
    """
    Calcula estatísticas de preço agregadas no banco (não em Python).
    Preços de terceiros ficam de fora enquanto houver preço da própria loja (ver _stats_base_cte).

    Returns:
        dict: current_price, lowest_price, average_price, median_price.
    """
    connect_db()
    try:
        latest = db.pricehistory.find_first(
            where={"productId": product_id},
            order={"scrapedAt": "desc"},
        )
        # prisma-client-py (v0.11) não expõe .aggregate() como método de conveniência,
        # então min/média/mediana são calculados numa única query raw no Postgres.
        rows = db.query_raw(
            _stats_base_cte('"productId" = $1')
            + '''
               SELECT
                   MIN(price) AS lowest,
                   AVG(price) AS average,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY price) AS median,
                   (SELECT COUNT(*) FROM priced) - COUNT(*) AS excluded
               FROM base''',
            product_id,
        )
        row = rows[0] if rows else {}

        return {
            "current_price": latest.price if latest else None,
            "lowest_price": float(row["lowest"]) if row.get("lowest") is not None else None,
            "average_price": round(float(row["average"]), 2) if row.get("average") is not None else None,
            "median_price": round(float(row["median"]), 2) if row.get("median") is not None else None,
            # Há preços de terceiros no histórico que ficaram fora das estatísticas
            "third_party_excluded": bool(row.get("excluded")),
        }
    except Exception as e:
        logger.error(f"Erro ao calcular estatísticas de preço para {product_id}: {e}")
        raise


@_with_reconnect
def get_group_price_stats(product_ids: list[str]) -> dict:
    """
    Calcula estatísticas agregadas (mínimo e mediana reais, sobre os preços
    pooled de várias listagens) — usado pelo card de grupo no modal, para não
    depender de combinar estatísticas por listagem no cliente (mediana não é
    distributiva: mediana das medianas != mediana do conjunto completo).

    Returns:
        dict: lowest_price, median_price.
    """
    connect_db()
    if not product_ids:
        return {"lowest_price": None, "median_price": None}
    try:
        placeholders = ", ".join(f"${i + 1}" for i in range(len(product_ids)))
        rows = db.query_raw(
            _stats_base_cte(f'"productId" IN ({placeholders})')
            + '''
                SELECT
                    MIN(price) AS lowest,
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY price) AS median
                FROM base''',
            *product_ids,
        )
        row = rows[0] if rows else {}

        return {
            "lowest_price": float(row["lowest"]) if row.get("lowest") is not None else None,
            "median_price": round(float(row["median"]), 2) if row.get("median") is not None else None,
        }
    except Exception as e:
        logger.error(f"Erro ao calcular estatísticas de grupo para {product_ids}: {e}")
        raise


@_with_reconnect
def get_latest_price_entry(product_id: str) -> PriceHistory | None:
    """Retorna a linha de histórico mais recente do produto, ou None se não houver nenhuma."""
    connect_db()
    try:
        return db.pricehistory.find_first(
            where={"productId": product_id},
            order={"scrapedAt": "desc"},
        )
    except Exception as e:
        logger.error(f"Erro ao buscar entrada de preço mais recente para {product_id}: {e}")
        raise


@_with_reconnect
def get_price_history_chart(product_id: str, days: int | None) -> list[PriceHistory]:
    """Retorna os pontos de histórico dentro da janela de dias informada (ou tudo, se None), mais antigos primeiro."""
    connect_db()
    try:
        where = {"productId": product_id}
        if days is not None:
            where["scrapedAt"] = {"gte": datetime.now(timezone.utc) - timedelta(days=days)}
        return db.pricehistory.find_many(where=where, order={"scrapedAt": "asc"})
    except Exception as e:
        logger.error(f"Erro ao buscar série de histórico para {product_id}: {e}")
        raise


@_with_reconnect
def get_price_history_page(product_id: str, page: int, limit: int) -> tuple[list[PriceHistory], int]:
    """Retorna uma página do histórico bruto (mais recentes primeiro) e o total de registros."""
    connect_db()
    try:
        total = db.pricehistory.count(where={"productId": product_id})
        entries = db.pricehistory.find_many(
            where={"productId": product_id},
            order={"scrapedAt": "desc"},
            skip=(page - 1) * limit,
            take=limit,
        )
        return entries, total
    except Exception as e:
        logger.error(f"Erro ao buscar página de histórico para {product_id}: {e}")
        raise


@_with_reconnect
def get_all_products() -> list:
    """Retorna todos os produtos com a última entrada de preço (para exibição no dashboard)."""
    connect_db()
    try:
        return db.product.find_many(
            order={"createdAt": "desc"},
            include={
                "history": {
                    "order_by": {"scrapedAt": "desc"},
                    "take": 1,
                },
            },
        )
    except Exception as e:
        logger.error(f"Erro ao buscar produtos: {e}")
        raise


@_with_reconnect
def get_products_with_history() -> list:
    """Retorna todos os produtos com o histórico de preços completo (mais recentes primeiro)."""
    connect_db()
    try:
        return db.product.find_many(
            order={"createdAt": "desc"},
            include={
                "history": {
                    "order_by": {"scrapedAt": "desc"},
                },
            },
        )
    except Exception as e:
        logger.error(f"Erro ao buscar produtos com histórico: {e}")
        raise


@_with_reconnect
def _delete_product_rows(product_id: str):
    connect_db()
    db.pricehistory.delete_many(where={"productId": product_id})
    return db.product.delete(where={"id": product_id})


def delete_product(product_id: str) -> bool:
    """
    Remove um produto e todo seu histórico de preços pelo ID.
    O histórico é deletado em cascata pelo banco.

    Returns:
        True se deletado, False se não encontrado.
    """
    connect_db()
    try:
        deleted = _delete_product_rows(product_id)
    except Exception as e:
        logger.error(f"Erro ao deletar produto {product_id}: {e}")
        return False
    logger.info(f"Produto {product_id} removido com sucesso.")
    # Os itens de grupo saem em cascata; grupos que ficaram com < 2 anúncios somem.
    # Falha na limpeza não pode virar False (404) para um produto que já foi apagado.
    try:
        _prune_small_groups_after_delete()
    except Exception as e:
        logger.error(
            f"Produto {product_id} removido, mas falhou a limpeza dos grupos com menos de "
            f"{MIN_GROUP_SIZE} anúncios: {e}"
        )
    return deleted is not None


# ─────────────────────────────────────────────
# ProductGroup — anúncios do mesmo produto em lojas diferentes
# ─────────────────────────────────────────────

MIN_GROUP_SIZE = 2


_ALREADY_GROUPED_MSG = "Algum desses anúncios já está em outro grupo. Atualize a página e tente de novo."


class ProductAlreadyGroupedError(Exception):
    """Algum dos anúncios já está em outro grupo (cada anúncio fica em no máximo um)."""


def _serialize_group(group) -> dict:
    return {
        "id": group.id,
        "name": group.name,
        "productIds": [item.productId for item in (group.items or [])],
        "createdAt": group.createdAt.isoformat(),
    }


def _prune_small_groups() -> int:
    """Remove grupos com menos de MIN_GROUP_SIZE anúncios. Retorna quantos removeu."""
    groups = db.productgroup.find_many(include={"items": True})
    small = [g.id for g in groups if len(g.items or []) < MIN_GROUP_SIZE]
    if small:
        db.productgroup.delete_many(where={"id": {"in": small}})
    return len(small)


@_with_reconnect
def _prune_small_groups_after_delete() -> int:
    """Versão com reconexão de _prune_small_groups, usada por delete_product."""
    connect_db()
    return _prune_small_groups()


@_with_reconnect
def list_groups() -> list[dict]:
    connect_db()
    groups = db.productgroup.find_many(include={"items": True}, order={"createdAt": "asc"})
    return [_serialize_group(g) for g in groups]


@_with_reconnect
def create_group(name: str, product_ids: list[str]) -> dict:
    """
    Cria um grupo com os anúncios informados (ids repetidos ou inexistentes são ignorados).

    Raises:
        ValueError: nome vazio ou menos de MIN_GROUP_SIZE anúncios válidos.
        ProductAlreadyGroupedError: algum anúncio já pertence a outro grupo.
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("O nome do grupo é obrigatório.")
    unique_ids = list(dict.fromkeys(product_ids))
    connect_db()
    existing = {p.id for p in db.product.find_many(where={"id": {"in": unique_ids}})}
    valid_ids = [pid for pid in unique_ids if pid in existing]
    if len(valid_ids) < MIN_GROUP_SIZE:
        raise ValueError(f"Um grupo precisa de pelo menos {MIN_GROUP_SIZE} anúncios monitorados.")
    if db.productgroupitem.find_many(where={"productId": {"in": valid_ids}}):
        raise ProductAlreadyGroupedError(_ALREADY_GROUPED_MSG)
    try:
        group = db.productgroup.create(
            data={
                "name": name,
                "items": {"create": [{"product": {"connect": {"id": pid}}} for pid in valid_ids]},
            },
            include={"items": True},
        )
    except UniqueViolationError as e:
        # Outra requisição agrupou o mesmo anúncio entre a checagem e o create
        raise ProductAlreadyGroupedError(_ALREADY_GROUPED_MSG) from e
    return _serialize_group(group)


@_with_reconnect
def add_products_to_group(group_id: str, product_ids: list[str]) -> dict:
    """
    Adiciona anúncios a um grupo existente (ids repetidos, inexistentes ou que já estão
    neste grupo são ignorados). Permite trocar um anúncio do grupo sem desfazê-lo:
    adiciona o novo e depois tira o antigo.

    Raises:
        LookupError: o grupo não existe.
        ValueError: nenhum dos ids é de um anúncio monitorado.
        ProductAlreadyGroupedError: algum anúncio já pertence a outro grupo.
    """
    connect_db()
    group = db.productgroup.find_unique(where={"id": group_id}, include={"items": True})
    if group is None:
        raise LookupError("Grupo não encontrado.")
    unique_ids = list(dict.fromkeys(product_ids))
    existing = {p.id for p in db.product.find_many(where={"id": {"in": unique_ids}})}
    valid_ids = [pid for pid in unique_ids if pid in existing]
    if not valid_ids:
        raise ValueError("Nenhum dos anúncios informados está sendo monitorado.")
    in_group = {item.productId for item in (group.items or [])}
    new_ids = [pid for pid in valid_ids if pid not in in_group]
    if not new_ids:
        return _serialize_group(group)
    if db.productgroupitem.find_many(where={"productId": {"in": new_ids}}):
        raise ProductAlreadyGroupedError(_ALREADY_GROUPED_MSG)
    try:
        group = db.productgroup.update(
            where={"id": group_id},
            data={"items": {"create": [{"product": {"connect": {"id": pid}}} for pid in new_ids]}},
            include={"items": True},
        )
    except UniqueViolationError as e:
        raise ProductAlreadyGroupedError(_ALREADY_GROUPED_MSG) from e
    return _serialize_group(group)


@_with_reconnect
def delete_group(group_id: str) -> bool:
    """Desfaz o grupo (os anúncios continuam monitorados). False se não existir."""
    connect_db()
    if db.productgroup.find_unique(where={"id": group_id}) is None:
        return False
    db.productgroup.delete(where={"id": group_id})
    return True


@_with_reconnect
def remove_product_from_group(group_id: str, product_id: str) -> dict | None:
    """
    Tira um anúncio do grupo. Se o grupo ficar com menos de MIN_GROUP_SIZE anúncios,
    ele é desfeito e o retorno é None; senão, retorna o grupo atualizado.

    Raises:
        LookupError: o grupo ou o anúncio no grupo não existe.
    """
    connect_db()
    key = {"groupId_productId": {"groupId": group_id, "productId": product_id}}
    if db.productgroupitem.find_unique(where=key) is None:
        raise LookupError("Anúncio não encontrado nesse grupo.")
    db.productgroupitem.delete(where=key)
    group = db.productgroup.find_unique(where={"id": group_id}, include={"items": True})
    if group is None:
        return None
    if len(group.items or []) < MIN_GROUP_SIZE:
        db.productgroup.delete(where={"id": group_id})
        return None
    return _serialize_group(group)


# ─────────────────────────────────────────────
# SearchResult — Busca automática de produtos
# ─────────────────────────────────────────────

@_with_reconnect
def _create_search_result(data: dict) -> None:
    connect_db()
    db.searchresult.create(data=data)


def save_search_results(search_id: str, query: str, results: list[dict]) -> int:
    """
    Persiste a lista de resultados de busca no banco de dados.
    Segue o padrão síncrono do projeto (prisma-client-python).

    Args:
        search_id: UUID que agrupa todos os resultados desta busca.
        query: Termo buscado pelo usuário (ex: "iPhone 15").
        results: Lista de dicts normalizados retornados pelos search_scrapers.

    Returns:
        Número de registros salvos com sucesso.
    """
    connect_db()
    saved = 0
    for item in results:
        try:
            _create_search_result({
                "search_id":    search_id,
                "query":        query,
                "store":        item["store"],
                "title":        item["title"],
                "price":        item.get("price"),
                "currency":     item.get("currency", "BRL"),
                "image_url":    item.get("image_url"),
                "product_url":  item["product_url"],
                "rating":       item.get("rating"),
                "review_count": item.get("review_count"),
            })
            saved += 1
        except Exception as e:
            logger.error(f"[db_client] Erro ao salvar SearchResult: {e}")
            continue
    return saved


@_with_reconnect
def _last_valid_price_for_url(url: str) -> float | None:
    connect_db()
    product = db.product.find_unique(where={"url": url})
    if not product:
        return None
    entries = db.pricehistory.find_many(
        where={"productId": product.id, "inStock": True},
        order={"scrapedAt": "desc"},
        take=1,
    )
    if entries and entries[0].price and entries[0].price > 0:
        return entries[0].price
    return None


def get_last_valid_price_for_url(url: str) -> float | None:
    """
    Returns the most recent positive price recorded for a product URL.
    Used by worker_tasks for sanity-checking new scraped prices.
    Returns None if the product is new or has no price history.
    """
    connect_db()
    try:
        return _last_valid_price_for_url(url)
    except Exception as e:
        logger.error("Erro ao buscar último preço para sanity check | url=%s | %s", url, e)
        return None


@_with_reconnect
def _find_search_results(search_id: str) -> list:
    connect_db()
    return db.searchresult.find_many(
        where={"search_id": search_id},
        order={"price": "asc"},
    )


def get_search_results(search_id: str) -> list:
    """
    Retorna todos os resultados de uma busca ordenados pelo menor preço.

    Args:
        search_id: UUID da busca a ser consultada.

    Returns:
        Lista de SearchResult ordenada por preço ascendente.
        Resultados sem preço (None) aparecem ao final.
    """
    connect_db()
    try:
        return _find_search_results(search_id)
    except Exception as e:
        logger.error(f"[db_client] Erro ao buscar SearchResults: {e}")
        return []
