"""Catálogo Fase 2 — Cliente CRM, herramientas atómicas, prompt y candados en Nea.

Verifica:
- Activación estricta solo cuando `context.catalog` existe y tiene ítems.
- Capacidades independientes por tipo de adjunto (`supportsImages` vs `supportsDocuments`).
- Conversión determinista de `precio_max` a centavos (`maxPriceCents`).
- Confirmaciones verificadas por recurso individual (ficha/imagen vs PDF).
- Cero impacto cuando el tenant no tiene catálogo publicado.
"""
from __future__ import annotations

import json
import httpx
import pytest
import respx

from app.crm import CrmConflict, CrmError
from app.crm_brains import BrainsCrmClient
from app.tools import (
    MAX_CATALOGO_ENVIOS_POR_TURNO,
    ToolRuntime,
    catalogo_del_contexto,
    con_catalogo,
)
from tests.conftest import make_ctx


CATALOGO_WA = {
    "publicUrl": "https://dev.aliantiscrm.com/catalogo/clinica-bogota",
    "totalItems": 4,
    "currency": "COP",
    "supportsImages": True,
    "supportsDocuments": True,
    "categories": [
        {"id": "ccat_consultas", "name": "Consultas"},
        {"id": "ccat_productos", "name": "Productos"},
    ],
    "hasUncategorized": True,
}


def _nombres(schemas):
    return {t["function"]["name"] for t in schemas or []}


def _runtime(catalogo=CATALOGO_WA):
    ctx = make_ctx()
    conv = type("Conv", (), {"id": 1, "greeted": True, "phase": "descubrimiento"})()
    return ctx, ToolRuntime(ctx, conv, "cv_cat_1", catalogo=catalogo)


# ---------------------------------------------------- catalogo_del_contexto & con_catalogo


def test_catalogo_del_contexto_valida_y_sanitiza():
    assert catalogo_del_contexto(None) is None
    assert catalogo_del_contexto({}) is None
    assert catalogo_del_contexto({"catalog": None}) is None
    assert catalogo_del_contexto({"catalog": {"publicUrl": "https://x.co/c", "totalItems": 0}}) is None
    assert catalogo_del_contexto({"catalog": {"publicUrl": "javascript:alert(1)", "totalItems": 3}}) is None

    limpio = catalogo_del_contexto({"catalog": CATALOGO_WA})
    assert limpio is not None
    assert limpio["publicUrl"] == CATALOGO_WA["publicUrl"]
    assert limpio["currency"] == "COP"
    assert limpio["supportsImages"] is True
    assert limpio["supportsDocuments"] is True
    assert limpio["categories"] == CATALOGO_WA["categories"]
    assert limpio["hasUncategorized"] is True


def test_con_catalogo_respeta_capacidades_por_tipo_de_adjunto():
    # Sin catálogo -> lista intacta
    base = [{"type": "function", "function": {"name": "handoff"}}]
    assert con_catalogo(base, None) == base

    # Canal solo texto (supportsImages=False, supportsDocuments=False) -> solo lectura
    solo_texto = {**CATALOGO_WA, "supportsImages": False, "supportsDocuments": False}
    assert _nombres(con_catalogo([], solo_texto)) == {
        "buscar_catalogo",
        "ver_producto_catalogo",
    }

    # Canal con imágenes pero SIN documentos -> solo ficha, sin PDF
    solo_img = {**CATALOGO_WA, "supportsImages": True, "supportsDocuments": False}
    assert _nombres(con_catalogo([], solo_img)) == {
        "buscar_catalogo",
        "ver_producto_catalogo",
        "enviar_ficha_catalogo",
    }

    # Canal con documentos pero SIN imágenes -> solo PDF, sin ficha
    solo_doc = {**CATALOGO_WA, "supportsImages": False, "supportsDocuments": True}
    assert _nombres(con_catalogo([], solo_doc)) == {
        "buscar_catalogo",
        "ver_producto_catalogo",
        "enviar_catalogo_pdf",
    }

    # Canal con ambos (WhatsApp) -> las 4 herramientas atómicas
    assert _nombres(con_catalogo([], CATALOGO_WA)) == {
        "buscar_catalogo",
        "ver_producto_catalogo",
        "enviar_ficha_catalogo",
        "enviar_catalogo_pdf",
    }


def test_schemas_no_incluyen_frase_de_envio_copiable():
    schemas = con_catalogo([], CATALOGO_WA)
    for s in schemas:
        desc = s["function"]["description"].lower()
        assert "te mandé" not in desc
        assert "te envié" not in desc


# ---------------------------------------------------- BrainsCrmClient HTTP contract


async def test_brains_client_catalog_endpoints(respx_mock):
    crm = BrainsCrmClient("http://crm.test", "secret-key", "clinica-bogota")
    crm.registrar_despacho("cv_1", "dsp_1")
    crm.supports_superado = True

    search_route = respx_mock.get("http://crm.test/api/brains/catalog").mock(
        return_value=httpx.Response(
            200,
            json={
                "publicUrl": CATALOGO_WA["publicUrl"],
                "filteredUrl": f"{CATALOGO_WA['publicUrl']}?categorias=ccat_consultas",
                "total": 1,
                "categories": CATALOGO_WA["categories"],
                "items": [{"id": "citm_1", "name": "Valoración"}],
            },
        )
    )
    res_search = await crm.buscar_catalogo(
        q="valoración",
        category_ids=["ccat_consultas", "ccat_productos"],
        kind="service",
        max_price_cents=15_000_000,
        limit=5,
    )
    assert res_search["total"] == 1
    req_params = dict(search_route.calls.last.request.url.params)
    assert req_params["q"] == "valoración"
    assert req_params["categoryIds"] == "ccat_consultas,ccat_productos"
    assert req_params["kind"] == "service"
    assert req_params["maxPriceCents"] == "15000000"
    assert req_params["limit"] == "5"

    respx_mock.get("http://crm.test/api/brains/catalog/citm_missing").mock(
        return_value=httpx.Response(
            404, json={"error": {"code": "not_found", "message": "No existe"}}
        )
    )
    with pytest.raises(CrmConflict) as exc_info:
        await crm.ver_producto_catalogo("citm_missing")
    assert exc_info.value.code == "not_found"

    share_route = respx_mock.post("http://crm.test/api/brains/catalog/share").mock(
        return_value=httpx.Response(
            201,
            json={
                "ok": True,
                "messageId": "msg_1",
                "status": "sent",
                "kind": "pdf",
                "label": "Catálogo PDF",
                "filename": "catalogo-clinica-bogota.pdf",
                "itemCount": 4,
            },
        )
    )
    res_share = await crm.compartir_catalogo(
        "cv_1", kind="pdf", category_ids=["ccat_consultas"], reenviar=True
    )
    assert res_share["messageId"] == "msg_1"
    sent_body = json.loads(share_route.calls.last.request.content)
    assert sent_body == {
        "dispatchId": "dsp_1",
        "conversationId": "cv_1",
        "kind": "pdf",
        "categoryIds": ["ccat_consultas"],
        "reenviar": True,
        "dropIfSuperseded": True,
    }

    # 422 item_without_image conserva payload['item']
    respx_mock.post("http://crm.test/api/brains/catalog/share").mock(
        return_value=httpx.Response(
            422,
            json={
                "error": {"code": "item_without_image", "message": "Sin foto"},
                "item": {
                    "id": "citm_2",
                    "name": "Control",
                    "priceFormatted": "$ 40.000",
                    "url": f"{CATALOGO_WA['publicUrl']}/citm_2",
                },
            },
        )
    )
    with pytest.raises(CrmConflict) as exc_img:
        await crm.compartir_catalogo("cv_1", kind="item", item_id="citm_2")
    assert exc_img.value.code == "item_without_image"
    assert exc_img.value.payload["item"]["url"].endswith("/citm_2")


# ---------------------------------------------------- ToolRuntime handlers


async def test_buscar_catalogo_convierte_precio_y_resuelve_categorias():
    ctx, rt = _runtime()
    capturado = {}

    async def fake_buscar(**kwargs):
        capturado.update(kwargs)
        return {
            "publicUrl": CATALOGO_WA["publicUrl"],
            "filteredUrl": f"{CATALOGO_WA['publicUrl']}?categorias=ccat_consultas",
            "total": 1,
            "categories": CATALOGO_WA["categories"],
            "items": [
                {
                    "id": "citm_1",
                    "kind": "service",
                    "name": "Valoración inicial",
                    "categoryName": "Consultas",
                    "priceFormatted": "$ 150.000",
                    "summary": "Evaluación personalizada",
                    "url": f"{CATALOGO_WA['publicUrl']}/citm_1",
                    "hasImage": True,
                }
            ],
        }

    ctx.crm.buscar_catalogo = fake_buscar
    out = await rt.execute(
        "buscar_catalogo",
        {
            "consulta": "valoracion",
            "categorias": ["consultas"],
            "tipo": "service",
            "precio_max": 200000,
        },
    )
    assert out["ok"] is True
    assert capturado["category_ids"] == ["ccat_consultas"]
    assert capturado["max_price_cents"] == 20_000_000
    assert capturado["kind"] == "service"
    assert out["filteredUrl"].endswith("?categorias=ccat_consultas")

    # Categoría inexistente se rechaza localmente sin tocar red (e incluye uncategorized si existe)
    bad = await rt.execute("buscar_catalogo", {"categorias": ["CategoriaInventada"]})
    assert bad["ok"] is False
    assert bad["error"] == "categoria_desconocida"
    assert "uncategorized" in bad["categorias_validas"]

    # Presupuesto negativo o no finito -> precio_invalido; presupuesto alto -> clamp seguro int4
    assert (await rt.execute("buscar_catalogo", {"precio_max": -100}))["error"] == "precio_invalido"
    assert (await rt.execute("buscar_catalogo", {"precio_max": float("inf")}))["error"] == "precio_invalido"
    await rt.execute("buscar_catalogo", {"precio_max": 30_000_000})
    assert capturado["max_price_cents"] == 2_147_483_647


async def test_envios_rastrean_exito_verificado_por_recurso_y_respetan_topes():
    ctx, rt = _runtime()
    llamadas = []

    async def fake_share(conv_id, **kwargs):
        llamadas.append(kwargs)
        if kwargs.get("item_id") == "citm_sin_foto":
            raise CrmConflict(
                "item_without_image",
                {
                    "item": {
                        "id": "citm_sin_foto",
                        "name": "Control telefónico",
                        "priceFormatted": "$ 40.000",
                        "url": f"{CATALOGO_WA['publicUrl']}/citm_sin_foto",
                    }
                },
            )
        if kwargs.get("item_id") == "citm_err":
            raise CrmError("502 meta down")
        if kwargs.get("kind") == "pdf" and kwargs.get("category_ids") == ["ccat_productos"]:
            raise CrmConflict("ya_enviado")
        return {
            "ok": True,
            "messageId": "msg_ok",
            "label": "Recurso enviado",
            "url": f"{CATALOGO_WA['publicUrl']}/citm_ok",
            "filename": "catalogo.pdf",
            "itemCount": 4,
        }

    ctx.crm.compartir_catalogo = fake_share

    # Fallo item_without_image -> NO marca enviada y devuelve enlace web
    r_no_img = await rt.execute("enviar_ficha_catalogo", {"item_id": "citm_sin_foto"})
    assert r_no_img["ok"] is False
    assert r_no_img["error"] == "sin_imagen"
    assert r_no_img["url"].endswith("/citm_sin_foto")
    assert rt.catalogo_fichas_enviadas == []

    # Fallo 502 CrmError -> NO marca enviada
    r_err = await rt.execute("enviar_ficha_catalogo", {"item_id": "citm_err"})
    assert r_err["ok"] is False
    assert rt.catalogo_fichas_enviadas == []

    # Ficha exitosa -> registra solo en catalogo_fichas_enviadas (NO en PDFs!)
    r_ficha = await rt.execute("enviar_ficha_catalogo", {"item_id": "citm_ok"})
    assert r_ficha["ok"] is True
    assert rt.catalogo_fichas_enviadas == ["citm_ok"]
    assert rt.catalogo_pdfs_enviados == []

    # Mismo ítem en el mismo turno -> deduplicado localmente sin otra llamada
    n_antes = len(llamadas)
    r_dup = await rt.execute("enviar_ficha_catalogo", {"item_id": "citm_ok"})
    assert r_dup["ok"] is True
    assert len(llamadas) == n_antes

    # PDF con categoría desconocida -> rechazado localmente sin llamar CRM
    r_bad_cat = await rt.execute("enviar_catalogo_pdf", {"categorias": ["NoExiste"]})
    assert r_bad_cat["ok"] is False
    assert r_bad_cat["error"] == "categoria_desconocida"
    assert rt.catalogo_pdfs_enviados == []

    # PDF ya_enviado -> NO marca enviado y explica que ya está arriba
    r_ya = await rt.execute("enviar_catalogo_pdf", {"categorias": ["Productos"]})
    assert r_ya["ok"] is False
    assert r_ya["error"] == "ya_enviado"
    assert "reenviar=true" in r_ya["detalle"]
    assert rt.catalogo_pdfs_enviados == []

    # PDF completo exitoso -> registra en catalogo_pdfs_enviados (llega al tope 2)
    r_pdf = await rt.execute("enviar_catalogo_pdf", {})
    assert r_pdf["ok"] is True
    assert rt.catalogo_pdfs_enviados == ["all"]
    assert (
        len(rt.catalogo_fichas_enviadas) + len(rt.catalogo_pdfs_enviados)
        == MAX_CATALOGO_ENVIOS_POR_TURNO
    )

    # 3er envío en el mismo turno -> tope local
    r_cap = await rt.execute("enviar_ficha_catalogo", {"item_id": "citm_otro"})
    assert r_cap["ok"] is False
    assert r_cap["error"] == "limite_de_envios"


async def test_canal_sin_imagenes_o_sin_documentos_bloquea_herramienta_correspondiente():
    _, rt_img_only = _runtime(
        {**CATALOGO_WA, "supportsImages": True, "supportsDocuments": False}
    )
    res_pdf = await rt_img_only.execute("enviar_catalogo_pdf", {})
    assert res_pdf["ok"] is False

    _, rt_doc_only = _runtime(
        {**CATALOGO_WA, "supportsImages": False, "supportsDocuments": True}
    )
    res_img = await rt_doc_only.execute("enviar_ficha_catalogo", {"item_id": "citm_1"})
    assert res_img["ok"] is False


# ---------------------------------------------------- Prompt & Candados (Task 4)


def test_lineas_catalogo_prompt_y_respeto_sector_pack():
    from app.profile import BusinessProfile
    from app.prompt import _lineas_catalogo, build_system_prompt
    from app.state import Conversation

    assert _lineas_catalogo(None) == []
    assert _lineas_catalogo({}) == []
    assert _lineas_catalogo({"catalog": {"publicUrl": "https://x.co/c", "totalItems": 0}}) == []

    texto_wa = " ".join(_lineas_catalogo({"catalog": CATALOGO_WA}))
    assert CATALOGO_WA["publicUrl"] in texto_wa
    assert "Consultas" in texto_wa
    assert "Productos" in texto_wa
    assert "buscar_catalogo" in texto_wa
    assert "enviar_ficha_catalogo" in texto_wa
    assert "enviar_catalogo_pdf" in texto_wa
    # Sin frases copiables de envío
    assert "te mandé" not in texto_wa.lower()
    assert "te envié" not in texto_wa.lower()

    solo_texto = {**CATALOGO_WA, "supportsImages": False, "supportsDocuments": False}
    texto_ig = " ".join(_lineas_catalogo({"catalog": solo_texto}))
    assert "enviar_ficha_catalogo" not in texto_ig
    assert "enviar_catalogo_pdf" not in texto_ig
    assert CATALOGO_WA["publicUrl"] in texto_ig

    # Sector pack estetica_salud se mantiene intacto junto con el catálogo
    profile = BusinessProfile(sector="estetica_salud")
    conv = Conversation(id=1, wa_identity="573001112233", greeted=True, phase="descubrimiento")
    prompt = build_system_prompt(profile=profile, context={"catalog": CATALOGO_WA}, conv=conv)
    assert "REGLAS DEL SECTOR" in prompt
    assert "CATÁLOGO DEL NEGOCIO" in prompt


def test_candados_catalogo_separan_pdf_de_ficha_y_aceptan_enlaces_web():
    from app.candados import (
        afirma_catalogo_ficha_enviada,
        afirma_catalogo_pdf_enviado,
    )

    # PDF detectado con precisión
    assert afirma_catalogo_pdf_enviado("Te envié el catálogo en PDF con los productos.") is True
    assert afirma_catalogo_pdf_enviado("Ahí te va el PDF del catálogo.") is True
    assert afirma_catalogo_pdf_enviado("¿Quieres que te envíe el catálogo en PDF?") is False
    assert afirma_catalogo_pdf_enviado("El PDF del catálogo que te mandé arriba tiene todo.") is False
    assert (
        afirma_catalogo_pdf_enviado(
            "Te comparto el catálogo web aquí: https://dev.aliantiscrm.com/catalogo/clinica-bogota"
        )
        is False
    )

    # Ficha/foto detectada con precisión y separada del PDF
    assert afirma_catalogo_ficha_enviada("Te mandé la foto del producto con su precio.") is True
    assert afirma_catalogo_ficha_enviada("Ahí te va la ficha de la limpieza facial.") is True
    assert afirma_catalogo_ficha_enviada("Te envié el catálogo en PDF.") is False
    assert afirma_catalogo_ficha_enviada("¿Te mando la foto del producto?") is False
    assert afirma_catalogo_ficha_enviada("La foto que te mandé arriba es esa.") is False
    assert (
        afirma_catalogo_ficha_enviada(
            "Aquí puedes ver la ficha en línea: https://dev.aliantiscrm.com/catalogo/clinica-bogota/citm_1"
        )
        is False
    )
    # Pero afirmar que envió una FOTO aunque pegue un enlace web sigue siendo falso
    assert (
        afirma_catalogo_ficha_enviada(
            "Te envié la foto del producto: https://dev.aliantiscrm.com/catalogo/clinica-bogota/citm_1"
        )
        is True
    )

    # Multi-línea y enlaces www. no deben disparar falso positivo en ficha web
    assert (
        afirma_catalogo_ficha_enviada(
            "Aquí te dejo la ficha de Valoración inicial:\nhttps://dev.aliantiscrm.com/catalogo/clinica/citm_1"
        )
        is False
    )
    assert (
        afirma_catalogo_ficha_enviada(
            "Aquí te dejo la ficha del producto: www.aliantiscrm.com/catalogo/clinica/citm_1"
        )
        is False
    )

    # Negaciones y ofertas condicionales no son falsas confirmaciones
    assert afirma_catalogo_pdf_enviado("No te envié el catálogo en PDF porque falló, pero mira el enlace.") is False
    assert afirma_catalogo_pdf_enviado("Por Instagram no te envío el PDF del catálogo, aquí tienes el enlace.") is False
    assert afirma_catalogo_pdf_enviado("Si quieres, te envío el catálogo en PDF.") is False
    assert afirma_catalogo_ficha_enviada("Si deseas te mando la foto del producto.") is False

    # Frases comunes en español/colombiano (enclíticos, compuesto, pasiva, dejo, adjunté)
    assert afirma_catalogo_pdf_enviado("Acabo de enviarte el catálogo en PDF.") is True
    assert afirma_catalogo_pdf_enviado("Te he enviado el catálogo en PDF.") is True
    assert afirma_catalogo_pdf_enviado("Listo, ya quedó enviado el catálogo en PDF.") is True
    assert afirma_catalogo_pdf_enviado("Te dejo el catálogo en PDF para que lo revises.") is True
    assert afirma_catalogo_pdf_enviado("Te adjunté el catálogo con los precios.") is True
    assert afirma_catalogo_ficha_enviada("Acabo de mandarte la foto del producto.") is True
    assert afirma_catalogo_ficha_enviada("Listo, ya se envió la foto del producto.") is True


def test_coordinacion_cruzada_documentos_respuestas_rapidas_y_catalogo():
    from app.turn import (
        _catalogo_ficha_no_enviada,
        _catalogo_pdf_no_enviado,
        _documento_no_enviado,
    )

    # 1. Negocio con documentos + catálogo envía documento (NO catálogo PDF) -> cero falso positivo
    _, rt_doc = _runtime()
    rt_doc.documentos = [{"id": "doc_1", "name": "Lista de precios"}]
    rt_doc.documentos_enviados = ["doc_1"]
    assert _catalogo_pdf_no_enviado("Listo, te envié el PDF con la lista de precios.", rt_doc) is False
    assert _catalogo_ficha_no_enviada("Listo, te envié la ficha técnica del equipo.", rt_doc) is False
    # Pero afirmar explícitamente «catálogo en PDF» sigue bloqueado!
    assert _catalogo_pdf_no_enviado("Listo, te envié el catálogo en PDF.", rt_doc) is True

    # 2. Negocio con quickReply con imagen + catálogo envía quickReply -> cero falso positivo en imagen de pago
    _, rt_qr = _runtime()
    rt_qr.respuestas = [{"id": "qr_1", "name": "Datos de pago", "hasImage": True}]
    rt_qr.respuestas_enviadas = ["qr_1"]
    assert _catalogo_ficha_no_enviada("Te envié la imagen con los datos de la cuenta.", rt_qr) is False
    # Pero afirmar foto de un producto sigue bloqueado!
    assert _catalogo_ficha_no_enviada("Te envié la foto del producto.", rt_qr) is True

    # 3. Negocio con documentos + catálogo envía catálogo PDF -> multi-oración NO permite bypass de folleto
    _, rt_multi = _runtime()
    rt_multi.documentos = [{"id": "doc_1", "name": "Folleto"}]
    rt_multi.catalogo_pdfs_enviados = ["all"]
    assert _documento_no_enviado("Te envié el catálogo en PDF.", rt_multi) is False
    assert _documento_no_enviado("Te envié el catálogo en PDF. También te mandé el folleto.", rt_multi) is True

    # 4. Negocio con documentos + catálogo envía ficha de catálogo -> «ficha técnica del producto» no dispara documento
    _, rt_ficha = _runtime()
    rt_ficha.documentos = [{"id": "doc_1", "name": "Folleto"}]
    rt_ficha.catalogo_fichas_enviadas = ["citm_1"]
    assert _documento_no_enviado("Te envié la ficha técnica del producto.", rt_ficha) is False


async def test_turno_bloquea_confirmacion_cruzada_ficha_vs_pdf_y_error_de_envio(respx_mock):
    from app.llm import LlmReply, ToolCall
    from app.main import create_app
    from tests.conftest import crm_context, despachar, mock_crm_basics

    async def _run_case(replies, share_fn, extra_context=None):
        ctx = make_ctx()
        rutas = mock_crm_basics(respx_mock)
        contexto = crm_context()
        contexto["catalog"] = CATALOGO_WA
        if extra_context:
            contexto.update(extra_context)
        rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
        ctx.crm.compartir_catalogo = share_fn
        ctx.llm.replies = list(replies)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
        ) as client:
            await despachar(client, ctx, esperar=True, text="mándame el catálogo")
        return ctx, rutas

    # Caso A: SOLO envió ficha con imagen, pero afirma haber enviado el PDF -> bloqueado y corregido
    async def ok_share(conv_id, **kwargs):
        return {"ok": True, "messageId": "msg_1", "label": "Valoración", "url": f"{CATALOGO_WA['publicUrl']}/citm_1"}

    ctx_a, rutas_a = await _run_case(
        [
            LlmReply(
                content=None,
                tool_calls=[ToolCall(id="c1", name="enviar_ficha_catalogo", arguments={"item_id": "citm_1"})],
            ),
            LlmReply(content="¡Listo! Te envié el catálogo en PDF con todos nuestros productos."),
            LlmReply(content="Ahí te dejé la ficha de Valoración con su precio. ¿Te gustaría agendar?"),
        ],
        ok_share,
    )
    # Hubo reintento de corrección (3 llamadas al LLM) y el mensaje final es el corregido
    assert len(ctx_a.llm.calls) == 3
    sent_a = json.loads(rutas_a["messages"].calls.last.request.content)["text"]
    assert "PDF" not in sent_a
    assert "Valoración" in sent_a

    # Caso B: SOLO envió PDF, pero afirma haber enviado la foto del producto -> bloqueado y corregido
    ctx_b, rutas_b = await _run_case(
        [
            LlmReply(
                content=None,
                tool_calls=[ToolCall(id="c2", name="enviar_catalogo_pdf", arguments={})],
            ),
            LlmReply(content="¡Listo! Te mandé la foto del producto con sus detalles."),
            LlmReply(content="Listo, ahí tienes el catálogo en PDF para que lo revises."),
        ],
        ok_share,
    )
    assert len(ctx_b.llm.calls) == 3
    sent_b = json.loads(rutas_b["messages"].calls.last.request.content)["text"]
    assert "foto" not in sent_b.lower()
    assert "PDF" in sent_b

    # Caso C: enviar_catalogo_pdf falla con CrmError, pero LLM afirma que lo envió -> bloqueado
    async def failing_share(conv_id, **kwargs):
        raise CrmError("502 meta down")

    ctx_c, rutas_c = await _run_case(
        [
            LlmReply(
                content=None,
                tool_calls=[ToolCall(id="c3", name="enviar_catalogo_pdf", arguments={})],
            ),
            LlmReply(content="¡Te envié el catálogo en PDF!"),
            LlmReply(content=f"No pude enviarlo como archivo, pero puedes verlo aquí: {CATALOGO_WA['publicUrl']}"),
        ],
        failing_share,
    )
    assert len(ctx_c.llm.calls) == 3
    sent_c = json.loads(rutas_c["messages"].calls.last.request.content)["text"]
    assert CATALOGO_WA["publicUrl"] in sent_c

    # Caso D: Negocio con documents Y catalog envía catálogo PDF -> NO hay falso positivo de _documento_no_enviado
    ctx_d, rutas_d = await _run_case(
        [
            LlmReply(
                content=None,
                tool_calls=[ToolCall(id="c4", name="enviar_catalogo_pdf", arguments={})],
            ),
            LlmReply(content="Listo, te envié el catálogo en PDF con nuestras opciones."),
        ],
        ok_share,
        extra_context={
            "documents": [
                {"id": "doc_1", "name": "Brochure corporativo", "whenToUse": "cuando pidan brochure", "departures": []}
            ]
        },
    )
    assert len(ctx_d.llm.calls) == 2
    sent_d = json.loads(rutas_d["messages"].calls.last.request.content)["text"]
    assert "PDF" in sent_d


async def test_turno_sin_catalogo_no_expone_herramientas_ni_reglas(respx_mock):
    from app.llm import LlmReply
    from app.main import create_app
    from tests.conftest import despachar, mock_crm_basics

    ctx = make_ctx()
    mock_crm_basics(respx_mock)
    ctx.llm.replies = [LlmReply(content="¡Hola! ¿En qué te ayudo?")]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
    ) as client:
        await despachar(client, ctx, esperar=True, text="hola")

    primera = ctx.llm.calls[0]
    nombres = _nombres(primera["tools"])
    assert "buscar_catalogo" not in nombres
    assert "ver_producto_catalogo" not in nombres
    assert "enviar_ficha_catalogo" not in nombres
    assert "enviar_catalogo_pdf" not in nombres
    assert "CATÁLOGO DEL NEGOCIO" not in primera["messages"][0]["content"]

