"""Pruebas unitarias e integración ASGI para Cotizaciones Fase 2 (`nea-agent`)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from app.crm import CrmConflict, CrmError
from app.crm_brains import (
    BrainsCrmClient,
    RUTA_COTIZACIONES,
    RUTA_COTIZACIONES_SHARE,
)
from app.tools import (
    ToolRuntime,
    con_catalogo,
    con_consultar_fuente,
    con_cotizaciones,
    con_enviar_documento,
    con_enviar_respuesta_rapida,
    con_mover_etapa,
    cotizaciones_del_contexto,
    schema_crear_cotizacion,
    schema_gestionar_cotizacion,
    tool_schemas,
)

SAMPLE_TOKEN = "a" * 48
SAMPLE_URL = f"https://dev.aliantiscrm.com/cotizacion/{SAMPLE_TOKEN}"


def _sample_quotes_context(
    *,
    supports_documents: bool = True,
    recent: list[dict] | None = None,
    total_count: int | None = None,
) -> dict:
    rec = (
        recent
        if recent is not None
        else [
            {
                "id": "qt_1",
                "number": "COT-0001",
                "status": "sent",
                "effectiveStatus": "sent",
                "title": "Plan facial",
                "currency": "COP",
                "totalCents": 36_000_000,
                "totalFormatted": "$ 360.000",
                "validUntil": "2027-01-13",
                "publicUrl": SAMPLE_URL,
                "items": [
                    {
                        "itemId": "citm_1",
                        "name": "Limpieza facial profunda",
                        "quantity": 2,
                        "lineTotalFormatted": "$ 360.000",
                    }
                ],
            }
        ]
    )
    return {
        "quotes": {
            "currency": "COP",
            "defaultValidityDays": 15,
            "supportsDocuments": supports_documents,
            "totalCount": total_count if total_count is not None else len(rec),
            "recent": rec,
        }
    }


def _runtime(crm: object, *, quotes: dict | None = None) -> ToolRuntime:
    ctx = SimpleNamespace(
        crm=crm,
        settings=SimpleNamespace(agent_timezone="America/Bogota"),
        store=None,
    )
    conv = type("Conv", (), {"id": 1, "greeted": True, "phase": "descubrimiento"})()
    return ToolRuntime(
        ctx=ctx,
        conv=conv,
        crm_conversation_id="cv_1",
        cotizaciones=quotes,
    )


class TestContextoYSchemas:
    def test_cotizaciones_del_contexto_sanitiza_y_omite_invalido(self) -> None:
        assert cotizaciones_del_contexto({}) is None
        assert cotizaciones_del_contexto({"quotes": None}) is None
        assert cotizaciones_del_contexto({"quotes": {"currency": ""}}) is None

        parsed = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=True))
        assert parsed is not None
        assert parsed["currency"] == "COP"
        assert parsed["defaultValidityDays"] == 15
        assert parsed["supportsDocuments"] is True
        assert parsed["totalCount"] == 1
        assert len(parsed["recent"]) == 1
        assert parsed["recent"][0]["publicUrl"] == SAMPLE_URL

    def test_presupuesto_estricto_nivel_2a_menor_a_20_herramientas_en_peor_caso(self) -> None:
        base = tool_schemas(
            agenda_enabled=True,
            agenda_v2=True,
            coordination=True,
        )
        catalogo = {
            "publicUrl": "https://dev.aliantiscrm.com/catalogo/lumiere",
            "totalItems": 10,
            "currency": "COP",
            "supportsImages": True,
            "supportsDocuments": True,
            "categories": [{"id": "ccat_1", "name": "Consultas", "itemCount": 5}],
            "hasUncategorized": False,
        }
        cotizaciones = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=True))
        all_tools = con_mover_etapa(base, ["Calificado"])
        all_tools = con_consultar_fuente(
            all_tools,
            [{"id": "kb", "name": "KB", "whenToUse": "precios", "ifNotFound": "say"}],
        )
        all_tools = con_enviar_documento(
            all_tools,
            [{"id": "doc_1", "name": "Guía", "whenToUse": "info", "departures": []}],
        )
        all_tools = con_enviar_respuesta_rapida(
            all_tools,
            [{"id": "qr_1", "name": "Hola", "whenToUse": "pago", "hasImage": False}],
        )
        all_tools = con_catalogo(all_tools, catalogo)
        all_tools = con_cotizaciones(all_tools, cotizaciones)

        # Techo estricto Nivel 2A (< 20)
        assert len(all_tools) == 19
        assert len(all_tools) < 20

    def test_gating_sin_cotizaciones_y_por_capacidad_de_documentos(self) -> None:
        base = tool_schemas()
        assert con_cotizaciones(base, None) == base

        wa_cot = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=True))
        ig_cot = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=False))

        wa_tools = con_cotizaciones([], wa_cot)
        ig_tools = con_cotizaciones([], ig_cot)
        assert [t["function"]["name"] for t in wa_tools] == [
            "crear_cotizacion",
            "gestionar_cotizacion",
        ]
        assert [t["function"]["name"] for t in ig_tools] == [
            "crear_cotizacion",
            "gestionar_cotizacion",
        ]

        wa_acciones = wa_tools[1]["function"]["parameters"]["properties"]["accion"]["enum"]
        ig_acciones = ig_tools[1]["function"]["parameters"]["properties"]["accion"]["enum"]
        assert wa_acciones == ["buscar", "enviar_pdf"]
        assert ig_acciones == ["buscar"]

    def test_schema_crear_cotizacion_no_expone_precios_ni_descuentos_ni_frases_copiables(
        self,
    ) -> None:
        cot = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=True))
        assert cot is not None
        s_crear = schema_crear_cotizacion(cot)
        s_gest = schema_gestionar_cotizacion(cot)

        props = set(s_crear["function"]["parameters"]["properties"].keys())
        item_props = set(
            s_crear["function"]["parameters"]["properties"]["items"]["items"]["properties"].keys()
        )
        assert not (props & {"precio", "price", "price_cents", "descuento", "discount", "moneda", "currency"})
        assert not (item_props & {"precio", "price", "unit_price", "descuento", "discount", "custom"})

        combined_desc = (
            s_crear["function"]["description"] + " " + s_gest["function"]["description"]
        ).lower()
        assert "te mandé" not in combined_desc
        assert "te envié" not in combined_desc


class TestBrainsCrmClientCotizaciones:
    @pytest.mark.asyncio
    async def test_listar_crear_y_enviar_pdf_contratos_http(self) -> None:
        with respx.mock(base_url="http://crm.test") as router:
            client = BrainsCrmClient(
                base_url="http://crm.test",
                secret="sec",
                organization="lumiere-bogota",
            )
            client.registrar_despacho("cv_1", "dsp_1")
            client.supports_superado = True

            # GET /api/brains/quotes
            route_get = router.get(RUTA_COTIZACIONES).mock(
                return_value=httpx.Response(
                    200, json={"quotes": [{"id": "qt_old", "number": "COT-0001"}]}
                )
            )
            listed = await client.listar_cotizaciones("cv_1", q="COT-0001", status="sent", limit=5)
            assert listed["quotes"][0]["number"] == "COT-0001"
            assert route_get.calls[0].request.url.params["q"] == "COT-0001"
            assert route_get.calls[0].request.url.params["conversationId"] == "cv_1"

            # POST /api/brains/quotes (201)
            route_create = router.post(RUTA_COTIZACIONES).mock(
                return_value=httpx.Response(
                    201,
                    json={
                        "ok": True,
                        "quote": {"id": "qt_2", "number": "COT-0002", "publicUrl": SAMPLE_URL},
                    },
                )
            )
            created = await client.crear_cotizacion(
                "cv_1",
                items=[{"itemId": "citm_1", "quantity": 2}],
                titulo="Plan facial",
                reemplazar_quote_id="qt_1",
            )
            assert created["quote"]["number"] == "COT-0002"
            req_body = route_create.calls[0].request.content.decode()
            assert '"dispatchId":"dsp_1"' in req_body or '"dispatchId": "dsp_1"' in req_body
            assert '"replaceQuoteId":"qt_1"' in req_body or '"replaceQuoteId": "qt_1"' in req_body
            assert '"dropIfSuperseded":true' in req_body or '"dropIfSuperseded": true' in req_body

            # 422 item_without_price → CrmConflict con payload
            router.post(RUTA_COTIZACIONES).mock(
                return_value=httpx.Response(
                    422,
                    json={
                        "error": {"code": "item_without_price", "message": "Sin precio"},
                        "itemName": "Bono regalo",
                    },
                )
            )
            with pytest.raises(CrmConflict) as exc_info:
                await client.crear_cotizacion("cv_1", items=[{"itemId": "citm_np", "quantity": 1}])
            assert exc_info.value.code == "item_without_price"
            assert exc_info.value.payload.get("itemName") == "Bono regalo"

            # POST /api/brains/quotes/share (409 delivery_uncertain y 502 CrmError)
            router.post(RUTA_COTIZACIONES_SHARE).mock(
                return_value=httpx.Response(
                    409,
                    json={"error": {"code": "delivery_uncertain", "message": "Incierto"}},
                )
            )
            with pytest.raises(CrmConflict) as exc2:
                await client.enviar_cotizacion_pdf("cv_1", quote_id="qt_2")
            assert exc2.value.code == "delivery_uncertain"

            router.post(RUTA_COTIZACIONES_SHARE).mock(return_value=httpx.Response(502))
            with pytest.raises(CrmError):
                await client.enviar_cotizacion_pdf("cv_1", quote_id="qt_2")

            await client.aclose()


class TestToolRuntimeCotizaciones:
    @pytest.mark.asyncio
    async def test_crear_buscar_enviar_pdf_tracking_y_finalize_reply(self) -> None:
        crm = SimpleNamespace(
            listar_cotizaciones=AsyncMock(
                return_value={"quotes": [{"id": "qt_old", "number": "COT-0001", "effectiveStatus": "sent"}]}
            ),
            crear_cotizacion=AsyncMock(
                return_value={
                    "ok": True,
                    "quote": {
                        "id": "qt_new",
                        "number": "COT-0008",
                        "status": "issued",
                        "totalFormatted": "$ 360.000",
                        "validUntil": "2027-01-13",
                        "publicUrl": SAMPLE_URL,
                        "items": [{"name": "Limpieza facial", "quantity": 2, "lineTotalFormatted": "$ 360.000"}],
                    },
                }
            ),
            enviar_cotizacion_pdf=AsyncMock(
                return_value={
                    "ok": True,
                    "messageId": "msg_1",
                    "quoteId": "qt_new",
                    "number": "COT-0008",
                    "publicUrl": SAMPLE_URL,
                    "status": "sent",
                }
            ),
        )
        cot = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=True))
        rt = _runtime(crm, quotes=cot)

        # Validación local de ítems inválidos
        bad = await rt.execute("crear_cotizacion", {"items": []})
        assert bad["ok"] is False
        assert not rt.cotizaciones_creadas

        bad_qty = await rt.execute("crear_cotizacion", {"items": [{"item_id": "citm_1", "cantidad": 0}]})
        assert bad_qty["ok"] is False

        # Búsqueda de cotización antigua bajo demanda
        found = await rt.execute("gestionar_cotizacion", {"accion": "buscar", "q": "COT-0001"})
        assert found["ok"] is True
        assert found["cotizaciones"][0]["number"] == "COT-0001"
        assert not rt.cotizaciones_pdfs_enviados

        # Creación válida
        created = await rt.execute(
            "crear_cotizacion",
            {"items": [{"item_id": "citm_1", "cantidad": 2}], "titulo": "Plan"},
        )
        assert created["ok"] is True
        assert "qt_new" in rt.cotizaciones_creadas
        assert ( "COT-0008", SAMPLE_URL ) in rt.cotizaciones_enlaces_creados
        assert not rt.cotizaciones_pdfs_enviados

        # Envío PDF confirmado
        sent = await rt.execute("gestionar_cotizacion", {"accion": "enviar_pdf", "quote_id": "qt_new"})
        assert sent["ok"] is True
        assert "qt_new" in rt.cotizaciones_pdfs_enviados

        # Coexistencia con booking_confirmation en finalize_reply: no borra el enlace de cotización
        rt.booking_confirmation = {
            "label": "martes 30 de diciembre a las 10:00",
            "meeting_url": None,
            "link_pending": False,
            "reminder_consent": False,
        }
        final_msg = rt.finalize_reply("borrador")
        assert "martes 30 de diciembre" in final_msg
        assert "COT-0008" in final_msg
        assert SAMPLE_URL in final_msg

    @pytest.mark.asyncio
    async def test_fallo_pdf_no_registra_envio_y_bloquea_pdf_en_canal_sin_documentos(self) -> None:
        crm = SimpleNamespace(
            enviar_cotizacion_pdf=AsyncMock(side_effect=CrmError("HTTP 502")),
            listar_cotizaciones=AsyncMock(return_value={"quotes": []}),
        )
        cot_wa = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=True))
        rt_wa = _runtime(crm, quotes=cot_wa)
        res = await rt_wa.execute("gestionar_cotizacion", {"accion": "enviar_pdf", "quote_id": "qt_1"})
        assert res["ok"] is False
        assert not rt_wa.cotizaciones_pdfs_enviados

        cot_ig = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=False))
        rt_ig = _runtime(crm, quotes=cot_ig)
        res_ig = await rt_ig.execute("gestionar_cotizacion", {"accion": "enviar_pdf", "quote_id": "qt_1"})
        assert res_ig["ok"] is False
        assert res_ig["error"] == "sin_documentos"


class TestPromptYCandadosCotizaciones:
    def test_prompt_identico_sin_quotes_y_compacto_con_quotes(self) -> None:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo

        from app.profile import BusinessProfile
        from app.prompt import build_system_prompt

        profile = BusinessProfile(
            tone="cálido",
            instructions="Atiende clientes de estética.",
            kb_text="Limpieza facial.",
            sector="estetica_salud",
        )
        conv = type("Conv", (), {"id": 1, "greeted": True, "phase": "descubrimiento"})()
        now = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
        tz = ZoneInfo("America/Bogota")

        sin_quotes = build_system_prompt(profile=profile, context={}, conv=conv, now=now, tz=tz)
        con_none = build_system_prompt(
            profile=profile, context={"quotes": None}, conv=conv, now=now, tz=tz
        )
        assert sin_quotes == con_none
        assert "COTIZACIONES" not in sin_quotes

        con_wa = build_system_prompt(
            profile=profile,
            context=_sample_quotes_context(supports_documents=True, total_count=8),
            conv=conv,
            now=now,
            tz=tz,
        )
        assert "COTIZACIONES" in con_wa
        assert "COT-0001" in con_wa
        assert SAMPLE_URL in con_wa
        assert "gestionar_cotizacion" in con_wa
        # Regla compacta y sin frases copiables
        delta = con_wa.replace(sin_quotes, "")
        assert "te mandé" not in delta.lower()
        assert "te envié" not in delta.lower()
        # Preserva SECTOR_PACKS["estetica_salud"] y exige confirmación antes de cotizar alternativos
        assert "consejos médicos" in con_wa.lower()
        assert "servicio alternativo" in con_wa.lower()

        con_ig = build_system_prompt(
            profile=profile,
            context=_sample_quotes_context(supports_documents=False, recent=[]),
            conv=conv,
            now=now,
            tz=tz,
        )
        assert "COTIZACIONES" in con_ig
        assert "PDF" in con_ig

    def test_candados_cotizacion_y_coordinacion_cruzada(self) -> None:
        from app.candados import (
            afirma_cotizacion_creada,
            afirma_cotizacion_pdf_enviada,
        )
        from app.turn import (
            _catalogo_pdf_no_enviado,
            _cotizacion_no_creada,
            _cotizacion_pdf_no_enviada,
            _documento_no_enviado,
            _respuesta_no_enviada,
        )

        # Detección de envío PDF de cotización
        assert afirma_cotizacion_pdf_enviada("¡Listo! Te envié el PDF de la cotización COT-0001.") is True
        assert afirma_cotizacion_pdf_enviada("Acabo de adjuntarte la cotización en PDF.") is True
        assert afirma_cotizacion_pdf_enviada("¿Quieres que te envíe el PDF de la cotización?") is False
        assert afirma_cotizacion_pdf_enviada("No pude enviar el PDF de la cotización, pero aquí está el enlace.") is False
        assert afirma_cotizacion_pdf_enviada(f"Aquí tienes el enlace de tu cotización COT-0001: {SAMPLE_URL}") is False

        # Detección de creación de cotización sin falso positivo en consultas de estado existentes
        assert afirma_cotizacion_creada("Ya te generé la cotización COT-0008 por $ 360.000.") is True
        assert afirma_cotizacion_creada("Listo, creé tu cotización oficial COT-0008.") is True
        assert afirma_cotizacion_creada("Tu cotización COT-0001 ya figura como aceptada.") is False
        assert afirma_cotizacion_creada("La cotización COT-0001 que te envié antes vence el 13 de enero.") is False
        assert afirma_cotizacion_creada("¿Quieres que te genere una cotización formal?") is False
        assert afirma_cotizacion_creada("No pude crear la cotización porque el bono no tiene precio definido.") is False

        cot = cotizaciones_del_contexto(_sample_quotes_context(supports_documents=True))
        rt = _runtime(SimpleNamespace(), quotes=cot)
        rt.documentos = [{"id": "doc_1", "name": "Folleto de bienvenida"}]
        rt.respuestas = [{"id": "qr_1", "name": "Datos de pago", "hasImage": False}]
        rt.catalogo = {"publicUrl": "https://dev.aliantiscrm.com/catalogo/lumiere", "totalItems": 5}

        # 1. Solo creó cotización (NO envió PDF): decir "te envié el PDF" -> bloqueado; enlace web -> permitido
        rt.cotizaciones_creadas = ["qt_2"]
        assert _cotizacion_pdf_no_enviada("Listo, te envié el PDF de la cotización COT-0002.", rt) is True
        assert _cotizacion_pdf_no_enviada(f"Aquí tienes tu cotización COT-0002: {SAMPLE_URL}", rt) is False
        assert _cotizacion_no_creada("Ya te generé la cotización COT-0002.", rt) is False

        # 2. Solo envió catálogo PDF (NO cotización PDF): afirmar PDF de cotización -> bloqueado
        rt_cat = _runtime(SimpleNamespace(), quotes=cot)
        rt_cat.catalogo = rt.catalogo
        rt_cat.catalogo_pdfs_enviados = ["all"]
        assert _cotizacion_pdf_no_enviada("Te envié el PDF de la cotización.", rt_cat) is True
        assert _cotizacion_pdf_no_enviada("Te envié el catálogo en PDF.", rt_cat) is False

        # 3. Envió PDF de cotización (2xx) con documents + catalog + quickReplies activos -> 0 falsos positivos
        rt_sent = _runtime(SimpleNamespace(), quotes=cot)
        rt_sent.documentos = rt.documentos
        rt_sent.respuestas = rt.respuestas
        rt_sent.catalogo = rt.catalogo
        rt_sent.cotizaciones_creadas = ["qt_2"]
        rt_sent.cotizaciones_pdfs_enviados = ["qt_2"]
        msg_ok = "Listo, ya te envié la cotización COT-0002 en PDF. Revísala cuando quieras."
        assert _cotizacion_pdf_no_enviada(msg_ok, rt_sent) is False
        assert _documento_no_enviado(msg_ok, rt_sent) is False
        assert _respuesta_no_enviada(msg_ok, rt_sent) is False
        assert _catalogo_pdf_no_enviado(msg_ok, rt_sent) is False

        # 4. Multi-oración: NO permite bypass de folleto al enviar cotización PDF,
        #    pero sí permite 2 oraciones naturales ("Generé tu cotización... Te envié el PDF con el detalle.")
        msg_bypass = "Te envié la cotización en PDF. También te mandé el folleto de bienvenida."
        assert _documento_no_enviado(msg_bypass, rt_sent) is True
        msg_dos_oraciones = "Generé tu cotización COT-0002 por $ 360.000. Te envié el PDF con el detalle completo."
        assert _documento_no_enviado(msg_dos_oraciones, rt_sent) is False

        # 5. Clíticos en envío PDF, pasiva refleja / pretérito compuesto en creación y reportes de estado previos
        assert afirma_cotizacion_pdf_enviada("¡Listo! Te la envié en PDF.") is True
        assert afirma_cotizacion_pdf_enviada("Ya te la mandé en PDF, revísala.") is True
        assert afirma_cotizacion_creada("Se generó tu cotización COT-0009 por $ 360.000.") is True
        assert afirma_cotizacion_creada("He generado tu cotización COT-0009 por $ 360.000.") is True
        assert (
            afirma_cotizacion_creada(
                "Tu cotización COT-0001 fue emitida el 20 de diciembre y sigue vigente."
            )
            is False
        )

        # 6. Sin crear cotización, afirmar que la generó -> bloqueado
        rt_empty = _runtime(SimpleNamespace(), quotes=cot)
        assert _cotizacion_no_creada("Ya te generé tu cotización COT-0009 por $ 360.000.", rt_empty) is True
        assert _cotizacion_no_creada("Tu cotización COT-0001 ya figura como aceptada.", rt_empty) is False


class TestTurnosAsgiCotizaciones:
    @pytest.mark.asyncio
    async def test_flujo_wa_crear_y_enviar_pdf_y_retry_sin_prefill_en_502(self, respx_mock) -> None:
        import json as _json

        from app.llm import LlmReply, ToolCall
        from app.main import create_app
        from tests.conftest import crm_context, despachar, make_ctx, mock_crm_basics

        async def _run(replies, *, crear_fn=None, share_fn=None, listar_fn=None, supports_docs=True):
            ctx = make_ctx()
            rutas = mock_crm_basics(respx_mock)
            contexto = crm_context()
            contexto["catalog"] = {
                "publicUrl": "https://dev.aliantiscrm.com/catalogo/lumiere",
                "totalItems": 4,
                "currency": "COP",
                "supportsImages": True,
                "supportsDocuments": supports_docs,
                "categories": [{"id": "ccat_1", "name": "Tratamientos"}],
                "hasUncategorized": False,
            }
            contexto["quotes"] = _sample_quotes_context(supports_documents=supports_docs)["quotes"]
            rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
            if crear_fn:
                ctx.crm.crear_cotizacion = crear_fn
            if share_fn:
                ctx.crm.enviar_cotizacion_pdf = share_fn
            if listar_fn:
                ctx.crm.listar_cotizaciones = listar_fn
            ctx.llm.replies = list(replies)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(ctx=ctx)), base_url="http://bot.test"
            ) as client:
                await despachar(client, ctx, esperar=True, text="Cotízame 2 limpiezas faciales")
            return ctx, rutas

        # 1. Happy path WA: crear + enviar PDF + enlace verificado
        async def ok_crear(conv_id, **kwargs):
            return {
                "ok": True,
                "quote": {
                    "id": "qt_new",
                    "number": "COT-0002",
                    "status": "issued",
                    "totalFormatted": "$ 360.000",
                    "validUntil": "2027-01-13",
                    "publicUrl": SAMPLE_URL,
                    "items": [{"name": "Limpieza facial", "quantity": 2, "lineTotalFormatted": "$ 360.000"}],
                },
            }

        async def ok_share(conv_id, **kwargs):
            return {
                "ok": True,
                "messageId": "msg_pdf_1",
                "quoteId": kwargs.get("quote_id"),
                "number": "COT-0002",
                "publicUrl": SAMPLE_URL,
                "status": "sent",
            }

        ctx_ok, rutas_ok = await _run(
            [
                LlmReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="crear_cotizacion",
                            arguments={"items": [{"item_id": "citm_1", "cantidad": 2}]},
                        )
                    ],
                ),
                LlmReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="c2",
                            name="gestionar_cotizacion",
                            arguments={"accion": "enviar_pdf", "quote_id": "qt_new"},
                        )
                    ],
                ),
                LlmReply(content=f"Listo, te envié la cotización COT-0002 en PDF ($ 360.000). También puedes verla aquí: {SAMPLE_URL}"),
            ],
            crear_fn=ok_crear,
            share_fn=ok_share,
        )
        assert len(ctx_ok.llm.calls) == 3
        sent_ok = _json.loads(rutas_ok["messages"].calls.last.request.content)["text"]
        assert "COT-0002" in sent_ok
        assert SAMPLE_URL in sent_ok

        # 2. Fallo 502 en enviar_pdf: Paso 1 rechaza falsa confirmación sin assistant prefill y corrige
        async def fail_share(conv_id, **kwargs):
            raise CrmError("HTTP 502")

        ctx_fail, rutas_fail = await _run(
            [
                LlmReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="c3",
                            name="crear_cotizacion",
                            arguments={"items": [{"item_id": "citm_1", "cantidad": 2}]},
                        )
                    ],
                ),
                LlmReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="c4",
                            name="gestionar_cotizacion",
                            arguments={"accion": "enviar_pdf", "quote_id": "qt_new"},
                        )
                    ],
                ),
                LlmReply(content="¡Listo! Te envié el PDF de tu cotización COT-0002."),
                LlmReply(content=f"No pude adjuntar el PDF ahora mismo, pero aquí tienes tu cotización COT-0002 ($ 360.000): {SAMPLE_URL}"),
            ],
            crear_fn=ok_crear,
            share_fn=fail_share,
        )
        assert len(ctx_fail.llm.calls) == 4
        # Verifica compatibilidad Gemini: el último mensaje antes del retry es `system`, sin `assistant` prefill
        retry_msgs = ctx_fail.llm.calls[3]["messages"]
        assert retry_msgs[-1]["role"] == "system"
        assert all(m.get("content") != "¡Listo! Te envié el PDF de tu cotización COT-0002." for m in retry_msgs if m.get("role") == "assistant")
        sent_fail = _json.loads(rutas_fail["messages"].calls.last.request.content)["text"]
        assert SAMPLE_URL in sent_fail

        # 3. Doble fallo (Paso 2): insiste en confirmar PDF no enviado -> ACUSE_TRASPASO + handoff
        ctx_p2, rutas_p2 = await _run(
            [
                LlmReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="c5",
                            name="crear_cotizacion",
                            arguments={"items": [{"item_id": "citm_1", "cantidad": 2}]},
                        )
                    ],
                ),
                LlmReply(content="Te envié el PDF de tu cotización COT-0002."),
                LlmReply(content="Ya te envié el PDF de la cotización COT-0002, revísalo."),
            ],
            crear_fn=ok_crear,
            share_fn=fail_share,
        )
        assert len(ctx_p2.llm.calls) == 3
        assert rutas_p2["handoff"].called

        # 4. Búsqueda bajo demanda de cotizaciones antiguas + reemplazo multiturno
        async def ok_listar(conv_id, **kwargs):
            return {
                "quotes": [
                    {
                        "id": "qt_old_1",
                        "number": "COT-0001",
                        "effectiveStatus": "sent",
                        "totalFormatted": "$ 180.000",
                        "publicUrl": SAMPLE_URL,
                    }
                ]
            }

        ctx_search, rutas_search = await _run(
            [
                LlmReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="c6",
                            name="gestionar_cotizacion",
                            arguments={"accion": "buscar", "q": "COT-0001"},
                        )
                    ],
                ),
                LlmReply(content="Tu cotización COT-0001 sigue vigente por $ 180.000."),
            ],
            listar_fn=ok_listar,
        )
        assert len(ctx_search.llm.calls) == 2
        assert "COT-0001" in _json.loads(rutas_search["messages"].calls.last.request.content)["text"]

        # 5. Canal sin documentos (Instagram): `gestionar_cotizacion` solo ofrece `buscar`
        ctx_ig, _ = await _run(
            [LlmReply(content="Con gusto te ayudo.")],
            supports_docs=False,
        )
        ig_tools = {t["function"]["name"]: t for t in ctx_ig.llm.calls[0]["tools"]}
        assert "crear_cotizacion" in ig_tools
        assert ig_tools["gestionar_cotizacion"]["function"]["parameters"]["properties"]["accion"]["enum"] == ["buscar"]
