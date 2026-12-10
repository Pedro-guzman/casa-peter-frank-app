"""Helpers compartidos entre main.py y meta_agent.py (sin dependencias de FastAPI)."""

import calendar
from datetime import datetime, timedelta
from typing import Optional, Any, Tuple, List


def calcular_ingreso_neto(precio_cobrado: Optional[float], metodo_pago: Optional[str]) -> float:
    """
    Reglas de negocio:
    - Efectivo: 0% comisión (neto = precio).
    - Transferencia: 0% comisión (neto = precio).
    - Tarjeta: 4% comisión (neto = precio * 0.96).
    """
    if precio_cobrado is None:
        return 0.0
    metodo = (metodo_pago or "").strip().lower()
    if metodo == "tarjeta":
        return round(float(precio_cobrado) * (1 - 0.04), 2)
    return round(float(precio_cobrado), 2)


def obtener_rango_fechas(
    filtro_tipo: Any = None,
    fecha_ref: Any = None,
    mes: Any = None,
    anio: Any = None
) -> Tuple[Optional[datetime], Optional[datetime], Optional[str], Optional[str], str]:
    """
    Calcula rangos de fechas (datetime y strings) compatibles con SQLite y PostgreSQL.
    Retorna: (start_dt, end_dt, start_str, end_str, label_periodo)
    """
    tipo = str(filtro_tipo).strip().lower() if isinstance(filtro_tipo, str) else "todos"
    f_ref = str(fecha_ref).strip() if isinstance(fecha_ref, str) else None
    m_val = int(mes) if isinstance(mes, int) or (isinstance(mes, str) and mes.isdigit()) else None
    a_val = int(anio) if isinstance(anio, int) or (isinstance(anio, str) and anio.isdigit()) else None

    if tipo == "dia":
        ref_str = f_ref if f_ref else datetime.now().strftime("%Y-%m-%d")
        try:
            dt = datetime.strptime(ref_str, "%Y-%m-%d")
        except Exception:
            dt = datetime.now()
            ref_str = dt.strftime("%Y-%m-%d")
        return (
            datetime(dt.year, dt.month, dt.day, 0, 0, 0),
            datetime(dt.year, dt.month, dt.day, 23, 59, 59, 999999),
            ref_str, ref_str, f"Día: {ref_str}"
        )

    elif tipo == "semana":
        if f_ref:
            try:
                ref_dt = datetime.strptime(f_ref, "%Y-%m-%d")
            except Exception:
                ref_dt = datetime.now()
        else:
            ref_dt = datetime.now()

        monday = ref_dt - timedelta(days=ref_dt.weekday())
        sunday = monday + timedelta(days=6)
        start_str = monday.strftime("%Y-%m-%d")
        end_str = sunday.strftime("%Y-%m-%d")
        return (
            datetime(monday.year, monday.month, monday.day, 0, 0, 0),
            datetime(sunday.year, sunday.month, sunday.day, 23, 59, 59, 999999),
            start_str, end_str, f"Semana: {start_str} al {end_str}"
        )

    elif tipo == "mes":
        now = datetime.now()
        m = m_val if m_val else now.month
        a = a_val if a_val else now.year
        _, last_day = calendar.monthrange(a, m)
        start_str = f"{a}-{str(m).zfill(2)}-01"
        end_str = f"{a}-{str(m).zfill(2)}-{str(last_day).zfill(2)}"
        return (
            datetime(a, m, 1, 0, 0, 0),
            datetime(a, m, last_day, 23, 59, 59, 999999),
            start_str, end_str, f"Mes: {str(m).zfill(2)}/{a}"
        )

    elif tipo == "anio":
        now = datetime.now()
        a = a_val if a_val else now.year
        return (
            datetime(a, 1, 1, 0, 0, 0),
            datetime(a, 12, 31, 23, 59, 59, 999999),
            f"{a}-01-01", f"{a}-12-31", f"Año: {a}"
        )

    return None, None, None, None, "Todo el historial"


def obtener_horarios_dia(fecha_str: str) -> List[str]:
    try:
        dt = datetime.strptime(fecha_str, "%Y-%m-%d")
    except Exception:
        return []
    dia_semana = dt.weekday()  # 0=Lun ... 6=Dom

    if dia_semana in [0, 1, 3, 4]:
        return ["09:00", "09:40", "10:20", "11:00", "11:40", "12:20", "15:40", "16:20", "17:00", "17:40", "18:20", "19:00"]
    elif dia_semana == 2:
        return ["09:00", "09:40", "10:20", "11:00", "11:40", "12:20"]
    elif dia_semana == 5:
        return ["08:00", "08:40", "09:20", "10:00", "10:40", "11:20", "12:00", "14:00", "14:40", "15:20", "16:00", "16:40", "17:20"]
    elif dia_semana == 6:
        return ["08:00", "08:40", "09:20", "10:00", "10:40", "11:20", "12:00"]
    return []
