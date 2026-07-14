#!/usr/bin/env python3
"""
Radio Stream Recorder
Graba emisoras de radio con programación horaria, segmentación automática y reintentos.
"""

import os
import sys
import json
import time
import signal
import logging
import argparse
import threading
import subprocess
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional

# Notificador de Slack (opcional)
try:
    import slack_notifier as _slack
except ImportError:
    _slack = None

# ── Rich para logging bonito ───────────────────────────────────────────────────
try:
    from rich.console import Console
    from rich.logging import RichHandler
    from rich.table import Table
    from rich.panel import Panel
    from rich import print as rprint
    RICH = True
except ImportError:
    RICH = False

# ── Logging ───────────────────────────────────────────────────────────────────
log_handlers = []
if RICH:
    log_handlers.append(RichHandler(rich_tracebacks=True, markup=True))
else:
    log_handlers.append(logging.StreamHandler())

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s" if RICH else "%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=log_handlers,
)
logger = logging.getLogger("radio_recorder")
console = Console() if RICH else None

# ── Constantes ────────────────────────────────────────────────────────────────
DEFAULT_SEGMENT_MINUTES = 30       # Duración de cada segmento
MAX_RETRIES = 10                   # Reintentos máximos por sesión de grabación
RETRY_DELAY_SECONDS = 15           # Espera entre reintentos
WATCHDOG_INTERVAL = 10             # Cada cuántos segundos el watchdog comprueba
MIN_FILE_GROWTH_BYTES = 4096       # Bytes mínimos que debe crecer el fichero por ciclo
FFMPEG_TIMEOUT_CONNECT = 15        # Segundos de timeout de conexión para ffmpeg
OUTPUT_DIR = Path("grabaciones")   # Directorio de salida por defecto

# Codecs de re-codificación por extensión de salida (HLS y fallback HTTP)
CODEC_ARGS = {
    ".mp3":  ["-acodec", "libmp3lame", "-b:a", "128k", "-f", "mp3"],
    ".aac":  ["-acodec", "aac",        "-b:a", "128k", "-f", "adts"],
    ".m4a":  ["-acodec", "aac",        "-b:a", "128k"],
    ".ogg":  ["-acodec", "libvorbis",  "-b:a", "128k", "-f", "ogg"],
    ".flac": ["-acodec", "flac",       "-f", "flac"],
}


# ─────────────────────────────────────────────────────────────────────────────
# CLASES PRINCIPALES
# ─────────────────────────────────────────────────────────────────────────────

class SegmentRecorder:
    """
    Graba UN segmento de duración fija usando ffmpeg.
    Lanza ffmpeg como subproceso y lo monitoriza.
    """

    def __init__(
        self,
        url: str,
        output_path: Path,
        duration_seconds: int,
        stop_event: threading.Event,
    ):
        self.url = url
        self.output_path = output_path
        self.duration_seconds = duration_seconds
        self.stop_event = stop_event
        self.process: Optional[subprocess.Popen] = None
        self._stderr_lines: list[str] = []   # stderr acumulado para diagnóstico

    @staticmethod
    def _is_hls(url: str) -> bool:
        return ".m3u8" in url.lower()

    def _ts_path(self) -> Path:
        """Fichero .ts temporal para HLS (se borra tras la conversión)."""
        return self.output_path.with_suffix(".tmp.ts")

    def _active_file(self) -> Path:
        """Fichero que está creciendo ahora mismo (ts para HLS, mp3 para HTTP)."""
        return self._ts_path() if self._is_hls(self.url) else self.output_path

    def _build_command(self) -> list[str]:
        if self._is_hls(self.url):
            return self._build_command_hls()
        return self._build_command_http()

    def _build_command_http(self, reencode: bool = False) -> list[str]:
        """
        Comando para streams HTTP/Icecast normales.
        reencode=False → '-c copy' (sin pérdida, rápido).
        reencode=True  → re-codifica al codec de la extensión de salida
                         (fallback cuando el codec del stream no encaja
                         con el contenedor, p.ej. stream AAC → .mp3).
        """
        ext = self.output_path.suffix.lower()
        if reencode:
            audio_args = CODEC_ARGS.get(ext, ["-acodec", "aac", "-b:a", "128k"])
        else:
            audio_args = ["-c", "copy"]
        return [
            "ffmpeg", "-y",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-timeout", str(FFMPEG_TIMEOUT_CONNECT * 1_000_000),
            "-i", self.url,
            "-t", str(self.duration_seconds),
            *audio_args,
            "-vn",
            str(self.output_path),
        ]

    def _build_command_hls(self) -> list[str]:
        """
        HLS: graba a .ts temporal sin -t (los timestamps HLS live son valores
        epoch que hacen salir a ffmpeg inmediatamente con -t).
        La duración la controla el loop record() con un deadline Python.
        stderr se descarta (DEVNULL) para evitar que el buffer lleno bloquee ffmpeg.
        """
        return [
            "ffmpeg", "-y",
            "-loglevel", "warning",          # Menos output → buffer no se llena
            "-live_start_index", "-1",
            "-allowed_extensions", "ALL",
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto,hls,applehttp",
            "-i", self.url,
            "-c", "copy",
            "-vn",
            "-f", "mpegts",
            str(self._ts_path()),
        ]

    def _drain_stderr(self):
        """Lee stderr en un hilo separado para evitar bloqueos por buffer lleno."""
        if self.process and self.process.stderr:
            for raw in self.process.stderr:
                line = raw.decode(errors="replace").rstrip()
                if line:
                    self._stderr_lines.append(line)

    def _convert_ts_to_final(self) -> bool:
        """Convierte el .ts temporal al formato final. Borra el .ts si tiene éxito."""
        ts = self._ts_path()
        if not ts.exists() or ts.stat().st_size < 4096:
            tail = "\n".join(self._stderr_lines[-8:])
            logger.warning(f"TS vacío o muy pequeño ({ts.name}). ffmpeg stderr:\n{tail}")
            ts.unlink(missing_ok=True)
            return False

        ext = self.output_path.suffix.lower()
        codec_args = CODEC_ARGS.get(ext, ["-acodec", "aac", "-b:a", "128k"])

        cmd = ["ffmpeg", "-y", "-i", str(ts), "-vn", "-ac", "2", "-ar", "44100",
               *codec_args, str(self.output_path)]
        popen_kw: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.STDOUT}
        if sys.platform == "win32":
            popen_kw["creationflags"] = subprocess.CREATE_NO_WINDOW

        result = subprocess.run(cmd, **popen_kw)
        ts.unlink(missing_ok=True)
        if result.returncode != 0:
            logger.warning(f"Error convirtiendo TS→{ext} (código {result.returncode})")
            return False
        return True

    def _kill_process(self):
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.process.kill()

    def record(self) -> bool:
        """Ejecuta ffmpeg. Devuelve True si grabó audio correctamente."""
        is_hls = self._is_hls(self.url)
        cmd = self._build_command()
        logger.debug(f"ffmpeg cmd: {' '.join(cmd)}")
        self._stderr_lines.clear()

        try:
            popen_kw: dict = {
                "stdout": subprocess.DEVNULL,
                # CRÍTICO: stderr debe drenarse continuamente o su buffer llena
                # y bloquea ffmpeg. Usamos un hilo lector para HTTP;
                # para HLS usamos DEVNULL directamente (menos output de todas formas)
                "stderr": subprocess.PIPE if not is_hls else subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                popen_kw["creationflags"] = subprocess.CREATE_NO_WINDOW

            self.process = subprocess.Popen(cmd, **popen_kw)

            # Hilo lector de stderr (solo para HTTP, evita bloqueo por buffer)
            if not is_hls:
                drain_t = threading.Thread(target=self._drain_stderr, daemon=True)
                drain_t.start()

            if is_hls:
                # HLS: la duración la controla un deadline Python
                deadline = time.time() + self.duration_seconds
                while self.process.poll() is None:
                    if self.stop_event.is_set() or time.time() >= deadline:
                        self._kill_process()
                        break
                    time.sleep(1)
                return self._convert_ts_to_final()
            else:
                # HTTP/Icecast: ffmpeg sale solo al cumplirse -t
                start_t = time.time()
                while self.process.poll() is None:
                    if self.stop_event.is_set():
                        self._kill_process()
                        return False
                    time.sleep(1)
                retcode = self.process.returncode
                if retcode == 0:
                    return True

                tail = "\n".join(self._stderr_lines[-5:])
                logger.debug(f"ffmpeg salió con código {retcode}: {tail}")

                # Fallo casi inmediato con fichero vacío → probablemente el
                # codec del stream no encaja con el contenedor de salida
                # (-c copy). Reintentar UNA vez re-codificando.
                elapsed = time.time() - start_t
                out_size = self.output_path.stat().st_size if self.output_path.exists() else 0
                if elapsed < 30 and out_size < MIN_FILE_GROWTH_BYTES:
                    self.output_path.unlink(missing_ok=True)
                    logger.warning(
                        f"⚠️  Copia directa falló ({self.output_path.suffix}); "
                        "reintentando con re-codificación…"
                    )
                    return self._record_http_reencode(popen_kw)
                return False

        except FileNotFoundError:
            logger.error("❌ ffmpeg no encontrado.")
            raise
        except Exception as exc:
            logger.error(f"Error al lanzar ffmpeg: {exc}")
            return False

    def terminate(self):
        self._kill_process()

    def _record_http_reencode(self, popen_kw: dict) -> bool:
        """Segundo intento HTTP re-codificando (fallback de record())."""
        self._stderr_lines.clear()
        cmd = self._build_command_http(reencode=True)
        try:
            self.process = subprocess.Popen(cmd, **popen_kw)
            if self.process.stderr:
                threading.Thread(target=self._drain_stderr, daemon=True).start()
            while self.process.poll() is None:
                if self.stop_event.is_set():
                    self._kill_process()
                    return False
                time.sleep(1)
            if self.process.returncode != 0:
                tail = "\n".join(self._stderr_lines[-5:])
                logger.debug(f"Re-codificación también falló: {tail}")
                return False
            return True
        except Exception as exc:
            logger.error(f"Error en re-codificación: {exc}")
            return False


class RadioStation:
    """
    Representa una emisora con su URL y configuración.
    Gestiona la grabación continua con segmentación y reintentos.
    """

    def __init__(
        self,
        name: str,
        url: str,
        segment_minutes: int = DEFAULT_SEGMENT_MINUTES,
        output_dir: Path = OUTPUT_DIR,
        audio_format: str = "mp3",
    ):
        self.name = name
        self.url = url
        self.segment_minutes = segment_minutes
        self.output_dir = output_dir / self._safe_name(name)
        self.audio_format = audio_format

        self.output_dir.mkdir(parents=True, exist_ok=True)

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._current_recorder: Optional[SegmentRecorder] = None
        self._active = False
        self._retry_count = 0
        self._total_segments = 0
        self._last_segment_path: Optional[Path] = None
        self._segment_start_time: Optional[float] = None   # time.time() al iniciar segmento
        self._segment_planned_secs: Optional[int] = None   # duración prevista del segmento actual
        self._last_retry_logged = 0                        # usado por la GUI para el log
        self.manual_mode = False   # True = grabación manual; el programador no interviene

    @staticmethod
    def _safe_name(name: str) -> str:
        return "".join(c if c.isalnum() or c in "-_ " else "_" for c in name).strip()

    def _segment_path(self) -> Path:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        return self.output_dir / f"{self._safe_name(self.name)}_{ts}.{self.audio_format}"

    def _record_loop(self, end_time: Optional[datetime]):
        """Bucle principal: graba segmentos hasta end_time o stop_event."""
        logger.info(f"[bold green]▶ Iniciando grabación:[/bold green] {self.name}" if RICH else f"▶ Iniciando grabación: {self.name}")
        self._retry_count = 0

        while not self._stop_event.is_set():
            now = datetime.now()
            if end_time and now >= end_time:
                logger.info(f"⏹  {self.name}: hora de fin alcanzada ({end_time.strftime('%H:%M')})")
                break

            # Calcular duración real del segmento (puede ser más corto al final)
            seg_secs = self.segment_minutes * 60
            if end_time:
                remaining = (end_time - now).total_seconds()
                seg_secs = min(seg_secs, remaining)
                if seg_secs <= 0:
                    break

            out_path = self._segment_path()
            self._last_segment_path = out_path

            logger.info(
                f"🎙  [cyan]{self.name}[/cyan] → segmento {self._total_segments + 1}: "
                f"{out_path.name} ({int(seg_secs // 60)}m {int(seg_secs % 60)}s)"
                if RICH else
                f"🎙  {self.name} → {out_path.name}"
            )

            self._segment_start_time = time.time()
            self._segment_planned_secs = int(seg_secs)
            recorder = SegmentRecorder(self.url, out_path, int(seg_secs), self._stop_event)
            self._current_recorder = recorder
            success = recorder.record()
            self._current_recorder = None

            if self._stop_event.is_set():
                break

            if success:
                if self._retry_count > 0 and _slack and _slack.get():
                    _slack.get().notify_recovery(self.name, self._retry_count)
                self._total_segments += 1
                self._retry_count = 0
                self._segment_start_time = None   # reset para el siguiente
                file_size = out_path.stat().st_size if out_path.exists() else 0
                logger.info(
                    f"✅ [green]{self.name}[/green] segmento guardado "
                    f"({file_size / 1024 / 1024:.1f} MB): {out_path.name}"
                    if RICH else
                    f"✅ {self.name} segmento guardado ({file_size / 1024 / 1024:.1f} MB)"
                )
            else:
                # Fallo → reintento
                self._retry_count += 1
                if _slack and _slack.get():
                    _slack.get().notify_failure(self.name, self._retry_count, MAX_RETRIES, self.url)
                if self._retry_count > MAX_RETRIES:
                    logger.error(
                        f"❌ {self.name}: superado máximo de reintentos ({MAX_RETRIES}). "
                        "Abortando esta sesión de grabación."
                    )
                    if _slack and _slack.get():
                        _slack.get().notify_max_retries(self.name, MAX_RETRIES, self.url)
                    break

                logger.warning(
                    f"⚠️  [yellow]{self.name}[/yellow]: fallo en grabación "
                    f"(intento {self._retry_count}/{MAX_RETRIES}). "
                    f"Reintentando en {RETRY_DELAY_SECONDS}s…"
                    if RICH else
                    f"⚠️  {self.name}: fallo. Reintento {self._retry_count}/{MAX_RETRIES} en {RETRY_DELAY_SECONDS}s"
                )
                self._stop_event.wait(timeout=RETRY_DELAY_SECONDS)

        self._active = False
        logger.info(f"⏹  {self.name}: grabación finalizada. Segmentos grabados: {self._total_segments}")

    def start(self, end_time: Optional[datetime] = None):
        """Arranca la grabación en un hilo propio."""
        if self._active:
            logger.warning(f"{self.name} ya está grabando.")
            return
        self._active = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._record_loop,
            args=(end_time,),
            daemon=True,
            name=f"recorder-{self.name}",
        )
        self._thread.start()

    def stop(self):
        """Para la grabación limpiamente."""
        if not self._active:
            return
        logger.info(f"⏹  Parando {self.name}…")
        self._stop_event.set()
        if self._current_recorder:
            self._current_recorder.terminate()
        if self._thread:
            self._thread.join(timeout=15)
        self._active = False

    @property
    def is_active(self) -> bool:
        return self._active

    # ── API pública de solo lectura para la GUI ──────────────────────────────

    @property
    def total_segments(self) -> int:
        return self._total_segments

    @property
    def retry_count(self) -> int:
        return self._retry_count

    @property
    def segment_start_time(self) -> Optional[float]:
        return self._segment_start_time

    @property
    def segment_planned_secs(self) -> Optional[int]:
        return self._segment_planned_secs

    @property
    def last_segment_path(self) -> Optional[Path]:
        return self._last_segment_path

    def active_temp_file(self) -> Optional[Path]:
        """Fichero temporal .ts en crecimiento (solo HLS en curso), o None."""
        rec = self._current_recorder
        if rec and rec._is_hls(rec.url):
            ts = rec._ts_path()
            if ts.exists():
                return ts
        return None


# ─────────────────────────────────────────────────────────────────────────────
# PROGRAMADOR
# ─────────────────────────────────────────────────────────────────────────────

class TimeSlot:
    """Un bloque horario: inicio, fin (opcionalmente con fecha) y días de la semana."""

    DAYS_MAP = {
        "lun": 0, "mar": 1, "mie": 2, "mié": 2, "jue": 3,
        "vie": 4, "sab": 5, "sáb": 5, "dom": 6,
        "mon": 0, "tue": 1, "wed": 2, "thu": 3,
        "fri": 4, "sat": 5, "sun": 6,
    }

    def __init__(self, start: str, end: str, days: Optional[list[str]] = None):
        """
        start/end: "HH:MM"
        days: lista de abreviaturas (["lun","mie","vie"]) o None = todos los días
        """
        self.start_time = datetime.strptime(start, "%H:%M").time()
        self.end_time = datetime.strptime(end, "%H:%M").time()
        if days:
            self.weekdays = {self.DAYS_MAP[d.lower()] for d in days}
        else:
            self.weekdays = set(range(7))  # Todos los días

    def crosses_midnight(self) -> bool:
        return self.end_time <= self.start_time

    def is_active_now(self) -> bool:
        now = datetime.now()
        current_t = now.time().replace(second=0, microsecond=0)

        if not self.crosses_midnight():
            if now.weekday() not in self.weekdays:
                return False
            return self.start_time <= current_t < self.end_time

        # Franja que cruza medianoche (p.ej. 23:00–01:00):
        # el tramo antes de medianoche pertenece al día de inicio;
        # el tramo de madrugada pertenece al día ANTERIOR (día de inicio).
        if current_t >= self.start_time:
            return now.weekday() in self.weekdays
        if current_t < self.end_time:
            return (now.weekday() - 1) % 7 in self.weekdays
        return False

    def next_start(self) -> Optional[datetime]:
        """Devuelve el próximo datetime en que debe arrancar este slot."""
        now = datetime.now()
        for delta_days in range(8):
            candidate = (now + timedelta(days=delta_days)).replace(
                hour=self.start_time.hour,
                minute=self.start_time.minute,
                second=0,
                microsecond=0,
            )
            if candidate.weekday() not in self.weekdays:
                continue
            if candidate > now:
                return candidate
        return None

    def end_datetime_today(self) -> datetime:
        """Fin del slot referido al día de hoy (o siguiente si pasó medianoche)."""
        now = datetime.now()
        end = now.replace(
            hour=self.end_time.hour,
            minute=self.end_time.minute,
            second=0,
            microsecond=0,
        )
        if end < now:
            end += timedelta(days=1)
        return end

    def __repr__(self):
        days_str = ",".join(str(d) for d in sorted(self.weekdays)) if len(self.weekdays) < 7 else "diario"
        return f"TimeSlot({self.start_time}-{self.end_time} [{days_str}])"


class ScheduledStation:
    """Asocia una emisora con sus franjas horarias."""

    def __init__(self, station: RadioStation, slots: list[TimeSlot]):
        self.station = station
        self.slots = slots
        self._scheduler_thread: Optional[threading.Thread] = None
        self._stop_scheduler = threading.Event()

    def _find_active_slot(self) -> Optional[TimeSlot]:
        for slot in self.slots:
            if slot.is_active_now():
                return slot
        return None

    def _scheduler_loop(self):
        logger.info(f"📅 Programador activo para [bold]{self.station.name}[/bold]" if RICH else f"📅 Programador activo: {self.station.name}")
        while not self._stop_scheduler.is_set():
            # Grabación manual en curso: el programador no arranca ni para nada
            if self.station.manual_mode:
                self._stop_scheduler.wait(timeout=5)
                continue

            active = self._find_active_slot()
            if active and not self.station.is_active:
                end_dt = active.end_datetime_today()
                logger.info(
                    f"📻 [bold cyan]{self.station.name}[/bold cyan] arrancando "
                    f"hasta las {end_dt.strftime('%H:%M')}"
                    if RICH else
                    f"📻 {self.station.name} arrancando hasta las {end_dt.strftime('%H:%M')}"
                )
                self.station.start(end_time=end_dt)
            elif not active and self.station.is_active:
                self.station.stop()

            self._stop_scheduler.wait(timeout=30)  # Comprueba cada 30 s

    def start_scheduler(self):
        self._stop_scheduler.clear()
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop,
            daemon=True,
            name=f"sched-{self.station.name}",
        )
        self._scheduler_thread.start()

    def stop_scheduler(self):
        self._stop_scheduler.set()
        self.station.manual_mode = False
        self.station.stop()
        if self._scheduler_thread:
            self._scheduler_thread.join(timeout=10)


# ─────────────────────────────────────────────────────────────────────────────
# GESTOR PRINCIPAL
# ─────────────────────────────────────────────────────────────────────────────

class RecorderManager:
    """
    Orquesta todas las emisoras programadas.
    Carga configuración desde JSON y gestiona el ciclo de vida.
    """

    def __init__(self, config_path: str, output_dir: Path = OUTPUT_DIR):
        self.config_path = config_path
        self.output_dir = output_dir
        self.scheduled: list[ScheduledStation] = []
        self._running = False

    def load_config(self):
        with open(self.config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        self.output_dir = Path(cfg.get("output_dir", str(self.output_dir)))
        self.output_dir.mkdir(parents=True, exist_ok=True)

        slack_cfg = cfg.get("slack", {})
        webhook = slack_cfg.get("webhook_url", "")
        if webhook and _slack:
            _slack.configure(
                webhook_url=webhook,
                channel=slack_cfg.get("channel", ""),
                username=slack_cfg.get("username", "📻 Radio Recorder"),
            )
            logger.info("✅ Notificaciones de Slack activadas.")

        segment_minutes = cfg.get("segment_minutes", DEFAULT_SEGMENT_MINUTES)
        audio_format = cfg.get("audio_format", "mp3")

        for entry in cfg.get("stations", []):
            station = RadioStation(
                name=entry["name"],
                url=entry["url"],
                segment_minutes=entry.get("segment_minutes", segment_minutes),
                output_dir=self.output_dir,
                audio_format=entry.get("audio_format", audio_format),
            )
            slots = []
            for slot_cfg in entry.get("schedule", []):
                slot = TimeSlot(
                    start=slot_cfg["start"],
                    end=slot_cfg["end"],
                    days=slot_cfg.get("days"),
                )
                slots.append(slot)

            if not slots:
                logger.warning(f"⚠️  {station.name} no tiene franjas horarias definidas.")
            self.scheduled.append(ScheduledStation(station, slots))

        self._print_schedule()

    def _print_schedule(self):
        if not RICH:
            print(f"\n{'='*60}")
            print(f"  Radio Recorder — {len(self.scheduled)} emisoras cargadas")
            print(f"{'='*60}")
            for ss in self.scheduled:
                print(f"  📻 {ss.station.name}")
                for s in ss.slots:
                    print(f"     {s.start_time} – {s.end_time}")
            return

        table = Table(title="📻 Emisoras Programadas", show_header=True, header_style="bold magenta")
        table.add_column("Emisora", style="cyan", no_wrap=True)
        table.add_column("URL", style="dim", max_width=40)
        table.add_column("Franjas horarias", style="green")
        table.add_column("Segmento", justify="right")

        for ss in self.scheduled:
            slots_str = "\n".join(
                f"{s.start_time.strftime('%H:%M')}–{s.end_time.strftime('%H:%M')}"
                + (f" ({','.join(str(d) for d in sorted(s.weekdays))})" if len(s.weekdays) < 7 else "")
                for s in ss.slots
            )
            table.add_row(
                ss.station.name,
                ss.station.url,
                slots_str or "—",
                f"{ss.station.segment_minutes} min",
            )

        console.print(Panel(table, border_style="blue"))

    def start(self):
        self._running = True
        for ss in self.scheduled:
            ss.start_scheduler()

        logger.info("🟢 [bold]Grabador activo.[/bold] Ctrl+C para salir." if RICH else "🟢 Grabador activo. Ctrl+C para salir.")

        def _handle_signal(sig, frame):
            self.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        while self._running:
            time.sleep(1)

    def stop(self):
        logger.info("🔴 Deteniendo todas las emisoras…")
        self._running = False
        for ss in self.scheduled:
            ss.stop_scheduler()
        logger.info("✅ Todo detenido.")


# ─────────────────────────────────────────────────────────────────────────────
# GRABACIÓN INMEDIATA (sin programación)
# ─────────────────────────────────────────────────────────────────────────────

def record_now(name: str, url: str, duration_min: int, segment_min: int,
               output_dir: Path, audio_format: str):
    """Graba inmediatamente sin programación."""
    station = RadioStation(name, url, segment_min, output_dir, audio_format)
    end_time = datetime.now() + timedelta(minutes=duration_min)
    logger.info(
        f"🎙  Grabando [bold cyan]{name}[/bold cyan] durante {duration_min} min "
        f"(segmentos de {segment_min} min)"
        if RICH else
        f"🎙  Grabando {name} durante {duration_min} min"
    )
    station.start(end_time=end_time)

    def _stop(sig, frame):
        station.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    while station.is_active:
        time.sleep(1)


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="radio_recorder",
        description="Grabador de emisoras de radio con programación horaria.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Ejemplos:
  # Usar un fichero de configuración JSON (modo programado):
  python radio_recorder.py schedule --config config.json

  # Grabar ahora mismo una emisora durante 2 horas:
  python radio_recorder.py record --name "Cope" --url "http://stream.cope.es/cope" --duration 120

  # Generar un config.json de ejemplo:
  python radio_recorder.py init
""",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ── schedule ──
    sched = sub.add_parser("schedule", help="Modo programado (usa fichero JSON)")
    sched.add_argument("--config", default="config.json", help="Ruta al fichero JSON")
    sched.add_argument("--output-dir", default=str(OUTPUT_DIR), help="Directorio de salida")

    # ── record ──
    rec = sub.add_parser("record", help="Grabación inmediata de una emisora")
    rec.add_argument("--name", required=True, help="Nombre de la emisora")
    rec.add_argument("--url", required=True, help="URL del stream")
    rec.add_argument("--duration", type=int, default=60, help="Duración en minutos (por defecto 60)")
    rec.add_argument("--segment", type=int, default=DEFAULT_SEGMENT_MINUTES,
                     help=f"Duración de cada segmento en minutos (por defecto {DEFAULT_SEGMENT_MINUTES})")
    rec.add_argument("--output-dir", default=str(OUTPUT_DIR), help="Directorio de salida")
    rec.add_argument("--format", default="mp3", dest="audio_format", help="Formato de audio (mp3, aac, …)")

    # ── init ──
    sub.add_parser("init", help="Genera un config.json de ejemplo")

    return parser


EXAMPLE_CONFIG = {
    "output_dir": "grabaciones",
    "segment_minutes": 30,
    "audio_format": "mp3",
    "stations": [
        {
            "name": "COPE",
            "url": "https://cope.stream.flumotion.com/cope/main/icecast.audio",
            "segment_minutes": 60,
            "schedule": [
                {"start": "08:00", "end": "12:00"},
                {"start": "15:00", "end": "20:00"},
            ],
        },
        {
            "name": "Cadena SER",
            "url": "https://playerservices.streamtheworld.com/api/livestream-redirect/SER_SC",
            "schedule": [
                {"start": "07:00", "end": "09:00", "days": ["lun", "mar", "mie", "jue", "vie"]},
                {"start": "10:00", "end": "12:00"},
            ],
        },
        {
            "name": "RNE Radio 1",
            "url": "https://rne.stream.flumotion.com/rne/radio1/icecast.audio",
            "segment_minutes": 30,
            "schedule": [
                {"start": "09:00", "end": "11:00"},
            ],
        },
    ],
}


def cmd_init():
    out = Path("config.json")
    if out.exists():
        answer = input("config.json ya existe. ¿Sobreescribir? [s/N] ").strip().lower()
        if answer != "s":
            print("Cancelado.")
            return
    with open(out, "w", encoding="utf-8") as f:
        json.dump(EXAMPLE_CONFIG, f, ensure_ascii=False, indent=2)
    print(f"✅ config.json generado en {out.absolute()}")
    print("   Edítalo con tus emisoras y franjas horarias.")


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "init":
        cmd_init()
        return

    if args.command == "schedule":
        mgr = RecorderManager(args.config, Path(args.output_dir))
        mgr.load_config()
        mgr.start()

    elif args.command == "record":
        record_now(
            name=args.name,
            url=args.url,
            duration_min=args.duration,
            segment_min=args.segment,
            output_dir=Path(args.output_dir),
            audio_format=args.audio_format,
        )


if __name__ == "__main__":
    main()
