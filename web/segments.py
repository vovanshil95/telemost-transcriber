"""Разрез фразы SpeechKit по говорящим и предложениям.

SpeechKit отдает фразу целиком, пока в речи нет паузы, поэтому в живом диалоге в одну фразу попадают
реплики разных людей. Время есть только у слов сырого текста; текст с пунктуацией и цифрами («20000 р.»)
сопоставляется с ними по словам (difflib), и каждое его слово получает время и говорящего.
"""

import re
from collections.abc import Callable
from difflib import SequenceMatcher

MIN_RUN_WORDS = 3  # короче — считать миганием рамки и отдать соседу
MIN_RUN_S = 1.2
SNAP_TOKENS = 3  # насколько слов можно сдвинуть разрез к ближайшему знаку препинания
TURN_GAP_S = 0.2  # пауза между словами, после которой разрез при смене говорящего не сдвигается


def _key(word: str) -> str:
    return re.sub(r"[^\w]", "", word.lower().replace("ё", "е"))


def raw_index(raw: list[str], tokens: list[str]) -> list[int]:
    """Для каждого слова текста с пунктуацией — номер слова сырого текста (со временем).

    Args:
        raw: слова сырого текста.
        tokens: слова текста с пунктуацией.

    Returns:
        Номер сырого слова для каждого токена.

    Example:
        >>> raw_index(["счет", "на", "двадцать", "тысяч", "рублей"], ["счет", "на", "20000", "р."])
        [0, 1, 2, 3]
    """
    out = [0] * len(tokens)
    sm = SequenceMatcher(None, [_key(w) for w in raw], [_key(t) for t in tokens], autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        for j in range(j1, j2):
            if op == "equal":
                out[j] = i1 + (j - j1)
            elif i2 > i1:  # replace: пропорционально внутри блока
                out[j] = i1 + (j - j1) * (i2 - i1) // (j2 - j1)
            else:  # insert: слова без пары — к предыдущему сырому слову
                out[j] = max(i1 - 1, 0)
    return [min(i, len(raw) - 1) for i in out] if raw else out


def smooth(labels: list[str | None], times: list[float]) -> list[str | None]:
    """Заполняет пропуски соседями и убирает короткие вкрапления другого говорящего.

    Args:
        labels: говорящий у каждого слова или None.
        times: время начала каждого слова, с.

    Returns:
        Сглаженные метки той же длины.
    """
    labels = list(labels)
    known = [i for i, n in enumerate(labels) if n]
    if not known:
        return labels
    for i, n in enumerate(labels):
        if not n:
            labels[i] = labels[min(known, key=lambda k: abs(k - i))]
    while True:
        runs, start = [], 0
        for i in range(1, len(labels) + 1):
            if i == len(labels) or labels[i] != labels[start]:
                runs.append((start, i))
                start = i
        if len(runs) < 2:
            return labels
        short = [(a, b) for a, b in runs if b - a < MIN_RUN_WORDS and times[b - 1] - times[a] < MIN_RUN_S]
        if not short:
            return labels
        a, b = short[0]
        fill = labels[a - 1] if a > 0 else labels[b]
        for i in range(a, b):
            labels[i] = fill


def _snap(tokens: list[str], cut: int, lo: int, hi: int) -> int:
    """Сдвигает разрез к концу предложения (или запятой) рядом, если он есть."""
    for marks in (".?!", ".?!,;:"):
        best = None
        for c in range(max(lo + 1, cut - SNAP_TOKENS), min(hi, cut + SNAP_TOKENS) + 1):
            if tokens[c - 1][-1:] and tokens[c - 1][-1] in marks and (best is None or abs(c - cut) < abs(best - cut)):
                best = c
        if best is not None:
            return best
    return cut


def split(text: str, words: list[list], name_at: Callable[[float], str | None]) -> list[tuple[float, str | None, str]]:
    """Режет фразу на предложения и подписывает каждое говорящим.

    Args:
        text: текст фразы (с пунктуацией, если пришел).
        words: слова сырого текста [[текст, начало, конец], …], время в секундах от начала потока.
        name_at: кто был в рамке в момент t (или None).

    Returns:
        [(время начала, имя или None, текст), …] по порядку.

    Example:
        >>> w = [["привет", 0, .4], ["как", .5, .7], ["ты", .8, 1], ["нормально", 2, 2.4], ["а", 2.5, 2.6], ["ты", 2.7, 3]]
        >>> split("Привет, как ты? Нормально, а ты?", w, lambda t: "А" if t < 1.5 else "Б")
        [(0.0, 'А', 'Привет, как ты?'), (2.0, 'Б', 'Нормально, а ты?')]
    """
    tokens = text.split()
    if not tokens:
        return []
    if not words:
        return [(0.0, None, text.strip())]
    times = [float(w[1]) for w in words]
    labels = smooth([name_at((float(w[1]) + float(w[2])) / 2) for w in words], times)
    idx = raw_index([str(w[0]) for w in words], tokens)
    names = [labels[i] for i in idx]
    cuts = [0]
    for k in range(1, len(tokens)):  # смена говорящего — разрез, по возможности на знаке препинания
        if names[k] != names[k - 1]:
            a, b = idx[k - 1], idx[k]
            gap = float(words[b][1]) - float(words[a][2]) if b > a else 0.0
            c = k if gap >= TURN_GAP_S else _snap(tokens, k, cuts[-1], len(tokens) - 1)
            if c > cuts[-1]:
                cuts.append(c)
    cuts.append(len(tokens))
    out = []
    for a, b in zip(cuts, cuts[1:]):
        who = max(set(names[a:b]), key=lambda n: (names[a:b].count(n), n or ""))
        start = a
        for k in range(a, b):  # внутри реплики — по предложениям
            if k == b - 1 or tokens[k][-1] in ".?!":
                part = " ".join(tokens[start:k + 1])
                out.append((times[idx[start]], who, part[:1].upper() + part[1:]))
                start = k + 1
    return out
