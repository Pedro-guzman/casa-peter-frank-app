"""
Integración con agentes externos de Meta (ej. "Muse").

Este módulo provee:
1. `GET  /meta/webhook`  -> Verificación de suscripción del webhook (hub.challenge),
   tal como lo exige Meta para WhatsApp Messenger / Messenger Platform.
2. `POST /meta/webhook`  -> Recepción de eventos (mensajes entrantes de WhatsApp/Messenger).
3. `POST /agente/muse`   -> API de acciones que el agente externo puede llamar para
   gestionar la app (disponibilidad, citas, ingresos, gastos, balance, horarios).

Configuración por variables de entorno (.env):
- META_VERIFY_TOKEN   : token que copias en la consola de Meta al crear el webhook.
- META_ACCESS_TOKEN   : token de página/whatsapp para ENVIAR respuestas (opcional).
- META_PHONE_NUMBER_ID: id del número de WhatsApp (opcional, para responder).
- AGENT_API_TOKEN     : token que debe enviar Muse en el header `X-Agent-Token`.

Si AGENT_API_TOKEN no está definido, la autenticación del endpoint de acciones
queda desactivada (solo recomendado en desarrollo).
"""

import os
import json
import hmac
import hashlib
import urllib.request
import urllib.error
from datetime import datetime
from typing import Optional, Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from database import get_db
from models import (
    BarberoModel,
    ServicioCatalogoModel,
    ServicioDiarioModel,
    CitaModel,
    GastoModel,
    HorarioExcepcionModel,
)

from main_helpers import (
    calcular_ingreso_neto,
    obtener_rango_fechas,
    obtener_horarios_dia,
)

router = APIRouter(tags=["Meta / Agente Externo"])

META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "")
META_ACCESS_TOKEN = os.getenv("META_ACCESS_TOKEN", "")
META_PHONE_NUMBER_ID = os.getenv("META_PHONE_NUMBER_ID", "")
AGENT_API_TOKEN = os.getenv("AGENT_API_TOKEN", "")

# Últimos eventos recibidos por el webhook (para depuración / inspector)
_webhook_log: list = []


# ----------------------------------------------------------------------
# Autenticación del agente
# ----------------------------------------------------------------------

def verificar_token_agente(request: Request) -> None:
    """Valida el header X-Agent-Token (o ?token=) contra AGENT_API_TOKEN."""
    if not AGENT_API_TOKEN:
        return  # Modo abierto (desarrollo)
    token = request.headers.get("x-agent-token") or request.query_params.get("token")
    if not token or not hmac.compare_digest(token, AGENT_API_TOKEN):
        raise HTTPException(status_code=401, detail="Token de agente inválido o ausente")


# ----------------------------------------------------------------------
# 1) Verificación del webhook (Meta hace GET con hub.challenge)
# ----------------------------------------------------------------------

@router.get("/meta/webhook")
def verificar_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    """
    Handshake obligatorio de Meta:
    GET /meta/webhook?hub.mode=subscribe&hub.verify_token=XXX&hub.challenge=12345
    """
    if hub_mode == "subscribe" and hub_verify_token and hmac.compare_digest(
        hub_verify_token, META_VERIFY_TOKEN or hub_verify_token
    ):
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verificación del webhook fallida")


# ----------------------------------------------------------------------
# 2) Recepción de eventos del webhook
# ----------------------------------------------------------------------

@router.post("/meta/webhook")
async def recibir_webhook(request: Request):
    """
    Recibe los eventos que Meta envía (mensajes de WhatsApp/Messenger, estados, etc.).
    Meta exige responder 200 rápido; procesamos y registramos.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {"raw": (await request.body()).decode(errors="ignore")}

    _webhook_log.append({"recibido": datetime.now().isoformat(), "payload": payload})
    _webhook_log[:] = _webhook_log[-50:]  # conservar solo los últimos 50

    # Intentar extraer un mensaje de texto de WhatsApp y responderlo
    try:
        entradas = payload.get("entry", [])
        for entrada in entradas:
            for cambio in entrada.get("changes", []):
                valor = cambio.get("value", {})
                for mensaje in valor.get("messages", []):
                    texto = (mensaje.get("text") or {}).get("body", "")
                    remitente = mensaje.get("from")
                    if texto and remitente:
                        _responder_por_whatsapp(remitente, texto)
    except Exception:
        pass

    return {"status": "EVENTO_RECIBIDO"}


@router.get("/meta/webhook/eventos")
def listar_eventos(request: Request, _: None = Depends(verificar_token_agente)):
    """Inspección de los últimos eventos recibidos (requiere token de agente)."""
    return {"total": len(_webhook_log), "eventos": _webhook_log}


# ----------------------------------------------------------------------
# Envío de respuestas vía Graph API de Meta (opcional)
# ----------------------------------------------------------------------

def _responder_por_whatsapp(destinatario: str, texto: str) -> None:
    """Envía un mensaje de texto por la Cloud API de WhatsApp si hay credenciales."""
    if not (META_ACCESS_TOKEN and META_PHONE_NUMBER_ID):
        return
    url = f"https://graph.facebook.com/v20.0/{META_PHONE_NUMBER_ID}/messages"
    cuerpo = json.dumps({
        "messaging_product": "whatsapp",
        "to": destinatario,
        "type": "text",
        "text": {"body": texto},
    }).encode()
    req = urllib.request.Request(
        url,
        data=cuerpo,
        headers={
            "Authorization": f"Bearer {META_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=10)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError):
        pass  # No bloquear el webhook si Meta falla


# ----------------------------------------------------------------------
# 3) API de acciones para el agente externo (Muse)
# ----------------------------------------------------------------------

@router.get("/agente/muse/capacidades")
def capacidades(_: None = Depends(verificar_token_agente)):
    """Describe qué acciones puede ejecutar el agente y sus parámetros."""
    return {
        "agente": "muse",
        "version": "1.0",
        "acciones": {
            "listar_barberos": {"params": {}},
            "listar_servicios": {"params": {}},
            "consultar_disponibilidad": {"params": {"fecha": "YYYY-MM-DD"}},
            "agendar_cita": {
                "params": {
                    "cliente_nombre": "str",
                    "fecha": "YYYY-MM-DD",
                    "hora": "HH:MM",
                    "anticipo": "Si|No (opcional)",
                    "barbero_id": "int (opcional)",
                    "servicio_id": "int (opcional)",
                    "precio_cobrado": "float (opcional)",
                    "metodo_pago": "efectivo|tarjeta|transferencia (opcional)",
                }
            },
            "cancelar_cita": {"params": {"cita_id": "int"}},
            "listar_citas": {"params": {"fecha": "YYYY-MM-DD (opcional)"}},
            "registrar_servicio": {
                "params": {
                    "cliente_nombre": "str",
                    "barbero_id": "int",
                    "servicio_id": "int",
                    "metodo_pago": "efectivo|tarjeta|transferencia",
                    "precio_cobrado": "float",
                }
            },
            "registrar_gasto": {
                "params": {
                    "fecha": "YYYY-MM-DD",
                    "categoria": "str",
                    "monto": "float",
                    "descripcion": "str (opcional)",
                }
            },
            "consultar_balance": {
                "params": {
                    "filtro_tipo": "dia|semana|mes|anio|todos",
                    "fecha_ref": "YYYY-MM-DD (opcional)",
                    "mes": "int (opcional)",
                    "anio": "int (opcional)",
                }
            },
            "habilitar_horario_extra": {"params": {"fecha": "YYYY-MM-DD", "hora": "HH:MM"}},
            "estado_horarios_excepcion": {"params": {}},
        },
    }


@router.post("/agente/muse")
def ejecutar_accion(
    request: Request,
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    _: None = Depends(verificar_token_agente),
):
    """
    Punto de entrada único para el agente. Formato:
        POST /agente/muse
        Header: X-Agent-Token: <AGENT_API_TOKEN>
        Body: {"accion": "consultar_disponibilidad", "params": {"fecha": "2026-12-12"}}
    """
    accion = str(payload.get("accion", "")).strip().lower()
    params: Dict[str, Any] = payload.get("params") or {}

    acciones = {
        "listar_barberos": acc_listar_barberos,
        "listar_servicios": acc_listar_servicios,
        "consultar_disponibilidad": acc_consultar_disponibilidad,
        "agendar_cita": acc_agendar_cita,
        "cancelar_cita": acc_cancelar_cita,
        "listar_citas": acc_listar_citas,
        "registrar_servicio": acc_registrar_servicio,
        "registrar_gasto": acc_registrar_gasto,
        "consultar_balance": acc_consultar_balance,
        "habilitar_horario_extra": acc_habilitar_horario_extra,
        "estado_horarios_excepcion": acc_estado_horarios_excepcion,
    }

    fn = acciones.get(accion)
    if not fn:
        raise HTTPException(
            status_code=400,
            detail=f"Acción desconocida: '{accion}'. Usa GET /agente/muse/capacidades.",
        )
    try:
        resultado = fn(db, params)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error ejecutando '{accion}': {e}")

    return {"accion": accion, "ok": True, "resultado": resultado}


# --- Implementación de cada acción ------------------------------------

def _s(param: Dict[str, Any], clave: str) -> Any:
    val = param.get(clave)
    if isinstance(val, str):
        return val.strip()
    return val


def acc_listar_barberos(db: Session, p: Dict[str, Any]):
    return [{"id": b.id, "nombre": b.nombre} for b in db.query(BarberoModel).all()]


def acc_listar_servicios(db: Session, p: Dict[str, Any]):
    return [
        {"id": s.id, "nombre": s.nombre_servicio}
        for s in db.query(ServicioCatalogoModel).order_by(ServicioCatalogoModel.id.asc()).all()
    ]


def acc_consultar_disponibilidad(db: Session, p: Dict[str, Any]):
    fecha = _s(p, "fecha") or datetime.now().strftime("%Y-%m-%d")
    horarios_base = obtener_horarios_dia(fecha)
    extras = [
        ex.hora
        for ex in db.query(HorarioExcepcionModel).filter_by(fecha=fecha, activo=True).all()
    ]
    horarios = sorted(set(horarios_base + extras))
    citas = db.query(CitaModel).filter_by(fecha=fecha).all()

    ocupadas = [{"hora": c.hora, "barbero_id": c.barbero_id, "cliente": c.cliente_nombre} for c in citas]
    libres = []
    for h in horarios:
        ocupados_hora = [c.barbero_id for c in citas if c.hora == h]
        for b in db.query(BarberoModel).all():
            if b.id not in ocupados_hora:
                libres.append({"hora": h, "barbero_id": b.id, "barbero": b.nombre})

    return {
        "fecha": fecha,
        "cerrado": not horarios,
        "horarios_libres": libres,
        "ocupadas": ocupadas,
    }


def acc_agendar_cita(db: Session, p: Dict[str, Any]):
    from pydantic import ValidationError
    from main import CitaCreate, agendar_cita  # reutilizar lógica central

    cita_data = {
        "cliente_nombre": _s(p, "cliente_nombre") or "Cliente Webhook",
        "fecha": _s(p, "fecha"),
        "hora": _s(p, "hora"),
        "anticipo": _s(p, "anticipo") or "No",
        "barbero_id": p.get("barbero_id"),
        "servicio_id": p.get("servicio_id"),
        "metodo_pago": p.get("metodo_pago"),
        "precio_cobrado": p.get("precio_cobrado"),
    }
    try:
        cita = CitaCreate(**cita_data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors())
    return agendar_cita(cita, db)


def acc_cancelar_cita(db: Session, p: Dict[str, Any]):
    from main import cancelar_cita

    cita_id = p.get("cita_id") or p.get("id")
    if cita_id is None:
        raise HTTPException(status_code=422, detail="Falta 'cita_id'")
    return cancelar_cita(int(cita_id), db)


def acc_listar_citas(db: Session, p: Dict[str, Any]):
    query = db.query(CitaModel)
    fecha = _s(p, "fecha")
    if fecha:
        query = query.filter(CitaModel.fecha == fecha)
    return [
        {
            "cita_id": c.id,
            "cliente": c.cliente_nombre,
            "fecha": c.fecha,
            "hora": c.hora,
            "anticipo": c.anticipo,
            "barbero_id": c.barbero_id,
            "servicio_id": c.servicio_id,
            "precio_cobrado": c.precio_cobrado,
            "metodo_pago": c.metodo_pago,
        }
        for c in query.order_by(CitaModel.fecha.asc(), CitaModel.hora.asc()).all()
    ]


def acc_registrar_servicio(db: Session, p: Dict[str, Any]):
    from pydantic import ValidationError
    from main import ServicioDiarioCreate, crear_servicio_diario

    data = {
        "cliente_nombre": _s(p, "cliente_nombre") or "Cliente Webhook",
        "barbero_id": p.get("barbero_id"),
        "servicio_id": p.get("servicio_id"),
        "metodo_pago": _s(p, "metodo_pago") or "efectivo",
        "precio_cobrado": p.get("precio_cobrado") or 0.0,
    }
    try:
        servicio = ServicioDiarioCreate(**data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors())
    return crear_servicio_diario(servicio, db)


def acc_registrar_gasto(db: Session, p: Dict[str, Any]):
    from pydantic import ValidationError
    from main import GastoSchema, crear_gasto

    data = {
        "fecha": _s(p, "fecha") or datetime.now().strftime("%Y-%m-%d"),
        "categoria": _s(p, "categoria") or "Otros",
        "monto": p.get("monto") or 0.0,
        "descripcion": p.get("descripcion"),
    }
    try:
        gasto = GastoSchema(**data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors())
    return crear_gasto(gasto, db)


def acc_consultar_balance(db: Session, p: Dict[str, Any]):
    from main import obtener_balance_financiero

    return obtener_balance_financiero(
        filtro_tipo=_s(p, "filtro_tipo") or "todos",
        fecha_ref=p.get("fecha_ref"),
        mes=p.get("mes"),
        anio=p.get("anio"),
        db=db,
    )


def acc_habilitar_horario_extra(db: Session, p: Dict[str, Any]):
    from main import HorarioExtraCreate, agregar_horario_extra

    fecha, hora = _s(p, "fecha"), _s(p, "hora")
    if not fecha or not hora:
        raise HTTPException(status_code=422, detail="Se requieren 'fecha' y 'hora'")
    return agregar_horario_extra(HorarioExtraCreate(fecha=fecha, hora=hora), db)


def acc_estado_horarios_excepcion(db: Session, p: Dict[str, Any]):
    activos = db.query(HorarioExcepcionModel).filter_by(activo=True).all()
    return [{"fecha": e.fecha, "hora": e.hora} for e in activos]
