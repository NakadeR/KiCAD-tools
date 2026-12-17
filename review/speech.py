"""Capture mono PCM in memory and transcribe locally with whisper.cpp."""

import io
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import wave


def tools():
    prefix = Path(sys.prefix)
    cli = (
        os.getenv("WHISPER_CLI")
        or shutil.which("whisper-cli", path=str(prefix / "bin"))
        or shutil.which("whisper-cli")
    )
    model = Path(os.getenv("WHISPER_MODEL") or prefix / "share/whisper/ggml-base.bin")
    if not cli or not model.is_file():
        raise RuntimeError("whisper-cli と多言語モデルの場所を確認してください")
    return cli, str(model)


def transcribe(pcm, cli, model, references=()):
    if len(pcm) < 8000:
        raise ValueError("音声が短すぎます。もう一度お話しください")
    if not any(pcm):
        raise ValueError("音声がありません。入力デバイスを確認してください")
    refs = [ref for ref in references if re.fullmatch("[A-Za-z]{1,8}[0-9]{1,6}", ref)]
    hint = "KiCad の設計レビュー。抵抗、配線、ネット、ビア、パッド。"
    if refs:
        hint += "、".join(refs[:24]) + "。"
    hint += "単位は mm、kΩ、µF。"
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(pcm)
    result = subprocess.run(
        [
            cli,
            "-m",
            model,
            "-l",
            "ja",
            "--prompt",
            hint,
            "-t",
            "4",
            "-nt",
            "-np",
            "-otxt",
            "-of",
            "-",
            "-f",
            "-",
        ],
        input=data.getvalue(),
        capture_output=True,
        timeout=180,
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.decode(errors="replace")[-260:] or "音声認識に失敗しました"
        )
    text = result.stdout.decode().strip()
    if not text:
        raise ValueError("音声を認識できませんでした")
    return text


class Recording:
    def __init__(self, references=()):
        self.cli, self.model = tools()
        self.references = references
        self.stopped = False
        self.process = subprocess.Popen(
            [
                "arecord",
                "-q",
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-c",
                "1",
                "-r",
                "16000",
                "-d",
                "60",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def stop(self):
        self.stopped = True
        self.process.send_signal(signal.SIGINT)

    def finish(self, recognizing):
        try:
            pcm, error = self.process.communicate(timeout=70)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()
            raise RuntimeError("録音がタイムアウトしました") from None
        if self.process.returncode and not self.stopped:
            raise RuntimeError(
                "録音に失敗しました　" + error.decode(errors="replace")[-200:]
            )
        recognizing()
        return transcribe(pcm, self.cli, self.model, self.references)


PREFIXES = {
    "アール": "R",
    "シー": "C",
    "エル": "L",
    "ユー": "U",
    "ディー": "D",
    "ジェイ": "J",
    "キュー": "Q",
    "ティーピー": "TP",
    "アイシー": "IC",
    "エルイーディー": "LED",
}
DIGITS = {
    "ゼロ": "0",
    "ワン": "1",
    "ツー": "2",
    "スリー": "3",
    "フォー": "4",
    "ファイブ": "5",
    "シックス": "6",
    "セブン": "7",
    "エイト": "8",
    "ナイン": "9",
    "一": "1",
    "二": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
    "〇": "0",
}
UNITS = {
    "ミリメートル": "mm",
    "ミリ": "mm",
    "マイクロメートル": "µm",
    "キロオーム": "kΩ",
    "メガオーム": "MΩ",
    "オーム": "Ω",
    "ピコファラド": "pF",
    "ナノファラド": "nF",
    "マイクロファラド": "µF",
    "ミリアンペア": "mA",
    "アンペア": "A",
    "ボルト": "V",
    "ミリボルト": "mV",
    "メガヘルツ": "MHz",
    "キロヘルツ": "kHz",
}


def alternatives(words):
    return "|".join(sorted(words, key=len, reverse=True))


REFERENCE = re.compile(
    rf"({alternatives(PREFIXES)}|[a-zA-Z]{{1,8}})\s*((?:{alternatives(DIGITS)}|\d)+)"
)
UNIT = re.compile(rf"(?<=\d)\s*({alternatives(UNITS)})(?![ァ-ヿ])")


def corrections(text, references):
    """Return optional, individually applicable edits in character coordinates."""
    for match in REFERENCE.finditer(text):
        prefix, number = match.groups()
        digits = re.sub(alternatives(DIGITS), lambda m: DIGITS[m[0]], number)
        ref = PREFIXES.get(prefix, prefix.upper()) + "".join(
            str(int(d)) for d in digits
        )
        if ref in references and ref != match[0]:
            yield match.start(), match.end(), ref
    for match in UNIT.finditer(text):
        yield match.start(), match.end(), UNITS[match[1]]
