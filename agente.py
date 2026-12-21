from array import array
import base64
from contextlib import nullcontext
import ctypes
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.request
import webbrowser
import mss
import pyautogui
from openai import OpenAI
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat, ImageTk

# --- LIBRERIE VOCE E MICROFONO ---
try:
    import edge_tts
    TTS_DISPONIBILE = True
except Exception:
    TTS_DISPONIBILE = False

try:
    import sounddevice as sd
    import speech_recognition as sr
    STT_DISPONIBILE = True
except Exception:
    STT_DISPONIBILE = False

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0
FONT_UI = "Segoe UI" if IS_WINDOWS else "Helvetica Neue"

if IS_WINDOWS:
    try:
        import uiautomation as auto
        UIA_DISPONIBILE = True
    except ImportError:
        UIA_DISPONIBILE = False
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
else:
    UIA_DISPONIBILE = False

OCR_DISPONIBILE = IS_WINDOWS or IS_MAC
if IS_MAC:
    try:
        import Quartz  # type: ignore
        import Vision  # type: ignore
    except ImportError:
        OCR_DISPONIBILE = False

pyautogui.FAILSAFE = True

# Doppio modello: testo preciso (7b) + visione solo quando serve
MODELLO_TESTO = "qwen2.5:7b"
MODELLO_VISIONE = "qwen3-vl:4b-instruct"

# Cartella dati con pieni permessi di scrittura
if IS_WINDOWS:
    CARTELLA_DATI = os.path.join(os.getenv("APPDATA", os.path.expanduser("~")), "Nitro")
else:
    CARTELLA_DATI = os.path.join(os.path.expanduser("~"), ".nitro")
os.makedirs(CARTELLA_DATI, exist_ok=True)
FILE_MEMORIA = os.path.join(CARTELLA_DATI, "memoria_nitro.json")

# Voce neurale italiana (Microsoft Edge TTS)
VOCE_TTS = "it-IT-DiegoNeural"
WAKE_WORDS = ("nitro", "nitrò", "niter", "neitro", "mitro")

# Parametri microfono (sounddevice)
SAMPLE_RATE = 16000
BLOCK_SIZE = 1024

# Coordinate (x1, y1, x2, y2) della barra Nitro per evitare auto-clic
OVERLAY_BOUNDS: tuple[int, int, int, int] | None = None

# Offset verticale per doppio clic in base all'app sotto il cursore
OFFSET_Y_DOPPIO_CLIC = {
    "shapr3d": -70,   # titolo sotto la miniatura: clicca sopra sull'anteprima
    "explorer": 0,    # Esplora file: clic diretto sul nome
    "esplora file": 0,
    "finder": 0,      # Finder (macOS)
    "vscode": 0,      # VS Code: clic diretto sul nome file
    "visual studio code": 0,
    "chrome": 0,
}

client = OpenAI(
    base_url="http://localhost:11434/v1",
    api_key="ollama"
)


def preriscalda_modello(nome_modello: str, keep_alive: str = "30m"):
    """Carica il modello in VRAM tramite API nativa Ollama (che rispetta keep_alive)."""
    def _task():
        try:
            payload = json.dumps({
                "model": nome_modello,
                "prompt": "",
                "keep_alive": keep_alive
            }).encode("utf-8")
            req = urllib.request.Request(
                "http://localhost:11434/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=60) as _:
                pass
        except Exception:
            pass
    threading.Thread(target=_task, daemon=True).start()


# --- UTILITÀ AUDIO (SOUNDDEVICE SENZA PYAUDIO / AUDIOOP) ---
def _calcola_rms_int16(dati: bytes) -> float:
    if not dati:
        return 0.0
    campioni = array("h")
    campioni.frombytes(dati)
    if not campioni:
        return 0.0
    return math.sqrt(sum(c * c for c in campioni) / len(campioni))


def calibra_soglia_mic(durata: float = 0.8) -> float:
    """Misura il rumore di fondo iniziale per impostare una soglia vocale affidabile."""
    if not STT_DISPONIBILE:
        return 450.0
    valori = []
    t_fine = time.monotonic() + durata
    try:
        with sd.RawInputStream(
            samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE, dtype="int16", channels=1
        ) as stream:
            while time.monotonic() < t_fine:
                dati, _ = stream.read(BLOCK_SIZE)
                valori.append(_calcola_rms_int16(bytes(dati)))
    except Exception:
        return 450.0
    if not valori:
        return 450.0
    media_fondo = sum(valori) / len(valori)
    return max(300.0, media_fondo * 2.6)


def registra_frase(
    soglia: float,
    timeout: float = 4.0,
    max_durata: float = 9.0,
    pausa_fine: float = 0.7,
    stop_check=None,
) -> "sr.AudioData | None":
    """Registra una singola frase dal microfono tramite sounddevice."""
    if not STT_DISPONIBILE:
        return None
    buffer_audio = bytearray()
    pre_buffer: list[bytes] = []
    ha_parlato = False
    t_inizio = time.monotonic()
    t_parla_inizio = 0.0
    t_ultimo_suono = 0.0
    with sd.RawInputStream(
        samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE, dtype="int16", channels=1
    ) as stream:
        while True:
            if stop_check and stop_check():
                return None
            dati, _ = stream.read(BLOCK_SIZE)
            chunk = bytes(dati)
            rms = _calcola_rms_int16(chunk)
            ora = time.monotonic()
            if not ha_parlato:
                pre_buffer.append(chunk)
                if len(pre_buffer) > 6:
                    pre_buffer.pop(0)
                if rms >= soglia:
                    ha_parlato = True
                    t_parla_inizio = ora
                    t_ultimo_suono = ora
                    for b in pre_buffer:
                        buffer_audio.extend(b)
                elif ora - t_inizio >= timeout:
                    return None
            else:
                buffer_audio.extend(chunk)
                if rms >= soglia * 0.75:
                    t_ultimo_suono = ora
                if ora - t_ultimo_suono >= pausa_fine or ora - t_parla_inizio >= max_durata:
                    break
    if not buffer_audio:
        return None
    return sr.AudioData(bytes(buffer_audio), SAMPLE_RATE, 2)


# --- SINTESI VOCALE NEURALE (EDGE TTS + AUDIO NATIVO WIN/MAC) ---
class MotoreVoce:
    def __init__(self, voce: str = VOCE_TTS):
        self.voce = voce
        self._lock = threading.Lock()
        self.sta_parlando = False

    def _pulisci_testo(self, testo: str) -> str:
        pulito = re.sub(r"\[[^\]]*\]", "", testo)
        pulito = re.sub(r"\$Tool:.*?\$", "", pulito)
        pulito = re.sub(r"\(\d+,\s*\d+[^)]*\)", "", pulito)
        pulito = re.sub(r"\s+", " ", pulito).strip()
        pulito = pulito.replace(" | ", ". ").strip(" .")
        return pulito

    def parla(self, testo: str, on_start=None, on_end=None):
        if not TTS_DISPONIBILE:
            return
        frase = self._pulisci_testo(testo)
        if not frase:
            return

        def _worker():
            with self._lock:
                self.sta_parlando = True
                if on_start:
                    on_start()
                tmp_path = None
                try:
                    tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
                    tmp_path = tmp.name
                    tmp.close()
                    edge_tts.Communicate(frase, self.voce).save_sync(tmp_path)
                    if IS_WINDOWS:
                        mci = ctypes.windll.winmm.mciSendStringW
                        alias = f"nitro_{int(time.time() * 1000)}"
                        mci(f'open "{tmp_path}" type mpegvideo alias {alias}', None, 0, 0)
                        mci(f"play {alias} wait", None, 0, 0)
                        mci(f"close {alias}", None, 0, 0)
                    elif IS_MAC:
                        subprocess.run(["afplay", tmp_path], check=False)
                except Exception as e:
                    print(f"[TTS] Errore: {e}")
                finally:
                    self.sta_parlando = False
                    if on_end:
                        on_end()
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass

        threading.Thread(target=_worker, daemon=True).start()


voce_nitro = MotoreVoce(VOCE_TTS)

# --- MAPPA COMPLETA DELLE SCORCIATOIE PER APP ---
SCORCIATOIE_APP = {
    "sistema": {
        "copia": ["ctrl", "c"],
        "incolla": ["ctrl", "v"],
        "taglia": ["ctrl", "x"],
        "annulla": ["ctrl", "z"],
        "ripeti": ["ctrl", "y"] if IS_WINDOWS else ["ctrl", "shift", "z"],
        "salva": ["ctrl", "s"],
        "seleziona tutto": ["ctrl", "a"],
        "cerca": ["ctrl", "f"],
        "cambia finestra": ["alt", "tab"] if IS_WINDOWS else ["ctrl", "tab"],
        "mostra desktop": ["win", "d"] if IS_WINDOWS else ["f11"],
        "esplora file": ["win", "e"] if IS_WINDOWS else ["ctrl", "n"],
        "chiudi finestra": ["alt", "f4"] if IS_WINDOWS else ["ctrl", "q"],
    },
    "chrome": {
        "nuova scheda": ["ctrl", "t"],
        "chiudi scheda": ["ctrl", "w"],
        "riapri scheda chiusa": ["ctrl", "shift", "t"],
        "barra indirizzi": ["ctrl", "l"],
        "aggiorna pagina": ["ctrl", "r"],
        "scheda successiva": ["ctrl", "tab"],
        "scheda precedente": ["ctrl", "shift", "tab"],
        "cronologia": ["ctrl", "h"],
        "download": ["ctrl", "j"],
    },
    "shapr3d": {
        "nuovo progetto": ["ctrl", "n"],
        "chiudi progetto": ["ctrl", "w"],
        "esporta": ["ctrl", "shift", "e"],
        "importa file": ["ctrl", "shift", "i"],
        "importa progetto": ["ctrl", "shift", "p"],
        "cerca comando": ["x"],
        "mostra o nascondi elementi (items)": ["ctrl", "alt", "s"],
        "mostra o nascondi cronologia (history)": ["ctrl", "alt", "h"],
        "mostra o nascondi proprietà": ["ctrl", "alt", "p"],
        "mostra o nascondi disegni 2d": ["ctrl", "shift", "\\"],
        "nascondi o mostra selezione": ["ctrl", "shift", "h"],
        "mostra corpi nascosti": ["alt", "h"],
        "cambia filtro selezione": ["tab"],
        "deseleziona o esci dallo strumento": ["esc"],
        "impostazioni": ["ctrl", ","],
        "annulla": ["ctrl", "z"],
        "ripeti": ["ctrl", "shift", "z"],
    },
    "vscode": {
        "apri file rapido": ["ctrl", "p"],
        "palette comandi": ["ctrl", "shift", "p"],
        "mostra o nascondi pannello inferiore": ["ctrl", "j"],
        "mostra o nascondi barra laterale": ["ctrl", "b"],
        "salva": ["ctrl", "s"],
    }
}

# --- PAGINE DIRETTE IMPOSTAZIONI WINDOWS / MACOS ---
PAGINE_IMPOSTAZIONI_WIN = {
    "personalizzazione": "ms-settings:personalization",
    "sfondo": "ms-settings:personalization-background",
    "colori": "ms-settings:colors",
    "bluetooth": "ms-settings:bluetooth",
    "wifi": "ms-settings:network-wifi",
    "wi-fi": "ms-settings:network-wifi",
    "rete": "ms-settings:network",
    "schermo": "ms-settings:display",
    "display": "ms-settings:display",
    "audio": "ms-settings:sound",
    "suono": "ms-settings:sound",
    "app": "ms-settings:appsfeatures",
    "applicazioni": "ms-settings:appsfeatures",
    "aggiornamenti": "ms-settings:windowsupdate",
    "update": "ms-settings:windowsupdate",
    "impostazioni": "ms-settings:",
}

PAGINE_IMPOSTAZIONI_MAC = {
    "sfondo": "x-apple.systempreferences:com.apple.Wallpaper-Settings.extension",
    "bluetooth": "x-apple.systempreferences:com.apple.BluetoothSettings",
    "wifi": "x-apple.systempreferences:com.apple.wifi-settings-extension",
    "wi-fi": "x-apple.systempreferences:com.apple.wifi-settings-extension",
    "rete": "x-apple.systempreferences:com.apple.Network-Settings.extension",
    "schermo": "x-apple.systempreferences:com.apple.Displays-Settings.extension",
    "display": "x-apple.systempreferences:com.apple.Displays-Settings.extension",
    "audio": "x-apple.systempreferences:com.apple.Sound-Settings.extension",
    "suono": "x-apple.systempreferences:com.apple.Sound-Settings.extension",
    "aggiornamenti": "x-apple.systempreferences:com.apple.Software-Update-Settings.extension",
    "update": "x-apple.systempreferences:com.apple.Software-Update-Settings.extension",
    "impostazioni": "x-apple.systempreferences:",
}


# --- GESTIONE MEMORIA PERMANENTE ---
def carica_memoria() -> dict:
    if os.path.exists(FILE_MEMORIA):
        with open(FILE_MEMORIA, "r", encoding="utf-8") as f:
            dati = json.load(f)
            dati.setdefault("ricordi", [])
            dati.setdefault("routine", {})
            dati.setdefault("cronologia", [])
            return dati
    if os.path.exists("memoria_jarvis.json"):
        with open("memoria_jarvis.json", "r", encoding="utf-8") as f:
            dati = json.load(f)
            dati.setdefault("ricordi", [])
            dati.setdefault("routine", {})
            dati.setdefault("cronologia", [])
            return dati
    return {"ricordi": [], "routine": {}, "cronologia": []}


def salva_su_disco(dati: dict):
    with open(FILE_MEMORIA, "w", encoding="utf-8") as f:
        json.dump(dati, f, indent=2, ensure_ascii=False)


memoria_utente = carica_memoria()


# --- CACHE SCHERMO IN THREAD PARALLELO ---
class SchermoCache:
    """Mantiene sempre l'ultimo frame in RAM per catture istantanee."""
    def __init__(self, fps: float = 2.0):
        self._lock = threading.Lock()
        self._ultimo_frame: Image.Image | None = None
        self._area_totale: dict = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._intervallo = 1.0 / max(0.5, fps)
        self._attivo = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        with mss.MSS() as sct:
            while self._attivo:
                try:
                    area = dict(sct.monitors[0])
                    cattura = sct.grab(area)
                    img = Image.frombytes("RGB", cattura.size, cattura.bgra, "raw", "BGRX")
                    with self._lock:
                        self._ultimo_frame = img
                        self._area_totale = area
                except Exception:
                    pass
                time.sleep(self._intervallo)

    def ottieni_frame(self) -> tuple[Image.Image, dict]:
        with self._lock:
            if self._ultimo_frame is not None:
                return self._ultimo_frame.copy(), dict(self._area_totale)
        with mss.MSS() as sct:
            area = dict(sct.monitors[0])
            cattura = sct.grab(area)
            img = Image.frombytes("RGB", cattura.size, cattura.bgra, "raw", "BGRX")
            return img, area

    def cattura_fresca(self) -> Image.Image:
        with mss.MSS() as sct:
            area = dict(sct.monitors[0])
            cattura = sct.grab(area)
            return Image.frombytes("RGB", cattura.size, cattura.bgra, "raw", "BGRX")

    def ferma(self):
        self._attivo = False


schermo_cache = SchermoCache(fps=2.0)


# --- DEMONE OCR PERSISTENTE PER WINDOWS ---
class OCRDemoneWindows:
    """Mantiene PowerShell/WinRT aperto in background per evitare 1-2s di avvio a ogni OCR."""
    def __init__(self):
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        if IS_WINDOWS:
            self._avvia()

    def _avvia(self):
        script_ps = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
$ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
Write-Output "READY"
while ($true) {
    $percorso = [Console]::In.ReadLine()
    if ($null -eq $percorso -or $percorso -eq "EXIT") { break }
    if ($null -eq $ocrEngine -or -not (Test-Path $percorso)) {
        Write-Output "[]"
        continue
    }
    try {
        $file=Await([Windows.Storage.StorageFile]::GetFileFromPathAsync($percorso)) ([Windows.Storage.StorageFile])
        $stream=Await($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder=Await([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap=Await($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result=Await($ocrEngine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $stream.Dispose()
        $items = @()
        foreach ($line in $result.Lines) {
            if ($line.Words.Count -eq 0) { continue }
            $minX = [double]::MaxValue
            $minY = [double]::MaxValue
            $maxX = 0
            $maxY = 0
            foreach ($w in $line.Words) {
                $r = $w.BoundingRect
                if ($r.X -lt $minX) { $minX = $r.X }
                if ($r.Y -lt $minY) { $minY = $r.Y }
                if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
            }
            $items += @{
                text = $line.Text
                x = [int](($minX + $maxX) / 2)
                y = [int](($minY + $maxY) / 2)
            }
        }
        Write-Output (ConvertTo-Json -InputObject @($items) -Compress)
    } catch {
        Write-Output "[]"
    }
}
"""
        try:
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script_ps],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=_NO_WINDOW
            )
            while True:
                riga = self._proc.stdout.readline()
                if not riga or riga.strip() == "READY":
                    break
        except Exception:
            self._proc = None

    def riconosci(self, percorso_img: str) -> list[dict]:
        with self._lock:
            if not self._proc or self._proc.poll() is not None:
                self._avvia()
            if not self._proc or not self._proc.stdin or not self._proc.stdout:
                return []
            try:
                self._proc.stdin.write(percorso_img + "\n")
                self._proc.stdin.flush()
                uscita = self._proc.stdout.readline().strip()
                if not uscita:
                    return []
                dati = json.loads(uscita)
                if isinstance(dati, dict):
                    return [dati]
                return dati if isinstance(dati, list) else []
            except Exception:
                return []

    def chiudi(self):
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.stdin.write("EXIT\n")
                    self._proc.stdin.flush()
                    self._proc.terminate()
                except Exception:
                    pass


ocr_demone_win = OCRDemoneWindows()


# --- 1. GLI "OCCHI", LE "MANI" E LA "MEMORIA" DI NITRO ---
def rileva_finestra_al_punto(x: int, y: int) -> str:
    if IS_WINDOWS:
        try:
            user32 = ctypes.windll.user32
            class POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
            hwnd = user32.WindowFromPoint(POINT(int(x), int(y)))
            if hwnd:
                GA_ROOT = 2
                root_hwnd = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
                lung = user32.GetWindowTextLengthW(root_hwnd)
                if lung > 0:
                    buf = ctypes.create_unicode_buffer(lung + 1)
                    user32.GetWindowTextW(root_hwnd, buf, lung + 1)
                    return buf.value.strip().lower()
        except Exception:
            pass
    elif IS_MAC:
        try:
            script = 'tell application "System Events" to get name of first application process whose frontmost is true'
            return subprocess.check_output(["osascript", "-e", script], text=True).strip().lower()
        except Exception:
            pass
    return ""


def porta_in_primo_piano(nome_finestra: str) -> bool:
    if not nome_finestra:
        return False
    if IS_WINDOWS and UIA_DISPONIBILE:
        try:
            root = auto.GetRootControl()
            for win in root.GetChildren():
                if nome_finestra.lower() in (win.Name or "").lower():
                    win.SwitchToThisWindow()
                    time.sleep(0.18)
                    return True
        except Exception:
            pass
    elif IS_MAC:
        try:
            nome_pulito = nome_finestra.replace('"', '\\"')
            res = subprocess.run(
                ["osascript", "-e", f'tell application "{nome_pulito}" to activate'],
                check=False,
                stderr=subprocess.DEVNULL
            )
            if res.returncode == 0:
                time.sleep(0.18)
                return True
        except Exception:
            pass
    return False


def esegui_clic_reale(x: int, y: int, doppio_clic: bool = False):
    if IS_WINDOWS:
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.05)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.04)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        if doppio_clic:
            time.sleep(0.07)
            user32.mouse_event(0x0002, 0, 0, 0, 0)
            time.sleep(0.04)
            user32.mouse_event(0x0004, 0, 0, 0, 0)
    else:
        pyautogui.moveTo(x, y, duration=0.05)
        if doppio_clic:
            pyautogui.doubleClick(x=x, y=y, interval=0.07)
        else:
            pyautogui.click(x=x, y=y)


def _schermo_cambiato(img_prima: Image.Image, img_dopo: Image.Image, soglia: float = 2.0) -> bool:
    a = img_prima.resize((320, 180))
    b = img_dopo.resize((320, 180))
    diff = ImageChops.difference(a, b)
    media = sum(ImageStat.Stat(diff).mean) / 3.0
    return media > soglia


def esegui_clic_intelligente(x: int, y: int, doppio_clic: bool = False) -> tuple[int, int, str]:
    if not doppio_clic:
        esegui_clic_reale(x, y, doppio_clic=False)
        return x, y, "clic diretto"
    titolo_win = rileva_finestra_al_punto(x, y)
    for app_key, offset_y in OFFSET_Y_DOPPIO_CLIC.items():
        if app_key in titolo_win:
            if app_key == "shapr3d":
                porta_in_primo_piano("Shapr3D")
            y_target = max(0, y + offset_y)
            esegui_clic_reale(x, y_target, doppio_clic=True)
            return x, y_target, f"regola '{app_key}' (dy={offset_y})"
    img_prima = schermo_cache.cattura_fresca()
    esegui_clic_reale(x, y, doppio_clic=True)
    time.sleep(0.45)
    img_dopo = schermo_cache.cattura_fresca()
    if _schermo_cambiato(img_prima, img_dopo):
        return x, y, "doppio clic diretto (riuscito)"
    y_sopra = max(0, y - 70)
    esegui_clic_reale(x, y_sopra, doppio_clic=True)
    return x, y_sopra, "fallback miniatura sopra (dy=-70)"


def cattura_tutti_schermi(max_dim: int = 1024) -> tuple[Image.Image, str, dict]:
    img_originale, area_totale = schermo_cache.ottieni_frame()
    img_ridotta = img_originale.copy()
    img_ridotta.thumbnail((max_dim, max_dim))
    buffer = io.BytesIO()
    img_ridotta.save(buffer, format="JPEG", quality=82)
    img_b64 = base64.b64encode(buffer.getvalue()).decode("utf-8")
    return img_originale, img_b64, area_totale


def estrai_termini_ricerca(descrizione: str) -> list[str]:
    desc_lower = descrizione.lower().strip()
    if "nuova chat" in desc_lower:
        return ["nuova chat", "new chat"]
    if "barra" in desc_lower and "gemini" in desc_lower:
        return ["chiedi a gemini", "ask gemini", "inserisci qui un prompt"]
    parole_escluse = {
        "clicca", "schiaccia", "premi", "sul", "sulla", "sullo", "sui", "sugli", "sulle",
        "pulsante", "icona", "scheda", "tasto", "progetto", "voce", "menu", "barra",
        "del", "della", "dello", "dei", "degli", "delle",
        "nel", "nella", "nello", "nei", "negli", "nelle",
        "con", "per", "tra", "fra", "che", "aperta", "aperto", "creare", "scrivere", "richiesta",
        "accanto", "alla", "alto", "basso", "destra", "sinistra",
        "shapr3d", "shapr", "chrome", "google", "windows", "macos", "mac", "finestra", "programma"
    }
    parole_chiave = [
        p for p in re.findall(r"[a-zA-Z0-9àèéìòù+:]+", desc_lower)
        if (len(p) >= 2 or p == "+") and p not in parole_escluse
    ]
    mappa_sinonimi = {
        "+": ["nuova scheda", "new tab", "aggiungi", "add"],
        "chiudi": ["chiudi", "close"],
        "condividi": ["condividi", "share"],
        "gemini": ["chiedi a gemini", "ask gemini", "inserisci qui un prompt"],
    }
    termini = []
    for p in parole_chiave:
        if p in mappa_sinonimi:
            termini.extend(mappa_sinonimi[p])
        else:
            termini.append(p)
    return termini


def cerca_controllo_windows(descrizione: str) -> tuple[int, int, str] | None:
    if not (IS_WINDOWS and UIA_DISPONIBILE):
        return None
    termini_ricerca = estrai_termini_ricerca(descrizione)
    if not termini_ricerca:
        return None
    _, area = schermo_cache.ottieni_frame()
    min_x, min_y = area["left"], area["top"]
    max_x, max_y = min_x + area["width"], min_y + area["height"]
    tipi_prioritari = {"EditControl", "ButtonControl", "TabItemControl", "MenuItemControl", "GroupControl"}
    try:
        root = auto.GetRootControl()
        for finestra in root.GetChildren():
            if finestra.ClassName == "Shell_TrayWnd":
                continue
            if finestra.ControlTypeName not in ("WindowControl", "PaneControl"):
                continue
            stack = [(finestra, 0)]
            visitati = 0
            candidato_secondario = None
            while stack and visitati < 120:
                ctrl, prof = stack.pop()
                visitati += 1
                nome_ctrl = (ctrl.Name or "").strip()
                nome_lower = nome_ctrl.lower()
                if (
                    nome_lower
                    and "barra delle applicazioni" not in nome_lower
                    and "google gemini" not in nome_lower
                    and ".com" not in nome_lower
                    and "http" not in nome_lower
                    and any(t in nome_lower for t in termini_ricerca)
                ):
                    rect = ctrl.BoundingRectangle
                    if rect and 4 < rect.width() < 900 and 4 < rect.height() < 600:
                        cx = int((rect.left + rect.right) / 2)
                        cy = int((rect.top + rect.bottom) / 2)
                        if not (min_x <= cx <= max_x and min_y <= cy <= max_y):
                            continue
                        if OVERLAY_BOUNDS:
                            ox1, oy1, ox2, oy2 = OVERLAY_BOUNDS
                            if ox1 <= cx <= ox2 and oy1 <= cy <= oy2:
                                continue
                        if ctrl.ControlTypeName in tipi_prioritari:
                            return cx, cy, nome_ctrl
                        if not candidato_secondario:
                            candidato_secondario = (cx, cy, nome_ctrl)
                if prof < 8:
                    try:
                        for figlio in ctrl.GetChildren():
                            stack.append((figlio, prof + 1))
                    except Exception:
                        pass
            if candidato_secondario:
                return candidato_secondario
    except Exception:
        return None
    return None


def _ocr_macos_nativo(percorso_img: str, larghezza: int, altezza: int) -> list[dict]:
    if not OCR_DISPONIBILE:
        return []
    try:
        url = Quartz.NSURL.fileURLWithPath_(percorso_img)
        richiesta = Vision.VNRecognizeTextRequest.alloc().init()
        richiesta.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(url, None)
        successo, _ = handler.performRequests_error_([richiesta], None)
        if not successo:
            return []
        items = []
        for oss in richiesta.results() or []:
            candidato = oss.topCandidates_(1)
            if not candidato:
                continue
            testo = str(candidato[0].string())
            box = oss.boundingBox()
            cx = int((box.origin.x + box.size.width / 2) * larghezza)
            cy = int((1.0 - (box.origin.y + box.size.height / 2)) * altezza)
            items.append({"text": testo, "x": cx, "y": cy})
        return items
    except Exception:
        return []


def cerca_testo_ocr(descrizione: str) -> tuple[int, int, str] | None:
    if not OCR_DISPONIBILE:
        return None
    termini_ricerca = estrai_termini_ricerca(descrizione)
    if not termini_ricerca:
        return None
    img_originale, area_totale = schermo_cache.ottieni_frame()
    w_orig, h_orig = img_originale.size
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        img_originale.save(tmp_path, format="PNG")
        if IS_WINDOWS:
            rilevamenti = ocr_demone_win.riconosci(tmp_path)
        elif IS_MAC:
            rilevamenti = _ocr_macos_nativo(tmp_path, w_orig, h_orig)
        else:
            rilevamenti = []
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
    miglior_match = None
    miglior_punteggio = -1.0
    desc_lower = descrizione.lower()
    for item in rilevamenti:
        testo_pulito = str(item.get("text", "")).strip()
        testo_lower = testo_pulito.lower()
        if not testo_lower or ".com" in testo_lower or "http" in testo_lower:
            continue
        x_reale = area_totale["left"] + int(item["x"])
        y_reale = area_totale["top"] + int(item["y"])
        if OVERLAY_BOUNDS:
            ox1, oy1, ox2, oy2 = OVERLAY_BOUNDS
            if ox1 <= x_reale <= ox2 and oy1 <= y_reale <= oy2:
                continue
        for termine in termini_ricerca:
            if termine in testo_lower:
                bonus_esatto = 3.0 if termine == testo_lower else 1.0
                bonus_lunghezza = len(termine) * 0.08
                bonus_posizione = (item.get("y", 0) / max(1, h_orig)) * 0.5 if ("barra" in desc_lower and "gemini" in desc_lower) else 0.0
                punteggio = bonus_esatto + bonus_lunghezza + bonus_posizione
                if punteggio > miglior_punteggio:
                    miglior_match = (x_reale, y_reale, testo_pulito)
                    miglior_punteggio = punteggio
    return miglior_match


def disegna_griglia_numerata(img: Image.Image, colonne: int, righe: int) -> tuple[str, dict]:
    copia = img.copy()
    draw = ImageDraw.Draw(copia)
    w, h = copia.size
    cell_w = w / colonne
    cell_h = h / righe
    font_path = "arial.ttf" if IS_WINDOWS else "/System/Library/Fonts/Supplemental/Arial.ttf"
    try:
        font = ImageFont.truetype(font_path, max(12, int(min(cell_w, cell_h) * 0.22)))
    except Exception:
        font = ImageFont.load_default()
    mappa_celle = {}
    num = 1
    for r in range(righe):
        for c in range(colonne):
            x1, y1 = int(c * cell_w), int(r * cell_h)
            x2, y2 = int((c + 1) * cell_w), int((r + 1) * cell_h)
            mappa_celle[num] = (x1, y1, x2, y2)
            draw.rectangle([x1, y1, x2, y2], outline=(255, 60, 60), width=1)
            etichetta = str(num)
            bbox = draw.textbbox((0, 0), etichetta, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.rectangle([x1 + 1, y1 + 1, x1 + tw + 5, y1 + th + 3], fill=(0, 0, 0))
            draw.text((x1 + 3, y1 + 2), etichetta, fill=(255, 230, 0), font=font)
            num += 1
    buf = io.BytesIO()
    copia.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("utf-8"), mappa_celle


def chiedi_numero_casella(img_b64: str, descrizione: str, max_num: int) -> int | None:
    prompt = (
        f"Sull'immagine c'è una griglia numerata da 1 a {max_num} (numeri in alto a sinistra). "
        f"In quale casella si trova '{descrizione}'? "
        'Rispondi SOLO con JSON: {"casella": numero}'
    )
    risposta = client.chat.completions.create(
        model=MODELLO_VISIONE,
        temperature=0.0,
        max_tokens=40,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}
                ]
            }
        ]
    )
    testo = risposta.choices[0].message.content.strip()
    try:
        valore = int(json.loads(testo).get("casella", 0))
        if 1 <= valore <= max_num:
            return valore
    except Exception:
        pass
    numeri = re.findall(r"\d+", testo)
    if numeri:
        valore = int(numeri[-1])
        return valore if 1 <= valore <= max_num else None
    return None


def _trova_coordinate_elemento(descrizione: str) -> tuple[int, int, str] | None:
    """Trova (x, y, nome) di un elemento su schermo usando UIA -> OCR -> Griglia."""
    desc_lower = descrizione.lower()
    salta_uia = any(k in desc_lower for k in ("gemini", "nuova chat", "chat", "chiedi", "14:", "15:", "16:", "17:", "18:", "19:", "20:", "08:", "09:", "10:", "11:", "12:", "13:"))
    if IS_WINDOWS and not salta_uia:
        t_uia = time.perf_counter()
        trovato_uia = cerca_controllo_windows(descrizione)
        if trovato_uia:
            print(f"[UIA {int((time.perf_counter() - t_uia) * 1000)}ms] {trovato_uia[2]} ({trovato_uia[0]}, {trovato_uia[1]})")
            return trovato_uia
    t_ocr = time.perf_counter()
    trovato_ocr = cerca_testo_ocr(descrizione)
    if trovato_ocr:
        print(f"[OCR {int((time.perf_counter() - t_ocr) * 1000)}ms] {trovato_ocr[2]} ({trovato_ocr[0]}, {trovato_ocr[1]})")
        return trovato_ocr
    t_griglia = time.perf_counter()
    img_originale, area_totale = schermo_cache.ottieni_frame()
    w_orig, h_orig = img_originale.size
    img_lavoro = img_originale.copy()
    img_lavoro.thumbnail((1600, 1600))
    scala_x = w_orig / img_lavoro.width
    scala_y = h_orig / img_lavoro.height
    b64_g1, celle_g1 = disegna_griglia_numerata(img_lavoro, colonne=10, righe=8)
    num_g1 = chiedi_numero_casella(b64_g1, descrizione, 80)
    if not num_g1:
        print(f"[GRIGLIA FALLITA {int((time.perf_counter() - t_griglia) * 1000)}ms] {descrizione}")
        return None
    x1, y1, x2, y2 = celle_g1[num_g1]
    pad_x, pad_y = int((x2 - x1) * 0.25), int((y2 - y1) * 0.25)
    rx1, ry1 = max(0, int((x1 - pad_x) * scala_x)), max(0, int((y1 - pad_y) * scala_y))
    rx2, ry2 = min(w_orig, int((x2 + pad_x) * scala_x)), min(h_orig, int((y2 + pad_y) * scala_y))
    ritaglio = img_originale.crop((rx1, ry1, rx2, ry2))
    ritaglio_zoom = ritaglio.resize((ritaglio.width * 2, ritaglio.height * 2), Image.Resampling.LANCZOS)
    b64_g2, celle_g2 = disegna_griglia_numerata(ritaglio_zoom, colonne=5, righe=5)
    num_g2 = chiedi_numero_casella(b64_g2, descrizione, 25)
    if num_g2:
        sx1, sy1, sx2, sy2 = celle_g2[num_g2]
        px_finale = rx1 + int((sx1 + sx2) / 4)
        py_finale = ry1 + int((sy1 + sy2) / 4)
    else:
        px_finale = int((rx1 + rx2) / 2)
        py_finale = int((ry1 + ry2) / 2)
    x_reale, y_reale = area_totale["left"] + px_finale, area_totale["top"] + py_finale
    print(f"[GRIGLIA {int((time.perf_counter() - t_griglia) * 1000)}ms] {descrizione} ({x_reale}, {y_reale})")
    return x_reale, y_reale, descrizione


def guarda_schermo(domanda: str):
    _, img_b64, _ = cattura_tutti_schermi(max_dim=1024)
    analisi = client.chat.completions.create(
        model=MODELLO_VISIONE,
        temperature=0.2,
        max_tokens=250,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Sei Nitro. Guarda questo screenshot e rispondi in italiano in modo conciso: {domanda}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}
                ]
            }
        ]
    )
    return analisi.choices[0].message.content


def clicca_elemento(descrizione: str, doppio_clic: bool = False):
    trovato = _trova_coordinate_elemento(descrizione)
    if not trovato:
        return f"Non sono riuscito a trovare '{descrizione}'."
    x_reale, y_reale, nome_reale = trovato
    xf, yf, nota = esegui_clic_intelligente(x_reale, y_reale, doppio_clic=doppio_clic)
    print(f"[CLIC] {nome_reale} ({xf}, {yf}) - {nota}")
    return f"Fatto, ho cliccato su '{nome_reale}'."


# --- GESTIONE FINESTRE, DRAG & DROP E SCHEDE CHROME ---
def _trova_hwnd_finestra(nome_app: str) -> int | None:
    """Trova l'handle (HWND) della prima finestra visibile che contiene nome_app nel titolo (Windows)."""
    if not IS_WINDOWS:
        return None
    user32 = ctypes.windll.user32
    bersaglio = nome_app.lower().strip()
    trovato = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            lung = user32.GetWindowTextLengthW(hwnd)
            if lung > 0:
                buf = ctypes.create_unicode_buffer(lung + 1)
                user32.GetWindowTextW(hwnd, buf, lung + 1)
                titolo = buf.value.lower()
                if bersaglio in titolo and titolo != "nitro":
                    trovato.append(hwnd)
                    return False
        return True

    user32.EnumWindows(WNDENUMPROC(_callback), 0)
    return trovato[0] if trovato else None


def _sposta_finestra_macos(nome_finestra: str, pos: str) -> str:
    """Sposta e ridimensiona finestre su macOS usando AppleScript (System Events)."""
    nome_pulito = nome_finestra.replace('"', '\\"')
    if "minim" in pos or "icona" in pos:
        script = f'''
        tell application "System Events"
            set matched to (first application process whose name contains "{nome_pulito}")
            set frontmost of matched to true
            keystroke "m" using command down
        end tell
        '''
        res = subprocess.run(["osascript", "-e", script], check=False, stderr=subprocess.DEVNULL)
        return f"Ho ridotto a icona '{nome_finestra}'." if res.returncode == 0 else f"Non ho trovato '{nome_finestra}'."
    _, area = schermo_cache.ottieni_frame()
    sw = int(area.get("width", 1440))
    sh = int(area.get("height", 900)) - 25
    top_y = 25
    if "sinistr" in pos:
        x, y, w, h = 0, top_y, sw // 2, sh
    elif "destr" in pos:
        x, y, w, h = sw // 2, top_y, sw // 2, sh
    elif "centr" in pos:
        w, h = int(sw * 0.7), int(sh * 0.8)
        x, y = (sw - w) // 2, top_y + (sh - h) // 2
    elif "schermo_intero" in pos or "massim" in pos:
        x, y, w, h = 0, top_y, sw, sh
    else:
        return f"Posizione '{pos}' non supportata su macOS."
    script = f'''
    tell application "System Events"
        set matched to (first application process whose name contains "{nome_pulito}")
        set frontmost of matched to true
        tell matched
            if (count of windows) > 0 then
                set position of window 1 to {{{x}, {y}}}
                set size of window 1 to {{{w}, {h}}}
            end if
        end tell
    end tell
    '''
    res = subprocess.run(["osascript", "-e", script], check=False, stderr=subprocess.DEVNULL)
    if res.returncode == 0:
        return f"Ho spostato '{nome_finestra}' ({pos})."
    return f"Non ho potuto spostare '{nome_finestra}'. Verifica i permessi di Accessibilità per Nitro."


def sposta_finestra(nome_finestra: str, posizione: str) -> str:
    """Sposta una finestra aperta: sinistra, destra, centro, schermo_intero, minimizza, monitor_destro, monitor_sinistro."""
    pos = posizione.lower().strip()
    if IS_MAC:
        return _sposta_finestra_macos(nome_finestra, pos)
    if not IS_WINDOWS:
        return "Funzione disponibile solo su Windows e macOS."
    hwnd = _trova_hwnd_finestra(nome_finestra)
    if not hwnd:
        return f"Non ho trovato nessuna finestra aperta con '{nome_finestra}'."
    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    SW_MAXIMIZE = 3
    SW_MINIMIZE = 6
    if "minim" in pos or "icona" in pos:
        user32.ShowWindow(hwnd, SW_MINIMIZE)
        return f"Ho ridotto a icona '{nome_finestra}'."
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.08)
    if "schermo_intero" in pos or "massim" in pos:
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
        return f"Ho massimizzato '{nome_finestra}'."
    if "monitor_destro" in pos or "monitor destro" in pos or "secondo monitor" in pos:
        pyautogui.hotkey("win", "shift", "right")
        return f"Ho spostato '{nome_finestra}' sul monitor a destra."
    if "monitor_sinistro" in pos or "monitor sinistro" in pos:
        pyautogui.hotkey("win", "shift", "left")
        return f"Ho spostato '{nome_finestra}' sul monitor a sinistra."
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1) - 40
    if "sinistr" in pos:
        user32.MoveWindow(hwnd, 0, 0, sw // 2, sh, True)
        return f"Ho spostato '{nome_finestra}' a sinistra."
    elif "destr" in pos:
        user32.MoveWindow(hwnd, sw // 2, 0, sw // 2, sh, True)
        return f"Ho spostato '{nome_finestra}' a destra."
    elif "centr" in pos:
        w, h = int(sw * 0.7), int(sh * 0.8)
        user32.MoveWindow(hwnd, (sw - w) // 2, (sh - h) // 2, w, h, True)
        return f"Ho centrato '{nome_finestra}'."
    return f"Posizione '{posizione}' non riconosciuta."


def _esegui_drag_fluido(x1: int, y1: int, x2: int, y2: int, durata: float = 0.5):
    """Trascina col mouse in modo fluido (necessario per Google Calendar e le tab di Chrome)."""
    passi = max(12, int(durata * 40))
    pausa = durata / passi
    pyautogui.moveTo(x1, y1, duration=0.08)
    time.sleep(0.06)
    pyautogui.mouseDown(button="left")
    time.sleep(0.08)
    for i in range(1, passi + 1):
        nx = int(x1 + (x2 - x1) * (i / passi))
        ny = int(y1 + (y2 - y1) * (i / passi))
        pyautogui.moveTo(nx, ny, duration=0)
        time.sleep(pausa)
    time.sleep(0.08)
    pyautogui.mouseUp(button="left")


def trascina_elemento(origine: str, destinazione: str) -> str:
    """Trascina un elemento visibile sullo schermo (es. evento Calendar) su una destinazione (es. fascia oraria 16:00)."""
    p_orig = _trova_coordinate_elemento(origine)
    if not p_orig:
        return f"Non sono riuscito a trovare '{origine}' sullo schermo."
    p_dest = _trova_coordinate_elemento(destinazione)
    if not p_dest:
        return f"Non sono riuscito a trovare la destinazione '{destinazione}' sullo schermo."
    x1, y1, nome_orig = p_orig
    x2, y2, nome_dest = p_dest
    if re.search(r"\b\d{1,2}[:.]?\d{0,2}\b", destinazione) and x2 < x1 - 120:
        x2 = x1
    _esegui_drag_fluido(x1, y1, x2, y2, durata=0.55)
    print(f"[DRAG] '{nome_orig}' ({x1},{y1}) -> '{nome_dest}' ({x2},{y2})")
    return f"Fatto, ho trascinato '{nome_orig}' su '{nome_dest}'."


def stacca_scheda_chrome(nome_scheda: str, posizione: str = "") -> str:
    """Stacca una scheda (tab) di Chrome in una nuova finestra e opzionalmente la posiziona."""
    trovata = _trova_coordinate_elemento(f"scheda {nome_scheda}")
    if not trovata:
        return f"Non ho trovato la scheda '{nome_scheda}' aperta."
    x1, y1, nome_reale = trovata
    _esegui_drag_fluido(x1, y1, x1, y1 + 160, durata=0.45)
    time.sleep(0.35)
    if posizione:
        return f"Ho staccato la scheda '{nome_reale}'. " + sposta_finestra(nome_reale, posizione)
    return f"Ho staccato la scheda '{nome_reale}' in una nuova finestra."


def premi_scorciatoia(tasti: list, finestra: str = ""):
    if finestra:
        porta_in_primo_piano(finestra)
    tasti_puliti = [t.lower().strip() for t in tasti]
    if IS_MAC:
        mappa_mac = {"ctrl": "command", "win": "command", "alt": "option"}
        tasti_puliti = [mappa_mac.get(t, t) for t in tasti_puliti]
    if len(tasti_puliti) == 1:
        pyautogui.press(tasti_puliti[0])
    else:
        pyautogui.hotkey(*tasti_puliti)
    target = f" su {finestra}" if finestra else ""
    return f"Scorciatoia eseguita{target}."


def apri_applicazione(nome: str):
    chiave = nome.lower().replace("-", " ").strip()
    if chiave.startswith("http"):
        webbrowser.open(chiave)
        return f"Ho aperto {chiave}."
    if IS_WINDOWS:
        for parola, uri in PAGINE_IMPOSTAZIONI_WIN.items():
            if parola in chiave and ("impostazion" in chiave or parola != "impostazioni"):
                if "impostazion" in chiave or parola in ("personalizzazione", "bluetooth", "wifi", "wi-fi", "windowsupdate"):
                    os.startfile(uri)
                    return f"Ho aperto Impostazioni {parola}."
    elif IS_MAC:
        for parola, uri in PAGINE_IMPOSTAZIONI_MAC.items():
            if parola in chiave and ("impostazion" in chiave or parola != "impostazioni"):
                if "impostazion" in chiave or parola in ("sfondo", "bluetooth", "wifi", "wi-fi", "aggiornamenti", "update"):
                    subprocess.Popen(["open", uri])
                    return f"Ho aperto Impostazioni {parola}."
    if porta_in_primo_piano(chiave):
        return f"Ho portato '{nome}' in primo piano."
    if IS_MAC:
        mappa_app_mac = {
            "blocco note": "TextEdit",
            "note": "Notes",
            "calcolatrice": "Calculator",
            "esplora file": "Finder",
            "finder": "Finder",
            "chrome": "Google Chrome",
            "vscode": "Visual Studio Code",
            "impostazioni": "System Settings",
        }
        nome_mac = mappa_app_mac.get(chiave, nome)
        try:
            subprocess.Popen(["open", "-a", nome_mac])
            return f"Ho aperto {nome_mac}."
        except Exception as e:
            return f"Errore: {e}"
    scorciatoie = {
        "blocco note": "notepad.exe",
        "notepad": "notepad.exe",
        "calcolatrice": "calc.exe",
        "paint": "mspaint.exe",
        "esplora file": "explorer.exe",
    }
    for k, exe in scorciatoie.items():
        if k in chiave:
            subprocess.Popen([exe])
            time.sleep(0.5)
            return f"Ho aperto {nome}."
    try:
        termine = chiave.replace("'", "")
        comando_ps = (
            f"$app = Get-StartApps | Where-Object {{ $_.Name -like '*{termine}*' }} | Select-Object -First 1; "
            f"if ($app) {{ $app.AppID }}"
        )
        app_id = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", comando_ps],
            text=True,
            creationflags=_NO_WINDOW
        ).strip()
        if app_id:
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
            time.sleep(0.8)
            return f"Ho aperto {nome}."
    except Exception:
        pass
    pyautogui.press("win")
    time.sleep(0.4)
    pyautogui.write(nome, interval=0.02)
    time.sleep(0.5)
    pyautogui.press("enter")
    time.sleep(0.8)
    return f"Ho avviato {nome}."


def scrivi_testo(testo: str):
    pyautogui.write(testo, interval=0.015)
    return f"Ho scritto: '{testo}'"


def salva_ricordo(informazione: str):
    if informazione not in memoria_utente["ricordi"]:
        memoria_utente["ricordi"].append(informazione)
        salva_su_disco(memoria_utente)
    return f"Ho memorizzato: '{informazione}'"


def dimentica_ricordo(parola_chiave: str):
    chiave = parola_chiave.lower().strip()
    if not memoria_utente["ricordi"]:
        return "La memoria è già vuota."
    if chiave in ["tutto", "tutti", "all"]:
        memoria_utente["ricordi"] = []
        salva_su_disco(memoria_utente)
        return "Ho cancellato tutti i ricordi."
    rimossi = [r for r in memoria_utente["ricordi"] if chiave in r.lower()]
    if not rimossi:
        return f"Nessun ricordo trovato con '{parola_chiave}'."
    memoria_utente["ricordi"] = [r for r in memoria_utente["ricordi"] if chiave not in r.lower()]
    salva_su_disco(memoria_utente)
    return f"Ho dimenticato: {', '.join(rimossi)}"


def crea_routine(nome_routine: str, applicazioni: list):
    chiave = nome_routine.lower().strip()
    memoria_utente["routine"][chiave] = applicazioni
    salva_su_disco(memoria_utente)
    return f"Ho creato la routine '{nome_routine}'."


def esegui_routine(nome_routine: str):
    chiave = nome_routine.lower().strip()
    if chiave not in memoria_utente["routine"]:
        return f"Routine '{nome_routine}' non trovata."
    for app in memoria_utente["routine"][chiave]:
        apri_applicazione(app)
    return f"Routine '{nome_routine}' avviata."


# --- GENERAZIONE 3D (THREE.JS TEMPLATE FISSO & OPENSCAD -> STL) ---
CARTELLA_3D = os.path.join(CARTELLA_DATI, "modelli_3d")
os.makedirs(CARTELLA_3D, exist_ok=True)


def _nome_file_sicuro(testo: str, prefisso: str = "modello_3d") -> str:
    pulito = re.sub(r"[^a-zA-Z0-9]+", "_", testo.lower()).strip("_")
    return pulito[:32] or prefisso


def _pulisci_blocco_codice(testo: str) -> str:
    match = re.search(r"```(?:js|javascript|html|scad|openscad)?\s*(.*?)```", testo, re.DOTALL | re.IGNORECASE)
    codice = match.group(1).strip() if match else testo.strip()
    codice = re.sub(r"</?script[^>]*>", "", codice, flags=re.IGNORECASE).strip()
    return codice


def _trova_openscad() -> str | None:
    percorso_path = shutil.which("openscad")
    if percorso_path:
        return percorso_path
    candidati = [
        r"C:\Program Files\OpenSCAD\openscad.exe",
        "/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD",
    ]
    for p in candidati:
        if os.path.exists(p):
            return p
    return None


def _costruisci_html_threejs(titolo: str, codice_modello_js: str) -> str:
    titolo_sicuro = titolo.replace("<", "<").replace(">", ">")
    return f"""<!DOCTYPE html>
<html lang="it">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{titolo_sicuro} — Nitro 3D</title>
  <style>
    body {{ margin: 0; overflow: hidden; background: #090b10; font-family: system-ui, sans-serif; color: #e5e7eb; }}
    #info {{
      position: fixed; left: 14px; bottom: 14px;
      background: rgba(17, 20, 29, 0.8); border: 1px solid rgba(255,255,255,0.12);
      padding: 8px 12px; border-radius: 10px; font-size: 13px;
    }}
    #errore {{
      position: fixed; top: 14px; left: 14px; right: 14px; display: none;
      background: rgba(127, 29, 29, 0.92); border: 1px solid #ef4444;
      padding: 10px 14px; border-radius: 10px; font-size: 13px; white-space: pre-wrap;
    }}
  </style>
</head>
<body>
  <div id="info"><strong>{titolo_sicuro}</strong> · Trascina per ruotare · Rotella per zoom</div>
  <div id="errore"></div>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/controls/OrbitControls.js"></script>
  <script>
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x090b10);

    const camera = new THREE.PerspectiveCamera(45, window.innerWidth / window.innerHeight, 0.1, 200);
    camera.position.set(4.5, 3.2, 5.5);

    const renderer = new THREE.WebGLRenderer({{ antialias: true }});
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setSize(window.innerWidth, window.innerHeight);
    document.body.appendChild(renderer.domElement);

    const controls = new THREE.OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.06;
    controls.autoRotate = true;
    controls.autoRotateSpeed = 1.4;

    scene.add(new THREE.HemisphereLight(0xdbeafe, 0x1e293b, 0.9));
    const keyLight = new THREE.DirectionalLight(0xffffff, 1.1);
    keyLight.position.set(6, 10, 7);
    scene.add(keyLight);
    const rimLight = new THREE.DirectionalLight(0x818cf8, 0.45);
    rimLight.position.set(-6, 3, -6);
    scene.add(rimLight);

    scene.add(new THREE.GridHelper(10, 20, 0x334155, 0x1e293b));

    const modello = new THREE.Group();
    try {{
{codice_modello_js}
    }} catch (err) {{
      const box = document.getElementById("errore");
      box.style.display = "block";
      box.textContent = "Errore nel codice 3D generato: " + err.message;
    }}
    scene.add(modello);

    // Centra il modello sopra la griglia e adatta la camera alle sue dimensioni
    const bounds = new THREE.Box3().setFromObject(modello);
    if (!bounds.isEmpty()) {{
      const size = new THREE.Vector3();
      const center = new THREE.Vector3();
      bounds.getSize(size);
      bounds.getCenter(center);
      modello.position.x -= center.x;
      modello.position.z -= center.z;
      modello.position.y -= bounds.min.y;

      const maxDim = Math.max(size.x, size.y, size.z, 1);
      const dist = maxDim * 2.1;
      camera.position.set(dist * 0.85, maxDim * 0.9, dist);
      controls.target.set(0, size.y * 0.5, 0);
      controls.update();
    }}

    window.addEventListener("resize", () => {{
      camera.aspect = window.innerWidth / window.innerHeight;
      camera.updateProjectionMatrix();
      renderer.setSize(window.innerWidth, window.innerHeight);
    }});

    (function animate() {{
      requestAnimationFrame(animate);
      controls.update();
      renderer.render(scene, camera);
    }})();
  </script>
</body>
</html>
"""


def genera_3d_threejs(descrizione: str) -> str:
    """Genera un modello 3D interattivo usando un template HTML + Three.js r128 fisso."""
    prompt = (
        f"Costruisci un modello 3D pulito e riconoscibile di: '{descrizione}'.\n"
        "Le variabili `THREE` (r128) e `const modello = new THREE.Group();` esistono già.\n"
        "REGOLE:\n"
        "- Scrivi SOLO il codice JavaScript che crea le mesh e le aggiunge a `modello.add(...)`.\n"
        "- Usa SOLO le primitive che servono davvero all'oggetto (non usarle tutte per forza).\n"
        "- Non mettere tutte le forme in (0,0,0): calcola sempre `position.y` in modo che i pezzi si appoggino uno sull'altro (asse Y verso l'alto, terra a y=0).\n"
        "- Usa colori realistici e sobri (niente rosso/verde/giallo neon tutti insieme).\n"
        "- Non scrivere HTML, scene, camera, renderer, luci, OrbitControls o animate.\n\n"
        "ESEMPIO DI COME IMPILARE BENE I PEZZI (semaforo):\n"
        "const matBase = new THREE.MeshStandardMaterial({ color: 0x334155, roughness: 0.6, metalness: 0.3 });\n"
        "const matLuce = new THREE.MeshStandardMaterial({ color: 0x22c55e, roughness: 0.3, emissive: 0x115522 });\n"
        "const palo = new THREE.Mesh(new THREE.CylinderGeometry(0.12, 0.14, 3, 16), matBase);\n"
        "palo.position.y = 1.5;\n"
        "modello.add(palo);\n"
        "const cassa = new THREE.Mesh(new THREE.BoxGeometry(0.6, 1.4, 0.4), matBase);\n"
        "cassa.position.y = 3.7;\n"
        "modello.add(cassa);\n"
        "const lente = new THREE.Mesh(new THREE.SphereGeometry(0.18, 16, 16), matLuce);\n"
        "lente.position.set(0, 3.7, 0.2);\n"
        "modello.add(lente);\n"
    )
    risposta = client.chat.completions.create(
        model=MODELLO_TESTO,
        temperature=0.15,
        messages=[{"role": "user", "content": prompt}],
    )
    codice_js = _pulisci_blocco_codice(risposta.choices[0].message.content or "")
    if "modello.add" not in codice_js or "THREE." not in codice_js:
        return "Non sono riuscito a generare un modello 3D valido."
    html = _costruisci_html_threejs(descrizione, codice_js)
    nome = _nome_file_sicuro(descrizione, "modello_3d")
    percorso_html = os.path.join(CARTELLA_3D, f"{nome}.html")
    with open(percorso_html, "w", encoding="utf-8") as f:
        f.write(html)
    webbrowser.open(f"file://{percorso_html}")
    return f"Ho creato e aperto il modello 3D di '{descrizione}' nel browser."


def genera_stl_openscad(descrizione: str) -> str:
    """Genera uno script OpenSCAD (.scad) e lo esporta in formato binario .stl."""
    openscad_exe = _trova_openscad()
    if not openscad_exe:
        return "OpenSCAD non è installato. Installalo per esportare i file STL."
    prompt = (
        f"Scrivi SOLO codice OpenSCAD valido (senza commenti né testo extra) "
        f"per creare un modello 3D stampabile e composto da più parti di: {descrizione}. "
        f"Usa solo primitive standard: cube, cylinder, sphere, translate, rotate, union, difference."
    )
    risposta = client.chat.completions.create(
        model=MODELLO_TESTO,
        temperature=0.2,
        messages=[{"role": "user", "content": prompt}],
    )
    scad = _pulisci_blocco_codice(risposta.choices[0].message.content or "")
    if "$fn" not in scad:
        scad = "$fn = 32;\n" + scad
    nome = _nome_file_sicuro(descrizione, "modello_stl")
    file_scad = os.path.join(CARTELLA_3D, f"{nome}.scad")
    file_stl = os.path.join(CARTELLA_3D, f"{nome}.stl")
    with open(file_scad, "w", encoding="utf-8") as f:
        f.write(scad)
    esito = subprocess.run(
        [openscad_exe, "-o", file_stl, "--export-format", "binstl", file_scad],
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
    )
    if esito.returncode != 0:
        return f"Errore durante la compilazione STL. Ho salvato il sorgente in {file_scad}."
    return f"File STL creato con successo: {file_stl}."


# --- ROUTER ISTANTANEO ---
REGOLE_RAPIDE = [
    (r"(nuova scheda|apri.*scheda|\+.*chrome|chrome.*\+)", ["ctrl", "t"], "Chrome"),
    (r"chiudi.*scheda", ["ctrl", "w"], "Chrome"),
    (r"riapri.*scheda", ["ctrl", "shift", "t"], "Chrome"),
    (r"aggiorna.*pagina", ["ctrl", "r"], "Chrome"),
    (r"cronologia", ["ctrl", "h"], "Chrome"),
    (r"download", ["ctrl", "j"], "Chrome"),
]


def _normalizza_ora(ora_raw: str) -> str:
    o = ora_raw.strip().replace(".", ":")
    if ":" not in o:
        if len(o) <= 2:
            return f"{int(o):02d}:00"
    return o


def _normalizza_posizione_finestra(pos_raw: str) -> str | None:
    p = pos_raw.lower().strip(" .!?")
    if "monitor" in p and "destr" in p or "secondo monitor" in p:
        return "monitor_destro"
    if "monitor" in p and "sinistr" in p:
        return "monitor_sinistro"
    if "sinistr" in p:
        return "sinistra"
    if "destr" in p:
        return "destra"
    if "centr" in p:
        return "centro"
    if "schermo intero" in p or "massim" in p:
        return "schermo_intero"
    if "minim" in p or "icona" in p:
        return "minimizza"
    return None


def _esegui_scrittura_con_invio_opzionale(testo_da_scrivere: str) -> str:
    premi_invio = False
    pattern_invio = (
        r"[\"'”’]?\s+(?:e|poi)(?:\s+di)?\s+(?:"
        r"(?:premi|schiaccia|clicca)(?:\s+(?:su|sul|sulla|il|la))?\s+(?:invio|enter|freccia(?:\s+per\s+inviare)?|tasto\s+invio|pulsante\s+invia)"
        r"|invio|invia(?:re|lo|la)?|mandalo|mandala"
        r")\s*$"
    )
    match_invio = re.search(pattern_invio, testo_da_scrivere, re.IGNORECASE)
    if match_invio:
        premi_invio = True
        testo_da_scrivere = testo_da_scrivere[:match_invio.start()].strip()
    testo_da_scrivere = testo_da_scrivere.strip().strip('"').strip("'").strip("“”’")
    esito = scrivi_testo(testo_da_scrivere)
    if premi_invio:
        time.sleep(0.12)
        pyautogui.press("enter")
        esito += " e premuto Invio"
    return esito


def router_rapido(richiesta: str) -> str | None:
    originale = richiesta.strip()
    testo = originale.lower()
    match_stl = re.search(
        r"(?:crea|genera|esporta|fai|disegna)\s+(?:un\s+)?(?:file\s+)?(?:stl|openscad)\s+(?:di|per|con|di\s+un|di\s+una)?\s*(.+)$",
        originale,
        re.IGNORECASE,
    )
    if match_stl:
        oggetto = match_stl.group(1).strip(" .!?")
        if oggetto:
            return genera_stl_openscad(oggetto)
    match_3d = re.search(
        r"(?:disegna|crea|genera|fai)\s+(?:in\s+3d|un\s+modello\s+3d(?:\s+di)?)\s+(.+)$",
        originale,
        re.IGNORECASE,
    )
    if match_3d:
        oggetto = match_3d.group(1).strip(" .!?")
        if oggetto:
            return genera_3d_threejs(oggetto)
    if "mostra desktop" in testo or "mostra scrivania" in testo:
        return premi_scorciatoia(["win", "d"] if IS_WINDOWS else ["f11"])
    if "esplora file" in testo or "apri finder" in testo:
        return apri_applicazione("esplora file" if IS_WINDOWS else "Finder")
    match_cal = re.search(
        r"(?:sposta|trascina|cambia)\s+(?:l['’]|il\s+|la\s+)?(.+?)\s+dall[ae]\s+(\d{1,2}(?:[:.]\d{2})?)\s+all[ae]\s+(\d{1,2}(?:[:.]\d{2})?)\b",
        originale,
        re.IGNORECASE
    )
    if match_cal:
        evento_raw = match_cal.group(1).strip()
        ora_da = _normalizza_ora(match_cal.group(2))
        ora_a = _normalizza_ora(match_cal.group(3))
        if evento_raw.lower() in ("appuntamento", "evento", "impegni", "impegno", "riunione"):
            origine = f"evento alle {ora_da}"
        else:
            origine = f"{evento_raw} {ora_da}"
        return trascina_elemento(origine, ora_a)
    match_stacca = re.match(
        r"^(?:stacca|trascina\s+fuori)\s+(?:la\s+)?(?:scheda|tab)\s+(.+?)(?:\s+(?:e|poi)\s+(?:mettila|spostala|metti|sposta)\s+(?:a|al|sul|sulla|in)?\s*(.+))?$",
        originale,
        re.IGNORECASE
    )
    if match_stacca:
        nome_tab = match_stacca.group(1).strip(" .!?")
        pos_raw = match_stacca.group(2) or ""
        pos_norm = _normalizza_posizione_finestra(pos_raw) if pos_raw else ""
        return stacca_scheda_chrome(nome_tab, posizione=pos_norm or "")
    if any(v in testo for v in ("metti ", "sposta ", "massimizza ", "riduci a icona ", "minimizza ", "centra ")):
        parti = re.split(r"\s+(?:e|poi)\s+|,\s*", originale, flags=re.IGNORECASE)
        risultati_win = []
        tutte_match = True
        for parte in parti:
            p = parte.strip(" .!?")
            m_pos = re.match(
                r"^(?:metti|sposta)\s+(?:la\s+finestra\s+)?(.+?)\s+(?:a|al|sul|sulla|in)\s+(sinistra|destra|centro|schermo intero|monitor destro|monitor sinistro|secondo monitor)$",
                p, re.IGNORECASE
            )
            m_max = re.match(r"^massimizza\s+(?:la\s+finestra\s+)?(.+)$", p, re.IGNORECASE)
            m_min = re.match(r"^(?:riduci\s+a\s+icona|minimizza)\s+(?:la\s+finestra\s+)?(.+)$", p, re.IGNORECASE)
            m_cen = re.match(r"^centra\s+(?:la\s+finestra\s+)?(.+)$", p, re.IGNORECASE)
            if m_pos:
                app_n = m_pos.group(1).strip()
                pos_n = _normalizza_posizione_finestra(m_pos.group(2))
                if pos_n:
                    risultati_win.append(sposta_finestra(app_n, pos_n))
                    continue
            elif m_max:
                risultati_win.append(sposta_finestra(m_max.group(1).strip(), "schermo_intero"))
                continue
            elif m_min:
                risultati_win.append(sposta_finestra(m_min.group(1).strip(), "minimizza"))
                continue
            elif m_cen:
                risultati_win.append(sposta_finestra(m_cen.group(1).strip(), "centro"))
                continue
            tutte_match = False
            break
        if tutte_match and risultati_win:
            return " ".join(risultati_win)
    if "nuova scheda" in testo and any(v in testo for v in ("scrivi", "digita", "cerca")):
        match_virgolettato = re.search(r'["“”\']([^"“”\']+)["“”\']', originale)
        if match_virgolettato:
            frase = match_virgolettato.group(1).strip()
            vuole_invio = any(k in testo for k in ("invia", "invio", "enter", "cerca"))
            premi_scorciatoia(["ctrl", "t"], finestra="Google Chrome" if IS_MAC else "Chrome")
            time.sleep(0.45)
            esito_testo = scrivi_testo(frase)
            if vuole_invio:
                time.sleep(0.12)
                pyautogui.press("enter")
                return f"Ho aperto una nuova scheda e cercato '{frase}'."
            return f"Ho aperto una nuova scheda. {esito_testo}"
        match_dopo_verbo = re.search(
            r"(?:scrivi|digita|cerca)(?:\s+(?:nella|in)\s+(?:barra(?:\s+di\s+ricerca)?|ricerca))?\s+(.+)$",
            originale,
            re.IGNORECASE
        )
        if match_dopo_verbo:
            frase = match_dopo_verbo.group(1).strip()
            premi_scorciatoia(["ctrl", "t"], finestra="Google Chrome" if IS_MAC else "Chrome")
            time.sleep(0.45)
            return f"Ho aperto una nuova scheda. {_esegui_scrittura_con_invio_opzionale(frase)}"
    if "impostazion" in testo:
        mappa = PAGINE_IMPOSTAZIONI_WIN if IS_WINDOWS else PAGINE_IMPOSTAZIONI_MAC
        for parola, uri in mappa.items():
            if parola != "impostazioni" and parola in testo:
                if IS_WINDOWS:
                    os.startfile(uri)
                else:
                    subprocess.Popen(["open", uri])
                return f"Ho aperto Impostazioni {parola}."
        if IS_WINDOWS:
            os.startfile("ms-settings:")
        else:
            subprocess.Popen(["open", "x-apple.systempreferences:"])
        return "Ho aperto le Impostazioni di sistema."
    è_composto = any(k in testo for k in ("scrivi", "digita", "cerca", "clicca", "invia", "invio", " poi ", ","))
    if not è_composto:
        for pattern, tasti, finestra in REGOLE_RAPIDE:
            if re.search(pattern, testo):
                win_target = ("Google Chrome" if (IS_MAC and finestra == "Chrome") else finestra)
                return premi_scorciatoia(tasti, finestra=win_target)
    match_doppio_scrivi = re.match(
        r"^(?:doppio clic|clicca due volte|fai doppio clic)\s+(?:su|sul|sulla|sullo|sui|sugli|sulle)\s+(.+?)\s+(?:e|poi)\s+(?:scrivi|digita)\s+(.+)$",
        originale,
        re.IGNORECASE
    )
    if match_doppio_scrivi:
        bersaglio = match_doppio_scrivi.group(1).strip(" .!?")
        frase = match_doppio_scrivi.group(2).strip()
        if bersaglio and frase:
            esito_clic = clicca_elemento(bersaglio, doppio_clic=True)
            time.sleep(0.25)
            return f"{esito_clic} {_esegui_scrittura_con_invio_opzionale(frase)}"
    match_clic_scrivi = re.match(
        r"^(?:clicca|schiaccia|premi)\s+(?:su|sul|sulla|sullo|sui|sugli|sulle)\s+(.+?)\s+(?:e|poi)\s+(?:scrivi|digita)\s+(.+)$",
        originale,
        re.IGNORECASE
    )
    if match_clic_scrivi:
        bersaglio = match_clic_scrivi.group(1).strip(" .!?")
        frase = match_clic_scrivi.group(2).strip()
        if bersaglio and frase:
            esito_clic = clicca_elemento(bersaglio, doppio_clic=False)
            time.sleep(0.25)
            return f"{esito_clic} {_esegui_scrittura_con_invio_opzionale(frase)}"
    match_doppio = re.match(
        r"^(?:doppio clic|clicca due volte|fai doppio clic)\s+(?:su|sul|sulla|sullo|sui|sugli|sulle)\s+(.+)$",
        testo
    )
    if match_doppio:
        bersaglio = match_doppio.group(1).strip(" .!?")
        if bersaglio:
            return clicca_elemento(bersaglio, doppio_clic=True)
    match_clic = re.match(
        r"^(?:clicca|schiaccia|premi)\s+(?:su|sul|sulla|sullo|sui|sugli|sulle)\s+(.+)$",
        testo
    )
    if match_clic:
        bersaglio = match_clic.group(1).strip(" .!?")
        if bersaglio:
            return clicca_elemento(bersaglio, doppio_clic=False)
    match_progetto = re.match(
        r"^(?:apri|avvia)\s+(?:il\s+)?progetto\s+(.+)$",
        originale,
        re.IGNORECASE
    )
    if match_progetto:
        nome_progetto = match_progetto.group(1).strip(" .!?")
        if nome_progetto:
            return clicca_elemento(nome_progetto, doppio_clic=True)
    match_apri = re.match(
        r"^(?:apri|avvia|lancia)(?:\s+(?:il|la|lo|l'|un|una))?\s+(.+)$",
        originale,
        re.IGNORECASE
    )
    if match_apri and not è_composto:
        nome_app = match_apri.group(1).strip(" .!?")
        if nome_app and " e " not in nome_app.lower() and " poi " not in nome_app.lower():
            return apri_applicazione(nome_app)
    return None


def estrai_tool_call_testo(contenuto: str) -> tuple[str, dict] | None:
    if not contenuto:
        return None
    match = re.search(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*(\{.*\})", contenuto, re.DOTALL)
    if not match:
        return None
    nome_fn = match.group(1).lower().strip()
    if nome_fn not in funzioni_disponibili:
        return None
    try:
        argomenti = json.loads(match.group(2))
        if isinstance(argomenti, dict):
            return nome_fn, argomenti
    except Exception:
        return None
    return None


# --- 2. STRUMENTI PER L'IA ---
tools = [
    {
        "type": "function",
        "function": {
            "name": "guarda_schermo",
            "description": "Cattura uno screenshot per rispondere a domande su ciò che è visibile.",
            "parameters": {
                "type": "object",
                "properties": {"domanda": {"type": "string"}},
                "required": ["domanda"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "clicca_elemento",
            "description": "Clicca su un elemento visibile sullo schermo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "descrizione": {"type": "string"},
                    "doppio_clic": {"type": "boolean"}
                },
                "required": ["descrizione"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "sposta_finestra",
            "description": "Sposta, affianca, centra, massimizza, minimizza o cambia monitor a una finestra aperta.",
            "parameters": {
                "type": "object",
                "properties": {
                    "nome_finestra": {"type": "string", "description": "Nome dell'app o parte del titolo, es. Chrome, Shapr3D, Visual Studio Code"},
                    "posizione": {"type": "string", "description": "Una tra: sinistra, destra, centro, schermo_intero, minimizza, monitor_destro, monitor_sinistro"}
                },
                "required": ["nome_finestra", "posizione"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "trascina_elemento",
            "description": "Trascina un elemento visibile dello schermo sopra un'altra posizione (es. spostare un appuntamento sul calendario dalle 14:00 alle 16:00).",
            "parameters": {
                "type": "object",
                "properties": {
                    "origine": {"type": "string", "description": "Cosa trascinare, es. 'evento alle 14:00' oppure 'riunione Matteo'"},
                    "destinazione": {"type": "string", "description": "Dove mollarlo, es. '16:00' oppure 'Cestino'"}
                },
                "required": ["origine", "destinazione"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "stacca_scheda_chrome",
            "description": "Stacca una singola scheda del browser trascinandola fuori in una nuova finestra, con posizione opzionale (sinistra, destra, monitor_destro, monitor_sinistro).",
            "parameters": {
                "type": "object",
                "properties": {
                    "nome_scheda": {"type": "string"},
                    "posizione": {"type": "string"}
                },
                "required": ["nome_scheda"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "premi_scorciatoia",
            "description": "Preme una combinazione di tasti portando eventualmente in primo piano una finestra.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasti": {"type": "array", "items": {"type": "string"}},
                    "finestra": {"type": "string"}
                },
                "required": ["tasti"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "apri_applicazione",
            "description": "Apre un programma, un sito web o una pagina delle Impostazioni di sistema.",
            "parameters": {
                "type": "object",
                "properties": {"nome": {"type": "string"}},
                "required": ["nome"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "scrivi_testo",
            "description": "Digita del testo nella finestra attiva.",
            "parameters": {
                "type": "object",
                "properties": {"testo": {"type": "string"}},
                "required": ["testo"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "salva_ricordo",
            "description": "Salva un'informazione nella memoria permanente.",
            "parameters": {
                "type": "object",
                "properties": {"informazione": {"type": "string"}},
                "required": ["informazione"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "dimentica_ricordo",
            "description": "Cancella ricordi dalla memoria permanente.",
            "parameters": {
                "type": "object",
                "properties": {"parola_chiave": {"type": "string"}},
                "required": ["parola_chiave"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "crea_routine",
            "description": "Salva una nuova routine di applicazioni.",
            "parameters": {
                "type": "object",
                "properties": {
                    "nome_routine": {"type": "string"},
                    "applicazioni": {"type": "array", "items": {"type": "string"}}
                },
                "required": ["nome_routine", "applicazioni"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "esegui_routine",
            "description": "Avvia una routine salvata.",
            "parameters": {
                "type": "object",
                "properties": {"nome_routine": {"type": "string"}},
                "required": ["nome_routine"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "genera_3d_threejs",
            "description": "Genera un modello 3D interattivo in HTML con Three.js e lo apre nel browser.",
            "parameters": {
                "type": "object",
                "properties": {"descrizione": {"type": "string"}},
                "required": ["descrizione"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "genera_stl_openscad",
            "description": "Genera un modello 3D con OpenSCAD e lo esporta in un file .stl.",
            "parameters": {
                "type": "object",
                "properties": {"descrizione": {"type": "string"}},
                "required": ["descrizione"]
            }
        }
    }
]

funzioni_disponibili = {
    "guarda_schermo": guarda_schermo,
    "clicca_elemento": clicca_elemento,
    "sposta_finestra": sposta_finestra,
    "trascina_elemento": trascina_elemento,
    "stacca_scheda_chrome": stacca_scheda_chrome,
    "premi_scorciatoia": premi_scorciatoia,
    "apri_applicazione": apri_applicazione,
    "scrivi_testo": scrivi_testo,
    "salva_ricordo": salva_ricordo,
    "dimentica_ricordo": dimentica_ricordo,
    "crea_routine": crea_routine,
    "esegui_routine": esegui_routine,
    "genera_3d_threejs": genera_3d_threejs,
    "genera_stl_openscad": genera_stl_openscad,
}


# --- 3. MOTORE DI ESECUZIONE UNIFICATO ---
def formato_scorciatoie() -> str:
    return "\n".join(
        f"- {app.upper()}: " + ", ".join(f"{a} = {'+'.join(t)}" for a, t in com.items())
        for app, com in SCORCIATOIE_APP.items()
    )


def costruisci_prompt_sistema() -> str:
    ricordi = "\n".join(f"- {r}" for r in memoria_utente["ricordi"]) or "Nessun ricordo salvato."
    routine = ", ".join(memoria_utente["routine"].keys()) or "Nessuna routine salvata."
    os_nome = "Windows" if IS_WINDOWS else ("macOS" if IS_MAC else sys.platform)
    return (
        f"Sei Nitro, assistente personale ultra-rapido e naturale (in esecuzione su {os_nome}). "
        "AGISCI SUBITO usando gli strumenti senza chiedere conferme. "
        "Se l'utente chiede più azioni nella stessa frase (es. spostare due finestre diverse), chiama TUTTI gli strumenti necessari in sequenza. "
        "Per aprire programmi o sezioni delle Impostazioni di sistema, usa 'apri_applicazione'. "
        "Per spostare, affiancare, massimizzare o minimizzare finestre usa 'sposta_finestra'. "
        "Per spostare appuntamenti sul calendario trascinandoli usa 'trascina_elemento'. "
        "Per staccare una scheda di Chrome usa 'stacca_scheda_chrome'. "
        "Per disegnare un modello 3D interattivo nel browser usa 'genera_3d_threejs'. "
        "Per creare un file .stl o OpenSCAD usa 'genera_stl_openscad'. "
        "Usa 'premi_scorciatoia' SOLO se l'azione richiesta è scritta ESATTAMENTE nell'elenco SCORCIATOIE RAPIDE qui sotto. "
        "NON inventare MAI scorciatoie da tastiera. "
        "Se l'utente chiede di cliccare su un elemento visibile dello schermo, chiama SEMPRE 'clicca_elemento'. "
        "Rispondi in italiano in modo breve, naturale e adatto ad essere letto ad alta voce.\n\n"
        f"SCORCIATOIE RAPIDE:\n{formato_scorciatoie()}\n\n"
        f"RICORDI:\n{ricordi}\n\n"
        f"ROUTINE: {routine}"
    )


messaggi = [{"role": "system", "content": costruisci_prompt_sistema()}]
lock_messaggi = threading.Lock()


def elabora_richiesta(richiesta: str) -> str:
    t0 = time.perf_counter()
    risultato_rapido = router_rapido(richiesta)
    if risultato_rapido:
        dt = int((time.perf_counter() - t0) * 1000)
        print(f"[FAST {dt}ms] {risultato_rapido}")
        return risultato_rapido
    with lock_messaggi:
        messaggi[0]["content"] = costruisci_prompt_sistema()
        messaggi.append({"role": "user", "content": richiesta})
        snapshot_messaggi = list(messaggi)
    t_llm = time.perf_counter()
    risposta = client.chat.completions.create(
        model=MODELLO_TESTO,
        temperature=0.0,
        messages=snapshot_messaggi,
        tools=tools
    )
    ms_llm = int((time.perf_counter() - t_llm) * 1000)
    messaggio_ia = risposta.choices[0].message
    with lock_messaggi:
        messaggi.append(messaggio_ia)
    if messaggio_ia.tool_calls:
        esiti = []
        for tool_call in messaggio_ia.tool_calls:
            nome_fn = tool_call.function.name
            argomenti = json.loads(tool_call.function.arguments)
            risultato = funzioni_disponibili[nome_fn](**argomenti)
            with lock_messaggi:
                messaggi.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": str(risultato)
                })
            esiti.append(str(risultato))
        dt = int((time.perf_counter() - t0) * 1000)
        print(f"[Tot: {dt}ms | LLM: {ms_llm}ms] " + " | ".join(esiti))
        return " ".join(esiti)
    fallback = estrai_tool_call_testo(messaggio_ia.content or "")
    if fallback:
        nome_fn, argomenti = fallback
        risultato = funzioni_disponibili[nome_fn](**argomenti)
        dt = int((time.perf_counter() - t0) * 1000)
        print(f"[Tot: {dt}ms | LLM: {ms_llm}ms] {risultato}")
        return str(risultato)
    dt = int((time.perf_counter() - t0) * 1000)
    print(f"[Tot: {dt}ms | LLM: {ms_llm}ms] {messaggio_ia.content}")
    return messaggio_ia.content or "Fatto."


# --- MONITOR CPU E RAM NATIVO (WINDOWS E MACOS) ---
class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]


def _ft_to_int(ft: _FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


_cpu_prev = (0, 0, 0)


def _leggi_prestazioni_mac() -> tuple[int, float, float, int]:
    """Legge CPU e RAM su macOS senza dipendenze esterne."""
    try:
        cores = os.cpu_count() or 1
        load1 = os.getloadavg()[0]
        cpu_pct = int(max(0, min(100, round((load1 / cores) * 100))))
        tot_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
        tot_gb = tot_bytes / (1024 ** 3)
        vm = subprocess.check_output(["vm_stat"], text=True)
        m_page = re.search(r"page size of (\d+) bytes", vm)
        page_size = int(m_page.group(1)) if m_page else 4096

        def _pages(label: str) -> int:
            m = re.search(rf"{label}:\s+(\d+)\.", vm)
            return int(m.group(1)) if m else 0

        usate_pages = _pages("Pages active") + _pages("Pages wired down") + _pages("Pages occupied by compressor")
        usata_gb = (usate_pages * page_size) / (1024 ** 3)
        ram_pct = int(max(0, min(100, round((usata_gb / tot_gb) * 100)))) if tot_gb > 0 else 0
        return cpu_pct, usata_gb, tot_gb, ram_pct
    except Exception:
        return 0, 0.0, 0.0, 0


def leggi_prestazioni_pc() -> tuple[int, float, float, int]:
    """Ritorna (cpu_pct, ram_usata_gb, ram_tot_gb, ram_pct) su Windows o macOS."""
    global _cpu_prev
    if IS_MAC:
        return _leggi_prestazioni_mac()
    if not IS_WINDOWS:
        return 0, 0.0, 0.0, 0
    mem = _MEMORYSTATUSEX()
    mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
    tot_gb = mem.ullTotalPhys / (1024 ** 3)
    usata_gb = (mem.ullTotalPhys - mem.ullAvailPhys) / (1024 ** 3)
    ram_pct = int(mem.dwMemoryLoad)
    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    i_now, k_now, u_now = _ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user)
    p_i, p_k, p_u = _cpu_prev
    _cpu_prev = (i_now, k_now, u_now)
    d_idle = i_now - p_i
    d_tot = (k_now - p_k) + (u_now - p_u)
    cpu_pct = int(max(0, min(100, round((1.0 - (d_idle / d_tot)) * 100)))) if d_tot > 0 else 0
    return cpu_pct, usata_gb, tot_gb, ram_pct


# --- 4. INTERFACCIA NITRO CON LOGO FUTURISTICO, ROBOTTINO ANIMATO, CRONOLOGIA E CPU/RAM ---
class NitroOverlay:
    COLORI_STATO = {
        "idle": "#38bdf8",        # Ciano calmo (in attesa)
        "listening": "#22d3ee",   # Azzurro acceso (in ascolto)
        "thinking": "#f59e0b",    # Ambra (elaborazione)
        "speaking": "#a78bfa",    # Viola (sta parlando)
        "error": "#f87171",       # Rosso
    }

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Nitro")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.94)
        self.root.configure(bg="#09090b")
        self.larghezza = 580
        schermo_w = self.root.winfo_screenwidth()
        pos_x = int((schermo_w - self.larghezza) / 2)
        self.root.geometry(f"{self.larghezza}x140+{pos_x}+28")
        self._offset_x = 0
        self._offset_y = 0
        self._attivo = True
        self._stato_visivo = "idle"
        self._angolo = 0.0
        self._fase = 0.0
        self._in_ascolto_comando = False
        self._soglia_mic = 450.0
        self._logo_tk = None
        self._robot_tk = None
        self._cronologia: list[str] = list(memoria_utente.get("cronologia", []))[-10:]
        container = tk.Frame(
            self.root, bg="#111115", padx=12, pady=10,
            highlightthickness=1, highlightbackground="#27272a"
        )
        container.pack(fill="both", expand=True)
        top = tk.Frame(container, bg="#111115")
        top.pack(fill="x")
        self.lbl_logo = tk.Label(
            top, width=54, height=54, bg="#111115",
            bd=0, highlightthickness=0, cursor="fleur"
        )
        self.lbl_logo.pack(side="left", padx=(0, 12))
        self.lbl_logo.bind("<Button-1>", self._inizio_spostamento)
        self.lbl_logo.bind("<B1-Motion>", self._sposta)
        centro = tk.Frame(top, bg="#111115")
        centro.pack(side="left", fill="both", expand=True)
        riga_titolo = tk.Frame(centro, bg="#111115")
        riga_titolo.pack(fill="x")
        lbl_nome = tk.Label(
            riga_titolo, text="NITRO", fg="#f4f4f5", bg="#111115",
            font=(FONT_UI, 10, "bold"), cursor="fleur"
        )
        lbl_nome.pack(side="left")
        lbl_nome.bind("<Button-1>", self._inizio_spostamento)
        lbl_nome.bind("<B1-Motion>", self._sposta)
        self.lbl_robot = tk.Label(
            riga_titolo, width=26, height=26, bg="#111115",
            bd=0, highlightthickness=0, cursor="fleur"
        )
        self.lbl_robot.pack(side="left", padx=(6, 2))
        self.lbl_robot.bind("<Button-1>", self._inizio_spostamento)
        self.lbl_robot.bind("<B1-Motion>", self._sposta)
        self.lbl_badge = tk.Label(
            riga_titolo, text="  •  In attesa ('Nitro')",
            fg="#38bdf8", bg="#111115", font=(FONT_UI, 8)
        )
        self.lbl_badge.pack(side="left")
        riga_input = tk.Frame(centro, bg="#111115")
        riga_input.pack(fill="x", pady=(4, 0))
        self.entry = tk.Entry(
            riga_input, bg="#1e1e24", fg="#f4f4f5", insertbackground="#38bdf8",
            relief="flat", font=(FONT_UI, 10), highlightthickness=1,
            highlightbackground="#32323c", highlightcolor="#38bdf8"
        )
        self.entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.entry.bind("<Return>", self._invia_da_input)
        self.entry.bind("<Escape>", lambda e: self.chiudi())
        self.btn_cronologia = tk.Button(
            riga_input, text="▾", command=self._apri_menu_cronologia,
            bg="#1e1e24", fg="#a1a1aa", activebackground="#27272a",
            activeforeground="#f4f4f5", relief="flat", bd=0,
            font=(FONT_UI, 10, "bold"), padx=7, pady=3, cursor="hand2"
        )
        self.btn_cronologia.pack(side="left", padx=(4, 0))
        self.btn_mic = tk.Button(
            riga_input, text="MIC", command=self._attiva_ascolto_manuale,
            bg="#1e293b", fg="#38bdf8", activebackground="#0284c7",
            activeforeground="white", relief="flat", bd=0,
            font=(FONT_UI, 8, "bold"), padx=9, pady=5, cursor="hand2"
        )
        self.btn_mic.pack(side="left", padx=(6, 0))
        btn_chiudi = tk.Button(
            top, text="×", command=self.chiudi, bg="#111115", fg="#71717a",
            activebackground="#ef4444", activeforeground="white",
            relief="flat", bd=0, font=(FONT_UI, 13, "bold"), width=2, cursor="hand2"
        )
        btn_chiudi.pack(side="right", anchor="n")
        self.lbl_risposta = tk.Label(
            container,
            text='Di\' "Nitro" o scrivi qui sotto.',
            fg="#d4d4d8", bg="#111115", anchor="w", justify="left",
            wraplength=self.larghezza - 32, font=(FONT_UI, 9)
        )
        self.lbl_risposta.pack(fill="x", pady=(8, 0))
        self.lbl_stats = tk.Label(
            container,
            text="CPU: --%   •   RAM: -- / -- GB (--%)",
            fg="#71717a", bg="#111115", anchor="w",
            font=(FONT_UI, 8)
        )
        self.lbl_stats.pack(fill="x", pady=(6, 0))
        self.root.protocol("WM_DELETE_WINDOW", self.chiudi)
        self.root.after(80, self._aggiorna_bounds)
        self.root.after(30, self._anima_logo)
        self.root.after(400, self._aggiorna_stats)
        if STT_DISPONIBILE:
            threading.Thread(target=self._loop_wake_word, daemon=True).start()
        else:
            self._imposta_stato("error", "Microfono non installato")

    def _aggiorna_stats(self):
        if not self._attivo:
            return
        cpu, ram_u, ram_t, ram_p = leggi_prestazioni_pc()
        col_cpu = "#f87171" if cpu >= 85 else ("#f59e0b" if cpu >= 60 else "#71717a")
        self.lbl_stats.config(
            text=f"CPU: {cpu}%   •   RAM: {ram_u:.1f} / {ram_t:.1f} GB ({ram_p}%)",
            fg=col_cpu
        )
        self.root.after(1000, self._aggiorna_stats)

    def _salva_in_cronologia(self, richiesta: str):
        testo = richiesta.strip()
        if not testo:
            return
        if testo in self._cronologia:
            self._cronologia.remove(testo)
        self._cronologia.append(testo)
        self._cronologia = self._cronologia[-10:]
        memoria_utente["cronologia"] = self._cronologia
        salva_su_disco(memoria_utente)

    def _apri_menu_cronologia(self):
        menu = tk.Menu(
            self.root, tearoff=0,
            bg="#18181b", fg="#f4f4f5",
            activebackground="#0284c7", activeforeground="white",
            bd=1, relief="flat", font=(FONT_UI, 9)
        )
        if not self._cronologia:
            menu.add_command(label="Nessuna richiesta recente", state="disabled")
        else:
            for item in reversed(self._cronologia):
                etichetta = item if len(item) <= 58 else item[:55] + "..."
                menu.add_command(
                    label=etichetta,
                    command=lambda cmd=item: self._seleziona_da_cronologia(cmd)
                )
        x = self.entry.winfo_rootx()
        y = self.entry.winfo_rooty() + self.entry.winfo_height() + 2
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _seleziona_da_cronologia(self, cmd: str):
        self.entry.delete(0, "end")
        self.entry.insert(0, cmd)
        self.entry.focus_force()

    def _aggiorna_bounds(self):
        global OVERLAY_BOUNDS
        try:
            self.root.update_idletasks()
            x1 = self.root.winfo_rootx()
            y1 = self.root.winfo_rooty()
            x2 = x1 + self.root.winfo_width()
            y2 = y1 + self.root.winfo_height()
            OVERLAY_BOUNDS = (x1, y1, x2, y2)
        except Exception:
            pass

    def _inizio_spostamento(self, event):
        self._offset_x = event.x
        self._offset_y = event.y

    def _sposta(self, event):
        x = self.root.winfo_x() + event.x - self._offset_x
        y = self.root.winfo_y() + event.y - self._offset_y
        self.root.geometry(f"+{x}+{y}")
        self._aggiorna_bounds()

    def _imposta_stato(self, stato: str, badge: str, messaggio: str | None = None):
        def _ui():
            self._stato_visivo = stato
            colore = self.COLORI_STATO.get(stato, "#38bdf8")
            self.lbl_badge.config(text=f"  •  {badge}", fg=colore)
            if messaggio is not None:
                self.lbl_risposta.config(text=messaggio, fg="#f4f4f5" if stato != "error" else "#fca5a5")
            self.root.update_idletasks()
            alt = max(136, 114 + self.lbl_risposta.winfo_reqheight())
            self.root.geometry(f"{self.larghezza}x{min(alt, 250)}")
            self._aggiorna_bounds()
        self.root.after(0, _ui)

    @staticmethod
    def _hex_to_rgba(col_hex: str, alpha: int) -> tuple[int, int, int, int]:
        h = col_hex.lstrip("#")
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)

    def _disegna_robot(self, col: str):
        scala = 4
        dim = 26
        hd = dim * scala
        img = Image.new("RGB", (hd, hd), (17, 17, 21))
        d = ImageDraw.Draw(img, "RGBA")
        bob = math.sin(self._fase * 1.15) * (1.8 * scala)
        cx = hd / 2
        cy = hd / 2 + bob + 4
        sway = math.sin(self._fase * 0.9) * (1.8 * scala)
        ant_x = cx + sway
        ant_y = cy - 11.5 * scala
        d.line([cx, cy - 6.5 * scala, ant_x, ant_y], fill=self._hex_to_rgba("#94a3b8", 220), width=int(1.4 * scala))
        d.ellipse([ant_x - 3.2 * scala, ant_y - 3.2 * scala, ant_x + 3.2 * scala, ant_y + 3.2 * scala],
                  fill=self._hex_to_rgba(col, 90))
        d.ellipse([ant_x - 1.7 * scala, ant_y - 1.7 * scala, ant_x + 1.7 * scala, ant_y + 1.7 * scala],
                  fill=self._hex_to_rgba(col, 255))
        d.rounded_rectangle(
            [cx - 5.5 * scala, cy + 5.8 * scala, cx + 5.5 * scala, cy + 9.2 * scala],
            radius=int(2 * scala), fill=(30, 41, 59, 255), outline=self._hex_to_rgba(col, 160), width=int(0.9 * scala)
        )
        d.rounded_rectangle(
            [cx - 8.5 * scala, cy - 6.5 * scala, cx + 8.5 * scala, cy + 5.8 * scala],
            radius=int(4 * scala), fill=(24, 24, 32, 255), outline=self._hex_to_rgba(col, 230), width=int(1.3 * scala)
        )
        d.rounded_rectangle(
            [cx - 6.6 * scala, cy - 4.0 * scala, cx + 6.6 * scala, cy + 3.2 * scala],
            radius=int(2.2 * scala), fill=(9, 13, 22, 255)
        )
        col_occhio = self._hex_to_rgba(col, 255)
        if self._stato_visivo == "thinking":
            shift = math.sin(self._fase * 2.4) * (2.2 * scala)
            for dx in (-2.8, 2.8):
                ex = cx + dx * scala + shift
                ey = cy - 0.5 * scala
                d.rounded_rectangle([ex - 1.5 * scala, ey - 1.5 * scala, ex + 1.5 * scala, ey + 1.5 * scala],
                                    radius=int(0.8 * scala), fill=col_occhio)
        elif self._stato_visivo == "speaking":
            for dx in (-2.9, 2.9):
                ex = cx + dx * scala
                d.ellipse([ex - 1.3 * scala, cy - 2.2 * scala, ex + 1.3 * scala, cy + 0.1 * scala], fill=col_occhio)
            for i, bx in enumerate((-3.2, -1.6, 0.0, 1.6, 3.2)):
                h_bar = (1.0 + abs(math.sin(self._fase * 3.0 + i * 0.9)) * 1.6) * scala
                px = cx + bx * scala
                d.line([px, cy + 1.7 * scala - h_bar / 2, px, cy + 1.7 * scala + h_bar / 2],
                       fill=col_occhio, width=int(0.9 * scala))
        else:
            blink = (self._stato_visivo == "idle") and (math.sin(self._fase * 0.35) > 0.94)
            for dx in (-2.9, 2.9):
                ex = cx + dx * scala
                ey = cy - 0.6 * scala
                if blink:
                    d.line([ex - 1.6 * scala, ey, ex + 1.6 * scala, ey], fill=col_occhio, width=int(1.2 * scala))
                else:
                    r_y = 2.0 if self._stato_visivo == "listening" else 1.6
                    d.rounded_rectangle([ex - 1.4 * scala, ey - r_y * scala, ex + 1.4 * scala, ey + r_y * scala],
                                        radius=int(1.0 * scala), fill=col_occhio)
        img_liscia = img.resize((dim, dim), Image.Resampling.LANCZOS)
        self._robot_tk = ImageTk.PhotoImage(img_liscia)
        self.lbl_robot.config(image=self._robot_tk)

    def _anima_logo(self):
        if not self._attivo:
            return
        scala = 4
        dim = 54
        hd = dim * scala
        cx = cy = hd / 2
        col = self.COLORI_STATO.get(self._stato_visivo, "#38bdf8")
        vel_rot = 2.2 if self._stato_visivo == "idle" else (8.5 if self._stato_visivo == "thinking" else 5.2)
        vel_pulse = 0.09 if self._stato_visivo == "idle" else (0.28 if self._stato_visivo in ("listening", "speaking") else 0.18)
        self._angolo = (self._angolo + vel_rot) % 360
        self._fase += vel_pulse
        pulso = math.sin(self._fase) * (1.8 if self._stato_visivo == "idle" else 3.2)
        img = Image.new("RGB", (hd, hd), (17, 17, 21))
        draw = ImageDraw.Draw(img, "RGBA")
        for r_g, a_g in ((24, 24), (19, 36), (13, 52), (8, 80)):
            rg = (r_g + pulso * 0.35) * scala
            draw.ellipse([cx - rg, cy - rg, cx + rg, cy + rg], fill=self._hex_to_rgba(col, a_g))
        r_tick_in = 22.8 * scala
        r_tick_out = 25.0 * scala
        for i in range(18):
            ang = math.radians(self._angolo * 0.5 + i * 20)
            p1 = (cx + math.cos(ang) * r_tick_in, cy + math.sin(ang) * r_tick_in)
            p2 = (cx + math.cos(ang) * r_tick_out, cy + math.sin(ang) * r_tick_out)
            alpha_t = 210 if i % 3 == 0 else 75
            draw.line([p1, p2], fill=self._hex_to_rgba(col, alpha_t), width=int((1.4 if i % 3 == 0 else 0.8) * scala))
        r1 = 19.6 * scala
        for i in range(3):
            start = (self._angolo + i * 120) % 360
            end = start + 76
            draw.arc([cx - r1, cy - r1, cx + r1, cy + r1], start=start, end=end,
                     fill=self._hex_to_rgba(col, 245), width=int(2.4 * scala))
            tip_ang = math.radians(end)
            tx = cx + math.cos(tip_ang) * r1
            ty = cy + math.sin(tip_ang) * r1
            draw.ellipse([tx - 1.9 * scala, ty - 1.9 * scala, tx + 1.9 * scala, ty + 1.9 * scala],
                         fill=(255, 255, 255, 235))
        r_mid = 14.5 * scala
        for i in range(2):
            start = (-self._angolo * 1.45 + i * 180) % 360
            draw.arc([cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid], start=start, end=start + 105,
                     fill=self._hex_to_rgba(col, 195), width=int(1.6 * scala))
        r_hex = (8.8 + pulso * 0.25) * scala
        punti_hex = [
            (
                cx + math.cos(math.radians(self._angolo * 1.1 + i * 60)) * r_hex,
                cy + math.sin(math.radians(self._angolo * 1.1 + i * 60)) * r_hex,
            )
            for i in range(6)
        ]
        draw.polygon(punti_hex, outline=self._hex_to_rgba(col, 235), width=int(1.4 * scala))
        r_core = max(3.5, 4.8 + pulso * 0.3) * scala
        draw.ellipse([cx - r_core, cy - r_core, cx + r_core, cy + r_core], fill=self._hex_to_rgba(col, 255))
        r_hot = r_core * 0.52
        draw.ellipse([cx - r_hot, cy - r_hot, cx + r_hot, cy + r_hot], fill=(255, 255, 255, 245))
        img_liscia = img.resize((dim, dim), Image.Resampling.LANCZOS)
        self._logo_tk = ImageTk.PhotoImage(img_liscia)
        self.lbl_logo.config(image=self._logo_tk)
        self._disegna_robot(col)
        self.root.after(33, self._anima_logo)

    def _attiva_ascolto_manuale(self):
        if not STT_DISPONIBILE or self._in_ascolto_comando:
            return
        self._in_ascolto_comando = True
        threading.Thread(target=self._ascolta_singolo_comando, daemon=True).start()

    def _ascolta_singolo_comando(self):
        r = sr.Recognizer()
        try:
            self._imposta_stato("listening", "Ti ascolto...", "Parla pure...")
            audio = registra_frase(
                self._soglia_mic, timeout=5.0, max_durata=10.0, pausa_fine=0.75,
                stop_check=lambda: not self._attivo
            )
            if audio is None:
                self._imposta_stato("idle", "In attesa ('Nitro')", "Nessun comando rilevato.")
                return
            testo = r.recognize_google(audio, language="it-IT").strip()
            if testo:
                self._esegui_richiesta(testo)
            else:
                self._imposta_stato("idle", "In attesa ('Nitro')")
        except sr.UnknownValueError:
            self._imposta_stato("idle", "In attesa ('Nitro')", "Non ho capito, riprova.")
        except Exception as err:
            self._imposta_stato("error", "Errore microfono", f"Errore: {err}")
        finally:
            self._in_ascolto_comando = False

    def _loop_wake_word(self):
        r = sr.Recognizer()
        try:
            self._imposta_stato("idle", "Calibro microfono...")
            self._soglia_mic = calibra_soglia_mic(durata=0.8)
            print(f"[MIC] Soglia calibrata: {self._soglia_mic:.0f}")
            self._imposta_stato("idle", "In attesa ('Nitro')")
            while self._attivo:
                if voce_nitro.sta_parlando or self._in_ascolto_comando:
                    time.sleep(0.15)
                    continue
                audio = registra_frase(
                    self._soglia_mic, timeout=3.0, max_durata=6.0, pausa_fine=0.65,
                    stop_check=lambda: not self._attivo or voce_nitro.sta_parlando or self._in_ascolto_comando
                )
                if audio is None or voce_nitro.sta_parlando:
                    continue
                try:
                    testo = r.recognize_google(audio, language="it-IT").strip()
                    basso = testo.lower()
                except (sr.UnknownValueError, sr.RequestError):
                    continue
                match_wake = next((w for w in WAKE_WORDS if w in basso), None)
                if not match_wake:
                    continue
                pos = basso.find(match_wake)
                comando = testo[pos + len(match_wake):].strip(" ,.!?:;")
                if comando:
                    self._esegui_richiesta(comando)
                else:
                    self._in_ascolto_comando = True
                    self._imposta_stato("listening", "Ti ascolto...", "Dimmi pure.")
                    voce_nitro.parla("Sì?")
                    while voce_nitro.sta_parlando and self._attivo:
                        time.sleep(0.05)
                    try:
                        audio_cmd = registra_frase(
                            self._soglia_mic, timeout=5.0, max_durata=10.0, pausa_fine=0.75,
                            stop_check=lambda: not self._attivo
                        )
                        if audio_cmd is not None:
                            cmd_testo = r.recognize_google(audio_cmd, language="it-IT").strip()
                            if cmd_testo:
                                self._esegui_richiesta(cmd_testo)
                            else:
                                self._imposta_stato("idle", "In attesa ('Nitro')")
                        else:
                            self._imposta_stato("idle", "In attesa ('Nitro')", "Non ho sentito il comando.")
                    except Exception:
                        self._imposta_stato("idle", "In attesa ('Nitro')", "Non ho capito, riprova.")
                    finally:
                        self._in_ascolto_comando = False
        except Exception as err:
            self._imposta_stato("error", "Microfono non disponibile", f"Errore mic: {err}")

    def _invia_da_input(self, _event=None):
        richiesta = self.entry.get().strip()
        if not richiesta:
            return
        self.entry.delete(0, "end")
        if richiesta.lower() in ["esci", "exit", "quit"]:
            self.chiudi()
            return
        threading.Thread(target=self._esegui_richiesta, args=(richiesta,), daemon=True).start()

    def _esegui_richiesta(self, richiesta: str):
        self._salva_in_cronologia(richiesta)
        self._imposta_stato("thinking", "Elaborazione...", f"Tu: {richiesta}")
        try:
            contesto = auto.UIAutomationInitializerInThread() if (IS_WINDOWS and UIA_DISPONIBILE) else nullcontext()
            with contesto:
                esito = elabora_richiesta(richiesta)
            self._imposta_stato("speaking", "Rispondo...", esito)
            voce_nitro.parla(
                esito,
                on_start=lambda: self._imposta_stato("speaking", "Rispondo..."),
                on_end=lambda: self._imposta_stato("idle", "In attesa ('Nitro')")
            )
            if not TTS_DISPONIBILE:
                self._imposta_stato("idle", "In attesa ('Nitro')", esito)
        except Exception as err:
            self._imposta_stato("error", "Errore", f"Errore: {err}")

    def chiudi(self):
        global OVERLAY_BOUNDS
        self._attivo = False
        OVERLAY_BOUNDS = None
        schermo_cache.ferma()
        ocr_demone_win.chiudi()
        self.root.destroy()

    def avvia(self):
        self.root.mainloop()


if __name__ == "__main__":
    preriscalda_modello(MODELLO_TESTO, keep_alive="30m")
    app = NitroOverlay()
    try:
        app.avvia()
    finally:
        schermo_cache.ferma()
        ocr_demone_win.chiudi()
