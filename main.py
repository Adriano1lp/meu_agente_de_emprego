from __future__ import annotations

import importlib
import json
import logging
import re
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.datastructures import MutableHeaders
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from auth import (
    create_access_token,
    decode_access_token,
    get_bearer_user_id,
    get_current_user_id,
)
from config import (
    APP_NAME,
    APP_VERSION,
    AUTH_MODE,
    PERSISTENCE_BACKEND,
    PUBLIC_BASE_URL,
    ensure_runtime_config,
    get_user_chroma_dir,
    get_user_cv_file,
    get_user_output_dir,
)
from cors_middleware import DynamicCORSMiddleware
from database.generated_file_names import caminho_pdf_proibido, is_safe_generated_file_name
from database.repository import (
    count_embedding_chunks,
    count_generated_files,
    create_generated_file,
    create_job_analysis_insight,
    create_processing_run,
    delete_embedding_chunks,
    get_latest_user_cv_metadata,
    get_latest_user_document_id,
    is_deleted_user,
    list_job_analysis_insights,
    user_owns_generated_file,
)
from services.main_chat import generate_cover_letter, pipeline_with_details
from services.main_carta import gerar_pdf_carta_apresentacao
from services.main_curriculo import gerar_pdf_profissional
from services.main_rag import rebuild_vectorstore_for_user
from services.auth_users import (
    accept_consent_for_user,
    accept_terms_for_user,
    authenticate_user,
    confirm_password_reset,
    get_outdated_consent_code,
    get_user_by_id,
    register_user,
    request_password_reset,
)
from services.account import delete_current_user, export_current_user
from services.billing import (
    consume_processar_quota,
    create_checkout_session,
    get_entitlement,
    handle_stripe_webhook,
    release_processar_quota,
    revert_processar_reservation,
)
from services.legal import get_legal_markdown
from services.development_plan import (
    DEFAULT_ANALYSIS_LIMIT,
    MAX_ANALYSIS_LIMIT,
    generate_development_plan,
    read_active_development_plan,
    read_development_plan_history,
    update_development_plan_item_status,
)
from services.object_storage import (
    get_bytes as get_object_bytes,
    put_file,
    user_object_key,
)
from services.structured_cv import (
    LIMITE_CORPO_BYTES,
    atualizar_cv_estruturado,
    criar_cv_estruturado,
    obter_cv_estruturado,
)
from services.user_data import (
    get_user_profile,
    save_manual_profile,
    save_user_cv,
    save_user_profile,
)
from services.refresh_rate_limit import (
    client_ip_for_refresh_limit,
    consume_refresh_rate_limit,
)
from services.web_session import (
    REFRESH_COOKIE_NAME,
    clear_refresh_cookie_header,
    cookie_session_requested,
    enforce_cookie_csrf,
    issue_web_session,
    logout_web_session,
    refresh_cookie_header,
    refresh_cookie_max_age,
    refresh_family_id,
    refresh_web_session,
)

ensure_runtime_config()

logger = logging.getLogger(__name__)

_MISSING_EMBEDDINGS_DETAIL = (
    "Curriculo nao esta pronto para analise. "
    "Embeddings do usuario nao encontrados. "
    "Envie o curriculo e execute POST /users/me/rebuild-embeddings antes de processar a vaga."
)
_EMBEDDINGS_FAILURE_REASON = "Nao foi possivel gerar os embeddings do curriculo"
_PROCESSAR_PARSE_FAILURE_DETAIL = (
    "Nao foi possivel interpretar a analise desta vaga. "
    "Ajuste o texto e tente novamente."
)
_PROCESSAR_INTERNAL_DETAIL = "Erro interno ao processar a vaga"
_EMPTY_CANDIDATE_CONTEXT_DETAIL = (
    "Nao foi possivel carregar o contexto do candidato para este usuario. "
    "Verifique o upload do curriculo e regenere os embeddings."
)
_INPUT_EXCEPTION_NAMES = frozenset({"OutputParserException"})

app = FastAPI(title=APP_NAME, version=APP_VERSION)

_EMPRESA_VAZIA = "Nome da empresa nao pode ser vazio"
_EMPRESA_LONGA = "Nome da empresa deve ter no maximo 100 caracteres"
_PDF_CAMINHO_INVALIDO = "Caminho de arquivo invalido"


def _detalhe_empresa_carta(exc: RequestValidationError) -> str | None:
    """400 string só para tamanho de empresa. Outros erros deste POST continuam 422."""
    erros = list(exc.errors())
    if len(erros) != 1:
        return None
    erro = erros[0]
    local = erro.get("loc") or ()
    if not local or local[-1] != "empresa":
        return None
    if erro.get("type") == "string_too_long":
        return _EMPRESA_LONGA
    if erro.get("type") == "string_too_short":
        return _EMPRESA_VAZIA
    return None


@app.exception_handler(RequestValidationError)
async def _validacao_da_requisicao(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    if request.method == "POST" and request.url.path == "/users/me/cover-letter":
        detalhe = _detalhe_empresa_carta(exc)
        if detalhe is not None:
            return JSONResponse(status_code=400, content={"detail": detalhe})
    return await request_validation_exception_handler(request, exc)

_AUTH_NO_STORE_PATHS = {
    "/auth/login",
    "/auth/register",
    "/auth/refresh",
    "/auth/logout",
    "/auth/me",
    "/users/me",
    "/users/me/cv/structured",
}


class _NoStoreAuthMiddleware:
    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") not in _AUTH_NO_STORE_PATHS:
            await self.app(scope, receive, send)
            return

        async def send_no_store(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_no_store)


app.add_middleware(DynamicCORSMiddleware)
app.add_middleware(_NoStoreAuthMiddleware)


class RequestData(BaseModel):
    texto: str = Field(min_length=1, max_length=20_000)


class CoverLetterRequest(BaseModel):
    """Empresa da carta avulsa. Strip e 1–100 caracteres; o 400 é tratado abaixo."""

    model_config = ConfigDict(str_strip_whitespace=True)

    empresa: str = Field(min_length=1, max_length=100)


class DevelopmentPlanGenerateRequest(BaseModel):
    limit: int = Field(default=DEFAULT_ANALYSIS_LIMIT, ge=1, le=MAX_ANALYSIS_LIMIT)
    replace_active: bool = False


class DevelopmentPlanItemStatusRequest(BaseModel):
    status: str


class UserProfileRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    nome_completo: str | None = None
    email: str | None = None
    telefone: str | None = None
    linkedin: str | None = None
    resumo_profissional: str | None = None
    habilidades: list[str] = Field(default_factory=list)
    idiomas: list[str] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    objetivos: list[str] = Field(default_factory=list)
    experiencias: list[str] = Field(default_factory=list)
    formacao: list[str] = Field(default_factory=list)


class ManualEducationRequest(BaseModel):
    instituicao: str
    curso: str
    grau: str | None = None
    ano_inicio: str | None = None
    ano_conclusao: str | None = None
    status: str | None = None
    detalhes: str | None = None


class ManualExperienceRequest(BaseModel):
    empresa: str
    cargo: str
    area: str | None = None
    data_inicio: str | None = None
    data_fim: str | None = None
    emprego_atual: bool = False
    atividades: str
    responsabilidades: str | None = None
    resultados: str | None = None
    ferramentas: str | None = None
    palavras_chave: str | None = None


class ManualProfileRequest(BaseModel):
    titulo_profissional: str | None = None
    resumo_profissional: str | None = None
    objetivos_profissionais: str | None = None
    senioridade: str | None = None
    modelo_trabalho: str | None = None
    disponibilidade: str | None = None
    formacoes: list[ManualEducationRequest] = Field(default_factory=list)
    experiencias: list[ManualExperienceRequest] = Field(default_factory=list)
    habilidades_tecnicas: list[str] = Field(default_factory=list)
    ferramentas: list[str] = Field(default_factory=list)
    idiomas: list[str] = Field(default_factory=list)
    certificacoes: list[str] = Field(default_factory=list)
    projetos: list[str] = Field(default_factory=list)
    atividades_complementares: list[str] = Field(default_factory=list)


def _has_profile_content(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())

    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)

    return value is not None


def _build_profile_payload(profile: UserProfileRequest) -> dict[str, Any]:
    payload = profile.model_dump(exclude_none=True, exclude_unset=True)
    return {
        field: value
        for field, value in payload.items()
        if _has_profile_content(value)
    }


class AuthRegisterRequest(BaseModel):
    display_name: str
    email: str
    password: str
    terms_accepted: bool | None = None
    terms_version: str | None = None
    privacy_accepted: bool | None = None
    privacy_version: str | None = None
    session: str | None = None


class AuthLoginRequest(BaseModel):
    email: str
    password: str
    session: str | None = None


class PasswordResetRequest(BaseModel):
    email: str


class PasswordResetConfirmRequest(BaseModel):
    token: str
    new_password: str


class TermsAcceptanceRequest(BaseModel):
    accepted: bool


class ConsentRequest(BaseModel):
    doc: str
    version: str


async def _read_optional_json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _read_authorization_header(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> str | None:
    return authorization


def _require_authorization_header(
    authorization: str | None = Depends(_read_authorization_header),
) -> str:
    if authorization is None:
        raise HTTPException(status_code=401, detail="Header Authorization obrigatorio")

    _, _, token = authorization.partition(" ")
    if not token.strip():
        raise HTTPException(status_code=401, detail="Authorization deve usar Bearer token")

    return token.strip()


def _raise_if_consent_outdated(user_id: str) -> None:
    code = get_outdated_consent_code(user_id)
    if code == "TERMS_OUTDATED":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "TERMS_OUTDATED",
                "message": "Termos de uso desatualizados. Reaceite a versao vigente.",
            },
        )
    if code == "PRIVACY_OUTDATED":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "PRIVACY_OUTDATED",
                "message": "Politica de privacidade desatualizada. Reaceite a versao vigente.",
            },
        )


def _require_terms_accepted(user_id: str = Depends(get_current_user_id)) -> str:
    return _enforce_active_consent(user_id)


def _require_jwt_terms_accepted(user_id: str = Depends(get_bearer_user_id)) -> str:
    return _enforce_active_consent(user_id)


def _enforce_active_consent(user_id: str) -> str:
    if is_deleted_user(user_id):
        raise HTTPException(status_code=401, detail="Usuario nao encontrado")
    _raise_if_consent_outdated(user_id)
    return user_id


def _require_delete_confirmation(payload: dict[str, Any]) -> None:
    if payload.get("confirm") != "DELETE":
        raise HTTPException(
            status_code=400,
            detail='Confirmacao obrigatoria. Envie {"confirm": "DELETE"}',
        )


@app.get("/health")
def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/auth/register")
def auth_register(
    payload: AuthRegisterRequest,
    x_mae_client: str | None = Header(default=None, alias="X-MAE-Client"),
    origin: str | None = Header(default=None, alias="Origin"),
    x_mae_csrf: str | None = Header(default=None, alias="X-MAE-CSRF"),
) -> Response:
    cookie_mode = cookie_session_requested(payload.session, x_mae_client)
    if cookie_mode:
        enforce_cookie_csrf(origin, x_mae_csrf)
    user = register_user(
        display_name=payload.display_name,
        email=payload.email,
        password=payload.password,
        terms_accepted=payload.terms_accepted,
        terms_version=payload.terms_version,
        privacy_accepted=payload.privacy_accepted,
        privacy_version=payload.privacy_version,
    )
    return _auth_session_response(user, cookie_mode=cookie_mode)


@app.post("/auth/login")
def auth_login(
    payload: AuthLoginRequest,
    x_mae_client: str | None = Header(default=None, alias="X-MAE-Client"),
    origin: str | None = Header(default=None, alias="Origin"),
    x_mae_csrf: str | None = Header(default=None, alias="X-MAE-CSRF"),
) -> Response:
    cookie_mode = cookie_session_requested(payload.session, x_mae_client)
    if cookie_mode:
        enforce_cookie_csrf(origin, x_mae_csrf)
    user = authenticate_user(payload.email, payload.password)
    return _auth_session_response(user, cookie_mode=cookie_mode)


@app.post("/auth/refresh")
def auth_refresh(
    request: Request,
    origin: str | None = Header(default=None, alias="Origin"),
    x_mae_csrf: str | None = Header(default=None, alias="X-MAE-CSRF"),
) -> Response:
    enforce_cookie_csrf(origin, x_mae_csrf)
    retry_after = consume_refresh_rate_limit(
        client_ip=client_ip_for_refresh_limit(request),
        family_id=refresh_family_id(request.cookies.get(REFRESH_COOKIE_NAME)),
    )
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Muitas tentativas de refresh",
            headers={"Retry-After": str(retry_after)},
        )
    try:
        body, raw_token = refresh_web_session(request.cookies.get(REFRESH_COOKIE_NAME))
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        response = JSONResponse(
            status_code=401,
            content={"detail": "Sessao invalida"},
        )
        response.headers.append("set-cookie", clear_refresh_cookie_header())
        return response

    response = JSONResponse(body)
    response.headers.append(
        "set-cookie",
        refresh_cookie_header(raw_token, refresh_cookie_max_age()),
    )
    return response


@app.post("/auth/logout")
def auth_logout(
    request: Request,
    origin: str | None = Header(default=None, alias="Origin"),
    x_mae_csrf: str | None = Header(default=None, alias="X-MAE-CSRF"),
) -> Response:
    enforce_cookie_csrf(origin, x_mae_csrf)
    logout_web_session(request.cookies.get(REFRESH_COOKIE_NAME))
    response = Response(status_code=204)
    response.headers.append("set-cookie", clear_refresh_cookie_header())
    return response


def _auth_session_response(user: dict[str, Any], *, cookie_mode: bool) -> Response:
    if not cookie_mode:
        token = create_access_token(
            user_id=user["user_id"],
            email=user["email"],
            display_name=user["display_name"],
        )
        return JSONResponse(
            {
                "access_token": token,
                "token_type": "bearer",
                "user": user,
            }
        )

    body, raw_token = issue_web_session(user)
    response = JSONResponse(body)
    response.headers.append(
        "set-cookie",
        refresh_cookie_header(raw_token, refresh_cookie_max_age()),
    )
    return response


@app.post("/auth/password-reset/request")
def auth_password_reset_request(payload: PasswordResetRequest) -> dict[str, Any]:
    return request_password_reset(payload.email)


@app.post("/auth/password-reset/confirm")
def auth_password_reset_confirm(payload: PasswordResetConfirmRequest) -> dict[str, str]:
    return confirm_password_reset(payload.token, payload.new_password)


@app.get("/auth/me")
def auth_me(authorization: str = Depends(_require_authorization_header)) -> dict[str, Any]:
    payload = decode_access_token(authorization)
    user_id = payload.get("user_id") or payload.get("sub")
    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(status_code=401, detail="Token sem usuario valido")

    if is_deleted_user(user_id):
        raise HTTPException(status_code=401, detail="Usuario nao encontrado")

    user = get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Usuario nao encontrado")

    _raise_if_consent_outdated(user_id)
    return user


@app.get("/users/me")
def get_current_user(user_id: str = Depends(_require_terms_accepted)) -> dict[str, Any]:
    user = get_user_by_id(user_id)
    response = {
        "user_id": user_id,
        "auth_mode": AUTH_MODE,
        "terms_accepted": bool(user.get("terms_accepted")) if user else False,
        "terms_accepted_at": user.get("terms_accepted_at") if user else None,
        "terms_version": user.get("terms_version") if user else None,
        "privacy_accepted": bool(user.get("privacy_accepted")) if user else False,
        "privacy_accepted_at": user.get("privacy_accepted_at") if user else None,
        "privacy_version": user.get("privacy_version") if user else None,
        "plan": user.get("plan") if user else "free",
        "subscription_status": user.get("subscription_status") if user else "none",
    }
    if user:
        response["email"] = user["email"]
        response["display_name"] = user["display_name"]
    return response


@app.get("/legal/terms")
def read_legal_terms(version: str = Query(...)) -> PlainTextResponse:
    return PlainTextResponse(
        get_legal_markdown("terms", version),
        media_type="text/markdown; charset=utf-8",
    )


@app.get("/legal/privacy")
def read_legal_privacy(version: str = Query(...)) -> PlainTextResponse:
    return PlainTextResponse(
        get_legal_markdown("privacy", version),
        media_type="text/markdown; charset=utf-8",
    )


@app.post("/consent")
def accept_consent(
    payload: ConsentRequest,
    user_id: str = Depends(get_current_user_id),
) -> dict[str, Any]:
    return accept_consent_for_user(
        user_id,
        doc=payload.doc,
        version=payload.version,
    )


@app.post("/users/me/terms/accept")
def accept_current_user_terms(
    payload: TermsAcceptanceRequest,
    user_id: str = Depends(get_current_user_id),
) -> dict[str, Any]:
    if not payload.accepted:
        raise HTTPException(status_code=400, detail="Aceite do termo de uso obrigatorio")
    return accept_terms_for_user(user_id)


@app.get("/billing/me")
def read_billing_entitlement(
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    entitlement = get_entitlement(user_id)
    return {
        "plan": entitlement["plan"],
        "subscription_status": entitlement["subscription_status"],
        "used": entitlement["used"],
        "limit": entitlement["limit"],
        "period": entitlement["period"],
        "period_end": entitlement["period_end"],
        "remaining": entitlement["remaining"],
    }


@app.post("/billing/checkout")
def create_billing_checkout(
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, str]:
    return create_checkout_session(user_id)


@app.post("/billing/webhook")
async def billing_webhook(
    request: Request,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
) -> dict[str, Any]:
    payload = await request.body()
    return handle_stripe_webhook(payload, stripe_signature)


@app.get("/users/me/export")
def export_current_user_data(
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    return export_current_user(user_id)


@app.delete("/users/me")
async def delete_current_user_account(
    request: Request,
    user_id: str = Depends(get_current_user_id),
) -> dict[str, Any]:
    if is_deleted_user(user_id):
        raise HTTPException(status_code=401, detail="Usuario nao encontrado")
    _require_delete_confirmation(await _read_optional_json_body(request))
    return delete_current_user(user_id)


@app.post("/users/me/upload-cv")
def upload_cv(
    file: UploadFile = File(...),
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    saved = save_user_cv(file, user_id)
    try:
        embeddings = rebuild_vectorstore_for_user(user_id)
    except Exception as exc:
        _log_cv_embedding_failure(exc)
        _invalidate_user_embeddings(user_id)
        return _public_upload_cv_response(_upload_cv_without_embeddings(saved))

    if not _user_has_embeddings(user_id):
        logger.error("Embeddings ausentes apos rebuild de CV")
        _invalidate_user_embeddings(user_id)
        return _public_upload_cv_response(_upload_cv_without_embeddings(saved))

    return _public_upload_cv_response({
        **saved,
        "embeddings": embeddings,
        "has_cv": True,
        "has_embeddings": True,
        "ready_for_analysis": True,
    })


_CONTENT_LENGTH_DIGITOS = re.compile(r"^[0-9]+$")


def _recusar_content_length_cv_estruturado(request: Request) -> None:
    declarado = request.headers.get("content-length")
    if declarado is None:
        return
    texto = declarado.strip()
    if not _CONTENT_LENGTH_DIGITOS.fullmatch(texto):
        raise HTTPException(status_code=400, detail="Content-Length invalido")
    if int(texto) > LIMITE_CORPO_BYTES:
        raise HTTPException(status_code=413, detail="Corpo excede 64 KB")


async def _ler_corpo_cv_estruturado(request: Request) -> bytes:
    """Le o corpo somando os bytes e corta em 64 KB sem consumir o restante."""
    _recusar_content_length_cv_estruturado(request)
    total = 0
    pedacos: list[bytes] = []
    async for pedaco in request.stream():
        if not pedaco:
            continue
        total += len(pedaco)
        if total > LIMITE_CORPO_BYTES:
            raise HTTPException(status_code=413, detail="Corpo excede 64 KB")
        pedacos.append(pedaco)
    return b"".join(pedacos)


@app.post("/users/me/cv/structured", status_code=201)
async def create_structured_cv(
    request: Request,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    return criar_cv_estruturado(user_id, await _ler_corpo_cv_estruturado(request))


@app.put("/users/me/cv/structured")
async def update_structured_cv(
    request: Request,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    return atualizar_cv_estruturado(user_id, await _ler_corpo_cv_estruturado(request))


@app.get("/users/me/cv/structured")
def read_structured_cv(
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    return obter_cv_estruturado(user_id)


@app.get("/users/me/cv")
def read_current_user_cv(user_id: str = Depends(_require_terms_accepted)) -> dict[str, Any]:
    cv = get_latest_user_cv_metadata(user_id)
    if cv is None:
        raise HTTPException(status_code=404, detail="Curriculo nao encontrado")
    return cv


@app.post("/users/me/profile")
def upsert_profile(
    profile: UserProfileRequest,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    profile_payload = _build_profile_payload(profile)
    if not profile_payload:
        raise HTTPException(status_code=400, detail="Perfil nao pode ser vazio")

    return save_user_profile(profile_payload, user_id)


@app.get("/users/me/profile")
def read_profile(user_id: str = Depends(_require_terms_accepted)) -> dict[str, Any]:
    profile = get_user_profile(user_id)
    if not profile:
        return {
            "user_id": user_id,
            "exists": False,
            "profile": None,
        }

    return {
        "user_id": user_id,
        "exists": True,
        **profile,
    }


@app.post("/users/me/manual-profile")
def create_manual_profile(
    profile: ManualProfileRequest,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    summary_or_goal = " ".join(
        value.strip()
        for value in (profile.resumo_profissional, profile.objetivos_profissionais)
        if value and value.strip()
    )
    if len(summary_or_goal) < 30:
        raise HTTPException(
            status_code=400,
            detail="Informe um resumo profissional ou objetivo com pelo menos 30 caracteres",
        )
    if not profile.formacoes and not profile.experiencias:
        raise HTTPException(
            status_code=400,
            detail="Informe pelo menos uma formacao ou experiencia profissional",
        )
    for education in profile.formacoes:
        if not education.instituicao.strip() or not education.curso.strip():
            raise HTTPException(
                status_code=400,
                detail="Informe instituicao e curso em todas as formacoes",
            )
    for experience in profile.experiencias:
        if not experience.empresa.strip() or not experience.cargo.strip():
            raise HTTPException(
                status_code=400,
                detail="Informe empresa e cargo em todas as experiencias",
            )
        if len(experience.atividades.strip()) < 20:
            raise HTTPException(
                status_code=400,
                detail="Descreva as principais atividades da experiencia com pelo menos 20 caracteres",
            )

    payload = profile.model_dump(exclude_none=True)
    saved = save_manual_profile(payload, user_id)
    embeddings = _public_embeddings_response(rebuild_vectorstore_for_user(user_id))
    return {
        **_without_hidden_fields(saved, _MANUAL_PROFILE_HIDDEN_FIELDS),
        "embeddings": embeddings,
        "ready_for_analysis": True,
    }


@app.get("/users/me/status")
def read_user_status(user_id: str = Depends(_require_terms_accepted)) -> dict[str, Any]:
    cv_file = get_user_cv_file(user_id)
    chroma_dir = get_user_chroma_dir(user_id)
    output_dir = get_user_output_dir(user_id)
    profile = get_user_profile(user_id)
    has_cv = cv_file.exists() or get_latest_user_document_id(user_id) is not None
    has_embeddings = _user_has_embeddings(user_id, chroma_dir)
    entitlement = get_entitlement(user_id)

    return {
        "user_id": user_id,
        "has_cv": has_cv,
        "has_profile": profile is not None,
        "has_embeddings": has_embeddings,
        "generated_files": max(
            count_generated_files(user_id),
            len([item for item in output_dir.iterdir() if item.is_file()]),
        ),
        "plan": entitlement["plan"],
        "used": entitlement["used"],
        "limit": entitlement["limit"],
        "remaining": entitlement["remaining"],
        "period": entitlement["period"],
        "subscription_status": entitlement["subscription_status"],
    }


@app.post("/users/me/rebuild-embeddings")
def rebuild_embeddings(user_id: str = Depends(_require_terms_accepted)) -> dict[str, Any]:
    return _public_embeddings_response(rebuild_vectorstore_for_user(user_id))


_FILE_NOT_FOUND_DETAIL = "Arquivo nao encontrado"


@app.get("/users/me/files/{file_name:path}")
def download_user_file(
    file_name: str,
    user_id: str = Depends(_require_jwt_terms_accepted),
) -> Response:
    # Rejeita '.', '..' e segmento vazio antes de banco, disco ou object storage.
    if caminho_pdf_proibido(file_name):
        raise HTTPException(status_code=400, detail=_PDF_CAMINHO_INVALIDO)

    if not is_safe_generated_file_name(file_name) or not user_owns_generated_file(
        user_id,
        file_name,
    ):
        raise HTTPException(status_code=404, detail=_FILE_NOT_FOUND_DETAIL)

    try:
        file_bytes = _read_owned_generated_pdf(user_id, file_name)
    except Exception as exc:
        logger.error(
            "Falha ao ler PDF gerado error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(status_code=404, detail=_FILE_NOT_FOUND_DETAIL) from None

    if file_bytes is None:
        raise HTTPException(status_code=404, detail=_FILE_NOT_FOUND_DETAIL)

    return Response(
        content=file_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{file_name}"'},
    )


@app.get("/users/me/gap-history")
def read_gap_history(
    user_id: str = Depends(_require_terms_accepted),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return {
        "items": list_job_analysis_insights(user_id, limit=limit, offset=offset),
        "limit": limit,
        "offset": offset,
    }


@app.post("/users/me/development-plan/generate")
def generate_user_development_plan(
    payload: DevelopmentPlanGenerateRequest,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    return generate_development_plan(
        user_id=user_id,
        limit=payload.limit,
        replace_active=payload.replace_active,
    )


@app.get("/users/me/development-plan/active")
def read_user_active_development_plan(
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    plan = read_active_development_plan(user_id)
    return {
        "exists": plan is not None,
        "plan": plan,
    }


@app.get("/users/me/development-plans")
def read_user_development_plans(
    user_id: str = Depends(_require_terms_accepted),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return {
        "items": read_development_plan_history(
            user_id=user_id,
            limit=limit,
            offset=offset,
        ),
        "limit": limit,
        "offset": offset,
    }


@app.patch("/users/me/development-plan/{pdi_id}/items/{item_id}")
def update_user_development_plan_item(
    pdi_id: str,
    item_id: str,
    payload: DevelopmentPlanItemStatusRequest,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    return update_development_plan_item_status(
        user_id=user_id,
        pdi_id=pdi_id,
        item_id=item_id,
        status=payload.status,
    )


@app.post("/processar")
def processar(
    request_data: RequestData,
    request: Request,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, Any]:
    texto_entrada = request_data.texto.strip()
    if not texto_entrada:
        raise HTTPException(status_code=400, detail="Texto nao pode ser vazio")

    if not _user_has_embeddings(user_id):
        raise HTTPException(status_code=400, detail=_MISSING_EMBEDDINGS_DETAIL)

    if int(get_entitlement(user_id)["remaining"]) <= 0:
        consume_processar_quota(user_id)

    preloaded_context, deferred_error = _probe_candidate_context(texto_entrada, user_id)

    reservation = consume_processar_quota(user_id)
    quota_period = str(reservation["period"])
    quota_reserved = True
    refund_quota = False
    undo_reservation = False
    try:
        if deferred_error is not None:
            raise deferred_error
        if preloaded_context is None:
            pipeline_result = pipeline_with_details(texto_entrada, user_id)
        else:
            pipeline_result = pipeline_with_details(
                texto_entrada,
                user_id,
                contexto=preloaded_context,
            )
        resposta_usuario = str(pipeline_result["resposta_usuario"])
        match_score = _safe_int(pipeline_result.get("match_score"))

        if not bool(pipeline_result.get("should_generate_curriculum", True)):
            processing_run_id = create_processing_run(
                {
                    "user_id": user_id,
                    "input_text": texto_entrada,
                    "job_data": pipeline_result.get("vaga"),
                    "matching": pipeline_result.get("matching"),
                    "optimization": pipeline_result.get("otimizacao"),
                    "response_text": resposta_usuario,
                    "status": "completed",
                    "error_message": None,
                    "completed_at": _utc_now_iso(),
                },
            )
            _create_gap_history_from_pipeline(
                user_id=user_id,
                processing_run_id=processing_run_id,
                input_text=texto_entrada,
                pipeline_result=pipeline_result,
                match_score=match_score,
                status="completed",
                generation_blocked=True,
                blocked_reason="low_match_score",
            )
            response = {
                "texto_resposta": resposta_usuario,
                "pdf_url": None,
                "user_id": user_id,
                "match_score": match_score,
                "pdf_generated": False,
                "generation_blocked": True,
                "blocked_reason": "low_match_score",
            }
        else:
            curriculo_otimizado = str(pipeline_result["curriculo"])
            nome_arquivo = f"{uuid.uuid4()}.pdf"
            caminho_pdf, object_key = _persist_generated_pdf(
                user_id,
                nome_arquivo,
                lambda path: gerar_pdf_profissional(curriculo_otimizado, str(path)),
            )
            quota_reserved = False

            pdf_url = _build_public_file_url(request, nome_arquivo)
            processing_run_id = create_processing_run(
                {
                    "user_id": user_id,
                    "input_text": texto_entrada,
                    "job_data": pipeline_result.get("vaga"),
                    "matching": pipeline_result.get("matching"),
                    "optimization": pipeline_result.get("otimizacao"),
                    "response_text": resposta_usuario,
                    "status": "completed",
                    "error_message": None,
                    "completed_at": _utc_now_iso(),
                },
            )
            create_generated_file(
                {
                    "user_id": user_id,
                    "processing_run_id": processing_run_id,
                    "file_name": nome_arquivo,
                    "file_path": str(caminho_pdf),
                    "object_key": object_key,
                    "public_url": pdf_url,
                    "media_type": "application/pdf",
                    "bytes_size": caminho_pdf.stat().st_size if caminho_pdf.exists() else None,
                },
            )
            _create_gap_history_from_pipeline(
                user_id=user_id,
                processing_run_id=processing_run_id,
                input_text=texto_entrada,
                pipeline_result=pipeline_result,
                match_score=match_score,
                status="completed",
                generation_blocked=False,
                blocked_reason=None,
            )

            response = {
                "texto_resposta": resposta_usuario,
                "pdf_url": pdf_url,
                "user_id": user_id,
                "match_score": match_score,
                "pdf_generated": True,
                "generation_blocked": False,
            }
        quota_reserved = False
        return response
    except HTTPException as exc:
        if quota_reserved and _is_empty_candidate_context(exc):
            undo_reservation = True
        raise
    except Exception as exc:
        if _processar_failure_kind(exc) == "provider":
            refund_quota = True
        create_processing_run(
            {
                "user_id": user_id,
                "input_text": texto_entrada,
                "job_data": None,
                "matching": None,
                "optimization": None,
                "response_text": None,
                "status": "failed",
                "error_message": str(exc),
                "completed_at": _utc_now_iso(),
            },
        )
        if _processar_failure_kind(exc) == "input":
            raise HTTPException(
                status_code=422,
                detail=_PROCESSAR_PARSE_FAILURE_DETAIL,
            ) from exc
        raise HTTPException(
            status_code=500,
            detail=_PROCESSAR_INTERNAL_DETAIL,
        ) from exc
    finally:
        if quota_reserved and undo_reservation:
            _revert_processar_reservation_quietly(user_id, quota_period)
        elif quota_reserved and refund_quota:
            _release_processar_quota_quietly(user_id, quota_period)


@app.post("/users/me/cover-letter")
def generate_user_cover_letter(
    payload: CoverLetterRequest,
    request: Request,
    user_id: str = Depends(_require_terms_accepted),
) -> dict[str, str]:
    empresa = payload.empresa

    try:
        carta = generate_cover_letter(empresa, user_id)

        nome_arquivo = f"carta-apresentacao-{uuid.uuid4()}.pdf"
        caminho_pdf, object_key = _persist_generated_pdf(
            user_id,
            nome_arquivo,
            lambda path: gerar_pdf_carta_apresentacao(carta, str(path)),
        )

        pdf_url = _build_public_file_url(request, nome_arquivo)
        processing_run_id = create_processing_run(
            {
                "user_id": user_id,
                "input_text": f"Carta de apresentacao para {empresa}",
                "job_data": {"empresa": empresa},
                "matching": None,
                "optimization": None,
                "response_text": carta,
                "status": "completed",
                "error_message": None,
                "completed_at": _utc_now_iso(),
            },
        )
        create_generated_file(
            {
                "user_id": user_id,
                "processing_run_id": processing_run_id,
                "file_name": nome_arquivo,
                "file_path": str(caminho_pdf),
                "object_key": object_key,
                "public_url": pdf_url,
                "media_type": "application/pdf",
                "bytes_size": caminho_pdf.stat().st_size if caminho_pdf.exists() else None,
            },
        )

        return {
            "texto_resposta": carta,
            "pdf_url": pdf_url,
            "user_id": user_id,
        }
    except HTTPException:
        raise
    except Exception as exc:
        create_processing_run(
            {
                "user_id": user_id,
                "input_text": f"Carta de apresentacao para {empresa}",
                "job_data": {"empresa": empresa},
                "matching": None,
                "optimization": None,
                "response_text": None,
                "status": "failed",
                "error_message": str(exc),
                "completed_at": _utc_now_iso(),
            },
        )
        raise HTTPException(
            status_code=500,
            detail="Erro interno ao gerar carta de apresentacao",
        ) from exc


def _user_has_embeddings(user_id: str, chroma_dir: Path | None = None) -> bool:
    if PERSISTENCE_BACKEND == "mongodb":
        return count_embedding_chunks(user_id) > 0
    directory = chroma_dir if chroma_dir is not None else get_user_chroma_dir(user_id)
    return directory.exists() and any(directory.iterdir())


_UPLOAD_CV_HIDDEN_FIELDS = frozenset({
    "cv_file",
    "original_file",
    "object_key",
    "extracted_text_object_key",
})
_MANUAL_PROFILE_HIDDEN_FIELDS = frozenset({"cv_file", "object_key"})
_EMBEDDING_HIDDEN_FIELDS = frozenset({"chroma_dir", "vector_store", "cv_file"})


def _without_hidden_fields(payload: dict[str, Any], hidden: frozenset[str]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in hidden}


def _public_embeddings_response(payload: dict[str, Any]) -> dict[str, Any]:
    return _without_hidden_fields(payload, _EMBEDDING_HIDDEN_FIELDS)


def _public_upload_cv_response(payload: dict[str, Any]) -> dict[str, Any]:
    body = _without_hidden_fields(payload, _UPLOAD_CV_HIDDEN_FIELDS)
    embeddings = body.get("embeddings")
    if isinstance(embeddings, dict):
        body["embeddings"] = _public_embeddings_response(embeddings)
    return body


def _upload_cv_without_embeddings(saved: dict[str, Any]) -> dict[str, Any]:
    return {
        **saved,
        "has_cv": True,
        "has_embeddings": False,
        "ready_for_analysis": False,
        "reason": _EMBEDDINGS_FAILURE_REASON,
    }


def _invalidate_user_embeddings(user_id: str) -> None:
    try:
        delete_embedding_chunks(user_id)
        chroma_dir = get_user_chroma_dir(user_id)
        for child in list(chroma_dir.iterdir()):
            if child.is_symlink():
                child.unlink()
            elif child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    except Exception as exc:
        logger.error(
            "Falha ao invalidar embeddings apos erro de upload error_type=%s",
            type(exc).__name__,
        )


def _log_cv_embedding_failure(exc: BaseException) -> None:
    if isinstance(exc, HTTPException):
        logger.error(
            "Falha ao gerar embeddings apos upload de CV error_type=HTTPException status_code=%s",
            exc.status_code,
        )
        return
    logger.error(
        "Falha ao gerar embeddings apos upload de CV error_type=%s",
        type(exc).__name__,
    )


def _optional_exception_types(module_name: str, *names: str) -> tuple[type[BaseException], ...]:
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError:
        return ()
    found: list[type[BaseException]] = []
    for name in names:
        value = getattr(module, name, None)
        if isinstance(value, type) and issubclass(value, BaseException):
            found.append(value)
    return tuple(found)


_PROVIDER_EXCEPTION_TYPES: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
    OSError,
    sqlite3.DatabaseError,
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
    httpx.HTTPStatusError,
    *_optional_exception_types(
        "openai",
        "APIConnectionError",
        "APITimeoutError",
        "APIStatusError",
        "RateLimitError",
        "InternalServerError",
    ),
    *_optional_exception_types("pymongo.errors", "PyMongoError"),
    *_optional_exception_types("botocore.exceptions", "BotoCoreError", "ClientError"),
)

_INPUT_EXCEPTION_TYPES: tuple[type[BaseException], ...] = (
    json.JSONDecodeError,
    ValidationError,
    *_optional_exception_types("langchain_core.exceptions", "OutputParserException"),
)


def _iter_exception_causes(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def _http_status_of(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_input_caused_failure(exc: BaseException) -> bool:
    if isinstance(exc, _INPUT_EXCEPTION_TYPES):
        return True
    return type(exc).__name__ in _INPUT_EXCEPTION_NAMES


def _is_provider_or_infra_failure(exc: BaseException) -> bool:
    if not isinstance(exc, _PROVIDER_EXCEPTION_TYPES):
        return False
    status = _http_status_of(exc)
    if isinstance(exc, httpx.HTTPStatusError) or status is not None:
        return status == 429 or (status is not None and status >= 500)
    return True


def _processar_failure_kind(exc: BaseException) -> str:
    saw_provider = False
    for current in _iter_exception_causes(exc):
        if _is_input_caused_failure(current):
            return "input"
        if _is_provider_or_infra_failure(current):
            saw_provider = True
    if saw_provider:
        return "provider"
    return "other"


def _release_processar_quota_quietly(user_id: str, period: str) -> None:
    try:
        release_processar_quota(user_id, period=period)
    except Exception as exc:
        logger.error(
            "Falha ao estornar cota de processar error_type=%s",
            type(exc).__name__,
        )


def _revert_processar_reservation_quietly(user_id: str, period: str) -> None:
    try:
        revert_processar_reservation(user_id, period=period)
    except Exception as exc:
        logger.error(
            "Falha ao reverter reserva de cota de processar error_type=%s",
            type(exc).__name__,
        )


def _empty_candidate_context_detail() -> str:
    import services.main_chat as main_chat

    detail = getattr(main_chat, "EMPTY_CANDIDATE_CONTEXT_DETAIL", None)
    if isinstance(detail, str) and detail.strip():
        return detail
    return _EMPTY_CANDIDATE_CONTEXT_DETAIL


def _is_empty_candidate_context(exc: HTTPException) -> bool:
    return exc.status_code == 400 and exc.detail == _empty_candidate_context_detail()


def _should_preload_candidate_context() -> bool:
    import services.main_chat as main_chat

    loader = getattr(main_chat, "load_candidate_context", None)
    real_pipeline = getattr(main_chat, "pipeline_with_details", None)
    if not callable(loader) or not callable(real_pipeline):
        return False
    return pipeline_with_details is real_pipeline


def _probe_candidate_context(
    texto: str,
    user_id: str,
) -> tuple[str | None, BaseException | None]:
    """Load context before reserving quota when the real pipeline is in use.

    An empty-context HTTP 400 propagates so the caller does not debit.
    Any other loader failure is returned and replayed after the reservation,
    so provider refunds and parse debits stay on the existing path.
    """
    if not _should_preload_candidate_context():
        return None, None

    import services.main_chat as main_chat

    try:
        context = main_chat.load_candidate_context(texto, user_id)
    except HTTPException as exc:
        if _is_empty_candidate_context(exc):
            raise
        return None, exc
    except Exception as exc:
        return None, exc

    if not isinstance(context, str) or not context.strip():
        raise HTTPException(status_code=400, detail=_empty_candidate_context_detail())
    return context, None


def _read_owned_generated_pdf(user_id: str, file_name: str) -> bytes | None:
    """Lê o PDF do dono. Não usa file_path/object_key gravados no banco."""
    if caminho_pdf_proibido(file_name):
        return None
    output_dir = get_user_output_dir(user_id).resolve()
    candidate = output_dir / file_name
    resolved = candidate.resolve()
    if resolved.parent != output_dir:
        return None
    if resolved.is_file():
        return resolved.read_bytes()
    return get_object_bytes(user_object_key(user_id, "outputs", file_name))


def _persist_generated_pdf(
    user_id: str,
    file_name: str,
    writer,
) -> tuple[Path, str]:
    caminho_pdf = get_user_output_dir(user_id) / file_name
    writer(caminho_pdf)
    object_key = user_object_key(user_id, "outputs", file_name)
    if caminho_pdf.exists():
        put_file(object_key, caminho_pdf, "application/pdf")
    return caminho_pdf, object_key


def _build_public_file_url(request: Request, file_name: str) -> str:
    if PUBLIC_BASE_URL:
        return f"{PUBLIC_BASE_URL}/users/me/files/{file_name}"

    return str(request.url_for("download_user_file", file_name=file_name))


def _utc_now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _create_gap_history_from_pipeline(
    *,
    user_id: str,
    processing_run_id: int | str,
    input_text: str,
    pipeline_result: dict[str, Any],
    match_score: int,
    status: str,
    generation_blocked: bool,
    blocked_reason: str | None,
) -> None:
    vaga = pipeline_result.get("vaga")
    matching = pipeline_result.get("matching")
    create_job_analysis_insight(
        {
            "user_id": user_id,
            "processing_run_id": processing_run_id,
            "job_title": _extract_job_title(vaga),
            "company_name": _extract_text_field(vaga, "empresa"),
            "job_summary": _summarize_text(input_text),
            "match_score": match_score,
            "strengths": _extract_list_field(matching, "pontos_fortes"),
            "critical_gaps": _extract_list_field(matching, "gaps_criticos"),
            "matching_skills": _extract_list_field(matching, "matching_skills"),
            "missing_skills": _extract_list_field(matching, "missing_skills"),
            "status": status,
            "generation_blocked": generation_blocked,
            "blocked_reason": blocked_reason,
            "source": "processar",
            "created_at": _utc_now_iso(),
        },
    )


def _extract_job_title(vaga: Any) -> str | None:
    for field_name in ("cargo", "titulo", "title", "job_title", "nivel"):
        value = _extract_text_field(vaga, field_name)
        if value and value != "Nao informado":
            return value
    return None


def _extract_text_field(source: Any, field_name: str) -> str | None:
    if isinstance(source, dict):
        value = source.get(field_name)
    else:
        value = getattr(source, field_name, None)

    if value is None:
        return None

    text = str(value).strip()
    return text or None


def _extract_list_field(source: Any, field_name: str) -> list[str]:
    if isinstance(source, dict):
        value = source.get(field_name)
    else:
        value = getattr(source, field_name, None)

    if not isinstance(value, list):
        return []

    return [str(item).strip() for item in value if str(item).strip()]


def _summarize_text(text: str, max_length: int = 500) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= max_length:
        return normalized
    return normalized[: max_length - 3].rstrip() + "..."
