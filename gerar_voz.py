import os
import re
import wave

import numpy as np
from piper.voice import PiperVoice

MODELO = os.path.join("piper-voice", "en_GB-alba-medium.onnx")
SAIDA = "voz-pre"

PALAVRAS = (
    "heading speed altitude flight level knots feet set thousand hundred "
    "zero one two three four five six seven eight niner"
).split()


FRASES = [
    "Push and start authorized.",
    "Pack one on, check.",
    "Pack two on, check.",
    "Spoilers armed.",
    "Spoilers disarmed.",
    "Gear up.",
    "Gear down.",
    "Speed check, flaps zero.",
]


def normalizar(texto):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", texto.lower())).strip()


NUMEROS = {"1": "one", "2": "two", "3": "three"}


def main():
    os.makedirs(SAIDA, exist_ok=True)
    voz = PiperVoice.load(MODELO)
    itens = set(PALAVRAS)
    for f in FRASES:
        itens.add(normalizar(re.sub(r"\b\d\b", lambda m: NUMEROS[m.group()], f)))
    for texto in sorted(itens):
        audio = np.concatenate([c.audio_float_array for c in voz.synthesize(texto)])
        pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
        nome = os.path.join(SAIDA, texto.replace(" ", "_") + ".wav")
        with wave.open(nome, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(voz.config.sample_rate)
            w.writeframes(pcm.tobytes())
        print("gerado:", nome)


if __name__ == "__main__":
    main()