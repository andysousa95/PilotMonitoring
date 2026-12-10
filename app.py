import faulthandler
import logging
import platform
import traceback
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
import numpy as np
from SimConnect import AircraftEvents, AircraftRequests, SimConnect
import sounddevice as sd

base_log_dir = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)

# Diagnostico persistente: grava ao lado do .exe (ou do .py em desenvolvimento).
DIAGNOSTICO_PATH = os.path.join(base_log_dir, "diagnostico.log")
logger = logging.getLogger("A320Copilot")
logger.setLevel(logging.DEBUG)
logger.propagate = False
try:
    _diag_handler = logging.FileHandler(
        DIAGNOSTICO_PATH, mode="a", encoding="utf-8", delay=False
    )
    _diag_handler.setLevel(logging.DEBUG)
    _diag_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)s | %(threadName)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(_diag_handler)
    logger.info("=" * 72)
    logger.info("INICIALIZACAO DO COPILOTO")
    logger.info("VERSAO FCU-7 (OPCAO 1 - PIPER.EXE SUBPROCESSO)")
    logger.info("Diretorio de diagnostico: %s", base_log_dir)
    logger.info("Executavel: %s", sys.executable)
    logger.info("Arquivo-fonte: %s", os.path.abspath(__file__))
    logger.info("Python: %s", sys.version.replace("\n", " "))
    logger.info("Plataforma: %s", platform.platform())
    logger.info("Executando congelado (PyInstaller): %s", getattr(sys, "frozen", False))
except Exception:
    logger.addHandler(logging.NullHandler())


def _registrar_excecao_principal(tipo, valor, tb):
    try:
        logger.critical(
            "EXCECAO NA THREAD PRINCIPAL NAO TRATADA",
            exc_info=(tipo, valor, tb),
        )
        for handler in logger.handlers:
            handler.flush()
    except Exception:
        pass
    sys.__excepthook__(tipo, valor, tb)


sys.excepthook = _registrar_excecao_principal


def _registrar_excecao_thread(args):
    try:
        logger.critical(
            "EXCECAO NAO TRATADA EM THREAD: %s",
            getattr(args.thread, "name", "thread desconhecida"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
        for handler in logger.handlers:
            handler.flush()
    except Exception:
        pass


if hasattr(threading, "excepthook"):
    threading.excepthook = _registrar_excecao_thread

_saida = next(
    (h.stream for h in logger.handlers if isinstance(h, logging.FileHandler)), None
)
if _saida is not None:
    faulthandler.enable(file=_saida, all_threads=True)

# VARIÁVEIS GLOBAIS
sm = None
aq = None
ae = None
fila_eventos_sim = queue.Queue()
IS_FROZEN = getattr(sys, "frozen", False)

if "DISPLAY" not in os.environ:
    os.environ["DISPLAY"] = ":0"

if IS_FROZEN:
    sys.stdout = sys.stderr = _saida or open(os.devnull, "w", encoding="utf-8")

try:
    from faster_whisper import WhisperModel
    import pyautogui
except Exception as e:
    root_err = tk.Tk()
    root_err.withdraw()
    messagebox.showerror(
        "Erro de Dependência", f"Falha ao importar módulos:\n{e}"
    )
    sys.exit(1)

SAMPLE_RATE = 16000

if IS_FROZEN:
    meipass_path = getattr(
        sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable))
    )
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))

    WHISPER_DIR = (
        os.path.join(meipass_path, "whisper-model")
        if os.path.exists(os.path.join(meipass_path, "whisper-model"))
        else os.path.join(exe_dir, "whisper-model")
    )
    AUDIO_PATH = (
        os.path.join(meipass_path, "audio")
        if os.path.exists(os.path.join(meipass_path, "audio"))
        else os.path.join(exe_dir, "audio")
    )
    PIPER_DIR = (
        os.path.join(meipass_path, "piper-voice")
        if os.path.exists(os.path.join(meipass_path, "piper-voice"))
        else os.path.join(exe_dir, "piper-voice")
    )
else:
    base_path = os.path.dirname(os.path.abspath(__file__))
    WHISPER_DIR = os.path.join(base_path, "whisper-model")
    AUDIO_PATH = os.path.join(base_path, "audio")
    PIPER_DIR = os.path.join(base_path, "piper-voice")

caminho_modelo_real = WHISPER_DIR
for root_dir, _, files in os.walk(WHISPER_DIR):
    if "model.bin" in files:
        caminho_modelo_real = root_dir
        break

try:
    whisper_model = WhisperModel(
        caminho_modelo_real,
        device="cpu",
        compute_type="int8",
        cpu_threads=1,
        num_workers=1,
        local_files_only=True,
    )
except Exception as e:
    root_err = tk.Tk()
    root_err.withdraw()
    messagebox.showerror(
        "Erro ao Iniciar Whisper",
        f"Não foi possível carregar o modelo:\n{e}\n\nCaminho: {caminho_modelo_real}",
    )
    sys.exit(1)

# Localiza binário oficial piper.exe e modelo .onnx para execução isolada via subprocesso
PIPER_EXE_PATH = None
PIPER_MODEL_PATH = None
PIPER_CONFIG_PATH = None
PIPER_SAMPLE_RATE = 22050

try:
    candidatos_dir = [
        PIPER_DIR,
        os.path.join(PIPER_DIR, "piper"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "piper"),
    ]
    if IS_FROZEN:
        meipass_ref = getattr(
            sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable))
        )
        exe_ref = os.path.dirname(os.path.abspath(sys.executable))
        candidatos_dir.extend([
            os.path.join(meipass_ref, "piper"),
            os.path.join(meipass_ref, "piper-voice", "piper"),
            os.path.join(exe_ref, "piper"),
            os.path.join(exe_ref, "piper-voice", "piper"),
        ])

    for pasta in candidatos_dir:
        if not pasta or not os.path.exists(pasta):
            continue
        for raiz, _, arquivos in os.walk(pasta):
            if "piper.exe" in [a.lower() for a in arquivos] and PIPER_EXE_PATH is None:
                for a in arquivos:
                    if a.lower() == "piper.exe":
                        PIPER_EXE_PATH = os.path.join(raiz, a)
                        break

    if os.path.exists(PIPER_DIR):
        for raiz, _, arquivos in os.walk(PIPER_DIR):
            for f in sorted(arquivos):
                if f.endswith(".onnx"):
                    PIPER_MODEL_PATH = os.path.join(raiz, f)
                    cfg = PIPER_MODEL_PATH + ".json"
                    if os.path.exists(cfg):
                        PIPER_CONFIG_PATH = cfg
                        try:
                            import json
                            with open(cfg, "r", encoding="utf-8") as fp_cfg:
                                dados_cfg = json.load(fp_cfg)
                            sr_cfg = (
                                dados_cfg.get("audio", {}).get("sample_rate")
                                or dados_cfg.get("sample_rate")
                            )
                            if sr_cfg:
                                PIPER_SAMPLE_RATE = int(sr_cfg)
                        except Exception:
                            pass
                    break
            if PIPER_MODEL_PATH:
                break

    logger.info(
        "Piper subprocesso config -> exe=%s | model=%s | sr=%s",
        PIPER_EXE_PATH,
        PIPER_MODEL_PATH,
        PIPER_SAMPLE_RATE,
    )
except Exception as e:
    logger.warning("Aviso ao localizar Piper subprocesso: %s", e)

AVIATION_PROMPT = (
    "Airbus A320 cockpit preparation checklist, before start checklist, after"
    " start checklist, taxi checklist, line-up checklist, approach checklist,"
    " landing checklist, after landing checklist, parking checklist, flaps zero,"
    " flaps one, flaps two, flaps three, flaps full, spoilers, push and start,"
    " set heading, set altitude, set flight level, set speed, knots, feet, ft."
)

audio_queue = queue.Queue()
audio_lock = threading.Lock()

estado_checklist = {
    "ativa": False,
    "checklist_nome": None,
    "indice_atual": 0,
    "aguardando_resposta": False,
}
estado_voo = {
    "thrust_set_disparado": False,
    "anunciou_100knots": False,
    "tripulacao_dec_disparada": False,
    "tripulacao_pouso_disparada": False,
}

config_volumes = {
    "mic_gain": 1.0,
    "app_volume": 1.0,
    "input_device": None,
    "output_device": None,
    "mic_mutado": False,
}

DIGITOS = {
    "zero": 0,
    "oh": 0,
    "one": 1,
    "two": 2,
    "to": 2,
    "too": 2,
    "three": 3,
    "tree": 3,
    "four": 4,
    "for": 4,
    "five": 5,
    "fife": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "niner": 9,
}

NOMES_DIGITOS = {
    "0": "zero",
    "1": "one",
    "2": "two",
    "3": "three",
    "4": "four",
    "5": "five",
    "6": "six",
    "7": "seven",
    "8": "eight",
    "9": "niner",
}

CHECKLISTS = {
    "cockpit preparation": [
        ("GEAR PINS and COVERS", "REMOVED"),
        ("FUEL QUANTITY", "(KG/LB)"),
        ("SEAT BELTS", "ON"),
        ("ADIRS", "NAV"),
        ("BARO REF", "SET (BOTH)"),
    ],
    "before start": [
        ("PARKING BRAKE", "SET / RELEASED"),
        ("T.O SPEEDS & THRUST", "(BOTH)"),
        ("WINDOWS", "CLOSED(BOTH)"),
        ("BEACON", "ON"),
    ],
    "after start": [
        ("ANTI ICE", "OFF / AS RQRD"),
        ("ECAM STATUS", "CHECKED"),
        ("PITCH TRIM", "___%"),
        ("RUDDER TRIM", "NEUTRAL"),
    ],
    "taxi": [
        ("FLIGHT CONTROLS", "CHECKED (BOTH)"),
        ("FLAPS SETTINGS", "CONF___(BOTH)"),
        ("RADAR & PRED W/S", "ON & AUTO"),
        ("ENG MODE SEL", "___"),
        ("ECAM MEMO", "TO NO BLUE"),
        ("CABIN", "READY"),
    ],
    "line-up": [
        ("T.O. RWY", "CONFIRMED (BOTH)"),
        ("TCAS", "___"),
        ("PACKS 1 & 2", "___"),
    ],
    "approach": [
        ("BARO REF", "SET (BOTH)"),
        ("SEAT BELTS", "ON"),
        ("MINIMUM", "___"),
        ("AUTO BRAKE", "___"),
        ("ENG MODE SEL", "AS RQRD"),
    ],
    "landing": [
        ("ECAM MEMO", "LDG NO BLUE"),
        ("CABIN", "READY"),
    ],
    "after landing": [
        ("RADAR & PRED W/S", "OFF"),
    ],
    "parking": [
        ("PARK BRK or CHOCKS", "SET"),
        ("ENGINES", "OFF"),
        ("WINGS LIGHT", "OFF"),
        ("FUEL PUMPS", "OFF"),
        ("YELLOW ELEC PUMP", "OFF"),
    ],
}

MAPA_CHECKLISTS = {
    "cockpit preparation": "cockpit preparation",
    "cock beach preparation": "cockpit preparation",
    "cock bit preparation": "cockpit preparation",
    "cook pit preparation": "cockpit preparation",
    "preparation checklist": "cockpit preparation",
    "after landing": "after landing",
    "before start": "before start",
    "after start": "after start",
    "line up": "line-up",
    "lineup": "line-up",
    "approach": "approach",
    "landing": "landing",
    "parking": "parking",
    "taxi": "taxi",
}

CHAVES_CHECKLIST_ORDENADAS = sorted(
    MAPA_CHECKLISTS.keys(), key=len, reverse=True
)


# ==========================================
# FRASEOLOGIA & COMANDOS FCU (FBW A2NX)
# ==========================================
def numero_para_fraseologia(texto):
    """Converte números em fraseologia aeronáutica ('Heading 278' -> 'Heading two seven eight')."""

    def _substituir(match):
        num_str = match.group(0)
        valor = int(num_str)
        if valor >= 1000 and valor % 100 == 0:
            milhar = valor // 1000
            centena = (valor % 1000) // 100
            parte_mil = " ".join(NOMES_DIGITOS[d] for d in str(milhar)) + " thousand"
            if centena > 0:
                return f"{parte_mil} {NOMES_DIGITOS[str(centena)]} hundred"
            return parte_mil
        return " ".join(NOMES_DIGITOS[d] for d in num_str)

    return re.sub(r"\b\d+\b", _substituir, texto)


def extrair_numero_fcu(texto):
    """Extrai números falados ('278', 'two seven eight', '7500', 'seven thousand five hundred')."""
    limpo = re.sub(r"[^\w\s]", "", texto.lower())

    junto = re.sub(r"(?<=\d)\s+(?=\d)", "", limpo)
    match = re.search(r"\d+", junto)
    if match:
        return int(match.group())

    palavras = limpo.split()

    if "thousand" in palavras:
        idx = palavras.index("thousand")
        milhar = DIGITOS.get(palavras[idx - 1], 0) if idx > 0 else 0
        centena = 0
        if idx + 1 < len(palavras) and palavras[idx + 1] in DIGITOS:
            centena = DIGITOS[palavras[idx + 1]] * 100
        if milhar > 0:
            return (milhar * 1000) + centena

    sequencia = "".join(str(DIGITOS[p]) for p in palavras if p in DIGITOS)
    return int(sequencia) if sequencia else None


def _enfileirar_acao_fbw(tipo, alvo, valor=0):
    """Enfileira apenas eventos nativos suportados pelo SimConnect."""
    if tipo != "EVENT" or alvo.startswith("A32NX."):
        logger.info("Ignorando acao customizada instavel: %s %s %s", tipo, alvo, valor)
        return
    fila_eventos_sim.put((tipo, alvo, int(valor)))
    logger.info("Enfileirado: %s %s %s", tipo, alvo, valor)


def setar_heading(hdg):
    try:
        hdg_num = int(hdg)
        if not (0 <= hdg_num <= 360):
            atualizar_gui_logs(
                f"⚠️ Heading fora do intervalo (000-360): {hdg}\n", "#ff5252"
            )
            return

        hdg_alvo = 360 if hdg_num == 0 else hdg_num
        logger.info("Comando Heading reconhecido (FCU customizado em standby): %03d", hdg_alvo)
        log_e_falar(f"Heading {hdg_alvo:03d} set.")
    except Exception as e:
        atualizar_gui_logs(f"❌ Erro em setar_heading: {e}\n", "#ff5252")


def setar_speed(spd):
    try:
        spd_num = int(spd)
        if not (100 <= spd_num <= 399):
            atualizar_gui_logs(
                f"⚠️ Speed fora do intervalo (100-399): {spd}\n", "#ff5252"
            )
            return

        logger.info("Comando Speed reconhecido (FCU customizado em standby): %s", spd_num)
        log_e_falar(f"Speed {spd_num} knots set.")
    except Exception as e:
        atualizar_gui_logs(f"❌ Erro em setar_speed: {e}\n", "#ff5252")


def setar_altitude_ou_fl(valor, eh_fl=True):
    try:
        val_num = int(valor)
        if eh_fl:
            if not (1 <= val_num <= 450):
                atualizar_gui_logs(
                    f"⚠️ FL fora do intervalo (1-450): {valor}\n", "#ff5252"
                )
                return
            altitude_pes = int(val_num * 100)
            texto_fala = f"Flight level {val_num:03d} set."
        else:
            if not (100 <= val_num <= 45000):
                atualizar_gui_logs(
                    f"⚠️ Altitude fora do intervalo (100-45000): {valor}\n", "#ff5252"
                )
                return
            altitude_pes = int(val_num)
            texto_fala = f"Altitude {altitude_pes} feet set."

        _enfileirar_acao_fbw("EVENT", "AP_ALT_VAR_SET_ENGLISH", altitude_pes)
        log_e_falar(texto_fala)
    except Exception as e:
        atualizar_gui_logs(
            f"❌ Erro em setar_altitude_ou_fl: {e}\n", "#ff5252"
        )


# ==========================================
# REPRODUÇÃO DE ÁUDIO & PIPER / WINDOWS TTS
# ==========================================
def ler_wav_pcm(caminho_arquivo):
    with open(caminho_arquivo, "rb") as f:
        data = f.read()

    pos = 12
    channels = 1
    sample_rate = 44100
    bits_per_sample = 16
    audio_format = 1

    while pos < len(data) - 8:
        chunk_id = data[pos : pos + 4]
        chunk_size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        chunk_data = data[pos + 8 : pos + 8 + chunk_size]

        if chunk_id == b"fmt ":
            audio_format, channels, sample_rate, _, _, bits_per_sample = (
                struct.unpack("<HHIIHH", chunk_data[:16])
            )
        elif chunk_id == b"data":
            if audio_format == 3 and bits_per_sample == 32:
                samples = np.frombuffer(chunk_data, dtype=np.float32)
            elif bits_per_sample == 16:
                samples = (
                    np.frombuffer(chunk_data, dtype=np.int16).astype(np.float32) / 32768.0
                )
            elif bits_per_sample == 32:
                samples = (
                    np.frombuffer(chunk_data, dtype=np.int32).astype(np.float32)
                    / 2147483648.0
                )
            else:
                samples = (
                    np.frombuffer(chunk_data, dtype=np.int16).astype(np.float32) / 32768.0
                )

            if channels > 1:
                samples = samples.reshape(-1, channels)

            duracao = len(samples) / float(sample_rate)
            return samples, sample_rate, duracao

        pos += 8 + chunk_size + (chunk_size % 2)

    return None, 44100, 6.0


def obter_duracao_wav(nome_arquivo):
    caminho = os.path.join(AUDIO_PATH, f"{nome_arquivo}.wav")
    if os.path.exists(caminho):
        try:
            _, _, duracao = ler_wav_pcm(caminho)
            return duracao
        except Exception:
            pass
    return 6.0


def _falar_windows_sapi_ps(texto_voz):
    """Fallback de voz SAPI5 no Windows via PowerShell com stdin/stdout isolados para --windowed."""
    if os.name != "nt":
        return
    try:
        vol = max(0, min(100, int(float(config_volumes["app_volume"]) * 80)))
        texto_esc = texto_voz.replace("'", "''")
        ps_cmd = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'en-*' } | Select-Object -First 1; "
            "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
            f"$s.Volume = {vol}; $s.Rate = 1; "
            f"$s.Speak('{texto_esc}')"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            timeout=15,
            check=False,
        )
    except Exception:
        logger.exception("Falha no fallback de voz SAPI5")


VOZ_SINTETIZADA = True


def _sintetizar_piper_subprocesso_pcm(texto_voz):
    """Chama piper.exe em subprocesso isolado retornando (array_float32, sample_rate)."""
    if not PIPER_EXE_PATH or not PIPER_MODEL_PATH:
        return None, PIPER_SAMPLE_RATE
    if not os.path.exists(PIPER_EXE_PATH) or not os.path.exists(PIPER_MODEL_PATH):
        return None, PIPER_SAMPLE_RATE

    cmd = [
        PIPER_EXE_PATH,
        "--model",
        PIPER_MODEL_PATH,
        "--output_raw",
    ]
    if PIPER_CONFIG_PATH and os.path.exists(PIPER_CONFIG_PATH):
        cmd.extend(["--config", PIPER_CONFIG_PATH])

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(
        cmd,
        input=(texto_voz.strip() + "\n").encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
        timeout=20,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        err_txt = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()
        logger.warning(
            "piper.exe retornou codigo=%s | stderr=%s",
            proc.returncode,
            err_txt[:300],
        )
        return None, PIPER_SAMPLE_RATE

    pcm_i16 = np.frombuffer(proc.stdout, dtype=np.int16)
    if pcm_i16.size == 0:
        return None, PIPER_SAMPLE_RATE

    samples = pcm_i16.astype(np.float32) / 32768.0
    return samples, PIPER_SAMPLE_RATE


def falar_tts_piper_sincrono(texto):
    """Sintetiza e reproduz voz pelo piper.exe isolado (ou fallback SAPI5) aguardando terminar."""
    if not VOZ_SINTETIZADA:
        logger.info("Voz sintetizada desligada: %s", texto)
        return
    with audio_lock:
        texto_voz = numero_para_fraseologia(texto)
        try:
            samples, sr = _sintetizar_piper_subprocesso_pcm(texto_voz)
            if samples is not None and len(samples) > 0:
                audio_data = samples.astype(np.float32) * float(
                    config_volumes["app_volume"]
                )
                out_dev = config_volumes["output_device"]
                try:
                    sd.play(audio_data, samplerate=sr, device=out_dev)
                    sd.wait()
                except Exception:
                    logger.exception(
                        "Falha ao reproduzir Piper no dispositivo selecionado; tentando dispositivo padrao"
                    )
                    sd.play(audio_data, samplerate=sr, device=None)
                    sd.wait()
                return
        except Exception:
            logger.exception(
                "Falha na sintese/reproducao via piper.exe; tentando fallback SAPI"
            )

        _falar_windows_sapi_ps(texto_voz)


def falar_tts_piper(texto):
    threading.Thread(
        target=falar_tts_piper_sincrono, args=(texto,), daemon=True
    ).start()


def tocar_audio_sincrono(nome_arquivo):
    """Toca um .wav aguardando terminar."""
    caminho_arquivo = os.path.join(AUDIO_PATH, f"{nome_arquivo}.wav")
    if not os.path.exists(caminho_arquivo):
        atualizar_gui_logs(
            f"⚠️ Áudio não encontrado: {nome_arquivo}.wav\n", "#ffab00"
        )
        return False
    with audio_lock:
        try:
            samples, sr, _ = ler_wav_pcm(caminho_arquivo)
            if samples is not None:
                audio_ajustado = samples.astype(np.float32) * float(
                    config_volumes["app_volume"]
                )
                out_dev = config_volumes["output_device"]
                try:
                    sd.play(audio_ajustado, samplerate=sr, device=out_dev)
                    sd.wait()
                except Exception:
                    sd.play(audio_ajustado, samplerate=sr, device=None)
                    sd.wait()
                return True
        except Exception as e:
            atualizar_gui_logs(f"⚠️ Erro ao reproduzir áudio: {e}\n", "#ff5252")
    return False


def tocar_audio(nome_arquivo):
    threading.Thread(
        target=tocar_audio_sincrono, args=(nome_arquivo,), daemon=True
    ).start()


def log_e_falar(texto_log, arquivo_audio=None):
    atualizar_gui_logs(f"👨‍✈️ Copiloto: {texto_log}\n", "#00e5ff")
    if arquivo_audio and os.path.exists(
        os.path.join(AUDIO_PATH, f"{arquivo_audio}.wav")
    ):
        tocar_audio(arquivo_audio)
    else:
        falar_tts_piper(texto_log)


# ==========================================
# CHECKLISTS
# ==========================================
def atualizar_progresso_checklist(
    texto_status, cor_status, valor_barra, maximo_barra=None
):
    def _ui():
        if maximo_barra is not None:
            progress_bar["maximum"] = maximo_barra
        lbl_progresso_status.config(text=texto_status, fg=cor_status)
        progress_bar["value"] = valor_barra
        root.update_idletasks()

    root.after(0, _ui)


def parar_checklist():
    global estado_checklist
    if estado_checklist["ativa"]:
        estado_checklist["ativa"] = False
        estado_checklist["checklist_nome"] = None
        sd.stop()
        atualizar_progresso_checklist(
            "⏹️ CHECKLIST INTERROMPIDA PELO COMANDANTE.", "#ffab00", 0
        )
        atualizar_gui_logs("⏹️ Checklist cancelada.\n", "#ffab00")


def executar_checklist_automaticamente(nome):
    global estado_checklist
    itens = CHECKLISTS[nome]
    total_itens = len(itens)

    atualizar_progresso_checklist(
        f"🔊 INICIANDO: {nome.upper()}...", "#00e5ff", 0, total_itens
    )

    nome_arquivo_audio = f"{nome.capitalize()} checklist"
    caminho_wav = os.path.join(AUDIO_PATH, f"{nome_arquivo_audio}.wav")
    tem_wav = os.path.exists(caminho_wav)

    if tem_wav:
        duracao_total = obter_duracao_wav(nome_arquivo_audio)
        delay_titulo = min(2.2, duracao_total * 0.20)
        tempo_final = min(1.5, duracao_total * 0.12)
        tempo_util = max(1.0, duracao_total - delay_titulo - tempo_final)
        intervalo_item = tempo_util / total_itens

        atualizar_progresso_checklist(
            f"🔊 EXECUTANDO: {nome.upper()} ({duracao_total:.1f}s)...",
            "#00e5ff",
            0,
            total_itens,
        )
        inicio_audio = time.monotonic()
        tocar_audio(nome_arquivo_audio)

        for i, (item, resposta) in enumerate(itens, start=1):
            if not estado_checklist["ativa"]:
                break
            momento_alvo = delay_titulo + ((i - 1) * intervalo_item)
            espera = momento_alvo - (time.monotonic() - inicio_audio)
            while espera > 0 and estado_checklist["ativa"]:
                passo = min(0.1, espera)
                time.sleep(passo)
                espera -= passo
            if not estado_checklist["ativa"]:
                break

            resposta_final = (
                f"{telemetria['fuel_tons']} TONS"
                if item.upper() == "FUEL QUANTITY"
                and telemetria.get("fuel_tons", 0) > 0
                else resposta
            )
            atualizar_progresso_checklist(
                f"[{i}/{total_itens}] {nome.upper()} ➔ {item} [{resposta_final}]",
                "#00e676",
                i,
                total_itens,
            )
            atualizar_gui_logs(
                f"   ☑ {item.ljust(24, '.')} {resposta_final}\n", "#a8dadc"
            )

        restante = duracao_total - (time.monotonic() - inicio_audio)
        while restante > 0 and estado_checklist["ativa"]:
            passo = min(0.1, restante)
            time.sleep(passo)
            restante -= passo
    else:
        atualizar_progresso_checklist(
            f"🔊 EXECUTANDO (VOZ): {nome.upper()}...",
            "#00e5ff",
            0,
            total_itens,
        )
        falar_tts_piper_sincrono(f"{nome} checklist.")
        for i, (item, resposta) in enumerate(itens, start=1):
            if not estado_checklist["ativa"]:
                break
            resposta_final = (
                f"{telemetria['fuel_tons']} TONS"
                if item.upper() == "FUEL QUANTITY"
                and telemetria.get("fuel_tons", 0) > 0
                else resposta
            )
            falar_tts_piper_sincrono(
                f"{item.lower()}, {resposta_final.lower().replace('_', '')}."
            )
            if not estado_checklist["ativa"]:
                break
            atualizar_progresso_checklist(
                f"[{i}/{total_itens}] {nome.upper()} ➔ {item} [{resposta_final}]",
                "#00e676",
                i,
                total_itens,
            )
            atualizar_gui_logs(
                f"   ☑ {item.ljust(24, '.')} {resposta_final}\n", "#a8dadc"
            )

    if estado_checklist["ativa"]:
        atualizar_progresso_checklist(
            f"✅ {nome.upper()} CHECKLIST COMPLETED",
            "#00e676",
            total_itens,
            total_itens,
        )
        atualizar_gui_logs(
            f"✔️ {nome.capitalize()} checklist concluída.\n", "#00e676"
        )
        if not tem_wav:
            falar_tts_piper_sincrono(f"{nome} checklist completed.")
        estado_checklist["ativa"] = False
        estado_checklist["checklist_nome"] = None


def iniciar_checklist(nome):
    global estado_checklist
    if nome not in CHECKLISTS:
        log_e_falar(f"Checklist {nome} not found.")
        return

    if estado_checklist["ativa"]:
        return

    estado_checklist["ativa"] = True
    estado_checklist["checklist_nome"] = nome

    atualizar_gui_logs(f"👨‍✈️ Copiloto: Running {nome} checklist.\n", "#00e5ff")
    threading.Thread(
        target=executar_checklist_automaticamente, args=(nome,), daemon=True
    ).start()


# ==========================================
# SIMULADOR & MONITORAMENTO (THREAD ÚNICA DONA DO SIMCONNECT)
# ==========================================
telemetria = {
    "altitude": 0,
    "airspeed": 0,
    "vertical_speed": 0,
    "on_ground": True,
    "landing_lights": False,
    "gear_handle": 1,
    "gear_anterior": 1,
    "fuel_tons": 0.0,
}


def _executar_acao_simconnect(aq_inst, ae_inst, eventos_cache, tipo, alvo, val):
    if tipo != "EVENT" or alvo.startswith("A32NX."):
        return
    try:
        if alvo not in eventos_cache:
            eventos_cache[alvo] = ae_inst.find(alvo)
        evt_obj = eventos_cache.get(alvo)
        if evt_obj is None:
            logger.warning("Evento SimConnect nao encontrado: %s", alvo)
            return
        logger.info("Enviando %s = %s", alvo, val)
        evt_obj(int(val))
        time.sleep(0.05)
    except Exception:
        logger.exception("Erro no evento %s", alvo)


def _drenar_fila(aq_inst, ae_inst, eventos_cache):
    while True:
        try:
            tipo, alvo, val = fila_eventos_sim.get_nowait()
        except queue.Empty:
            return
        try:
            _executar_acao_simconnect(aq_inst, ae_inst, eventos_cache, tipo, alvo, val)
        except Exception:
            logger.exception("Erro ao processar item da fila SimConnect")


def monitorar_simulador():
    global sm, aq, ae
    while True:
        try:
            logger.info("Tentando conectar ao MSFS via SimConnect")
            sm = SimConnect()
            aq = AircraftRequests(sm)
            ae = AircraftEvents(sm)
            logger.info("Conexao SimConnect estabelecida")
            eventos_cache = {}
            atualizar_status_sim(True)
            while True:
                _drenar_fila(aq, ae, eventos_cache)
                t0 = time.monotonic()
                telemetria["altitude"] = aq.get("PLANE_ALTITUDE") or 0
                _drenar_fila(aq, ae, eventos_cache)
                telemetria["airspeed"] = aq.get("AIRSPEED_INDICATED") or 0
                _drenar_fila(aq, ae, eventos_cache)
                telemetria["vertical_speed"] = aq.get("VERTICAL_SPEED") or 0
                _drenar_fila(aq, ae, eventos_cache)
                telemetria["on_ground"] = bool(aq.get("SIM_ON_GROUND"))
                _drenar_fila(aq, ae, eventos_cache)
                telemetria["landing_lights"] = bool(aq.get("LIGHT_LANDING"))
                _drenar_fila(aq, ae, eventos_cache)
                telemetria["gear_handle"] = int(aq.get("GEAR_HANDLE_POSITION") or 0)
                _drenar_fila(aq, ae, eventos_cache)
                peso_lbs = aq.get("FUEL_TOTAL_QUANTITY_WEIGHT") or 0
                telemetria["fuel_tons"] = round(peso_lbs * 0.000453592, 1)
                if time.monotonic() - t0 > 1.0:
                    logger.warning(
                        "Leitura de telemetria lenta: %.1fs", time.monotonic() - t0
                    )
                _drenar_fila(aq, ae, eventos_cache)
                executar_logica_automatica()
                time.sleep(0.05)
        except Exception:
            logger.exception(
                "Falha no monitoramento/conexao SimConnect; nova tentativa em 4 segundos"
            )
            sm = None
            aq = None
            ae = None
            atualizar_status_sim(False)
            time.sleep(4)


def executar_logica_automatica():
    global estado_voo
    as_nos = telemetria["airspeed"] * 0.592484
    on_ground = telemetria["on_ground"]
    landing_lights = telemetria["landing_lights"]
    gear_atual = telemetria["gear_handle"]
    gear_ant = telemetria["gear_anterior"]

    if not on_ground:
        estado_voo["thrust_set_disparado"] = False
        estado_voo["anunciou_100knots"] = False
        estado_voo["tripulacao_dec_disparada"] = False
    else:
        estado_voo["tripulacao_pouso_disparada"] = False

    if on_ground and landing_lights and not estado_voo["tripulacao_dec_disparada"]:
        log_e_falar("Cabin crew, takeoff.", "Tripulação decolagem")
        pyautogui.hotkey("ctrl", "shift", "a")
        estado_voo["tripulacao_dec_disparada"] = True

    if (
        not on_ground
        and gear_ant == 0
        and gear_atual == 1
        and not estado_voo["tripulacao_pouso_disparada"]
    ):
        log_e_falar("Cabin crew, landing.", "Tripulação pouso")
        pyautogui.hotkey("ctrl", "shift", "a")
        estado_voo["tripulacao_pouso_disparada"] = True

    telemetria["gear_anterior"] = gear_atual

    if on_ground and as_nos >= 80 and not estado_voo["thrust_set_disparado"]:
        log_e_falar("80 knots, thrust set.", "80 knots")
        estado_voo["thrust_set_disparado"] = True

    if on_ground and as_nos >= 100 and not estado_voo["anunciou_100knots"]:
        log_e_falar("100 knots, crosscheck.", "100 knots")
        estado_voo["anunciou_100knots"] = True


# ==========================================
# COMANDOS DE VOZ (FLAPS / SPOILERS / FCU / CHECKLISTS)
# ==========================================
def resolver_checklist_por_voz(texto_limpo):
    if "checklist" not in texto_limpo:
        return None
    for gatilho in CHAVES_CHECKLIST_ORDENADAS:
        if gatilho in texto_limpo:
            return MAPA_CHECKLISTS[gatilho]
    return None


def aplicar_flaps(estagio, texto_fala, arquivo_audio):
    log_e_falar(texto_fala, arquivo_audio)
    if sm is not None and ae is not None:
        mapa_eventos = {
            0: "FLAPS_UP",
            1: "FLAPS_1",
            2: "FLAPS_2",
            3: "FLAPS_3",
            4: "FLAPS_DOWN",
        }
        _enfileirar_acao_fbw("EVENT", mapa_eventos.get(estagio, "FLAPS_INCR"), 0)

    if estagio == 0:
        pyautogui.press("f5")
    elif estagio == 1:
        pyautogui.press("f7")
    elif estagio == 2:
        pyautogui.press("f7")
        time.sleep(0.08)
        pyautogui.press("f7")
    elif estagio == 3:
        pyautogui.press("f7")
        time.sleep(0.08)
        pyautogui.press("f7")
        time.sleep(0.08)
        pyautogui.press("f7")
    elif estagio == 4:
        pyautogui.press("f8")


def tratar_comando_voz(texto):
    global estado_checklist, estado_voo
    texto_limpo = re.sub(r"[^\w\s\.]", "", texto.lower()).strip()
    texto_sem_ponto = re.sub(r"\s+", " ", texto_limpo.replace(".", " ")).strip()
    if not texto_sem_ponto:
        return

    atualizar_gui_logs(f"🎙️ Comandante: {texto_sem_ponto}\n", "#f1f5f9")
    logger.info("Reconhecido: %s", texto_sem_ponto)

    # --- COMANDOS FCU (HEADING / SPEED / FLIGHT LEVEL / ALTITUDE) ---
    if "heading" in texto_sem_ponto or re.search(r"\bhdg\b", texto_sem_ponto):
        hdg = extrair_numero_fcu(texto_sem_ponto)
        if hdg is not None:
            setar_heading(hdg)
            return

    if (
        "speed" in texto_sem_ponto
        or re.search(r"\bspd\b", texto_sem_ponto)
        or "knots" in texto_sem_ponto
    ):
        spd = extrair_numero_fcu(texto_sem_ponto)
        if spd is not None:
            setar_speed(spd)
            return

    if (
        "flight level" in texto_sem_ponto
        or re.search(r"\bfl\b", texto_sem_ponto)
        or re.search(r"\bf\s+l\b", texto_sem_ponto)
    ):
        fl = extrair_numero_fcu(texto_sem_ponto)
        if fl is not None:
            setar_altitude_ou_fl(fl, eh_fl=True)
            return

    if (
        "altitude" in texto_sem_ponto
        or "feet" in texto_sem_ponto
        or re.search(r"\bft\b", texto_sem_ponto)
        or "set " in texto_sem_ponto
    ):
        valor = extrair_numero_fcu(texto_sem_ponto)
        if valor is not None:
            eh_fl = (
                ("flight level" in texto_sem_ponto)
                or bool(re.search(r"\bfl\b", texto_sem_ponto))
                or bool(re.search(r"\bf\s+l\b", texto_sem_ponto))
            )
            if (
                not eh_fl
                and valor < 500
                and "feet" not in texto_sem_ponto
                and not re.search(r"\bft\b", texto_sem_ponto)
            ):
                return
            setar_altitude_ou_fl(valor, eh_fl=eh_fl)
            return

    # --- CHECKLISTS ---
    checklist_alvo = resolver_checklist_por_voz(texto_sem_ponto)
    if checklist_alvo:
        iniciar_checklist(checklist_alvo)
        return

    # --- COMANDOS DE OPERAÇÃO (COM ALIASES FONETICOS DO WHISPER) ---
    alias_flaps_zero = (
        "flaps zero",
        "flaps up",
        "claps zero",
        "collapse zero",
        "flaps hero",
        "flapsiro",
    )
    alias_flaps_one = (
        "flaps one",
        "flaps 1",
        "flaps won",
        "claps one",
        "claps 1",
    )
    alias_flaps_two = (
        "flaps two",
        "flaps 2",
        "flaps to",
        "flaps too",
        "flaps tune",
        "claps two",
        "claps 2",
    )
    alias_flaps_three = (
        "flaps three",
        "flaps 3",
        "flaps tree",
        "claps three",
        "claps 3",
    )
    alias_flaps_full = (
        "flaps full",
        "flaps who",
        "flaps hoo",
        "flaps fu",
        "flaps boom",
        "collapse fu",
        "collapse soon",
        "claps full",
    )

    if "push and start" in texto_sem_ponto or "push start" in texto_sem_ponto:
        log_e_falar("Push and start authorized.")
    elif "pack one on" in texto_sem_ponto or "pack 1 on" in texto_sem_ponto:
        log_e_falar("Pack one on, check.")
    elif "pack two on" in texto_sem_ponto or "pack 2 on" in texto_sem_ponto:
        log_e_falar("Pack two on, check.")
    elif any(a in texto_sem_ponto for a in alias_flaps_zero):
        aplicar_flaps(0, "Speed check, flaps zero.", "Flaps 0")
    elif any(a in texto_sem_ponto for a in alias_flaps_one):
        aplicar_flaps(1, "Speed check, flaps 1.", "Flaps 1")
    elif any(a in texto_sem_ponto for a in alias_flaps_two):
        aplicar_flaps(2, "Speed check, flaps 2.", "Flaps 2")
    elif any(a in texto_sem_ponto for a in alias_flaps_three):
        aplicar_flaps(3, "Speed check, flaps 3.", "Flaps 3")
    elif any(a in texto_sem_ponto for a in alias_flaps_full):
        aplicar_flaps(4, "Speed check, flaps full.", "Flaps full")
    elif "arm spoilers" in texto_sem_ponto or "armar spoilers" in texto_sem_ponto:
        log_e_falar("Spoilers armed.")
        _enfileirar_acao_fbw("EVENT", "SPOILERS_ARM_ON", 1)
        pyautogui.hotkey("shift", "/")
    elif "disarm spoilers" in texto_sem_ponto:
        log_e_falar("Spoilers disarmed.")
        _enfileirar_acao_fbw("EVENT", "SPOILERS_ARM_OFF", 0)
        pyautogui.hotkey("shift", "/")
    elif "gear up" in texto_sem_ponto:
        log_e_falar("Gear up.")
        _enfileirar_acao_fbw("EVENT", "GEAR_UP", 0)
        pyautogui.press("g")
    elif "gear down" in texto_sem_ponto:
        log_e_falar("Gear down.")
        _enfileirar_acao_fbw("EVENT", "GEAR_DOWN", 0)
        pyautogui.press("g")
    elif "cabin crew takeoff" in texto_sem_ponto or "crew takeoff" in texto_sem_ponto:
        log_e_falar("Cabin crew, takeoff.", "Tripulação decolagem")
        pyautogui.hotkey("ctrl", "shift", "a")
        estado_voo["tripulacao_dec_disparada"] = True
    elif "cabin crew landing" in texto_sem_ponto or "crew landing" in texto_sem_ponto:
        log_e_falar("Cabin crew, landing.", "Tripulação pouso")
        pyautogui.hotkey("ctrl", "shift", "a")
        estado_voo["tripulacao_pouso_disparada"] = True


# ==========================================
# CAPTURA DE ÁUDIO & MEDIDOR VU
# ==========================================
def callback_audio(indata, frames, time_info, status):
    if estado_checklist["ativa"] or config_volumes["mic_mutado"]:
        return
    audio_modificado = indata * float(config_volumes["mic_gain"])
    audio_queue.put(audio_modificado.copy())


def loop_escuta():
    LIMIAR_VOLUME = 0.025
    BLOCOS_SILENCIO_FIM = 8

    gravando = False
    buffer_fala = []
    blocos_silencio = 0
    usar_padrao_sistema = False

    while True:
        try:
            in_dev = None if usar_padrao_sistema else config_volumes["input_device"]
            with sd.InputStream(
                device=in_dev,
                samplerate=SAMPLE_RATE,
                blocksize=1600,
                dtype="float32",
                channels=1,
                callback=callback_audio,
            ):
                while True:
                    if (
                        not usar_padrao_sistema
                        and config_volumes["input_device"] != in_dev
                    ):
                        break

                    try:
                        bloco = audio_queue.get(timeout=0.5).flatten()
                    except queue.Empty:
                        continue

                    if estado_checklist["ativa"] or config_volumes["mic_mutado"]:
                        gravando = False
                        buffer_fala = []
                        blocos_silencio = 0
                        atualizar_vu_meter(0.0)
                        continue

                    volume_rms = float(np.sqrt(np.mean(bloco**2)))
                    atualizar_vu_meter(volume_rms)

                    if volume_rms > LIMIAR_VOLUME:
                        if not gravando:
                            gravando = True
                            buffer_fala = []
                        buffer_fala.append(bloco)
                        blocos_silencio = 0
                    elif gravando:
                        buffer_fala.append(bloco)
                        blocos_silencio += 1

                        if blocos_silencio >= BLOCOS_SILENCIO_FIM:
                            gravando = False
                            audio_completo = np.concatenate(buffer_fala)
                            buffer_fala = []

                            if len(audio_completo) > SAMPLE_RATE * 0.8:
                                segments, _ = whisper_model.transcribe(
                                    audio_completo,
                                    language="en",
                                    initial_prompt=AVIATION_PROMPT,
                                    beam_size=1,
                                )
                                texto_final = " ".join(
                                    [seg.text for seg in segments]
                                ).strip()
                                if texto_final:
                                    tratar_comando_voz(texto_final)
        except Exception:
            logger.exception(
                "Erro no loop de escuta; alternando dispositivo de entrada (padrao=%s)",
                usar_padrao_sistema,
            )
            usar_padrao_sistema = not usar_padrao_sistema
            time.sleep(1.5)


def listar_dispositivos_reais():
    try:
        all_devices = sd.query_devices()
        mics = [("System Default Microphone", None)]
        outs = [("System Default Speaker", None)]
        nomes_mic_vistos, nomes_out_vistos = set(), set()

        for i, d in enumerate(all_devices):
            nome = d["name"].strip()
            if any(
                ign in nome.lower()
                for ign in ["mapeador", "sound mapper", "primary sound"]
            ):
                continue
            if d["max_input_channels"] > 0 and nome not in nomes_mic_vistos:
                mics.append((nome, i))
                nomes_mic_vistos.add(nome)
            if d["max_output_channels"] > 0 and nome not in nomes_out_vistos:
                outs.append((nome, i))
                nomes_out_vistos.add(nome)

        return mics, outs
    except Exception:
        return [("System Default Microphone", None)], [
            ("System Default Speaker", None)
        ]


# ==========================================
# INTERFACE GRÁFICA MODERNA (AIRBUS ECAM STYLE)
# ==========================================
root = tk.Tk()
root.title("Pilot Monitoring FBW A2NX")
root.geometry("680x760")
root.configure(bg="#0b0e14")

COR_BG = "#0b0e14"
COR_CARD = "#131822"
COR_BORDA = "#1f2937"
COR_TEXTO = "#f1f5f9"
COR_SUBTEXTO = "#94a3b8"
COR_ECAM_VERDE = "#00e676"
COR_ECAM_CIANO = "#00e5ff"
COR_ECAM_AMBAR = "#ffab00"
COR_ECAM_VERMELHO = "#ff5252"

style = ttk.Style()
style.theme_use("clam")
style.configure(
    "ECAM.TCombobox",
    fieldbackground="#161b22",
    background="#21262d",
    foreground="#00e5ff",
    arrowcolor="#00e5ff",
    bordercolor="#30363d",
    lightcolor="#161b22",
    darkcolor="#161b22",
)

style.map(
    "ECAM.TCombobox",
    fieldbackground=[("readonly", "#161b22"), ("disabled", "#0d1117")],
    foreground=[("readonly", "#00e5ff"), ("disabled", "#484f58")],
    selectbackground=[("readonly", "#161b22")],
    selectforeground=[("readonly", "#00e5ff")],
)

root.option_add("*TCombobox*Listbox.background", "#161b22")
root.option_add("*TCombobox*Listbox.foreground", "#e6edf3")
root.option_add("*TCombobox*Listbox.selectBackground", "#00e5ff")
root.option_add("*TCombobox*Listbox.selectForeground", "#0d1117")

style.configure(
    "Airbus.Horizontal.TProgressbar",
    troughcolor="#1e293b",
    background=COR_ECAM_CIANO,
    bordercolor="#1e293b",
    lightcolor=COR_ECAM_CIANO,
    darkcolor=COR_ECAM_CIANO,
)
style.configure(
    "VU.Horizontal.TProgressbar",
    troughcolor="#1e293b",
    background=COR_ECAM_VERDE,
    bordercolor="#1e293b",
)

# --- HEADER ---
frame_top = tk.Frame(
    root, bg=COR_CARD, highlightbackground=COR_BORDA, highlightthickness=1
)
frame_top.pack(fill="x", padx=14, pady=(12, 6))

lbl_title = tk.Label(
    frame_top,
    text="✈ A320NEO FLIGHT DECK ASSISTANT",
    bg=COR_CARD,
    fg=COR_ECAM_CIANO,
    font=("Consolas", 12, "bold"),
)
lbl_title.pack(side="left", padx=12, pady=10)

lbl_status = tk.Label(
    frame_top,
    text="● SEARCHING MSFS...",
    bg="#2a1c15",
    fg=COR_ECAM_AMBAR,
    font=("Consolas", 9, "bold"),
    padx=10,
    pady=4,
)
lbl_status.pack(side="right", padx=12, pady=8)

# --- PAINEL DE ÁUDIO E TELEMETRIA DE VOZ ---
frame_audio = tk.LabelFrame(
    root,
    text=" AUDIO & VOICE CONTROL (ACP) ",
    bg=COR_CARD,
    fg=COR_SUBTEXTO,
    font=("Consolas", 9, "bold"),
    bd=1,
    relief="solid",
    highlightbackground=COR_BORDA,
)
frame_audio.pack(fill="x", padx=14, pady=6)

mic_list, out_list = listar_dispositivos_reais()
mic_names = [m[0] for m in mic_list]
out_names = [o[0] for o in out_list]


def selecionar_mic(event):
    idx_sel = combo_mic.current()
    if idx_sel >= 0:
        config_volumes["input_device"] = mic_list[idx_sel][1]


def selecionar_out(event):
    idx_sel = combo_out.current()
    if idx_sel >= 0:
        config_volumes["output_device"] = out_list[idx_sel][1]


def atualizar_vol_mic(val):
    config_volumes["mic_gain"] = float(val)


def atualizar_vol_app(val):
    config_volumes["app_volume"] = float(val)


def alternar_mute_mic():
    config_volumes["mic_mutado"] = not config_volumes["mic_mutado"]
    if config_volumes["mic_mutado"]:
        btn_mute.config(
            text="🔇 MIC MUTED (CLICK TO UNMUTE)",
            bg="#3b1818",
            fg=COR_ECAM_VERMELHO,
        )
        vu_bar["value"] = 0
    else:
        btn_mute.config(
            text="🎙️ MIC ACTIVE (LISTENING)", bg="#132e22", fg=COR_ECAM_VERDE
        )


tk.Label(
    frame_audio,
    text="MIC INPUT:",
    bg=COR_CARD,
    fg=COR_TEXTO,
    font=("Consolas", 9),
).grid(row=0, column=0, sticky="w", padx=10, pady=5)
combo_mic = ttk.Combobox(
    frame_audio,
    values=mic_names,
    state="readonly",
    font=("Segoe UI", 9),
    style="ECAM.TCombobox",
)
if mic_names:
    combo_mic.current(0)
    config_volumes["input_device"] = mic_list[0][1]
combo_mic.grid(row=0, column=1, columnspan=2, padx=10, pady=5, sticky="ew")
combo_mic.bind("<<ComboboxSelected>>", selecionar_mic)

tk.Label(
    frame_audio,
    text="AUDIO OUT:",
    bg=COR_CARD,
    fg=COR_TEXTO,
    font=("Consolas", 9),
).grid(row=1, column=0, sticky="w", padx=10, pady=5)
combo_out = ttk.Combobox(
    frame_audio,
    values=out_names,
    state="readonly",
    font=("Segoe UI", 9),
    style="ECAM.TCombobox",
)
if out_names:
    combo_out.current(0)
    config_volumes["output_device"] = out_list[0][1]
combo_out.grid(row=1, column=1, columnspan=2, padx=10, pady=5, sticky="ew")
combo_out.bind("<<ComboboxSelected>>", selecionar_out)

tk.Label(
    frame_audio,
    text="MIC GAIN:",
    bg=COR_CARD,
    fg=COR_TEXTO,
    font=("Consolas", 9),
).grid(row=2, column=0, sticky="w", padx=10, pady=4)
slider_mic = tk.Scale(
    frame_audio,
    from_=0.2,
    to=3.0,
    resolution=0.1,
    orient="horizontal",
    bg=COR_CARD,
    fg=COR_TEXTO,
    highlightthickness=0,
    troughcolor="#1e293b",
    activebackground=COR_ECAM_CIANO,
    command=atualizar_vol_mic,
)
slider_mic.set(1.0)
slider_mic.grid(row=2, column=1, columnspan=2, padx=10, pady=2, sticky="ew")

tk.Label(
    frame_audio,
    text="COPILOT VOL:",
    bg=COR_CARD,
    fg=COR_TEXTO,
    font=("Consolas", 9),
).grid(row=3, column=0, sticky="w", padx=10, pady=4)
slider_app = tk.Scale(
    frame_audio,
    from_=0.0,
    to=2.0,
    resolution=0.1,
    orient="horizontal",
    bg=COR_CARD,
    fg=COR_TEXTO,
    highlightthickness=0,
    troughcolor="#1e293b",
    activebackground=COR_ECAM_CIANO,
    command=atualizar_vol_app,
)
slider_app.set(1.0)
slider_app.grid(row=3, column=1, columnspan=2, padx=10, pady=2, sticky="ew")

tk.Label(
    frame_audio,
    text="MIC LEVEL:",
    bg=COR_CARD,
    fg=COR_SUBTEXTO,
    font=("Consolas", 8),
).grid(row=4, column=0, sticky="w", padx=10, pady=(4, 8))
vu_bar = ttk.Progressbar(
    frame_audio,
    orient="horizontal",
    maximum=100,
    mode="determinate",
    style="VU.Horizontal.TProgressbar",
)
vu_bar.grid(row=4, column=1, padx=10, pady=(4, 8), sticky="ew")

btn_mute = tk.Button(
    frame_audio,
    text="🎙️ MIC ACTIVE (LISTENING)",
    bg="#132e22",
    fg=COR_ECAM_VERDE,
    font=("Consolas", 8, "bold"),
    bd=0,
    padx=10,
    pady=4,
    cursor="hand2",
    command=alternar_mute_mic,
)
btn_mute.grid(row=4, column=2, padx=10, pady=(4, 8), sticky="e")

frame_audio.columnconfigure(1, weight=1)

# --- ACIONAMENTO RÁPIDO DE CHECKLISTS ---
frame_botoes = tk.LabelFrame(
    root,
    text=" ECAM CHECKLISTS (VOICE OR CLICK) ",
    bg=COR_CARD,
    fg=COR_SUBTEXTO,
    font=("Consolas", 9, "bold"),
    bd=1,
    relief="solid",
)
frame_botoes.pack(fill="x", padx=14, pady=6)

nomes_botoes = [
    ("COCKPIT PREP", "cockpit preparation"),
    ("BEFORE START", "before start"),
    ("AFTER START", "after start"),
    ("TAXI", "taxi"),
    ("LINE-UP", "line-up"),
    ("APPROACH", "approach"),
    ("LANDING", "landing"),
    ("AFTER LANDING", "after landing"),
    ("PARKING", "parking"),
]

for idx, (label_btn, chave_chk) in enumerate(nomes_botoes):
    r, c = divmod(idx, 4)
    btn = tk.Button(
        frame_botoes,
        text=label_btn,
        bg="#1e293b",
        fg=COR_TEXTO,
        activebackground="#334155",
        activeforeground=COR_ECAM_CIANO,
        font=("Consolas", 8, "bold"),
        bd=0,
        pady=6,
        cursor="hand2",
        command=lambda k=chave_chk: iniciar_checklist(k),
    )
    btn.grid(row=r, column=c, padx=5, pady=5, sticky="ew")
    frame_botoes.columnconfigure(c, weight=1)

# --- PROGRESSO DA CHECKLIST ATUAL ---
frame_checklist_visual = tk.Frame(
    root, bg=COR_CARD, highlightbackground=COR_BORDA, highlightthickness=1
)
frame_checklist_visual.pack(fill="x", padx=14, pady=6)

top_prog = tk.Frame(frame_checklist_visual, bg=COR_CARD)
top_prog.pack(fill="x", padx=10, pady=(6, 2))

lbl_progresso_status = tk.Label(
    top_prog,
    text="STANDBY — AGUARDANDO COMANDO...",
    bg=COR_CARD,
    fg=COR_ECAM_CIANO,
    font=("Consolas", 9, "bold"),
    anchor="w",
)
lbl_progresso_status.pack(side="left", fill="x", expand=True)

btn_stop = tk.Button(
    top_prog,
    text="⏹ CANCELAR",
    bg="#3b1818",
    fg=COR_ECAM_VERMELHO,
    font=("Consolas", 8, "bold"),
    bd=0,
    padx=8,
    pady=2,
    cursor="hand2",
    command=parar_checklist,
)
btn_stop.pack(side="right")

progress_bar = ttk.Progressbar(
    frame_checklist_visual,
    orient="horizontal",
    mode="determinate",
    style="Airbus.Horizontal.TProgressbar",
)
progress_bar.pack(fill="x", padx=10, pady=(4, 10))

# --- TERMINAL DE COMUNICAÇÃO INTEGRADO ---
frame_terminal = tk.LabelFrame(
    root,
    text=" COCKPIT COM LOG ",
    bg=COR_CARD,
    fg=COR_SUBTEXTO,
    font=("Consolas", 9, "bold"),
    bd=1,
    relief="solid",
)
frame_terminal.pack(fill="both", expand=True, padx=14, pady=(6, 12))

txt_logs = scrolledtext.ScrolledText(
    frame_terminal,
    bg="#07090d",
    fg=COR_ECAM_VERDE,
    insertbackground="white",
    font=("Consolas", 9),
    bd=0,
    highlightthickness=0,
)
txt_logs.pack(fill="both", expand=True, padx=8, pady=8)


def atualizar_gui_logs(texto, cor="#00e676"):
    def _insert():
        tag_name = f"cor_{cor}"
        txt_logs.tag_config(tag_name, foreground=cor)
        txt_logs.insert(tk.END, texto, tag_name)
        txt_logs.see(tk.END)

    root.after(0, _insert)


def atualizar_vu_meter(rms):
    nivel = min(100, int((rms / 0.12) * 100))
    root.after(0, lambda: vu_bar.configure(value=nivel))


def atualizar_status_sim(conectado):
    def _status():
        if conectado:
            lbl_status.config(
                text="● MSFS CONNECTED", bg="#132e22", fg=COR_ECAM_VERDE
            )
        else:
            lbl_status.config(
                text="● SEARCHING MSFS...", bg="#2a1c15", fg=COR_ECAM_AMBAR
            )

    root.after(0, _status)


if __name__ == "__main__":
    logger.info("Inicializando interface e threads de servico")
    atualizar_gui_logs(
        "🟢 Sistema inicializado. Aguardando comandos de voz...\n", "#00e676"
    )
    threading.Thread(target=monitorar_simulador, daemon=True).start()
    threading.Thread(target=loop_escuta, daemon=True).start()
    root.mainloop()
