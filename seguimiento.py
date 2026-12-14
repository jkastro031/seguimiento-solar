"""Seguimiento de plantas solares FusionSolar.

Uso:
  python seguimiento.py            -> consulta la API, guarda, analiza, avisa y genera panel.html
  python seguimiento.py --panel    -> solo regenera panel.html con lo que ya está guardado
  python seguimiento.py --demo     -> genera panel_demo.html con datos de demostración (sin API)
  python seguimiento.py --probar-correo -> envía un correo de prueba
"""
from __future__ import annotations

import argparse
import configparser
import datetime as dt
import html
import json
import logging
import random
import smtplib
import sqlite3
import statistics
import sys
import time
from email.message import EmailMessage
from pathlib import Path

CARPETA = Path(__file__).resolve().parent
log = logging.getLogger("seguimiento")

ESQUEMA = """
CREATE TABLE IF NOT EXISTS plantas(codigo TEXT PRIMARY KEY, nombre TEXT, capacidad_kwp REAL);
CREATE TABLE IF NOT EXISTS lecturas_planta(ts INTEGER, codigo TEXT, salud INTEGER, kwh_hoy REAL, kwh_total REAL,
    PRIMARY KEY(ts, codigo));
CREATE TABLE IF NOT EXISTS produccion_diaria(codigo TEXT, fecha TEXT, kwh REAL, PRIMARY KEY(codigo, fecha));
CREATE TABLE IF NOT EXISTS inversores(id TEXT PRIMARY KEY, codigo_planta TEXT, nombre TEXT, sn TEXT, modelo TEXT);
CREATE TABLE IF NOT EXISTS lecturas_inversor(ts INTEGER, id TEXT, conectado INTEGER, potencia_kw REAL,
    kwh_hoy REAL, strings TEXT, PRIMARY KEY(ts, id));
CREATE TABLE IF NOT EXISTS alarmas_activas(clave TEXT PRIMARY KEY, codigo_planta TEXT, dispositivo TEXT, sn TEXT,
    alarma TEXT, gravedad TEXT, desde_ms INTEGER, causa TEXT, sugerencia TEXT, vista_ts INTEGER);
CREATE TABLE IF NOT EXISTS hallazgos(fecha TEXT, id TEXT, n INTEGER, tipo TEXT, veces INTEGER, detalle TEXT,
    ultimo_ts INTEGER, PRIMARY KEY(fecha, id, n, tipo));
CREATE TABLE IF NOT EXISTS avisos(clave TEXT PRIMARY KEY, ts INTEGER, texto TEXT);
CREATE TABLE IF NOT EXISTS historial_avisos(ts INTEGER, nivel TEXT, texto TEXT);
"""


# ----------------------------------------------------------------- configuración
def leer_config(ruta: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "fusionsolar": {"dominio": "intl.fusionsolar.huawei.com", "usuario": "", "codigo_sistema": "", "idioma": "es_ES"},
        "analisis": {"hora_inicio_sol": "8", "hora_fin_sol": "16", "corriente_minima_a": "3",
                     "umbral_string_bajo": "0.75", "umbral_voltaje_bajo": "0.8", "veces_para_avisar": "3",
                     "caida_voltaje_panel": "0.07", "caida_corriente_hist": "0.15", "lecturas_minimas_base": "10",
                     "sol_fuerte_voltaje": "0.5",
                     "ignorar_strings": ""},
        "correo": {"servidor": "smtp.gmail.com", "puerto": "587", "usuario": "", "clave": "", "para": "",
                   "hora_resumen": "18"},
        "archivos": {"base_datos": "seguimiento.db", "panel": "panel.html"},
    })
    if ruta.exists():
        cfg.read(ruta, encoding="utf-8")
    # En la nube (GitHub Actions) los datos sensibles llegan como variables de entorno (secretos)
    import os
    for var, (sec, clave) in {
        "FS_DOMINIO": ("fusionsolar", "dominio"), "FS_USUARIO": ("fusionsolar", "usuario"),
        "FS_CODIGO_SISTEMA": ("fusionsolar", "codigo_sistema"),
        "SMTP_USUARIO": ("correo", "usuario"), "SMTP_CLAVE": ("correo", "clave"), "SMTP_PARA": ("correo", "para"),
        "PANEL": ("archivos", "panel"),
    }.items():
        if os.environ.get(var, "").strip():
            cfg[sec][clave] = os.environ[var].strip()
    return cfg


def abrir_db(ruta: Path) -> sqlite3.Connection:
    db = sqlite3.connect(ruta)
    db.row_factory = sqlite3.Row
    db.executescript(ESQUEMA)
    return db


# ----------------------------------------------------------------- recolección
def recolectar(db: sqlite3.Connection, cfg) -> list[str]:
    from fusionsolar_api import FusionSolarAPI, LimiteAPI, TIPOS_INVERSOR, strings_de

    fs = cfg["fusionsolar"]
    if not fs["usuario"] or not fs["codigo_sistema"]:
        raise SystemExit("Falta el usuario de API en config.ini (sección [fusionsolar]). Ver LEEME.md.")
    api = FusionSolarAPI(fs["dominio"], fs["usuario"], fs["codigo_sistema"], fs["idioma"])
    ahora = int(time.time())
    errores = []
    try:
        plantas = api.plantas()
        db.executemany("INSERT OR REPLACE INTO plantas VALUES(:codigo,:nombre,:capacidad_kwp)", plantas)
        codigos = [p["codigo"] for p in plantas]

        def paso(nombre, fn):
            try:
                fn()
            except LimiteAPI as e:
                errores.append(str(e))
                log.warning(e)

        def kpi_plantas():
            for cod, m in api.kpi_plantas(codigos).items():
                db.execute("INSERT OR REPLACE INTO lecturas_planta VALUES(?,?,?,?,?)",
                           (ahora, cod, int(m.get("real_health_state") or 0), _f(m.get("day_power")),
                            _f(m.get("total_power"))))

        def produccion():
            hoy = dt.date.today()
            fechas = {hoy}
            hace30 = (hoy - dt.timedelta(days=30)).isoformat()
            tiene_mes_previo = db.execute("SELECT 1 FROM produccion_diaria WHERE fecha<=? LIMIT 1", (hace30,)).fetchone()
            if hoy.day <= 2 or not tiene_mes_previo:  # traer también el mes anterior (primer uso o inicio de mes)
                fechas.add(hoy.replace(day=1) - dt.timedelta(days=1))
            for f in fechas:
                ms = int(dt.datetime(f.year, f.month, f.day, 12).timestamp() * 1000)
                for r in api.produccion_diaria(codigos, ms):
                    dia = dt.datetime.fromtimestamp(r["fecha_ms"] / 1000).date().isoformat()
                    db.execute("INSERT OR REPLACE INTO produccion_diaria VALUES(?,?,?)", (r["codigo"], dia, r["kwh"]))

        def inversores():
            devs = [d for d in api.dispositivos(codigos) if d["tipo"] in TIPOS_INVERSOR]
            db.executemany("INSERT OR REPLACE INTO inversores VALUES(:id,:codigo_planta,:nombre,:sn,:modelo)", devs)
            kpis = api.kpi_inversores(devs)
            for d in devs:
                m = kpis.get(d["id"], {})
                conectado = 1 if str(m.get("run_state", "0")) in ("1", "1.0") else 0
                db.execute("INSERT OR REPLACE INTO lecturas_inversor VALUES(?,?,?,?,?,?)",
                           (ahora, d["id"], conectado, _f(m.get("active_power")), _f(m.get("day_cap")),
                            json.dumps(strings_de(m))))

        def alarmas():
            activas = api.alarmas_activas(codigos)
            db.execute("UPDATE alarmas_activas SET vista_ts = -vista_ts WHERE vista_ts > 0")  # marcar como no vistas
            for a in activas:
                clave = f"{a['sn']}|{a['alarma']}|{a['desde_ms']}"
                db.execute("""INSERT INTO alarmas_activas VALUES(?,?,?,?,?,?,?,?,?,?)
                              ON CONFLICT(clave) DO UPDATE SET vista_ts=excluded.vista_ts""",
                           (clave, a["codigo_planta"], a["dispositivo"], a["sn"], a["alarma"], a["gravedad"],
                            a["desde_ms"], a["causa"], a["sugerencia"], ahora))
            db.execute("DELETE FROM alarmas_activas WHERE vista_ts < 0")  # ya no están activas

        paso("kpi_plantas", kpi_plantas)
        paso("produccion", produccion)
        paso("inversores", inversores)
        paso("alarmas", alarmas)
        db.commit()
    finally:
        api.logout()
    return errores


def _f(x) -> float:
    try:
        v = float(x)
        return 0.0 if v != v else v
    except (TypeError, ValueError):
        return 0.0


# ----------------------------------------------------------------- análisis
def ultima_lectura(db) -> int | None:
    r = db.execute("SELECT MAX(ts) t FROM lecturas_inversor").fetchone()
    return r["t"] if r and r["t"] else None


def picos_corriente(db, dias: int = 30) -> dict[str, float]:
    """Corriente máxima de string de cada inversor en los últimos días (su "sol pleno")."""
    res: dict[str, float] = {}
    for r in db.execute("SELECT id, strings FROM lecturas_inversor WHERE ts > ?", (int(time.time()) - dias * 86400,)):
        for x in json.loads(r["strings"] or "[]"):
            res[r["id"]] = max(res.get(r["id"], 0.0), x["i"])
    return res


def _strings_lectura(db, ts: int, usados, i_min: float, picos: dict | None = None, frac_sol: float = 0.0) -> dict:
    """Strings de la lectura ts con sol suficiente: {id: {"planta", "sn", "ss": [...], "fuerte": bool}}.

    "fuerte" = el mejor string da al menos frac_sol de la corriente máxima del inversor. Con poca luz
    (amanecer, atardecer, nublado) el voltaje cae y se desparrama entre strings, así que solo se juzga
    el voltaje con sol fuerte.
    """
    picos = picos or {}
    res = {}
    for r in db.execute("""SELECT l.id, l.conectado, l.strings, i.sn, i.codigo_planta FROM lecturas_inversor l
                           JOIN inversores i ON i.id=l.id WHERE l.ts=?""", (ts,)):
        if not r["conectado"]:
            continue
        ss = [s for s in json.loads(r["strings"] or "[]") if s["n"] in usados.get(r["id"], set()) or s["i"] > 0.5]
        if ss and (i_max := max(s["i"] for s in ss)) >= i_min:
            fuerte = i_max >= frac_sol * max(picos.get(r["id"], 0.0), i_max)
            res[r["id"]] = {"planta": r["codigo_planta"], "sn": r["sn"], "ss": ss, "fuerte": fuerte}
    return res


def _relativos(lectura: dict) -> dict:
    """Cada string frente a sus pares en el mismo momento: {(id, n): (v/v_pares, i/i_pares)}.

    Pares = los otros strings del mismo inversor; si el inversor tiene uno solo, los strings de los
    otros inversores de la misma planta. Al comparar en el mismo instante se cancelan nubes y temperatura.
    """
    res = {}
    for iid, inv in lectura.items():
        for s in inv["ss"]:
            pares = [o for o in inv["ss"] if o["n"] != s["n"]]
            if not pares:
                pares = [o for jid, otro in lectura.items() if jid != iid and otro["planta"] == inv["planta"] for o in otro["ss"]]
            pv = [o["v"] for o in pares if o["v"] > 50]
            pi = [o["i"] for o in pares if o["i"] > 0.3]
            if pv and pi and s["v"] > 0:
                res[(iid, s["n"])] = (s["v"] / statistics.median(pv), s["i"] / statistics.median(pi))
    return res


def lineas_base(db, cfg, antes_de: int, dias: int = 30) -> dict:
    """Relación normal de cada string con sus pares (mediana de los últimos días, sin contar hoy).

    Devuelve {(id, n, hora): (rel_v, rel_i, lecturas)} por hora del día (así una sombra que cae todas las
    tardes se vuelve "normal" a esa hora) y {(id, n, None): ...} con todas las horas juntas.
    """
    a = cfg["analisis"]
    h0, h1, i_min = int(a["hora_inicio_sol"]), int(a["hora_fin_sol"]), float(a["corriente_minima_a"])
    frac = float(a["sol_fuerte_voltaje"])
    usados, picos = strings_usados(db), picos_corriente(db)
    # Los días en que un string ya tenía falla no cuentan como "normales" (si no, la falla se volvería normal)
    con_falla = {(r["fecha"], r["id"], r["n"]) for r in db.execute(
        "SELECT fecha, id, n FROM hallazgos WHERE tipo IN ('panel_caido','voltaje_bajo','sin_corriente')")}
    acum: dict = {}
    for (t,) in db.execute("SELECT DISTINCT ts FROM lecturas_inversor WHERE ts>=? AND ts<?",
                           (antes_de - dias * 86400, antes_de)):
        if not (h0 <= dt.datetime.fromtimestamp(t).hour < h1):
            continue
        momento = dt.datetime.fromtimestamp(t)
        fecha = momento.date().isoformat()
        lectura = _strings_lectura(db, t, usados, i_min, picos, frac)
        for (iid, n), (rv, ri) in _relativos(lectura).items():
            if (fecha, iid, n) in con_falla:
                continue
            for clave in ((iid, n, momento.hour), (iid, n, None)):
                v, i = acum.setdefault(clave, ([], []))
                i.append(ri)
                if lectura[iid]["fuerte"]:  # el voltaje "normal" se aprende solo con sol fuerte
                    v.append(rv)
    return {k: (statistics.median(v) if v else 0.0, statistics.median(i), len(v), len(i)) for k, (v, i) in acum.items()}


def analizar_strings(db, cfg, ts: int, base: dict | None = None) -> None:
    """Revisa los strings en la lectura ts y acumula hallazgos del día.

    Con historia suficiente (>= lecturas_minimas_base), compara cada string con su propia relación normal
    frente a sus pares: así detecta un solo panel caído (el voltaje baja ~1/N) aunque el string sea más
    corto o distinto por diseño. Sin historia, usa los umbrales fijos.
    """
    a = cfg["analisis"]
    hora = dt.datetime.fromtimestamp(ts).hour
    if not (int(a["hora_inicio_sol"]) <= hora < int(a["hora_fin_sol"])):
        return
    i_min, umbral_i, umbral_v = float(a["corriente_minima_a"]), float(a["umbral_string_bajo"]), float(a["umbral_voltaje_bajo"])
    caida_v, caida_i = float(a["caida_voltaje_panel"]), float(a["caida_corriente_hist"])
    min_base, frac = int(a["lecturas_minimas_base"]), float(a["sol_fuerte_voltaje"])
    ignorar = {x.strip().upper() for x in a["ignorar_strings"].split(",") if x.strip()}
    fecha = dt.datetime.fromtimestamp(ts).date().isoformat()
    inicio_dia = int(dt.datetime.combine(dt.datetime.fromtimestamp(ts).date(), dt.time()).timestamp())
    if base is None:
        base = lineas_base(db, cfg, inicio_dia)
    lectura = _strings_lectura(db, ts, strings_usados(db), i_min, picos_corriente(db), frac)
    rel = _relativos(lectura)

    for iid, inv in lectura.items():
        ss = inv["ss"]
        i_max = max(s["i"] for s in ss)
        voltajes = [s["v"] for s in ss if s["v"] > 50]
        v_med = statistics.median(voltajes) if len(voltajes) >= 2 else None
        for s in ss:
            if f"{inv['sn']}:{s['n']}".upper() in ignorar:
                continue
            problemas = []
            b_h, b_t = base.get((iid, s["n"], hora)), base.get((iid, s["n"], None))
            # la referencia de esta hora si ya hay suficiente historia; si no, la de todo el día
            b = b_h if b_h and b_h[3] >= min_base else b_t
            r = rel.get((iid, s["n"]))
            if s["i"] < 0.3:
                problemas.append(("sin_corriente", f"{s['i']:.1f} A con {s['v']:.0f} V; el mejor string da {i_max:.1f} A"))
            elif b and r and b[3] >= min_base:
                # Comparación con su propia historia
                dv = 1 - r[0] / b[0] if b[0] else 0
                di = 1 - r[1] / b[1] if b[1] else 0
                if dv >= caida_v and inv["fuerte"] and b[2] >= min_base // 2:
                    n_eq = round(1 / dv) if dv > 0 else 0
                    problemas.append(("panel_caido", f"voltaje {100 * dv:.0f}% más bajo que lo normal frente a los demás "
                                      f"({s['v']:.0f} V); equivale a ~1 panel en un string de {n_eq}"))
                if di >= caida_i:
                    problemas.append(("corriente_baja", f"corriente {100 * di:.0f}% más baja que lo normal frente a los demás "
                                      f"({s['i']:.1f} A)"))
            else:
                # Sin historia todavía: umbrales fijos
                if len(ss) >= 2 and s["i"] < umbral_i * i_max:
                    problemas.append(("corriente_baja", f"{s['i']:.1f} A = {100 * s['i'] / i_max:.0f}% del mejor string ({i_max:.1f} A)"))
                if v_med and inv["fuerte"] and 50 < s["v"] < umbral_v * v_med:
                    problemas.append(("voltaje_bajo", f"{s['v']:.0f} V contra {v_med:.0f} V de mediana"))
            for tipo, detalle in problemas:
                db.execute("""INSERT INTO hallazgos VALUES(?,?,?,?,1,?,?)
                              ON CONFLICT(fecha,id,n,tipo) DO UPDATE SET veces=veces+1, detalle=excluded.detalle,
                              ultimo_ts=excluded.ultimo_ts""", (fecha, iid, s["n"], tipo, detalle, ts))
    db.commit()


def strings_usados(db) -> dict[str, set[int]]:
    """Strings que alguna vez tuvieron corriente (>0.5 A): así no confundimos entradas vacías con fallas."""
    res: dict[str, set[int]] = {}
    for r in db.execute("SELECT id, strings FROM lecturas_inversor WHERE ts > ?", (int(time.time()) - 30 * 86400,)):
        for s in json.loads(r["strings"] or "[]"):
            if s["i"] > 0.5:
                res.setdefault(r["id"], set()).add(s["n"])
    return res


def calcular_avisos(db, cfg, ts: int) -> list[tuple[str, str, str]]:
    """Devuelve [(clave, nivel, texto)] con lo que merece aviso ahora."""
    avisos = []
    nombres = {r["codigo"]: r["nombre"] for r in db.execute("SELECT * FROM plantas")}
    hora = dt.datetime.fromtimestamp(ts).hour
    de_dia = int(cfg["analisis"]["hora_inicio_sol"]) <= hora < int(cfg["analisis"]["hora_fin_sol"])

    # 1) Cambios de estado de planta (comparado con la lectura anterior)
    tss = [r["ts"] for r in db.execute("SELECT DISTINCT ts FROM lecturas_planta ORDER BY ts DESC LIMIT 2")]
    if tss:
        actual = {r["codigo"]: r["salud"] for r in db.execute("SELECT * FROM lecturas_planta WHERE ts=?", (tss[0],))}
        previo = {r["codigo"]: r["salud"] for r in db.execute("SELECT * FROM lecturas_planta WHERE ts=?", (tss[-1],))} if len(tss) > 1 else {}
        etiquetas = {1: "DESCONECTADA", 2: "CON FALLA", 3: "normal"}
        for cod, s in actual.items():
            p = previo.get(cod)
            if p is not None and p != s:
                nivel = "bueno" if s == 3 else "critico"
                avisos.append((f"planta|{cod}|{s}|{ts}", nivel,
                               f"{nombres.get(cod, cod)}: pasó de {etiquetas.get(p, p)} a {etiquetas.get(s, s)}"))
            elif p is None and s in (1, 2):
                avisos.append((f"planta|{cod}|{s}", "critico", f"{nombres.get(cod, cod)}: está {etiquetas[s]}"))

    # 2) Inversores desconectados de día
    if de_dia:
        for r in db.execute("""SELECT i.nombre, i.codigo_planta FROM lecturas_inversor l JOIN inversores i ON i.id=l.id
                               WHERE l.ts=? AND l.conectado=0""", (ts,)):
            avisos.append((f"inv|{r['nombre']}", "critico",
                           f"{nombres.get(r['codigo_planta'], '')}: el inversor {r['nombre']} está desconectado en horas de sol"))

    # 3) Alarmas graves o críticas nuevas
    for r in db.execute("SELECT * FROM alarmas_activas WHERE gravedad IN ('Crítica','Grave')"):
        avisos.append((f"alarma|{r['clave']}", "critico",
                       f"{nombres.get(r['codigo_planta'], '')}: alarma {r['gravedad']} «{r['alarma']}» en {r['dispositivo']} "
                       f"desde {_fecha_ms(r['desde_ms'])}"))

    # 4) Strings con problema repetido hoy
    veces = int(cfg["analisis"]["veces_para_avisar"])
    hoy = dt.date.today().isoformat()
    textos = {"sin_corriente": "no está dando corriente", "corriente_baja": "da menos corriente que los demás",
              "voltaje_bajo": "tiene voltaje bajo (posible panel o diodo dañado)",
              "panel_caido": "parece tener un panel caído o en corto"}
    for r in db.execute("""SELECT h.*, i.nombre inv, i.codigo_planta FROM hallazgos h JOIN inversores i ON i.id=h.id
                           WHERE h.fecha=? AND h.veces>=?""", (hoy, veces)):
        avisos.append((f"string|{r['id']}|{r['n']}|{r['tipo']}|{hoy}", "atencion",
                       f"{nombres.get(r['codigo_planta'], '')}: el string PV{r['n']} del inversor {r['inv']} "
                       f"{textos[r['tipo']]} ({r['detalle']})"))
    return avisos


def _fecha_ms(ms) -> str:
    try:
        return dt.datetime.fromtimestamp(int(ms) / 1000).strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError, OSError):
        return "?"


def filtrar_nuevos(db, avisos, horas_repetir: int = 24):
    """Quita los avisos ya enviados en las últimas horas_repetir horas."""
    ahora, nuevos = int(time.time()), []
    for clave, nivel, texto in avisos:
        r = db.execute("SELECT ts FROM avisos WHERE clave=?", (clave,)).fetchone()
        if r and ahora - r["ts"] < horas_repetir * 3600:
            continue
        nuevos.append((clave, nivel, texto))
    return nuevos


def registrar_avisos(db, avisos):
    ahora = int(time.time())
    for clave, nivel, texto in avisos:
        db.execute("INSERT OR REPLACE INTO avisos VALUES(?,?,?)", (clave, ahora, texto))
        db.execute("INSERT INTO historial_avisos VALUES(?,?,?)", (ahora, nivel, texto))
    db.commit()


# ----------------------------------------------------------------- correo
def enviar_correo(cfg, asunto: str, cuerpo: str) -> bool:
    c = cfg["correo"]
    if not (c["usuario"] and c["clave"] and c["para"]):
        log.info("Correo no configurado; el aviso queda solo en el panel.")
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = asunto, c["usuario"], c["para"]
    msg.set_content(cuerpo)
    with smtplib.SMTP(c["servidor"], int(c["puerto"]), timeout=30) as s:
        s.starttls()
        s.login(c["usuario"], c["clave"].replace(" ", ""))  # las claves de app de Gmail se copian con espacios
        s.send_message(msg)
    return True


def resumen_diario(db, cfg) -> str | None:
    """Texto del resumen del día, una vez por día después de hora_resumen."""
    hoy = dt.date.today().isoformat()
    if dt.datetime.now().hour < int(cfg["correo"]["hora_resumen"]):
        return None
    if db.execute("SELECT 1 FROM avisos WHERE clave=?", (f"resumen|{hoy}",)).fetchone():
        return None
    d = datos_panel(db)
    lineas = [f"Resumen de plantas – {dt.date.today():%d/%m/%Y}", "",
              f"Producción de hoy: {d['kpi']['kwh_hoy']:.1f} kWh",
              f"Plantas: {d['kpi']['normal']} normales, {d['kpi']['falla']} con falla, {d['kpi']['desconectada']} desconectadas", ""]
    for p in d["plantas"]:
        lineas.append(f"- {p['nombre']}: {p['estado']}, {p['kwh_hoy']:.1f} kWh ({p['rend']:.2f} kWh/kWp)")
    if d["hallazgos"]:
        lineas += ["", "Strings a revisar:"] + [f"- {h['planta']} / {h['inversor']} PV{h['n']}: {h['texto']}" for h in d["hallazgos"]]
    return "\n".join(lineas)


# ----------------------------------------------------------------- panel HTML
ESTADOS = {1: ("desconectada", "Desconectada"), 2: ("falla", "Con falla"), 3: ("normal", "Normal"), 0: ("desconocido", "Sin dato")}


def datos_panel(db) -> dict:
    plantas = {r["codigo"]: dict(r) for r in db.execute("SELECT * FROM plantas")}
    t = db.execute("SELECT MAX(ts) t FROM lecturas_planta").fetchone()["t"]
    lect = {r["codigo"]: dict(r) for r in db.execute("SELECT * FROM lecturas_planta WHERE ts=?", (t,))} if t else {}
    desde = (dt.date.today() - dt.timedelta(days=29)).isoformat()
    prod = {}
    for r in db.execute("SELECT * FROM produccion_diaria WHERE fecha>=? ORDER BY fecha", (desde,)):
        prod.setdefault(r["codigo"], {})[r["fecha"]] = r["kwh"]
    dias = [(dt.date.today() - dt.timedelta(days=k)).isoformat() for k in range(29, -1, -1)]

    ti = ultima_lectura(db)
    invs = {}
    if ti:
        for r in db.execute("""SELECT i.*, l.conectado, l.potencia_kw, l.kwh_hoy, l.strings FROM inversores i
                               LEFT JOIN lecturas_inversor l ON l.id=i.id AND l.ts=?""", (ti,)):
            invs.setdefault(r["codigo_planta"], []).append(dict(r))
    # strings: mejor momento del día de hoy (lectura con mayor corriente total) por inversor
    hoy0 = int(dt.datetime.combine(dt.date.today(), dt.time()).timestamp())
    mejor = {}
    for r in db.execute("SELECT id, ts, strings FROM lecturas_inversor WHERE ts>=?", (hoy0,)):
        ss = json.loads(r["strings"] or "[]")
        tot = sum(s["i"] for s in ss)
        if tot > mejor.get(r["id"], (-1,))[0]:
            mejor[r["id"]] = (tot, r["ts"], ss)
    usados = strings_usados(db)
    hall = {}
    hoy = dt.date.today().isoformat()
    for r in db.execute("SELECT * FROM hallazgos WHERE fecha=?", (hoy,)):
        hall.setdefault((r["id"], r["n"]), []).append(dict(r))

    lista, k = [], {"normal": 0, "falla": 0, "desconectada": 0, "kwh_hoy": 0.0, "kwp": 0.0}
    for cod, p in sorted(plantas.items(), key=lambda x: x[1]["nombre"].lower()):
        l = lect.get(cod, {})
        salud = l.get("salud", 0)
        clase, etiqueta = ESTADOS.get(salud, ESTADOS[0])
        if clase in k:
            k[clase] += 1
        kwh = l.get("kwh_hoy", 0.0)
        k["kwh_hoy"] += kwh
        k["kwp"] += p["capacidad_kwp"] or 0
        cap = p["capacidad_kwp"] or 0
        serie = [prod.get(cod, {}).get(d) for d in dias]
        ult = next((d for d in reversed(dias) if prod.get(cod, {}).get(d)), None) or (dias[-1] if kwh > 0 else None)
        inversores = []
        for inv in sorted(invs.get(cod, []), key=lambda x: x["nombre"] or ""):
            m = mejor.get(inv["id"])
            ss = m[2] if m else json.loads(inv["strings"] or "[]")
            ss = [s for s in ss if s["n"] in usados.get(inv["id"], set()) or s["i"] > 0.5 or s["v"] > 50]
            imax = max([s["i"] for s in ss] or [0])
            inversores.append({
                "nombre": inv["nombre"], "sn": inv["sn"], "modelo": inv["modelo"] or "",
                "conectado": bool(inv["conectado"]), "potencia": inv["potencia_kw"] or 0, "kwh_hoy": inv["kwh_hoy"] or 0,
                "hora_strings": dt.datetime.fromtimestamp(m[1]).strftime("%H:%M") if m else "",
                "strings": [{"n": s["n"], "v": s["v"], "i": s["i"], "pct": (s["i"] / imax * 100) if imax else 0,
                             "problemas": [h["tipo"] for h in hall.get((inv["id"], s["n"]), [])]} for s in ss],
            })
        lista.append({"codigo": cod, "nombre": p["nombre"], "estado": etiqueta, "clase": clase, "kwp": cap,
                      "kwh_hoy": kwh, "rend": kwh / cap if cap else 0, "total_mwh": l.get("kwh_total", 0) / 1000,
                      "serie": serie, "ultimo_dia_con_datos": ult, "inversores": inversores})

    nombres = {c: p["nombre"] for c, p in plantas.items()}
    alarmas = [dict(r) | {"planta": nombres.get(r["codigo_planta"], r["codigo_planta"]), "desde": _fecha_ms(r["desde_ms"])}
               for r in db.execute("SELECT * FROM alarmas_activas ORDER BY desde_ms DESC")]
    textos = {"sin_corriente": "Sin corriente", "corriente_baja": "Corriente baja", "voltaje_bajo": "Voltaje bajo",
              "panel_caido": "Panel caído"}
    hallazgos = [{"planta": nombres.get(r["codigo_planta"], ""), "inversor": r["inv"], "n": r["n"],
                  "tipo": textos[r["tipo"]], "veces": r["veces"], "texto": r["detalle"]}
                 for r in db.execute("""SELECT h.*, i.nombre inv, i.codigo_planta FROM hallazgos h
                                        JOIN inversores i ON i.id=h.id WHERE h.fecha=? ORDER BY h.veces DESC""", (hoy,))]
    avisos = [{"fecha": dt.datetime.fromtimestamp(r["ts"]).strftime("%d/%m %H:%M"), "nivel": r["nivel"], "texto": r["texto"]}
              for r in db.execute("SELECT * FROM historial_avisos ORDER BY ts DESC LIMIT 40")]
    total_dia = [sum((prod.get(c, {}).get(d) or 0) for c in plantas) for d in dias]
    return {"kpi": k, "plantas": lista, "alarmas": alarmas, "hallazgos": hallazgos, "avisos": avisos,
            "dias": dias, "total_dia": total_dia,
            "actualizado": dt.datetime.fromtimestamp(max(t or 0, ti or 0)).strftime("%d/%m/%Y %H:%M") if (t or ti) else "nunca"}


def generar_panel(db, ruta: Path, demo: bool = False) -> None:
    datos = datos_panel(db)
    plantilla = (CARPETA / "plantilla_panel.html").read_text(encoding="utf-8")
    contenido = (plantilla
                 .replace("/*__DATOS__*/null", json.dumps(datos, ensure_ascii=False).replace("</", "<\\/"))
                 .replace("__DEMO__", "1" if demo else "0"))
    ruta.write_text(contenido, encoding="utf-8")
    log.info("Panel generado: %s", ruta)


# ----------------------------------------------------------------- demo
def cargar_demo(db) -> None:
    """Datos inventados con la forma de tus plantas, solo para ver cómo se ve el panel."""
    random.seed(7)
    plantas = [  # codigo, nombre, kWp, salud, inversores [(nombre, sn, modelo, conectado, strings[(v,i)])]
        ("D01", "granja Isabella", 0, 1, [("Inverter(COM1-12)", "6T2559045746", "SUN2000-330KTL-H1", 0, []),
                                          ("Inverter(COM1-13)", "6T2559040945", "SUN2000-330KTL-H1", 0, []),
                                          ("Inverter(COM1-14)", "6T2549004228", "SUN2000-330KTL-H1", 0, [])]),
        ("D02", "sierra nevada F10", 7.08, 3, [("INV-TA2490033179", "TA2490033179", "SUN2000-8K-LC0", 1, [(249, 15.6), (261, 14.3)])]),
        ("D03", "TENNIS PARK F4", 15.879, 1, [("INV-NS24BG109040", "NS24BG109040", "SUN2000-10K-LC0", 0, [])]),
        ("D04", "SIERRA NEVADA E32", 6.0, 1, [("INV-102346066067", "102346066067", "SUN2000-6KTL-L1", 0, [])]),
        ("D05", "SierraNevadaP16", 14.16, 3, [("INV-TA24B0111863", "TA24B0111863", "SUN2000-3KTL-L1", 1, [(308, 9.5)]),
                                              ("INV-TA2490033258", "TA2490033258", "SUN2000-8K-LC0", 1, [(344, 6.4), (346, 6.5)])]),
        ("D06", "TramontiI15", 12.0, 1, [("INV-TA24B0110595", "TA24B0110595", "SUN2000-6KTL-L1", 0, []),
                                         ("INV-TA24B0157201", "TA24B0157201", "SUN2000-6KTL-L1", 0, [])]),
        ("D07", "SierraNevadaK11", 14.16, 2, [("INV-HV2470173036", "HV2470173036", "SUN2000-6KTL-L1", 0, []),
                                              ("INV-TA24B0110865", "TA24B0110865", "SUN2000-6KTL-L1", 1, [(273, 11.5), (273, 11.4)])]),
        ("D08", "SierraNevadaE36", 14.16, 3, [("INV-TA24B0157020", "TA24B0157020", "SUN2000-6KTL-L1", 1, [(276, 11.2), (277, 11.1)]),
                                              ("INV-TA24B0190755", "TA24B0190755", "SUN2000-6KTL-L1", 1, [(268, 11.5), (270, 11.3)])]),
        ("D09", "tennis park G11", 10.62, 3, [("INV-NS24BG069442", "NS24BG069442", "SUN2000-10K-LC0", 1, [(331, 13.2), (348, 11.7), (159, 13.3)])]),
        ("D10", "tennisparkG6", 7.08, 3, [("INV-TA24B0110435", "TA24B0110435", "SUN2000-6KTL-L1", 1, [(466, 12.8)]),
                                          ("INV-TA24B0110777", "TA24B0110777", "SUN2000-6KTL-L1", 1, [(464, 13.1)])]),
        ("D11", "sierranevadae33", 7.02, 3, [("INV-HV2470173058", "HV2470173058", "SUN2000-6KTL-L1", 1, [(250, 12.2), (245, 12.5)])]),
    ]
    hoy = dt.date.today()
    base = int(dt.datetime.combine(hoy, dt.time(12)).timestamp())
    previo = base - 1800
    for cod, nombre, kwp, salud, invs in plantas:
        db.execute("INSERT OR REPLACE INTO plantas VALUES(?,?,?)", (cod, nombre, kwp))
        caida = {"D01": 999, "D03": 40, "D04": 999, "D06": 999, "D07": 0}.get(cod)
        kwh_hoy = 0.0
        for k in range(29, -1, -1):
            dia = hoy - dt.timedelta(days=k)
            sol = 4.2 + random.uniform(-1.6, 0.9)
            factor = 1.0
            if cod == "D07" and k <= 3:
                factor = 0.5
            if caida is not None and cod != "D07" and k <= caida:
                continue
            kwh = round(kwp * sol * factor * random.uniform(0.9, 1.05), 2)
            if k == 0:
                kwh = round(kwh * 0.55, 2)  # a mediodía va a mitad de día
                kwh_hoy = kwh
            db.execute("INSERT OR REPLACE INTO produccion_diaria VALUES(?,?,?)", (cod, dia.isoformat(), kwh))
        db.execute("INSERT OR REPLACE INTO lecturas_planta VALUES(?,?,?,?,?)", (previo, cod, 3 if cod == "D07" else salud, 0, 0))
        db.execute("INSERT OR REPLACE INTO lecturas_planta VALUES(?,?,?,?,?)", (base, cod, salud, kwh_hoy, kwp * 1400 * random.uniform(0.5, 1.5)))
        for nom, sn, modelo, con, ss in invs:
            iid = sn
            db.execute("INSERT OR REPLACE INTO inversores VALUES(?,?,?,?,?)", (iid, cod, nom, sn, modelo))
            for t in range(base - 4 * 3600, base + 1, 1800):  # lecturas cada 30 min desde las 8
                f = 0.75 + 0.25 * (1 - abs(t - base) / (4 * 3600))
                strs = [{"n": n + 1, "v": v, "i": round(i * f, 2)} for n, (v, i) in enumerate(ss)]
                pot = sum(s["v"] * s["i"] for s in strs) / 1000
                db.execute("INSERT OR REPLACE INTO lecturas_inversor VALUES(?,?,?,?,?,?)",
                           (t, iid, con, round(pot, 2), 0, json.dumps(strs)))
    alarmas = [
        ("D07", "INV-HV2470173036", "HV2470173036", "Error de conexión con la red", "Grave", 4),
        ("D07", "INV-HV2470173036", "HV2470173036", "Fallo de la red eléctrica", "Grave", 21),
        ("D03", "INV-NS24BG109040", "NS24BG109040", "Error de conexión con la red", "Grave", 41),
        ("D01", "Logger-102585626978", "102585626978", "Error de conexión con la red", "Grave", 74),
        ("D04", "INV-102346066067", "102346066067", "Error de conexión con la red", "Grave", 103),
    ]
    for cod, dev, sn, nom, grav, dias in alarmas:
        ms = int((time.time() - dias * 86400) * 1000)
        db.execute("INSERT OR REPLACE INTO alarmas_activas VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (f"{sn}|{nom}|{ms}", cod, dev, sn, nom, grav, ms, "", "", base))
    db.commit()


# ----------------------------------------------------------------- principal
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(CARPETA / "config.ini"))
    ap.add_argument("--panel", action="store_true", help="solo regenerar el panel")
    ap.add_argument("--demo", action="store_true", help="panel con datos de demostración")
    ap.add_argument("--probar-correo", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(CARPETA / "seguimiento.log", encoding="utf-8")])
    cfg = leer_config(Path(args.config))

    if args.probar_correo:
        ok = enviar_correo(cfg, "Prueba – seguimiento solar", "Si te llega este correo, los avisos están bien configurados.")
        print("Correo enviado." if ok else "Falta configurar la sección [correo] de config.ini.")
        return 0 if ok else 1

    if args.demo:
        ruta_db = CARPETA / "demo.db"
        ruta_db.unlink(missing_ok=True)
        db = abrir_db(ruta_db)
        cargar_demo(db)
        ts = ultima_lectura(db)
        for t in [r["ts"] for r in db.execute("SELECT DISTINCT ts FROM lecturas_inversor ORDER BY ts")]:
            analizar_strings(db, cfg, t)
        avisos = filtrar_nuevos(db, calcular_avisos(db, cfg, ts))
        registrar_avisos(db, avisos)
        generar_panel(db, CARPETA / "panel_demo.html", demo=True)
        print(f"{len(avisos)} avisos de demostración. Abre panel_demo.html")
        return 0

    db = abrir_db(CARPETA / cfg["archivos"]["base_datos"])
    panel = CARPETA / cfg["archivos"]["panel"]
    if args.panel:
        generar_panel(db, panel)
        return 0

    errores = recolectar(db, cfg)
    ts = ultima_lectura(db)
    if ts:
        analizar_strings(db, cfg, ts)
        avisos = filtrar_nuevos(db, calcular_avisos(db, cfg, ts))
        if avisos:
            cuerpo = "\n".join(f"{'⚠' if n == 'atencion' else ('✅' if n == 'bueno' else '🔴')} {t}" for _, n, t in avisos)
            try:
                enviar_correo(cfg, f"Plantas solares: {len(avisos)} aviso(s)", cuerpo + "\n\nAbre panel.html para ver el detalle.")
            except Exception as e:  # el panel se genera igual
                log.error("No se pudo enviar el correo: %s", e)
            registrar_avisos(db, avisos)
    resumen = resumen_diario(db, cfg)
    if resumen:
        try:
            if enviar_correo(cfg, f"Resumen solar {dt.date.today():%d/%m}", resumen):
                db.execute("INSERT OR REPLACE INTO avisos VALUES(?,?,?)", (f"resumen|{dt.date.today().isoformat()}", int(time.time()), "resumen"))
                db.commit()
        except Exception as e:
            log.error("No se pudo enviar el resumen: %s", e)
    generar_panel(db, panel)
    for e in errores:
        log.warning(e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
