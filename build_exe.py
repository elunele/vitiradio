#!/usr/bin/env python3
"""
build_exe.py — Empaqueta Radio Recorder en un .exe con PyInstaller
Ejecutar en el directorio del proyecto:
    python build_exe.py
"""

import subprocess
import sys
from pathlib import Path


def check_pyinstaller():
    try:
        import PyInstaller
        print(f"✅ PyInstaller {PyInstaller.__version__} encontrado.")
    except ImportError:
        print("⚠️  PyInstaller no instalado. Instalando…")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])


def run_build():
    here = Path(__file__).parent.resolve()


    args = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",                    # Un solo .exe
        "--windowed",                   # SIN consola (GUI pura, no abre terminal negra)
        "--name", "RadioRecorder",
        # NOTA: radio_recorder.py NO va como --add-data (PyInstaller lo
        # empaqueta como módulo al importarlo la GUI). config.json tampoco:
        # la app lo lee del directorio de trabajo, junto al .exe.
        # Imports ocultos necesarios para customtkinter
        "--hidden-import", "customtkinter",
        "--hidden-import", "PIL",
        "--hidden-import", "PIL._tkinter_finder",
        "--hidden-import", "PIL.Image",
        "--collect-all", "customtkinter",
        # Descomenta para añadir icono personalizado:
        "--icon", str(here / "victor.ico"),
        str(here / "radio_gui.py"),
    ]

    print("\n🔨 Construyendo ejecutable…\n")
    result = subprocess.run(args, cwd=here)

    if result.returncode == 0:
        exe_name = "RadioRecorder.exe" if sys.platform == "win32" else "RadioRecorder"
        dist_path = here / "dist" / exe_name
        print(f"\n✅ Ejecutable creado en: {dist_path}")
        try:
            print(f"   Tamaño: {dist_path.stat().st_size / 1024 / 1024:.1f} MB")
        except Exception:
            pass
        print("\n📋 Pasos finales:")
        print("   1. Copia 'config.json' al mismo directorio que el .exe")
        print("   2. ffmpeg.exe debe estar en el PATH del sistema")
        print("      o cópialo junto al .exe")
        print("   3. Ejecuta RadioRecorder.exe  ← sin ventana negra 🎉")
    else:
        print("\n❌ Error al construir. Revisa los mensajes anteriores.")
        sys.exit(1)


if __name__ == "__main__":
    check_pyinstaller()
    run_build()
