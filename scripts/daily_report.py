#!/usr/bin/env python3
"""
Informe diario automático de Finca Gallinal → Telegram.

Este script se ejecuta sin interfaz (headless). Reutiliza la lógica de `app.py`:
  · Inyecta un stub de Streamlit para poder importar app.py sin renderizar UI.
  · El propio arranque de app.py autocarga los datos desde Supabase
    (histórico, actuaciones, trampas/biofix de carpocapsa) y la previsión Sencrop.
  · Construye el informe con build_daily_report_text() y lo envía con
    telegram_send_message().

Variables de entorno necesarias (GitHub Secrets):
  SUPABASE_URL, SUPABASE_KEY          → para autocargar datos
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID → para enviar el informe
  SENCROP_APP_ID, SENCROP_APP_SECRET   → (opcional) previsión meteo
  (o SENCROP_TOKEN)
"""
import os
import sys
import types

import pandas as pd

# Forzar UTF-8 en la salida (la consola de Windows usa cp1252 por defecto)
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

# La raíz del repo (donde está app.py) es el directorio padre de scripts/
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# ── Forzar modo headless ANTES de importar app ────────────────────────────────
os.environ["FINCA_GALLINAL_HEADLESS"] = "1"


# ══════════════════════════════════════════════════════════════════════════════
# Stub de Streamlit: permite importar app.py fuera de `streamlit run`.
# Todas las llamadas a st.* son no-ops salvo session_state y secrets.
# ══════════════════════════════════════════════════════════════════════════════
class _El:
    """Elemento stub: soporta context manager, llamada y acceso a atributos."""
    def __enter__(self):       return self
    def __exit__(self, *a):    return False
    def __call__(self, *a, **k): return self
    def __getattr__(self, n):  return self
    def __iter__(self):        return iter([])


class _SessionState(dict):
    def __getattr__(self, n):
        try:
            return self[n]
        except KeyError:
            raise AttributeError(n)
    def __setattr__(self, n, v):
        self[n] = v
    def __delattr__(self, n):
        try:
            del self[n]
        except KeyError:
            raise AttributeError(n)


class _Secrets:
    """Lee los secrets desde las variables de entorno."""
    def __init__(self, d):
        self._d = dict(d)
    def get(self, k, default=None):
        return self._d.get(k, default)
    def __getitem__(self, k):
        return self._d[k]
    def __contains__(self, k):
        return k in self._d


class _StreamlitStub(types.ModuleType):
    def __init__(self, name):
        super().__init__(name)
        self.session_state = _SessionState()
        self.secrets = _Secrets(os.environ)

    def set_page_config(self, *a, **k):
        return None

    def cache_data(self, *a, **k):
        # Soporta @st.cache_data y @st.cache_data(ttl=...).
        # En Streamlit real, la función decorada gana métodos .clear() y
        # .clear_all(); el stub los añade como no-ops para no romper el código
        # que llama, por ejemplo, cached_download_climate_snapshot.clear().
        def _wrap(fn):
            try:
                fn.clear = lambda *aa, **kk: None
                fn.clear_all = lambda *aa, **kk: None
            except Exception:
                pass
            return fn
        if a and callable(a[0]) and not k:
            return _wrap(a[0])
        return _wrap

    cache_resource = cache_data

    def columns(self, spec, *a, **k):
        n = spec if isinstance(spec, int) else len(spec)
        return [_El() for _ in range(n)]

    def tabs(self, labels, *a, **k):
        try:
            return [_El() for _ in labels]
        except TypeError:
            return [_El()]

    def __getattr__(self, name):
        # Cualquier otra llamada st.* → no-op que devuelve un elemento stub
        def _noop(*a, **k):
            return _El()
        return _noop


def _install_streamlit_stub():
    st_stub = _StreamlitStub("streamlit")

    comp_pkg = types.ModuleType("streamlit.components")
    comp_v1  = types.ModuleType("streamlit.components.v1")
    comp_v1.html = lambda *a, **k: None
    comp_v1.declare_component = lambda *a, **k: (lambda *a, **k: None)
    comp_pkg.v1 = comp_v1
    st_stub.components = comp_pkg

    sys.modules["streamlit"] = st_stub
    sys.modules["streamlit.components"] = comp_pkg
    sys.modules["streamlit.components.v1"] = comp_v1
    return st_stub


def refresh_sencrop_data(app, history):
    """Descarga de Sencrop las horas nuevas (desde la última registrada hasta hoy),
    las fusiona con el histórico y sube el snapshot actualizado a Supabase.
    Devuelve el histórico actualizado. Nunca lanza: ante cualquier fallo conserva
    el histórico que ya tenía."""
    print("-" * 60)
    print("DESCARGA AUTOMÁTICA DE SENCROP")
    try:
        if not app.sencrop_is_configured():
            print("  Sencrop no configurado (faltan SENCROP_APP_ID/SECRET o SENCROP_TOKEN). Se omite.")
            return history

        token = app.sencrop_get_token_from_secrets()
        if not token:
            print("  No se pudo obtener el token de Sencrop. Se omite la descarga.")
            return history

        today = pd.Timestamp.today().normalize().date()
        if history is not None and not history.empty:
            last_dt = pd.to_datetime(history["fecha_hora"]).max()
            start_date = last_dt.date()
            print(f"  Última hora registrada: {last_dt}")
        else:
            start_date = today - pd.Timedelta(days=30)
            print("  Sin histórico previo; se descargan los últimos 30 días.")

        # Nota: sencrop_get_statistics ya pide internamente un rango ≥7 días (Sencrop
        # devuelve vacío con rangos muy estrechos) y recorta la salida a lo pedido.

        print(f"  Descargando Sencrop {start_date} → {today}…")
        # Se pasa user_id vacío A PROPÓSITO: desde el cambio a la API pública
        # (21/08/2026) las medidas van por /users/{userId}/devices/{deviceId}/statistics
        # y sencrop_download_all_sensors resuelve el userId preguntándoselo a Sencrop
        # (/me). Así no depende del SENCROP_USER_ID de los Secrets, que estaba mal
        # (51822 en vez de 32171). Antes esto era cierto por otro motivo: el endpoint
        # interno iba por organisationId + stationId y el usuario no pintaba nada.
        # Sencrop suele estar INESTABLE a primera hora de la mañana (responde vacío
        # unos minutos). Reintentamos con esperas crecientes hasta ~7 min para
        # aguantar esas caídas. Las respuestas vacías son rápidas, así que esto cabe
        # de sobra en el timeout del job (10 min) salvo caída muy larga.
        import time as _time
        _delays = [20, 30, 45, 60, 90]  # 5 esperas → 6 intentos (~4 min máx)
        _total = len(_delays) + 1
        df_new, errs = None, None
        for _intento in range(1, _total + 1):
            df_new, errs = app.sencrop_download_all_sensors(token, "", start_date, today)
            if df_new is not None and not df_new.empty:
                if _intento > 1:
                    print(f"  Descarga OK en el intento {_intento}.")
                break
            _wait = _delays[_intento - 1] if _intento <= len(_delays) else 0
            print(f"  Intento {_intento}/{_total} sin datos (errs={errs}). "
                  f"{('Reintentando en ' + str(_wait) + ' s…') if _wait else 'Sin más reintentos.'}")
            if _wait:
                _time.sleep(_wait)
        if errs:
            print(f"  Avisos/errores Sencrop: {errs}")
        if df_new is None or df_new.empty:
            print(f"  No se descargaron datos nuevos tras {_total} intentos (Sencrop "
                  "caído un buen rato). Se conserva el histórico; mañana recuperará lo que falte.")
            return history

        # Fusionar solo las horas que no teníamos
        if history is None or history.empty:
            merged = app.compact_history(df_new)
            n_prev = 0
        else:
            n_prev = len(history)
            existing = set(pd.to_datetime(history["fecha_hora"]).dropna())
            only_new = df_new[~pd.to_datetime(df_new["fecha_hora"]).isin(existing)]
            merged = app.compact_history(pd.concat([history, only_new], ignore_index=True))
        n_added = len(merged) - n_prev
        print(f"  Histórico: {n_prev} → {len(merged)} filas (+{n_added} nuevas)")

        # Subir snapshot actualizado a Supabase
        ok, msg = app.upload_climate_snapshot_to_supabase(merged)
        print(f"  Snapshot Supabase: {'OK' if ok else 'FALLO'} · {msg}")
        return merged
    except Exception as exc:
        import traceback as _tb
        print(f"  EXCEPCIÓN en la descarga de Sencrop: {exc}")
        _tb.print_exc()
        return history


def refresh_rio_data(app):
    """Zona Río (sensor «Gallinal Los Pinos»): baja las horas nuevas y guarda su histórico
    APARTE en Supabase. Bloque aislado a propósito: si falla, la descarga de la Nave, el
    informe y Telegram siguen igual. Nunca lanza."""
    print("-" * 60)
    print("DESCARGA ZONA RÍO (sensor Gallinal Los Pinos)")
    try:
        if not app.sencrop_is_configured():
            print("  Sencrop no configurado. Se omite.")
            return None
        token = app.sencrop_get_token_from_secrets()
        if not token:
            print("  Sin token de Sencrop. Se omite.")
            return None
        ss = app.st.session_state
        rio = ss.get("history_rio_df", pd.DataFrame())
        if rio is None or rio.empty:
            try:
                rio, _ = app.load_climate_rio_from_supabase(use_cache=False)
            except Exception as _e:
                print(f"  (no se pudo leer el histórico del Río: {_e})")
                rio = pd.DataFrame()
        today = pd.Timestamp.today().normalize().date()
        if rio is not None and not rio.empty:
            _ult = pd.to_datetime(rio["fecha_hora"]).max()
            start = _ult.date()
            print(f"  Última hora registrada: {_ult}")
        else:
            start = app.ZONA_RIO_INICIO_DATOS.date()
            print(f"  Sin histórico del Río: carga inicial desde {start}.")
        # Un solo reintento: si Sencrop estaba caído, la descarga de la Nave ya ha
        # esperado sus ~4 minutos y no hay que comerse el tiempo del job.
        import time as _time
        df_new, errs = None, None
        for _intento, _espera in enumerate([30, 0], start=1):
            df_new, errs = app.sencrop_download_rio(token, start, today)
            if df_new is not None and not df_new.empty:
                break
            if errs in (["TOKEN_EXPIRED"], ["USER_MISMATCH"]):
                break
            print(f"  Intento {_intento}/2 sin datos (errs={errs}).")
            if _espera:
                _time.sleep(_espera)
        if errs:
            print(f"  Avisos Zona Río: {errs}")
        if df_new is None or df_new.empty:
            print("  Sin datos nuevos del Río; se conserva lo que había.")
            return rio
        n_prev = 0 if rio is None or rio.empty else len(rio)
        merged = app.fusionar_historico(rio, df_new, reemplazar=False)
        ss["history_rio_df"] = merged
        print(f"  Histórico Río: {n_prev} → {len(merged)} filas (+{len(merged) - n_prev} nuevas)")
        ok, msg = app.upload_climate_rio_to_supabase(merged)
        print(f"  Snapshot Río Supabase: {'OK' if ok else 'FALLO'} · {msg}")
        return merged
    except Exception as exc:
        import traceback as _tb
        print(f"  EXCEPCIÓN en la descarga del Río: {exc}")
        _tb.print_exc()
        return None


def refresh_vegga_irrigation(app):
    """Login ROPC a VEGGA + descarga del historial de riego de los 3 cabezales y lo
    fusiona (REEMPLAZANDO por Campo·Fecha) con el irrigation_log de Supabase. Silencioso:
    ante cualquier fallo no tumba el informe."""
    print("-" * 60)
    print("DESCARGA AUTOMÁTICA DE RIEGO (VEGGA)")
    try:
        _user, _pass = app.vegga_credentials_from_secrets()
        if not (_user and _pass):
            print("  VEGGA no configurado (faltan VEGGA_USERNAME/VEGGA_PASSWORD). Se omite.")
            return
        token, err = app.vegga_get_token(_user, _pass)
        if err or not token:
            print(f"  No se pudo iniciar sesión en VEGGA: {err}. Se omite.")
            return
        today = pd.Timestamp.today().normalize().date()
        start = today - pd.Timedelta(days=45)   # rango seguro; el merge reemplaza por fecha.
        new_df, warns = app.vegga_download_all_devices(
            token, start.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"))
        if warns:
            print(f"  Avisos VEGGA: {warns}")
        if new_df is None or new_df.empty:
            print("  VEGGA no devolvió datos de riego. Se conserva lo que había.")
            return
        _il, _ = app.load_irrigation_log_from_supabase()
        exist = app.normalize_irrigation_log_df(_il if _il is not None else pd.DataFrame())
        newn = app.normalize_irrigation_log_df(new_df)
        if not exist.empty:
            keys = set(map(tuple, newn[["Campo", "Fecha"]].to_numpy()))
            exist = exist[~exist[["Campo", "Fecha"]].apply(tuple, axis=1).isin(keys)]
        merged = app.normalize_irrigation_log_df(pd.concat([exist, newn], ignore_index=True))
        ok, msg = app.upload_irrigation_log_to_supabase(merged)
        print(f"  Riego VEGGA: {len(newn)} registros · log {len(merged)} filas · "
              f"Supabase {'OK' if ok else 'FALLO'} · {msg}")
        try:
            app.save_irrigation_sync_at("VEGGA (cron diario)")
        except Exception:
            pass
    except Exception as exc:
        import traceback as _tb
        print(f"  EXCEPCIÓN en la descarga de VEGGA: {exc}")
        _tb.print_exc()


def _send_telegram_document(zip_bytes, filename, caption):
    """Envía un archivo a Telegram (sendDocument) usando el bot del informe."""
    import requests
    token   = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return False, "Telegram no configurado"
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    try:
        r = requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption[:1000]},
            files={"document": (filename, zip_bytes, "application/zip")},
            timeout=180,
        )
        if r.status_code == 200 and r.json().get("ok"):
            return True, "enviado"
        return False, f"HTTP {r.status_code}: {r.text[:200]}"
    except Exception as e:
        return False, str(e)


def maybe_weekly_backup(app, history, activities, traps, biofix):
    """Una vez por semana (domingo por defecto), genera el ZIP con TODOS los datos
    y lo envía a Telegram como copia de seguridad off-site. Se puede forzar con
    FORCE_BACKUP=1 y cambiar el día con BACKUP_WEEKDAY (0=lun … 6=dom)."""
    import io, zipfile
    force = os.environ.get("FORCE_BACKUP", "") == "1"
    try:
        backup_wd = int(os.environ.get("BACKUP_WEEKDAY", "6"))
    except ValueError:
        backup_wd = 6
    today = pd.Timestamp.now()
    if not force and today.weekday() != backup_wd:
        return  # hoy no toca

    print("─" * 60)
    print("COPIA DE SEGURIDAD SEMANAL")

    def _as_df(x):
        if isinstance(x, pd.DataFrame):
            return x
        if isinstance(x, (tuple, list)) and x and isinstance(x[0], pd.DataFrame):
            return x[0]
        return pd.DataFrame()

    # Mismo contenido que la copia manual de ⚙️ Configuración: lo reúne app.py, que sabe
    # qué datos usa la app. Lo que ya viene cargado del informe se reutiliza.
    sources = app.copia_de_seguridad_datos({
        "history_df": history, "activities_df": activities,
        "carpocapsa_traps_df": traps, "carpocapsa_biofix_df": biofix,
    })
    buf, incluidos = io.BytesIO(), []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, df in sources.items():
            if isinstance(df, pd.DataFrame) and not df.empty:
                z.writestr(name, df.to_csv(index=False).encode("utf-8-sig"))
                incluidos.append(f"{name} ({len(df)})")
    buf.seek(0)
    if not incluidos:
        print("  Sin datos para respaldar.")
        return
    fname = f"backup_finca_gallinal_{today.strftime('%Y%m%d')}.zip"
    caption = "💾 Copia de seguridad semanal · " + " · ".join(incluidos)
    ok, det = _send_telegram_document(buf.getvalue(), fname, caption)
    print(f"  Backup {'ENVIADO' if ok else 'FALLÓ'}: {det}")


def main():
    _install_streamlit_stub()

    # Importar app.py: al hacerlo, su bloque de arranque autocarga los datos
    # desde Supabase (si SUPABASE_URL / SUPABASE_KEY están en el entorno).
    try:
        import app
    except Exception as exc:
        print(f"ERROR importando app.py: {exc}", file=sys.stderr)
        raise

    # ── DIAGNÓSTICO (solo si REPORT_DEBUG=1) ──────────────────────────────────
    # Para depurar problemas de carga, define la variable de entorno REPORT_DEBUG=1
    # en el workflow. En el día a día permanece silencioso.
    _DEBUG = os.environ.get("REPORT_DEBUG") == "1"
    if _DEBUG:
        print("=" * 60)
        print("DIAGNÓSTICO DE ENTORNO")
        def _mask(v):
            if not v:
                return "(vacío)"
            return f"{v[:6]}…{v[-4:]} (len={len(v)})"
        print(f"  SUPABASE_URL       presente: {_mask(os.environ.get('SUPABASE_URL',''))}")
        print(f"  SUPABASE_KEY       presente: {_mask(os.environ.get('SUPABASE_KEY',''))}")
        print(f"  TELEGRAM_BOT_TOKEN presente: {_mask(os.environ.get('TELEGRAM_BOT_TOKEN',''))}")
        print(f"  TELEGRAM_CHAT_ID   presente: {_mask(os.environ.get('TELEGRAM_CHAT_ID',''))}")
        try:
            print(f"  supabase_is_configured() = {app.supabase_is_configured()}")
            _u, _k = app.get_supabase_credentials()
            print(f"  URL normalizada: {_u}")
        except Exception as _e:
            print(f"  ERROR comprobando config Supabase: {_e}")
        print("-" * 60)
        print("CARGA DIRECTA DESDE SUPABASE")
        try:
            _h, _hmsg = app.load_climate_snapshot_from_supabase(use_cache=False)
            print(f"  histórico  → {0 if _h is None else len(_h)} filas · msg: {_hmsg}")
        except Exception as _e:
            print(f"  histórico  → EXCEPCIÓN: {_e}")
        try:
            _a, _amsg = app.load_activities_from_supabase()
            print(f"  actuaciones→ {0 if _a is None else len(_a)} filas · msg: {_amsg}")
        except Exception as _e:
            print(f"  actuaciones→ EXCEPCIÓN: {_e}")
        try:
            _t, _b, _d, _cmsg = app.load_carpocapsa_snapshot_from_supabase()
            print(f"  carpocapsa → trampas: {0 if _t is None else len(_t)} · "
                  f"biofix: {0 if _b is None else len(_b)} · msg: {_cmsg}")
        except Exception as _e:
            print(f"  carpocapsa → EXCEPCIÓN: {_e}")
        print("=" * 60)

    ss = app.st.session_state

    history    = ss.get("history_df",            pd.DataFrame())
    activities = ss.get("activities_df",         pd.DataFrame())
    traps      = ss.get("carpocapsa_traps_df",   pd.DataFrame())
    biofix     = ss.get("carpocapsa_biofix_df",  pd.DataFrame())
    forecast   = ss.get("forecast_df",           pd.DataFrame())

    # Si el autoload del import no rellenó session_state, cargar aquí directamente.
    # Cada carga va protegida para que un fallo aislado no tumbe el informe.
    if (history is None or history.empty):
        try:
            _h, _ = app.load_climate_snapshot_from_supabase(use_cache=False)
            if _h is not None and not _h.empty:
                history = _h
        except Exception as _e:
            print(f"  (fallback histórico falló: {_e})")
    if (activities is None or activities.empty):
        try:
            _a, _ = app.load_activities_from_supabase()
            if _a is not None and not _a.empty:
                activities = _a
        except Exception as _e:
            print(f"  (fallback actuaciones falló: {_e})")
    # Agrowork: antes del informe, trae los tratamientos de los últimos 365 días y los guarda
    # en Supabase (sustituye el periodo: lo cambiado se actualiza y lo borrado desaparece).
    # Si falla, el informe sigue con lo que ya había.
    try:
        if app.agrowork_is_configured() and app.agrowork_modo() == app.AGROWORK_MODO_SUSTITUIR:
            _hoy = pd.Timestamp.today().normalize()
            _ok, _msg, _res = app.sincronizar_agrowork(_hoy - pd.Timedelta(days=365), _hoy, existente=activities)
            print(f"  Agrowork → {'OK' if _ok else 'ERROR'} · {_res} · {_msg}")
            if _ok:
                activities = ss.get("activities_df", activities)
        elif app.agrowork_is_configured():
            print("  Agrowork en modo COMPARAR: el informe no toca las actuaciones (manda Agroptima).")
    except Exception as _e:
        print(f"  (sincronización con Agrowork falló: {_e})")
    if (traps is None or traps.empty) or (biofix is None or biofix.empty):
        try:
            _t, _b, _d, _ = app.load_carpocapsa_snapshot_from_supabase()
            if _t is not None and not _t.empty:
                traps = _t
            if _b is not None and not _b.empty:
                biofix = _b
                ss["carpocapsa_biofix_df"] = _b
        except Exception as _e:
            print(f"  (fallback carpocapsa falló: {_e})")

    # Fenología: la carga automática del import ya la trae. Si falló, se reintenta: sin ella
    # Decisiones usa las fechas de la literatura y la regla de la noche del moteado acaba
    # siempre el 4 de junio, y el informe no cuadraría con la app.
    _phen = ss.get("phenology_df", pd.DataFrame())
    if _phen is None or _phen.empty:
        try:
            _p, _pmsg = app.load_phenology_from_supabase()
            if _p is not None and not _p.empty:
                ss["phenology_df"] = app.normalize_phenology_df(_p)
            print(f"  (fenología reintentada: {_pmsg})")
        except Exception as _e:
            print(f"  (fallback fenología falló: {_e})")
    print(f"  fenología en el informe: {len(ss.get('phenology_df', pd.DataFrame()))} filas")

    # ── Descarga automática de Sencrop: actualiza el histórico hasta hoy ──────
    # Descarga las horas nuevas desde la última registrada y guarda el snapshot
    # actualizado en Supabase, para que el informe use datos frescos.
    history = refresh_sencrop_data(app, history)

    # ── Zona Río: su histórico va APARTE (no se mezcla con el de la Nave) ─────
    refresh_rio_data(app)

    # ── Lluvia prestada: el pluviómetro de la Nave está averiado ──────────────
    # El snapshot que se acaba de subir a Supabase lleva lo que midió el sensor. De aquí
    # en adelante el informe calcula con la lluvia del sensor del Río (ver app.py).
    try:
        ss["history_sensor_df"] = history
        history = app.lluvia_prestada_aplicar(history)
        ss["history_df"] = history
        if app.lluvia_prestada_ventana() is not None:
            print(f"  Lluvia prestada del sensor del Río (desde "
                  f"{app.LLUVIA_PRESTADA_DESDE:%d/%m/%Y}): "
                  f"{history.attrs.get('lluvia_prestada_horas', 0)} horas · "
                  f"{history.attrs.get('lluvia_prestada_mm_sensor', 0):.1f} mm medidos por la "
                  f"Nave → {history.attrs.get('lluvia_prestada_mm', 0):.1f} mm del Río.")
    except Exception as _e:
        print(f"  (la lluvia prestada no se pudo aplicar: {_e})")

    # ── Descarga automática de RIEGO desde VEGGA (actualiza irrigation_log) ────
    refresh_vegga_irrigation(app)

    print(f"Datos finales → histórico: {len(history)} filas · "
          f"actuaciones: {len(activities)} · trampas: {len(traps)} · "
          f"biofix: {len(biofix)} · previsión: {len(forecast)}")

    # ── Archivar la previsión de riesgo del día (para la "Fiabilidad de la
    #    previsión"). Es idempotente: una vez por día de emisión, aunque también
    #    se haya abierto el panel en la app. Silencioso: nunca tumba el informe. ──
    try:
        # Llamada SIEMPRE: si hay previsión Sencrop, archiva enfermedad + lluvia; si no,
        # archiva al menos la lluvia del WRF9 (Windguru), que NO depende del forecast de
        # Sencrop (lectura anónima). Idempotente: una vez por día de emisión.
        app.archive_today_forecast(history, forecast if forecast is not None else pd.DataFrame())
        # Confirmación explícita de la 3ª fuente (WRF 1 km MeteoGalicia) en el log:
        # así se ve de un vistazo si la API_KEY está presente y devolvió lluvia.
        try:
            _mg = app.meteosix_wrf_daily_rain() or {}
            _mg_msg = (f"MeteoGalicia 1km: {len(_mg)} día(s)" if _mg
                       else "MeteoGalicia 1km: SIN datos (¿falta METEOSIX_API_KEY o punto fuera?)")
        except Exception:
            _mg_msg = "MeteoGalicia 1km: error"
        print(f"Previsión de riesgo archivada (Sencrop si hay + WRF9 Windguru + {_mg_msg}).")
        # Serie HORARIA de MeteoGalicia (temperatura, HR y lluvia). Solo se puede hacer
        # desde aquí: Streamlit Cloud no consigue conectar con MeteoGalicia. Es únicamente
        # recogida de datos — no cambia nada de lo que se ve — para poder decidir con
        # hechos si MeteoGalicia puede sustituir a la previsión de Sencrop, que dejó de
        # estar disponible con API key el 19/08/2026.
        try:
            _ok_h, _msg_h = app.archive_mg_hourly_forecast()
            print(f"  MeteoGalicia horaria: {'OK' if _ok_h else 'no archivada'} — {_msg_h}")
        except Exception as _eh:
            print(f"  MeteoGalicia horaria: error — {_eh}")
        # El mismo archivo para el punto de la Zona Río, en su propio fichero: solo
        # recogida de datos, para saber cuánto acierta allí antes de que mande.
        try:
            _ok_r, _msg_r = app.archive_mg_hourly_forecast(
                coords=app.METEOSIX_COORDS_RIO, path=app.SUPABASE_MG_HOURLY_RIO_PATH)
            print(f"  MeteoGalicia horaria Zona Río: {'OK' if _ok_r else 'no archivada'} — {_msg_r}")
        except Exception as _er:
            print(f"  MeteoGalicia horaria Zona Río: error — {_er}")
    except Exception as _e:
        print(f"  (archivado de previsión falló: {_e})")

    # ── DIAGNÓSTICO de cálculo (solo si REPORT_DEBUG=1) ────────────────────────
    if _DEBUG:
        print("-" * 60)
        print("CÁLCULO DE VENTANAS / DECISIONES")
        import traceback as _tb
        try:
            _cw = app.carpocapsa_build_multi_windows(
                traps, history, activities_df=activities,
                campaign_year=pd.Timestamp.now().year,
            )
            print(f"  carpocapsa_build_multi_windows → {len(_cw)} ventanas")
            if not _cw.empty:
                print("  Estados:", _cw['Estado'].value_counts().to_dict())
        except Exception:
            print("  EXCEPCIÓN en carpocapsa_build_multi_windows:")
            _tb.print_exc()
        try:
            _rk = app.build_risk_timeline(history, forecast, days_back=60)
            _dc = app.daily_treatment_decision(history, activities, _rk, persistence_days=16)
            print(f"  daily_treatment_decision → {len(_dc)} filas")
            if not _dc.empty and "_priority" in _dc.columns:
                print("  Prioridades:", _dc['_priority'].value_counts().to_dict())
        except Exception:
            print("  EXCEPCIÓN en daily_treatment_decision:")
            _tb.print_exc()
        print("=" * 60)

    # Construir el informe (mismo texto que el botón manual de la app)
    texto = app.build_daily_report_text(
        history, traps, activities,
        forecast_df=forecast,
        persistence_days=16,
    )

    print("─" * 60)
    print(texto)
    print("─" * 60)

    # Enviar a Telegram
    if not app.telegram_is_configured():
        print("AVISO: Telegram no configurado (faltan TELEGRAM_BOT_TOKEN / "
              "TELEGRAM_CHAT_ID). No se envía.", file=sys.stderr)
        return 1

    ok, detalle = app.telegram_send_message(texto)
    if ok:
        print(f"✅ Informe enviado: {detalle}")
        # Copia de seguridad semanal (domingos) a Telegram, tras el informe.
        try:
            maybe_weekly_backup(app, history, activities, traps, biofix)
        except Exception as _e:
            print(f"  (backup semanal falló: {_e})")
        return 0
    print(f"❌ Error al enviar: {detalle}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
