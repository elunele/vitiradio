#!/usr/bin/env python3
"""
Radio Recorder — Interfaz Gráfica
GUI completa para grabar emisoras de radio con programación horaria.
"""

import os
import sys
import json
import time
import queue
import threading
import subprocess
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional

import customtkinter as ctk
from tkinter import filedialog, messagebox, StringVar, BooleanVar

# ── Importar el núcleo grabador (mismo directorio) ────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from radio_recorder import (
    RadioStation, ScheduledStation, TimeSlot,
    DEFAULT_SEGMENT_MINUTES, OUTPUT_DIR, EXAMPLE_CONFIG
)

# ── Tema ──────────────────────────────────────────────────────────────────────
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")

# ── Paleta ────────────────────────────────────────────────────────────────────
C_BG       = "#0d0f14"
C_PANEL    = "#13161e"
C_CARD     = "#1a1e2a"
C_BORDER   = "#252a38"
C_ACCENT   = "#e8383d"
C_ACCENT2  = "#ff6b35"
C_GREEN    = "#2ecc71"
C_YELLOW   = "#f39c12"
C_RED      = "#e74c3c"
C_MUTED    = "#4a5068"
C_TEXT     = "#dce1f0"
C_TEXT_DIM = "#6b7394"

DAYS_ES = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
DAY_KEYS = ["lun", "mar", "mie", "jue", "vie", "sab", "dom"]


# ─────────────────────────────────────────────────────────────────────────────
# MODELO DE ESTADO de una emisora (para la GUI)
# ─────────────────────────────────────────────────────────────────────────────

class StationState:
    def __init__(self, cfg: dict):
        self.name: str = cfg["name"]
        self.url: str = cfg["url"]
        self.segment_minutes: int = cfg.get("segment_minutes", DEFAULT_SEGMENT_MINUTES)
        self.audio_format: str = cfg.get("audio_format", "mp3")
        self.schedule_cfgs: list[dict] = cfg.get("schedule", [])

        self.station: Optional[RadioStation] = None
        self.scheduled: Optional[ScheduledStation] = None

        # Estado visible
        self.status: str = "stopped"      # stopped | recording | waiting | error
        self.segments_done: int = 0
        self.current_file: str = ""
        self.segment_start: Optional[datetime] = None
        self.retries: int = 0
        self.total_mb: float = 0.0
        self.next_slot_str: str = ""

    def build(self, output_dir: Path):
        self.station = RadioStation(
            name=self.name,
            url=self.url,
            segment_minutes=self.segment_minutes,
            output_dir=output_dir,
            audio_format=self.audio_format,
        )
        slots = []
        for s in self.schedule_cfgs:
            slots.append(TimeSlot(s["start"], s["end"], s.get("days")))
        self.scheduled = ScheduledStation(self.station, slots)

    def start_scheduler(self):
        if self.scheduled:
            self.scheduled.start_scheduler()

    def stop_scheduler(self):
        if self.scheduled:
            self.scheduled.stop_scheduler()

    def is_recording(self) -> bool:
        return self.station.is_active if self.station else False


# ─────────────────────────────────────────────────────────────────────────────
# TARJETA DE EMISORA
# ─────────────────────────────────────────────────────────────────────────────

class StationCard(ctk.CTkFrame):
    def __init__(self, parent, state: StationState, log_cb, **kw):
        super().__init__(parent, fg_color=C_CARD, corner_radius=10, border_width=1,
                         border_color=C_BORDER, **kw)
        self.state = state
        self.log_cb = log_cb
        self._build()

    def _build(self):
        self.grid_columnconfigure(1, weight=1)

        # — Indicador de estado (círculo) —
        self.indicator = ctk.CTkLabel(self, text="●", font=("Courier", 22),
                                      text_color=C_MUTED, width=30)
        self.indicator.grid(row=0, column=0, rowspan=2, padx=(14, 6), pady=10, sticky="ns")

        # — Nombre —
        self.lbl_name = ctk.CTkLabel(self, text=self.state.name,
                                     font=ctk.CTkFont("Courier New", 15, "bold"),
                                     text_color=C_TEXT, anchor="w")
        self.lbl_name.grid(row=0, column=1, sticky="ew", padx=4, pady=(10, 0))

        # — URL —
        url_short = self.state.url[:55] + "…" if len(self.state.url) > 55 else self.state.url
        self.lbl_url = ctk.CTkLabel(self, text=url_short, font=("Courier New", 10),
                                    text_color=C_TEXT_DIM, anchor="w")
        self.lbl_url.grid(row=1, column=1, sticky="ew", padx=4, pady=(0, 8))

        # — Stats frame —
        stats = ctk.CTkFrame(self, fg_color="transparent")
        stats.grid(row=2, column=0, columnspan=3, sticky="ew", padx=14, pady=(0, 6))
        for i in range(4):
            stats.grid_columnconfigure(i, weight=1)

        def stat_pair(parent, col, label, var):
            ctk.CTkLabel(parent, text=label, font=("Courier New", 9),
                         text_color=C_TEXT_DIM).grid(row=0, column=col, sticky="w", padx=6)
            lbl = ctk.CTkLabel(parent, textvariable=var, font=("Courier New", 11, "bold"),
                               text_color=C_TEXT)
            lbl.grid(row=1, column=col, sticky="w", padx=6)
            return lbl

        self._sv_status   = StringVar(value="Detenida")
        self._sv_segments = StringVar(value="0")
        self._sv_size     = StringVar(value="0.0 MB")
        self._sv_next     = StringVar(value="—")

        stat_pair(stats, 0, "ESTADO",    self._sv_status)
        stat_pair(stats, 1, "PARTES",    self._sv_segments)
        stat_pair(stats, 2, "GRABADO",   self._sv_size)
        stat_pair(stats, 3, "PRÓXIMA",   self._sv_next)

        # — Barra de progreso del segmento actual —
        self.progress = ctk.CTkProgressBar(self, height=4, fg_color=C_BORDER,
                                           progress_color=C_ACCENT)
        self.progress.set(0)
        self.progress.grid(row=3, column=0, columnspan=3, sticky="ew", padx=14, pady=(2, 4))

        # — Fichero actual —
        self._sv_file = StringVar(value="")
        self.lbl_file = ctk.CTkLabel(self, textvariable=self._sv_file,
                                     font=("Courier New", 9), text_color=C_TEXT_DIM, anchor="w")
        self.lbl_file.grid(row=4, column=0, columnspan=3, sticky="ew", padx=14, pady=(0, 6))

        # — Botones —
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.grid(row=0, column=2, rowspan=2, padx=10, pady=8)

        self.btn_record = ctk.CTkButton(btn_frame, text="▶ GRABAR AHORA",
                                        width=130, height=28,
                                        fg_color=C_ACCENT, hover_color="#b02a2e",
                                        font=("Courier New", 11, "bold"),
                                        command=self._toggle_manual)
        self.btn_record.pack(pady=(0, 4))

        self.btn_open = ctk.CTkButton(btn_frame, text="📁 Carpeta",
                                      width=130, height=24,
                                      fg_color=C_BORDER, hover_color=C_MUTED,
                                      font=("Courier New", 10),
                                      command=self._open_folder)
        self.btn_open.pack()

        self._manual_active = False

    def _toggle_manual(self):
        if not self._manual_active:
            self._start_manual()
        else:
            self._stop_manual()

    def _start_manual(self):
        # Duración opcional (vacío o cancelar = grabar hasta pulsar DETENER)
        dlg = ctk.CTkInputDialog(
            title=f"Grabar ahora — {self.state.name}",
            text="Duración en minutos\n(vacío = hasta que pulses DETENER):",
        )
        raw = (dlg.get_input() or "").strip()
        end_time = None
        if raw:
            try:
                minutes = int(raw)
                if minutes <= 0:
                    raise ValueError
                end_time = datetime.now() + timedelta(minutes=minutes)
            except ValueError:
                messagebox.showerror("Error", "La duración debe ser un número entero de minutos.")
                return

        self._manual_active = True
        self.btn_record.configure(text="⏹ DETENER", fg_color=C_MUTED, hover_color=C_RED)
        if self.state.station:
            self.state.station.manual_mode = True
            self.state.station.start(end_time=end_time)
        if end_time:
            self.log_cb(f"▶ Grabación manual iniciada: {self.state.name} "
                        f"(hasta {end_time.strftime('%H:%M')})")
        else:
            self.log_cb(f"▶ Grabación manual iniciada: {self.state.name}")

    def _stop_manual(self):
        self._manual_active = False
        self.btn_record.configure(text="▶ GRABAR AHORA", fg_color=C_ACCENT, hover_color="#b02a2e")

        def _do():
            if self.state.station:
                self.state.station.stop()
                self.state.station.manual_mode = False

        threading.Thread(target=_do, daemon=True).start()
        self.log_cb(f"⏹ Grabación manual detenida: {self.state.name}")

    def _open_folder(self):
        folder = self.state.station.output_dir if self.state.station else None
        if folder and folder.exists():
            try:
                if sys.platform == "win32":
                    os.startfile(str(folder))
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(folder)])
                else:
                    subprocess.Popen(["xdg-open", str(folder)])
            except Exception:
                pass

    def refresh(self):
        """Llamado periódicamente para actualizar la UI con el estado real."""
        s = self.state
        is_rec = s.is_recording()

        # La grabación manual terminó sola (duración cumplida) → resetear botón
        if self._manual_active and not is_rec:
            self._manual_active = False
            if s.station:
                s.station.manual_mode = False
            self.btn_record.configure(text="▶ GRABAR AHORA", fg_color=C_ACCENT,
                                      hover_color="#b02a2e")
            self.log_cb(f"⏹ Grabación manual finalizada: {s.name}")

        # Detectar reintento activo
        is_retrying = (s.station and s.station.retry_count > 0 and not is_rec)

        # Color del indicador + texto de estado
        if is_rec:
            # Parpadeo visual: alterna entre dos símbolos cada segundo
            tick = int(time.time() * 2) % 2
            color = C_GREEN
            status_txt = "◉ GRABANDO" if tick else "● GRABANDO"
            self.configure(border_color=C_GREEN)
        elif is_retrying:
            color = C_ACCENT2
            r = s.station.retry_count
            status_txt = f"↻ REINTENTANDO ({r}/10)"
            self.configure(border_color=C_ACCENT2)
        elif s.status == "error":
            color = C_RED
            status_txt = "✕ ERROR"
            self.configure(border_color=C_RED)
        elif s.schedule_cfgs:
            color = C_YELLOW
            status_txt = "◌ En espera"
            self.configure(border_color=C_BORDER)
        else:
            color = C_MUTED
            status_txt = "— Detenida"
            self.configure(border_color=C_BORDER)

        self.indicator.configure(text_color=color)
        self._sv_status.set(status_txt)

        # Contadores desde el objeto RadioStation
        if s.station:
            segs = s.station.total_segments
            retries = s.station.retry_count
            self._sv_segments.set(f"{segs}" + (f"  ⚠{retries}" if retries > 0 else ""))

            # Tamaño: suma ficheros finales + el .tmp.ts activo (HLS en curso)
            if s.station.output_dir.exists():
                total = sum(f.stat().st_size for f in s.station.output_dir.glob(f"*.{s.audio_format}"))
                ts = s.station.active_temp_file() if is_rec else None
                if ts:
                    total += ts.stat().st_size
                self._sv_size.set(f"{total / 1024 / 1024:.1f} MB")

            # Fichero actual: mostrar progreso del .tmp.ts mientras HLS graba
            last = s.station.last_segment_path
            if last:
                ts = s.station.active_temp_file() if is_rec else None
                if ts:
                    size_kb = ts.stat().st_size // 1024
                    self._sv_file.set(f"↳ {last.name}  [{size_kb} KB grabados]")
                else:
                    self._sv_file.set(f"↳ {last.name}")

        # Progreso del segmento actual (usa la duración REAL planificada,
        # que puede ser menor que segment_minutes en el último tramo)
        if is_rec and s.station and s.station.segment_start_time:
            planned = s.station.segment_planned_secs or (s.segment_minutes * 60)
            elapsed = time.time() - s.station.segment_start_time
            progress = min(elapsed / max(planned, 1), 1.0)
            self.progress.set(progress)
            self.progress.configure(progress_color=C_GREEN if progress < 0.9 else C_YELLOW)
        else:
            self.progress.set(0)

        # Próxima franja
        if not is_rec and s.scheduled:
            nxt_times = []
            for slot in s.scheduled.slots:
                nxt = slot.next_start()
                if nxt:
                    nxt_times.append(nxt)
            if nxt_times:
                nxt_times.sort()
                self._sv_next.set(nxt_times[0].strftime("%H:%M"))
            else:
                self._sv_next.set("—")
        elif is_rec and s.scheduled:
            active_slot = next((sl for sl in s.scheduled.slots if sl.is_active_now()), None)
            if active_slot:
                self._sv_next.set(f"Hasta {active_slot.end_time.strftime('%H:%M')}")


# ─────────────────────────────────────────────────────────────────────────────
# DIALOGO: AÑADIR / EDITAR EMISORA
# ─────────────────────────────────────────────────────────────────────────────

class StationDialog(ctk.CTkToplevel):
    def __init__(self, parent, existing: Optional[dict] = None):
        super().__init__(parent)
        self.title("Emisora" if not existing else f"Editar — {existing['name']}")
        self.geometry("520x600")
        self.resizable(False, False)
        self.configure(fg_color=C_PANEL)
        self.grab_set()

        self.result: Optional[dict] = None
        self._slot_rows: list[dict] = []

        self._build(existing or {})

    def _build(self, cfg: dict):
        pad = {"padx": 20, "pady": 6}

        ctk.CTkLabel(self, text="NOMBRE DE LA EMISORA",
                     font=("Courier New", 10), text_color=C_TEXT_DIM).pack(anchor="w", **pad)
        self.e_name = ctk.CTkEntry(self, placeholder_text="COPE, RNE, SER…",
                                   fg_color=C_CARD, border_color=C_BORDER)
        self.e_name.pack(fill="x", **pad)
        if cfg.get("name"):
            self.e_name.insert(0, cfg["name"])

        ctk.CTkLabel(self, text="URL DEL STREAM",
                     font=("Courier New", 10), text_color=C_TEXT_DIM).pack(anchor="w", **pad)
        self.e_url = ctk.CTkEntry(self, placeholder_text="https://…",
                                  fg_color=C_CARD, border_color=C_BORDER)
        self.e_url.pack(fill="x", **pad)
        if cfg.get("url"):
            self.e_url.insert(0, cfg["url"])

        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", **pad)
        ctk.CTkLabel(row, text="SEGMENTO (min)", font=("Courier New", 10),
                     text_color=C_TEXT_DIM).pack(side="left")
        self.e_seg = ctk.CTkEntry(row, width=60, fg_color=C_CARD, border_color=C_BORDER)
        self.e_seg.insert(0, str(cfg.get("segment_minutes", DEFAULT_SEGMENT_MINUTES)))
        self.e_seg.pack(side="left", padx=(10, 30))

        ctk.CTkLabel(row, text="FORMATO", font=("Courier New", 10),
                     text_color=C_TEXT_DIM).pack(side="left")
        self.e_fmt = ctk.CTkOptionMenu(row, values=["mp3", "aac", "ogg", "flac"],
                                        fg_color=C_CARD, button_color=C_BORDER,
                                        dropdown_fg_color=C_CARD)
        self.e_fmt.set(cfg.get("audio_format", "mp3"))
        self.e_fmt.pack(side="left", padx=10)

        # — Franjas horarias —
        ctk.CTkLabel(self, text="FRANJAS HORARIAS",
                     font=("Courier New", 10), text_color=C_TEXT_DIM).pack(anchor="w", **pad)

        self.slots_frame = ctk.CTkScrollableFrame(self, height=220,
                                                   fg_color=C_CARD, corner_radius=8)
        self.slots_frame.pack(fill="x", **pad)

        for s in cfg.get("schedule", []):
            self._add_slot_row(s)
        if not cfg.get("schedule"):
            self._add_slot_row({})

        ctk.CTkButton(self, text="＋ Añadir franja", fg_color=C_BORDER,
                      hover_color=C_MUTED, font=("Courier New", 11),
                      command=lambda: self._add_slot_row({})).pack(**pad)

        # — Botones OK / Cancelar —
        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=14)
        ctk.CTkButton(btns, text="Guardar", fg_color=C_ACCENT,
                      hover_color="#b02a2e", font=("Courier New", 12, "bold"),
                      command=self._save).pack(side="right", padx=6)
        ctk.CTkButton(btns, text="Cancelar", fg_color=C_BORDER,
                      hover_color=C_MUTED, font=("Courier New", 12),
                      command=self.destroy).pack(side="right")

    def _add_slot_row(self, cfg: dict):
        row_data = {}
        frame = ctk.CTkFrame(self.slots_frame, fg_color=C_BORDER, corner_radius=6)
        frame.pack(fill="x", pady=4, padx=4)

        time_row = ctk.CTkFrame(frame, fg_color="transparent")
        time_row.pack(fill="x", padx=8, pady=(6, 2))

        ctk.CTkLabel(time_row, text="De", font=("Courier New", 11),
                     text_color=C_TEXT_DIM).pack(side="left")
        e_start = ctk.CTkEntry(time_row, width=70, placeholder_text="08:00",
                               fg_color=C_CARD, border_color=C_BORDER)
        if cfg.get("start"):
            e_start.insert(0, cfg["start"])
        e_start.pack(side="left", padx=6)

        ctk.CTkLabel(time_row, text="a", font=("Courier New", 11),
                     text_color=C_TEXT_DIM).pack(side="left")
        e_end = ctk.CTkEntry(time_row, width=70, placeholder_text="12:00",
                             fg_color=C_CARD, border_color=C_BORDER)
        if cfg.get("end"):
            e_end.insert(0, cfg["end"])
        e_end.pack(side="left", padx=6)

        row_data["start"] = e_start
        row_data["end"] = e_end

        # Días
        days_row = ctk.CTkFrame(frame, fg_color="transparent")
        days_row.pack(fill="x", padx=8, pady=(2, 6))
        ctk.CTkLabel(days_row, text="Días:", font=("Courier New", 10),
                     text_color=C_TEXT_DIM).pack(side="left")

        existing_days = set(cfg.get("days", DAY_KEYS))
        day_vars = []
        for i, (label, key) in enumerate(zip(DAYS_ES, DAY_KEYS)):
            var = BooleanVar(value=(key in existing_days))
            chk = ctk.CTkCheckBox(days_row, text=label, variable=var,
                                   font=("Courier New", 10),
                                   checkbox_width=14, checkbox_height=14,
                                   fg_color=C_ACCENT, hover_color="#b02a2e")
            chk.pack(side="left", padx=3)
            day_vars.append((key, var))
        row_data["days"] = day_vars

        # Botón eliminar
        def _remove():
            frame.destroy()
            self._slot_rows.remove(row_data)

        ctk.CTkButton(time_row, text="✕", width=28, height=24,
                      fg_color="transparent", hover_color=C_RED,
                      text_color=C_RED, font=("Courier New", 12),
                      command=_remove).pack(side="right")

        self._slot_rows.append(row_data)

    def _save(self):
        name = self.e_name.get().strip()
        url = self.e_url.get().strip()
        if not name or not url:
            messagebox.showerror("Error", "Nombre y URL son obligatorios.")
            return

        try:
            seg = int(self.e_seg.get())
        except ValueError:
            messagebox.showerror("Error", "El segmento debe ser un número.")
            return

        slots = []
        for row in self._slot_rows:
            start = row["start"].get().strip()
            end = row["end"].get().strip()
            if not start or not end:
                continue
            selected_days = [k for k, v in row["days"] if v.get()]
            slot = {"start": start, "end": end}
            if len(selected_days) < 7:
                slot["days"] = selected_days
            slots.append(slot)

        self.result = {
            "name": name,
            "url": url,
            "segment_minutes": seg,
            "audio_format": self.e_fmt.get(),
            "schedule": slots,
        }
        self.destroy()


# ─────────────────────────────────────────────────────────────────────────────
# VENTANA PRINCIPAL
# ─────────────────────────────────────────────────────────────────────────────

class RadioRecorderApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("📻 Viti Radio")
        self.geometry("960x720")
        self.minsize(800, 600)
        self.configure(fg_color=C_BG)

        self._states: list[StationState] = []
        self._cards: list[StationCard] = []
        self._running = False
        self._output_dir = Path("grabaciones")
        self._config_path: Optional[Path] = None
        self._log_queue: queue.Queue = queue.Queue()

        self._build_ui()
        self._load_default_config()
        self._start_refresh_loop()

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        # ── Barra superior ────────────────────────────────────────────────────
        header = ctk.CTkFrame(self, fg_color=C_PANEL, height=54, corner_radius=0)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)

        ctk.CTkLabel(header, text="📻  Viti Radio",
                     font=ctk.CTkFont("Courier New", 18, "bold"),
                     text_color=C_ACCENT).pack(side="left", padx=20)

        # Botones de la barra
        btn_kw = dict(height=30, font=("Courier New", 11), corner_radius=6)

        self.btn_start_all = ctk.CTkButton(header, text="▶ INICIAR TODO",
                                           fg_color=C_GREEN, hover_color="#27ae60",
                                           text_color="#000", command=self._start_all, **btn_kw)
        self.btn_start_all.pack(side="right", padx=6, pady=10)

        self.btn_stop_all = ctk.CTkButton(header, text="⏹ DETENER TODO",
                                          fg_color=C_MUTED, hover_color=C_RED,
                                          command=self._stop_all, **btn_kw)
        self.btn_stop_all.pack(side="right", padx=6, pady=10)

        ctk.CTkButton(header, text="＋ Emisora",
                      fg_color=C_ACCENT, hover_color="#b02a2e",
                      command=self._add_station, **btn_kw).pack(side="right", padx=6, pady=10)

        ctk.CTkButton(header, text="📂 Cargar JSON",
                      fg_color=C_BORDER, hover_color=C_MUTED,
                      command=self._load_config_dialog, **btn_kw).pack(side="right", padx=6, pady=10)

        ctk.CTkButton(header, text="💾 Guardar JSON",
                      fg_color=C_BORDER, hover_color=C_MUTED,
                      command=self._save_config, **btn_kw).pack(side="right", padx=6, pady=10)

        # ── Estado global ──────────────────────────────────────────────────────
        self._sv_global = StringVar(value="● Sistema detenido")
        ctk.CTkLabel(header, textvariable=self._sv_global,
                     font=("Courier New", 11), text_color=C_TEXT_DIM).pack(side="left", padx=10)

        # ── Barra de resumen visual (semáforos de emisoras) ───────────────────
        self.summary_bar = ctk.CTkFrame(self, fg_color=C_PANEL, height=52, corner_radius=0)
        self.summary_bar.pack(fill="x", side="top")
        self.summary_bar.pack_propagate(False)
        self._summary_pills: list[ctk.CTkFrame] = []   # se regeneran al cambiar emisoras

        # ── Cuerpo: panel emisoras + panel logs ───────────────────────────────
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=10, pady=8)
        body.grid_columnconfigure(0, weight=3)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        # Panel de emisoras
        stations_outer = ctk.CTkFrame(body, fg_color=C_PANEL, corner_radius=10)
        stations_outer.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        stations_outer.grid_rowconfigure(1, weight=1)
        stations_outer.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(stations_outer, text="EMISORAS",
                     font=("Courier New", 11, "bold"), text_color=C_MUTED).grid(
                         row=0, column=0, sticky="w", padx=14, pady=(10, 4))

        self.stations_scroll = ctk.CTkScrollableFrame(stations_outer, fg_color="transparent")
        self.stations_scroll.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 6))
        self.stations_scroll.grid_columnconfigure(0, weight=1)

        # Panel de logs
        logs_outer = ctk.CTkFrame(body, fg_color=C_PANEL, corner_radius=10)
        logs_outer.grid(row=0, column=1, sticky="nsew")
        logs_outer.grid_rowconfigure(1, weight=1)
        logs_outer.grid_columnconfigure(0, weight=1)

        log_header = ctk.CTkFrame(logs_outer, fg_color="transparent")
        log_header.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
        ctk.CTkLabel(log_header, text="ACTIVIDAD",
                     font=("Courier New", 11, "bold"), text_color=C_MUTED).pack(side="left")
        ctk.CTkButton(log_header, text="Limpiar", width=60, height=22,
                      fg_color=C_BORDER, hover_color=C_MUTED,
                      font=("Courier New", 9),
                      command=self._clear_log).pack(side="right")

        self.log_box = ctk.CTkTextbox(logs_outer, fg_color=C_CARD,
                                      font=("Courier New", 10),
                                      text_color=C_TEXT_DIM,
                                      wrap="word", state="disabled",
                                      corner_radius=8)
        self.log_box.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 6))

        # ── Barra inferior ────────────────────────────────────────────────────
        footer = ctk.CTkFrame(self, fg_color=C_PANEL, height=30, corner_radius=0)
        footer.pack(fill="x", side="bottom")
        footer.pack_propagate(False)

        self._sv_footer = StringVar(value="Listo.")
        ctk.CTkLabel(footer, textvariable=self._sv_footer,
                     font=("Courier New", 10), text_color=C_TEXT_DIM).pack(side="left", padx=14)

        self._sv_time = StringVar()
        ctk.CTkLabel(footer, textvariable=self._sv_time,
                     font=("Courier New", 10), text_color=C_MUTED).pack(side="right", padx=14)

    # ── Tarjetas ──────────────────────────────────────────────────────────────

    def _rebuild_cards(self):
        for w in self.stations_scroll.winfo_children():
            w.destroy()
        self._cards.clear()
        for state in self._states:
            card = StationCard(self.stations_scroll, state, self._log)
            card.pack(fill="x", padx=2, pady=4)
            self.stations_scroll.grid_columnconfigure(0, weight=1)
            self._cards.append(card)
        self._rebuild_summary_pills()

    def _rebuild_summary_pills(self):
        """Crea las píldoras de resumen en la barra superior (una por emisora)."""
        for w in self.summary_bar.winfo_children():
            w.destroy()
        self._summary_pills.clear()

        ctk.CTkLabel(self.summary_bar, text="RESUMEN:",
                     font=("Courier New", 9, "bold"), text_color=C_MUTED).pack(side="left", padx=(12, 4), pady=10)

        for state in self._states:
            pill = ctk.CTkFrame(self.summary_bar, fg_color=C_CARD,
                                corner_radius=8, border_width=1, border_color=C_BORDER)
            pill.pack(side="left", padx=4, pady=8, ipadx=6, ipady=2)
            pill._state_ref = state  # referencia para refresco

            dot = ctk.CTkLabel(pill, text="●", font=("Courier New", 13),
                               text_color=C_MUTED)
            dot.pack(side="left", padx=(6, 2))

            name_short = state.name[:14] + ("…" if len(state.name) > 14 else "")
            lbl = ctk.CTkLabel(pill, text=name_short, font=("Courier New", 10, "bold"),
                               text_color=C_TEXT)
            lbl.pack(side="left", padx=(0, 6))

            pill._dot = dot
            pill._lbl = lbl
            self._summary_pills.append(pill)

    def _refresh_summary(self):
        """Actualiza los colores de las píldoras según el estado actual."""
        for pill in self._summary_pills:
            s = pill._state_ref
            is_rec = s.is_recording()
            is_retrying = (s.station and s.station.retry_count > 0 and not is_rec)

            if is_rec:
                tick = int(time.time() * 2) % 2
                color = C_GREEN
                dot_txt = "◉" if tick else "●"
                pill.configure(border_color=C_GREEN)
            elif is_retrying:
                color = C_ACCENT2
                dot_txt = "↻"
                pill.configure(border_color=C_ACCENT2)
            elif s.schedule_cfgs:
                color = C_YELLOW
                dot_txt = "◌"
                pill.configure(border_color=C_BORDER)
            else:
                color = C_MUTED
                dot_txt = "●"
                pill.configure(border_color=C_BORDER)

            pill._dot.configure(text=dot_txt, text_color=color)

    # ── Config ────────────────────────────────────────────────────────────────

    def _load_default_config(self):
        p = Path("config.json")
        if p.exists():
            self._load_config(p)
        else:
            self._log("No se encontró config.json. Usa '＋ Emisora' o carga un fichero.")

    def _load_config_dialog(self):
        path = filedialog.askopenfilename(
            title="Cargar configuración",
            filetypes=[("JSON", "*.json"), ("Todos", "*.*")],
        )
        if path:
            self._load_config(Path(path))

    def _load_config(self, path: Path):
        self._stop_all()
        try:
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            messagebox.showerror("Error", f"No se pudo cargar el fichero:\n{e}")
            return

        self._config_path = path
        self._output_dir = Path(cfg.get("output_dir", "grabaciones"))
        self._output_dir.mkdir(parents=True, exist_ok=True)

        global_seg = cfg.get("segment_minutes", DEFAULT_SEGMENT_MINUTES)
        global_fmt = cfg.get("audio_format", "mp3")

        self._states.clear()
        for entry in cfg.get("stations", []):
            entry.setdefault("segment_minutes", global_seg)
            entry.setdefault("audio_format", global_fmt)
            st = StationState(entry)
            st.build(self._output_dir)
            self._states.append(st)

        self._rebuild_cards()
        self._log(f"✅ Config cargada: {path.name} ({len(self._states)} emisoras)")
        self.title("📻 Viti Radio")

    def _save_config(self):
        path = filedialog.asksaveasfilename(
            title="Guardar configuración",
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
            initialfile=self._config_path.name if self._config_path else "config.json",
        )
        if not path:
            return
        cfg = {
            "output_dir": str(self._output_dir),
            "segment_minutes": DEFAULT_SEGMENT_MINUTES,
            "audio_format": "mp3",
            "stations": [
                {
                    "name": s.name,
                    "url": s.url,
                    "segment_minutes": s.segment_minutes,
                    "audio_format": s.audio_format,
                    "schedule": s.schedule_cfgs,
                }
                for s in self._states
            ],
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        self._log(f"💾 Config guardada: {path}")

    # ── Emisoras ──────────────────────────────────────────────────────────────

    def _add_station(self):
        dlg = StationDialog(self)
        self.wait_window(dlg)
        if dlg.result:
            st = StationState(dlg.result)
            st.build(self._output_dir)
            self._states.append(st)
            self._rebuild_cards()
            self._log(f"＋ Emisora añadida: {st.name}")

    # ── Control global ────────────────────────────────────────────────────────

    def _start_all(self):
        if self._running:
            return
        self._running = True
        for st in self._states:
            st.start_scheduler()
        self._sv_global.set("● Sistema activo — programación en marcha")
        self._log("▶ Programación iniciada para todas las emisoras.")
        self.btn_start_all.configure(fg_color=C_MUTED, state="disabled")
        self.btn_stop_all.configure(fg_color=C_RED, hover_color="#a93226", state="normal")

    def _stop_all(self):
        # Para también si _running es False (p.ej. emisoras paradas individualmente)
        self._running = False
        self._sv_global.set("⏳ Deteniendo…")
        self.btn_stop_all.configure(state="disabled")
        self.btn_start_all.configure(state="disabled")

        def _do_stop():
            for st in self._states:
                st.stop_scheduler()
            # Volver al hilo de la GUI para actualizar botones
            self.after(0, self._on_stopped)

        threading.Thread(target=_do_stop, daemon=True).start()

    def _on_stopped(self):
        self._sv_global.set("● Sistema detenido")
        self._log("⏹ Todas las grabaciones detenidas.")
        self.btn_start_all.configure(fg_color=C_GREEN, state="normal")
        self.btn_stop_all.configure(fg_color=C_MUTED, state="normal")

    # ── Logs ──────────────────────────────────────────────────────────────────

    def _log(self, msg: str):
        self._log_queue.put(msg)

    def _flush_logs(self):
        while not self._log_queue.empty():
            msg = self._log_queue.get_nowait()
            ts = datetime.now().strftime("%H:%M:%S")
            self.log_box.configure(state="normal")
            self.log_box.insert("end", f"[{ts}] {msg}\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

    def _clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    # ── Loop de refresco ──────────────────────────────────────────────────────

    def _start_refresh_loop(self):
        self._refresh()

    def _refresh(self):
        # Reloj
        self._sv_time.set(datetime.now().strftime("%A %d/%m/%Y  %H:%M:%S"))

        # Barra de resumen superior (píldoras)
        self._refresh_summary()

        # Tarjetas
        for card in self._cards:
            card.refresh()

        # Logs desde la cola
        self._flush_logs()

        # Detectar fallos para el log (sin resetear el contador, la tarjeta lo muestra)
        for st in self._states:
            if st.station:
                current = st.station.retry_count
                if current > 0 and current != st.station._last_retry_logged:
                    self._log(f"⚠️  {st.name}: reintentando conexión ({current}/10)…")
                st.station._last_retry_logged = current

        # Stats globales en footer
        total_active = sum(1 for s in self._states if s.is_recording())
        total_retrying = sum(
            1 for s in self._states
            if s.station and s.station.retry_count > 0 and not s.is_recording()
        )
        footer_parts = [f"{total_active} grabando", f"{len(self._states)} configuradas"]
        if total_retrying:
            footer_parts.append(f"⚠ {total_retrying} reintentando")
        footer_parts.append("Programación ACTIVA" if self._running else "Programación DETENIDA")
        self._sv_footer.set("  ·  ".join(footer_parts))

        self.after(1000, self._refresh)   # Cada 1 s (para el parpadeo)

    # ── Cierre ────────────────────────────────────────────────────────────────

    def on_close(self):
        if messagebox.askyesno("Salir", "¿Detener todas las grabaciones y salir?"):
            self._stop_all()
            self.destroy()


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    app = RadioRecorderApp()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()


if __name__ == "__main__":
    main()
