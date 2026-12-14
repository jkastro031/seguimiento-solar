"""Cliente mínimo de la API Northbound (OpenAPI) de Huawei FusionSolar / SmartPVMS.

Usa un usuario de API ("Northbound") creado en FusionSolar por el administrador de la empresa.
Docs: https://support.huawei.com/enterprise/en/doc/EDOC1100492747 (SmartPVMS Northbound API Reference)
"""
from __future__ import annotations

import time
import logging

import requests

log = logging.getLogger(__name__)

TIPO_INVERSOR = 1
TIPOS_INVERSOR = (1, 38)  # 1 = inversor de string, 38 = inversor residencial

# real_health_state de getStationRealKpi
SALUD_PLANTA = {1: "desconectada", 2: "con falla", 3: "normal"}
# lev de getAlarmList
GRAVEDAD = {1: "Crítica", 2: "Grave", 3: "Menor", 4: "Aviso"}


class ErrorAPI(Exception):
    pass


class LimiteAPI(ErrorAPI):
    """failCode 407: se superó el límite de consultas de Huawei. Hay que esperar."""


class FusionSolarAPI:
    def __init__(self, dominio: str, usuario: str, codigo_sistema: str, idioma: str = "es_ES"):
        self.base = f"https://{dominio.strip().rstrip('/')}/thirdData"
        self.usuario = usuario
        self.codigo_sistema = codigo_sistema
        self.idioma = idioma
        self.s = requests.Session()
        self.s.headers["Content-Type"] = "application/json"
        self.conectado = False

    # ---------- sesión ----------
    def login(self) -> None:
        r = self.s.post(f"{self.base}/login", json={"userName": self.usuario, "systemCode": self.codigo_sistema}, timeout=30)
        r.raise_for_status()
        j = r.json()
        if not j.get("success"):
            raise ErrorAPI(f"No se pudo iniciar sesión en la API (failCode {j.get('failCode')}): {j.get('message')}")
        token = r.headers.get("xsrf-token") or r.cookies.get("XSRF-TOKEN")
        if token:
            self.s.headers["XSRF-TOKEN"] = token
        self.conectado = True

    def _post(self, ruta: str, cuerpo: dict, reintento: bool = True):
        if not self.conectado:
            self.login()
        r = self.s.post(f"{self.base}/{ruta}", json=cuerpo, timeout=60)
        r.raise_for_status()
        j = r.json()
        if j.get("success"):
            return j.get("data")
        codigo = j.get("failCode")
        if codigo == 305 and reintento:  # sesión vencida
            self.conectado = False
            return self._post(ruta, cuerpo, reintento=False)
        if codigo == 407:
            raise LimiteAPI(f"{ruta}: límite de consultas de Huawei alcanzado; se reintentará en la próxima ejecución")
        raise ErrorAPI(f"{ruta}: failCode {codigo} {j.get('message') or ''}")

    def logout(self) -> None:
        if self.conectado:
            try:
                self.s.post(f"{self.base}/logout", json={"xsrfToken": self.s.headers.get("XSRF-TOKEN", "")}, timeout=15)
            except requests.RequestException:
                pass
            self.conectado = False

    # ---------- consultas ----------
    def plantas(self) -> list[dict]:
        """Devuelve [{codigo, nombre, capacidad_kwp}]."""
        res, pagina = [], 1
        while True:
            data = self._post("stations", {"pageNo": pagina})
            for p in data.get("list", []):
                res.append({
                    "codigo": p["plantCode"],
                    "nombre": p.get("plantName", p["plantCode"]),
                    "capacidad_kwp": float(p.get("capacity") or 0),
                })
            if pagina >= int(data.get("pageCount") or 1):
                return res
            pagina += 1

    def kpi_plantas(self, codigos: list[str]) -> dict[str, dict]:
        res = {}
        for grupo in _trozos(codigos, 100):
            for item in self._post("getStationRealKpi", {"stationCodes": ",".join(grupo)}) or []:
                res[item["stationCode"]] = item.get("dataItemMap", {})
        return res

    def produccion_diaria(self, codigos: list[str], cuando_ms: int) -> list[dict]:
        """kWh por día del mes que contiene cuando_ms."""
        res = []
        for grupo in _trozos(codigos, 100):
            for item in self._post("getKpiStationDay", {"stationCodes": ",".join(grupo), "collectTime": cuando_ms}) or []:
                m = item.get("dataItemMap", {})
                kwh = m.get("PVYield") if m.get("PVYield") is not None else m.get("inverter_power")
                res.append({"codigo": item["stationCode"], "fecha_ms": item["collectTime"], "kwh": _num(kwh)})
        return res

    def dispositivos(self, codigos: list[str]) -> list[dict]:
        res = []
        for grupo in _trozos(codigos, 100):
            for d in self._post("getDevList", {"stationCodes": ",".join(grupo)}) or []:
                res.append({
                    "id": str(d["id"]),
                    "codigo_planta": d.get("stationCode"),
                    "nombre": d.get("devName"),
                    "sn": d.get("esnCode"),
                    "tipo": d.get("devTypeId"),
                    "modelo": d.get("invType") or d.get("model"),
                })
        return res

    def kpi_inversores(self, devs: list[dict]) -> dict[str, dict]:
        """devs: [{id, tipo}]. Huawei pide una consulta por tipo de dispositivo."""
        res = {}
        for tipo in sorted({d["tipo"] for d in devs}):
            ids = [d["id"] for d in devs if d["tipo"] == tipo]
            for grupo in _trozos(ids, 100):
                for item in self._post("getDevRealKpi", {"devIds": ",".join(grupo), "devTypeId": tipo}) or []:
                    res[str(item["devId"])] = item.get("dataItemMap", {})
        return res

    def alarmas_activas(self, codigos: list[str], dias: int = 365) -> list[dict]:
        fin = int(time.time() * 1000)
        ini = fin - dias * 86400_000
        res = []
        for grupo in _trozos(codigos, 100):
            datos = self._post("getAlarmList", {
                "stationCodes": ",".join(grupo), "beginTime": ini, "endTime": fin, "language": self.idioma,
            }) or []
            for a in datos:
                if a.get("status") not in (None, 1):  # 1 = activa / no procesada
                    continue
                res.append({
                    "codigo_planta": a.get("stationCode"),
                    "dispositivo": a.get("devName"),
                    "sn": a.get("esnCode"),
                    "alarma": a.get("alarmName"),
                    "gravedad": GRAVEDAD.get(a.get("lev"), str(a.get("lev"))),
                    "desde_ms": a.get("raiseTime"),
                    "causa": a.get("alarmCause"),
                    "sugerencia": a.get("repairSuggestion"),
                })
        return res


def strings_de(kpi: dict, max_strings: int = 36) -> list[dict]:
    """Extrae [{n, v, i}] de un dataItemMap de inversor (pv1_u, pv1_i, ...)."""
    res = []
    for n in range(1, max_strings + 1):
        v, i = kpi.get(f"pv{n}_u"), kpi.get(f"pv{n}_i")
        if v is None and i is None:
            continue
        res.append({"n": n, "v": _num(v), "i": _num(i)})
    return res


def _num(x) -> float:
    try:
        f = float(x)
        return 0.0 if f != f or abs(f) > 1e9 else f
    except (TypeError, ValueError):
        return 0.0


def _trozos(lista, n):
    for k in range(0, len(lista), n):
        yield lista[k:k + n]
