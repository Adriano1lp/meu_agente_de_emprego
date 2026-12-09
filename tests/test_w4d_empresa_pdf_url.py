"""W4d: empresa da carta (1–100) e pdf_url sem segmento '.', '..' ou vazio."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from config import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION, get_user_output_dir
from database.generated_file_names import caminho_pdf_proibido
from database.repository import create_generated_file, create_processing_run
from services.billing import current_usage_period, get_processar_usage

_EMPRESA_VAZIA = "Nome da empresa nao pode ser vazio"
_EMPRESA_LONGA = "Nome da empresa deve ter no maximo 100 caracteres"
_CAMINHO_INVALIDO = "Caminho de arquivo invalido"
_PDF_VALIDO = b"%PDF-1.4 carta-ou-cv-valido"
_NOME_VALIDO = "8f1c0a3e-6b2d-4c9a-9f10-1c2d3e4f5a6b.pdf"


def _install_heavy_service_stubs() -> None:
    stubs = {
        "services.main_chat": {
            "generate_cover_letter": MagicMock(),
            "pipeline_with_details": MagicMock(
                return_value={
                    "resposta_usuario": "Analise ok",
                    "match_score": 80,
                    "should_generate_curriculum": False,
                    "vaga": {"cargo": "Dev"},
                    "matching": {"pontos_fortes": ["Python"]},
                    "otimizacao": {},
                }
            ),
        },
        "services.main_carta": {
            "gerar_pdf_carta_apresentacao": MagicMock(),
        },
        "services.main_curriculo": {
            "gerar_pdf_profissional": MagicMock(),
        },
        "services.main_rag": {
            "rebuild_vectorstore_for_user": MagicMock(),
        },
        "services.development_plan": {
            "DEFAULT_ANALYSIS_LIMIT": 10,
            "MAX_ANALYSIS_LIMIT": 20,
            "generate_development_plan": MagicMock(),
            "read_active_development_plan": MagicMock(),
            "read_development_plan_history": MagicMock(),
            "update_development_plan_item_status": MagicMock(),
        },
        "services.user_data": {
            "get_user_profile": MagicMock(),
            "save_manual_profile": MagicMock(),
            "save_user_cv": MagicMock(),
            "save_user_profile": MagicMock(),
        },
    }
    for name, attributes in stubs.items():
        if name in sys.modules:
            continue
        module = ModuleType(name)
        for key, value in attributes.items():
            setattr(module, key, value)
        sys.modules[name] = module


def _client() -> TestClient:
    _install_heavy_service_stubs()
    from main import app

    return TestClient(app)


def _app():
    _install_heavy_service_stubs()
    from main import app

    return app


def _register(client: TestClient, email: str) -> dict[str, object]:
    response = client.post(
        "/auth/register",
        json={
            "display_name": "Usuario Carta",
            "email": email,
            "password": "senha-forte-123",
            "terms_accepted": True,
            "terms_version": CURRENT_TERMS_VERSION,
            "privacy_accepted": True,
            "privacy_version": CURRENT_PRIVACY_VERSION,
        },
    )
    assert response.status_code == 200
    body = response.json()
    return {
        "user_id": body["user"]["user_id"],
        "auth": {"Authorization": f"Bearer {body['access_token']}"},
    }


def _runs(db_path: Path, user_id: object) -> int:
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM processing_runs WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return int(row[0]) if row else 0


def _uso(user_id: object) -> int:
    return get_processar_usage(str(user_id), current_usage_period())


def _bloquear_geracao(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    chamadas = {"carta": 0, "pdf": 0, "cota": 0}

    def carta(*_args, **_kwargs):
        chamadas["carta"] += 1
        return "nao deveria gerar"

    def pdf(*_args, **_kwargs):
        chamadas["pdf"] += 1

    def cota(*_args, **_kwargs):
        chamadas["cota"] += 1
        raise AssertionError("cota reservada")

    monkeypatch.setattr("main.generate_cover_letter", carta)
    monkeypatch.setattr("main.gerar_pdf_carta_apresentacao", pdf)
    monkeypatch.setattr("main.consume_processar_quota", cota)
    return chamadas


def _bloquear_leitura(monkeypatch: pytest.MonkeyPatch) -> None:
    def estoura(*_args, **_kwargs):
        raise AssertionError("acesso indevido ao arquivo")

    monkeypatch.setattr("main._read_owned_generated_pdf", estoura)
    monkeypatch.setattr("main.user_owns_generated_file", estoura)
    monkeypatch.setattr("main.get_user_output_dir", estoura)
    monkeypatch.setattr("main.get_object_bytes", estoura)


def _logs_da_api(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """O cliente HTTP registra a URL que ele mesmo enviou. Isso não é log da API."""
    return [
        registro
        for registro in caplog.records
        if not registro.name.startswith(("httpx", "httpcore", "asyncio"))
    ]


def _assert_caminho_recusado(status: int, body: bytes, segredo: str, caplog: pytest.LogCaptureFixture) -> None:
    assert status == 400
    texto = body.decode()
    assert json.loads(texto) == {"detail": _CAMINHO_INVALIDO}
    assert segredo not in texto
    for registro in _logs_da_api(caplog):
        assert segredo not in registro.getMessage()
        assert segredo not in str(getattr(registro, "args", ""))


def _get_asgi(path: str, headers: dict[str, str]) -> tuple[int, bytes]:
    """Entrega o path cru, como o uvicorn faz depois de um unquote. Sem urljoin."""
    app = _app()
    status: dict[str, int] = {}
    chunks: list[bytes] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body") or b"")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": [
            (chave.lower().encode("latin-1"), valor.encode("latin-1"))
            for chave, valor in headers.items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "root_path": "",
        "state": {},
    }
    asyncio.run(app(scope, receive, send))
    return status["code"], b"".join(chunks)


@pytest.mark.parametrize(
    ("caminho", "proibido"),
    [
        ("a//b", True),
        ("a/../b", True),
        ("./x", True),
        ("x/.", True),
        ("..", True),
        (".", True),
        (".. ", True),
        ("%2e%2e", True),
        ("a%2F..%2Fb", True),
        ("..%20", True),
        ("%252e%252e", True),
        ("a%2F%2Fb", True),
        ("%2e/x", True),
        ("x/%2e", True),
        (_NOME_VALIDO, False),
        ("carta-apresentacao-11111111-2222-4333-8444-555555555555.pdf", False),
        ("cv..pdf", False),
    ],
)
def test_caminho_pdf_proibido_so_olha_segmento(caminho: str, proibido: bool) -> None:
    assert caminho_pdf_proibido(caminho) is proibido


@pytest.mark.parametrize(
    "relativo",
    [
        "segredo-pdf//b",
        "segredo-pdf/../b",
        "./segredo-pdf",
        "segredo-pdf/.",
        "segredo-pdf/..",
        "..",
        ".",
        ".. ",
        "%2e%2e",
        "segredo-pdf%2F..%2Fb",
        "..%20",
        "%252e%252e",
    ],
)
def test_pdf_url_com_segmento_proibido_responde_400_sem_disco(
    isolated_db,
    monkeypatch,
    caplog,
    relativo: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    client = _client()
    owner = _register(client, f"pdf.{abs(hash(relativo))}@example.com")
    _bloquear_leitura(monkeypatch)
    destino = get_user_output_dir(str(owner["user_id"])) / _NOME_VALIDO
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(_PDF_VALIDO)

    status, body = _get_asgi(f"/users/me/files/{relativo}", owner["auth"])
    _assert_caminho_recusado(status, body, "segredo-pdf", caplog)
    assert _PDF_VALIDO not in body
    assert destino.read_bytes() == _PDF_VALIDO


@pytest.mark.parametrize(
    "url",
    [
        "/users/me/files/segredo-pdf//b",
        "/users/me/files/segredo-pdf/%2e%2e/b",
        "/users/me/files/%2e/segredo-pdf",
        "/users/me/files/segredo-pdf/%2e",
        "/users/me/files/%2e%2e",
        "/users/me/files/segredo-pdf%2F..%2Fb",
        "/users/me/files/..%20",
        "/users/me/files/%252e%252e",
        "/users/me/files/a%2F%2Fsegredo-pdf",
    ],
)
def test_pdf_url_codificado_no_cliente_http_responde_400_sem_disco(
    isolated_db,
    monkeypatch,
    caplog,
    url: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    client = _client()
    owner = _register(client, f"enc.{abs(hash(url))}@example.com")
    _bloquear_leitura(monkeypatch)

    response = client.get(url, headers=owner["auth"])
    _assert_caminho_recusado(response.status_code, response.content, "segredo-pdf", caplog)


def test_pdf_url_valido_continua_sendo_servido(isolated_db) -> None:
    client = _client()
    owner = _register(client, "pdf.valido@example.com")
    run_id = create_processing_run(
        {
            "user_id": owner["user_id"],
            "input_text": "Vaga com curriculo",
            "job_data": {"cargo": "Analista"},
            "matching": None,
            "optimization": None,
            "response_text": "analise",
            "status": "completed",
            "error_message": None,
            "completed_at": "2026-09-01T00:00:00+00:00",
        },
    )
    create_generated_file(
        {
            "user_id": owner["user_id"],
            "processing_run_id": run_id,
            "file_name": _NOME_VALIDO,
            "file_path": f"/var/lib/fatia/chroma/{owner['user_id']}/{_NOME_VALIDO}",
            "object_key": f"users/other-tenant/outputs/{_NOME_VALIDO}",
            "public_url": f"https://files.example/permanent/{_NOME_VALIDO}",
            "media_type": "application/pdf",
            "bytes_size": len(_PDF_VALIDO),
        },
    )
    destino = get_user_output_dir(str(owner["user_id"])) / _NOME_VALIDO
    destino.write_bytes(_PDF_VALIDO)
    pdf_url = f"/users/me/files/{_NOME_VALIDO}"

    baixado = client.get(pdf_url, headers=owner["auth"])
    assert baixado.status_code == 200
    assert baixado.content == _PDF_VALIDO
    assert baixado.headers["content-type"].startswith("application/pdf")
    assert "chroma" not in baixado.headers.get("content-disposition", "")
    assert "/var/lib" not in baixado.text

    status, body = _get_asgi(pdf_url, owner["auth"])
    assert status == 200
    assert body == _PDF_VALIDO


def test_nome_que_nao_e_segmento_proibido_continua_404(isolated_db, monkeypatch) -> None:
    client = _client()
    owner = _register(client, "pdf.allowlist@example.com")
    _bloquear_leitura(monkeypatch)
    response = client.get("/users/me/files/cv..pdf", headers=owner["auth"])
    assert response.status_code == 404
    assert response.json()["detail"] == "Arquivo nao encontrado"


@pytest.mark.parametrize("empresa", ["", "   ", "\n\t  "])
def test_empresa_vazia_ou_so_espacos_retorna_400_sem_geracao(
    isolated_db,
    monkeypatch,
    caplog,
    empresa: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    client = _client()
    session = _register(client, f"vazia.{abs(hash(empresa))}@example.com")
    chamadas = _bloquear_geracao(monkeypatch)

    response = client.post(
        "/users/me/cover-letter",
        headers=session["auth"],
        json={"empresa": empresa},
    )
    assert response.status_code == 400
    assert response.json() == {"detail": _EMPRESA_VAZIA}
    assert chamadas == {"carta": 0, "pdf": 0, "cota": 0}
    assert _uso(session["user_id"]) == 0
    assert _runs(isolated_db, session["user_id"]) == 0
    assert _logs_da_api(caplog) == []


def test_empresa_com_101_caracteres_retorna_400_sem_geracao(
    isolated_db,
    monkeypatch,
    caplog,
) -> None:
    caplog.set_level(logging.DEBUG)
    client = _client()
    session = _register(client, "longa@example.com")
    chamadas = _bloquear_geracao(monkeypatch)
    segredo = "SIGILO-EMPRESA-" + ("A" * 90)
    assert len(segredo) >= 101

    response = client.post(
        "/users/me/cover-letter",
        headers=session["auth"],
        json={"empresa": segredo},
    )
    assert response.status_code == 400
    assert response.json() == {"detail": _EMPRESA_LONGA}
    assert segredo not in response.text
    assert all(segredo not in registro.getMessage() for registro in _logs_da_api(caplog))
    assert chamadas == {"carta": 0, "pdf": 0, "cota": 0}
    assert _uso(session["user_id"]) == 0
    assert _runs(isolated_db, session["user_id"]) == 0


def test_empresa_longa_sem_autenticacao_continua_401(isolated_db, monkeypatch) -> None:
    client = _client()
    chamadas = _bloquear_geracao(monkeypatch)
    response = client.post(
        "/users/me/cover-letter",
        json={"empresa": "A" * 101},
    )
    assert response.status_code == 401
    assert chamadas == {"carta": 0, "pdf": 0, "cota": 0}


@pytest.mark.parametrize(
    "corpo",
    [
        {},
        {"empresa": 123},
        {"empresa": None},
    ],
)
def test_empresa_fora_do_texto_continua_422_sem_geracao(
    isolated_db,
    monkeypatch,
    corpo: dict,
) -> None:
    client = _client()
    session = _register(client, f"tipo.{abs(hash(json.dumps(corpo)))}@example.com")
    chamadas = _bloquear_geracao(monkeypatch)
    response = client.post(
        "/users/me/cover-letter",
        headers=session["auth"],
        json=corpo,
    )
    assert response.status_code == 422
    assert chamadas == {"carta": 0, "pdf": 0, "cota": 0}
    assert _uso(session["user_id"]) == 0


def test_empresa_com_100_caracteres_aceita_e_pdf_url_valido_baixa(
    isolated_db,
    monkeypatch,
) -> None:
    client = _client()
    session = _register(client, "cem@example.com")
    recebidas: list[str] = []

    def carta(empresa: str, user_id: str) -> str:
        recebidas.append(empresa)
        assert user_id == session["user_id"]
        return "Carta pronta"

    def escrever(_texto: str, caminho: str) -> None:
        Path(caminho).write_bytes(_PDF_VALIDO)

    monkeypatch.setattr("main.generate_cover_letter", carta)
    monkeypatch.setattr("main.gerar_pdf_carta_apresentacao", escrever)

    exatos = "E" * 100
    response = client.post(
        "/users/me/cover-letter",
        headers=session["auth"],
        json={"empresa": exatos},
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"texto_resposta", "pdf_url", "user_id"}
    assert body["texto_resposta"] == "Carta pronta"
    assert body["user_id"] == session["user_id"]
    assert recebidas == [exatos]
    assert "carta-apresentacao-" in body["pdf_url"]
    baixado = client.get(body["pdf_url"], headers=session["auth"])
    assert baixado.status_code == 200
    assert baixado.content == _PDF_VALIDO
    assert _uso(session["user_id"]) == 0

    recebidas.clear()
    com_espacos = f"  {'B' * 100}  "
    padded = client.post(
        "/users/me/cover-letter",
        headers=session["auth"],
        json={"empresa": com_espacos},
    )
    assert padded.status_code == 200
    assert recebidas == ["B" * 100]
    assert _uso(session["user_id"]) == 0
