"""Pruebas unitarias de adaptación panhispánica y Colombia para nea-agent."""
from app.candados import (
    afirma_agendado,
    afirma_documento_enviado,
    afirma_respuesta_enviada,
    promete_traspaso,
)
from app.cierres import es_cierre
from app.dias import nombra_un_dia
from app.hostility import is_hostile
from app.prompt import zona_del_negocio
from app.stall import es_relleno


def test_zona_del_negocio_usa_organization_timezone_cuando_no_hay_booking():
    tz = zona_del_negocio(
        {"booking": None, "organization": {"timezone": "America/Bogota"}}
    )
    assert getattr(tz, "key", None) == "America/Bogota"


def test_candados_cubren_usted_y_medios_de_pago_colombianos():
    assert promete_traspaso("En breve le escribe un asesor por aquí.")
    assert promete_traspaso("Déjeme pasarlo con el equipo comercial.")
    assert afirma_agendado("Ya le agendé la cita para mañana.")
    assert afirma_documento_enviado("Ya le envié el folleto con los precios.")
    assert afirma_respuesta_enviada(
        "Aquí le dejo los datos de Nequi para hacer la consignación."
    )
    assert afirma_respuesta_enviada(
        "Ya le compartí la llave Bre-B y el enlace de PSE."
    )


def test_hostility_y_stall_y_cierres_reconocen_espanol_colombiano():
    assert is_hostile("son unos hijueputas ladrones")
    assert is_hostile("qué gonorrea de servicio")
    assert is_hostile("malparidos tumbadores")
    assert not is_hostile("qué chimba, qué pena molestar parce")
    assert es_relleno("dale listo")
    assert es_relleno("hágale, de una")
    assert es_cierre("text", "con gusto, bendiciones")
    assert nombra_un_dia("¿atienden el lunes festivo?")
    assert nombra_un_dia("¿tienen espacio después del puente?")
