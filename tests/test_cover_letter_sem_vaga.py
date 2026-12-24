"""Carta avulsa sem vaga: nao inventa cargo nem vaga-alvo."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from fastapi import HTTPException

DATA_D = "9 de dezembro de 2026"
EMPRESA = "Horizonte Digital"
PERFIL_CV = (
    "Marina Costa, desenvolvedora Python. "
    "Experiencia: Desenvolvedora Java na DS Plus (2015 a 2018). "
    "Resumo: automacao de APIs e qualidade de software."
)
CARGO_EXERCIDO = "Desenvolvedora Java"
VAGA_INVENTADA = "Analista de Dados"
_MODULO_REAL: ModuleType | None = None


@pytest.fixture
def main_chat():
    """Carrega o modulo real sem deixar o stub dos outros testes permanente."""
    global _MODULO_REAL
    import services

    anterior = sys.modules.get("services.main_chat")
    atributo_anterior = getattr(services, "main_chat", None)
    if _MODULO_REAL is None:
        sys.modules.pop("services.main_chat", None)
        _MODULO_REAL = importlib.import_module("services.main_chat")
    else:
        sys.modules["services.main_chat"] = _MODULO_REAL
        services.main_chat = _MODULO_REAL

    try:
        yield _MODULO_REAL
    finally:
        if anterior is None:
            sys.modules.pop("services.main_chat", None)
        else:
            sys.modules["services.main_chat"] = anterior
        if atributo_anterior is None:
            if hasattr(services, "main_chat"):
                delattr(services, "main_chat")
        else:
            services.main_chat = atributo_anterior


def _preparar_geracao(main_chat, monkeypatch, contexto: str) -> dict[str, str]:
    monkeypatch.setattr(
        main_chat,
        "_agora_carta",
        lambda: datetime(2026, 12, 9, 15, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(
        main_chat,
        "_load_candidate_context",
        lambda empresa, user_id: contexto,
    )
    capturado: dict[str, str] = {}

    class _CadeiaFalsa:
        def invoke(self, payload: dict[str, str]) -> str:
            capturado.update(payload)
            prompt = main_chat.prompt_carta_apresentacao.format(**payload)
            # Simula um modelo que copiaria vaga-alvo se o prompt ou o padrao a injetasse.
            if VAGA_INVENTADA.casefold() in prompt.casefold() and (
                VAGA_INVENTADA.casefold() not in contexto.casefold()
            ):
                return (
                    f"Curitiba, {payload['data']}\n\n"
                    f"Prezados recrutadores,\n\n"
                    f"Candidate-me a vaga de {VAGA_INVENTADA} na empresa informada.\n"
                )
            return (
                f"Curitiba, {payload['data']}\n\n"
                f"Prezados recrutadores da {EMPRESA},\n\n"
                f"Sou {PERFIL_CV}\n\n"
                "Atenciosamente,\n"
                "Marina Costa"
            )

    monkeypatch.setattr(main_chat, "cadeia_carta_apresentacao", _CadeiaFalsa())
    return capturado


def test_prompt_da_carta_avulsa_nao_traz_vaga_padrao(main_chat):
    template = main_chat.prompt_carta_apresentacao.template
    variaveis = set(main_chat.prompt_carta_apresentacao.input_variables)

    assert variaveis == {"contexto", "empresa", "data"}
    assert "cargo" not in variaveis
    assert "vaga" not in variaveis
    assert VAGA_INVENTADA.casefold() not in template.casefold()
    assert "analista de dados" not in template.casefold()
    assert "nenhuma vaga" in template.casefold()
    assert "cargo-alvo" in template.casefold()
    assert "somente a empresa foi informada" in template.casefold()


def test_carta_avulsa_so_com_empresa_cita_perfil_e_nao_inventa_vaga(
    main_chat,
    monkeypatch,
):
    capturado = _preparar_geracao(main_chat, monkeypatch, PERFIL_CV)

    carta = main_chat.generate_cover_letter(EMPRESA, "user-1")
    prompt = main_chat.prompt_carta_apresentacao.format(**capturado)

    assert set(capturado) == {"contexto", "empresa", "data"}
    assert EMPRESA in capturado["empresa"]
    assert "Marina Costa" in capturado["contexto"]
    assert "desenvolvedora Python" in capturado["contexto"]
    assert VAGA_INVENTADA.casefold() not in capturado["contexto"].casefold()
    assert VAGA_INVENTADA.casefold() not in prompt.casefold()
    assert "cargo" not in capturado
    assert "vaga" not in capturado
    assert EMPRESA in carta
    assert "Marina Costa" in carta
    assert "desenvolvedora Python" in carta
    assert VAGA_INVENTADA.casefold() not in carta.casefold()
    assert "vaga de" not in carta.casefold()
    assert carta.startswith(f"Curitiba, {DATA_D}")
    assert main_chat.formatar_data_carta(
        datetime(2026, 12, 9, 15, 0, tzinfo=UTC),
    ) == DATA_D


def test_cargo_ja_exercido_no_cv_permanece_no_contexto_da_carta(
    main_chat,
    monkeypatch,
):
    capturado = _preparar_geracao(main_chat, monkeypatch, PERFIL_CV)

    carta = main_chat.generate_cover_letter(EMPRESA, "user-1")

    assert CARGO_EXERCIDO in capturado["contexto"]
    assert CARGO_EXERCIDO in carta
    assert VAGA_INVENTADA.casefold() not in carta.casefold()


def test_cargos_alvo_do_cv_estruturado_nao_entram_como_vaga_da_carta(
    main_chat,
    monkeypatch,
):
    contexto = (
        "## IDENTIFICACAO\n"
        "Local: Campinas/SP | Modalidade: remoto | Senioridade: pleno\n"
        f"Cargos-alvo: {VAGA_INVENTADA}\n\n"
        "## RESUMO\n"
        f"{PERFIL_CV}\n\n"
        "## EXPERIENCIA\n"
        f"- {CARGO_EXERCIDO}, DS Plus (2015-01 a 2018-12)\n"
    )
    capturado = _preparar_geracao(main_chat, monkeypatch, contexto)

    carta = main_chat.generate_cover_letter(EMPRESA, "user-1")
    prompt = main_chat.prompt_carta_apresentacao.format(**capturado)

    assert "Cargos-alvo:" not in capturado["contexto"]
    assert VAGA_INVENTADA.casefold() not in capturado["contexto"].casefold()
    assert CARGO_EXERCIDO in capturado["contexto"]
    assert "Marina Costa" in capturado["contexto"]
    assert VAGA_INVENTADA.casefold() not in prompt.casefold()
    assert VAGA_INVENTADA.casefold() not in carta.casefold()
    assert CARGO_EXERCIDO in carta
    assert EMPRESA in carta


def _gerar_pdf_real():
    caminho = Path(__file__).resolve().parents[1] / "services" / "main_carta.py"
    spec = importlib.util.spec_from_file_location("main_carta_real_sem_vaga", caminho)
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo.gerar_pdf_carta_apresentacao


def test_pdf_da_carta_avulsa_continua_sendo_gerado(main_chat, monkeypatch, tmp_path: Path):
    gerar_pdf_carta_apresentacao = _gerar_pdf_real()

    _preparar_geracao(main_chat, monkeypatch, PERFIL_CV)
    carta = main_chat.generate_cover_letter(EMPRESA, "user-1")
    pdf = tmp_path / "carta-apresentacao-teste.pdf"
    gerar_pdf_carta_apresentacao(carta, str(pdf))

    assert pdf.exists()
    assert pdf.read_bytes().startswith(b"%PDF")
    assert VAGA_INVENTADA.casefold() not in carta.casefold()


def test_carta_sem_contexto_continua_400(main_chat, monkeypatch):
    monkeypatch.setattr(main_chat, "_use_mongodb_embeddings", lambda: False)
    monkeypatch.setattr(main_chat, "_build_user_retriever", lambda _user_id: None)

    with pytest.raises(HTTPException) as exc:
        main_chat.generate_cover_letter(EMPRESA, "user-1")

    assert exc.value.status_code == 400
    assert "Embeddings do usuario nao encontrados" in str(exc.value.detail)


def test_empresa_vazia_na_geracao_continua_400(main_chat):
    with pytest.raises(HTTPException) as exc:
        main_chat.generate_cover_letter("   ", "user-1")

    assert exc.value.status_code == 400
    assert exc.value.detail == "Nome da empresa nao pode ser vazio"
