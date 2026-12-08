"""Flow — o cérebro do AudioFlow.

Não é um LLM: é um interpretador determinístico, rápido e gratuito,
especializado no domínio do AudioFlow. Ele entende pedidos naturais,
follow-ups ("a segunda", "mais opções", "agora em 320"), controla as
configurações do app (formato, qualidade, numeração e assinatura falada)
e mantém o contexto da conversa por sessão.

Exemplos:

    "Flow, me arruma 40 músicas de forró nordestino atualizadas,
     com Lucas CDs no meio e no fim, em MP3 320"

    "e gospel?"                  -> mantém quantidade/formato/assinatura
    "a segunda"                  -> seleciona a 2ª playlist encontrada
    "baixa a segunda"            -> inicia o download de verdade
    "muda pra M4A 256"           -> ajusta o plano sem buscar de novo
    "sem assinatura"             -> desliga a assinatura
    "mais opções"                -> mostra a próxima leva de playlists
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from . import search_api

log = logging.getLogger("audioflow.flow")

MAX_QUANTITY = 50
DEFAULT_QUANTITY = 20
DEFAULT_FORMAT = "mp3"
DEFAULT_QUALITY = 192
DEFAULT_WATERMARK_TEXT = "Lucas CDs"
MAX_CANDIDATES = 9
SHOWN_CANDIDATES = 3

_FORMATS = {
    "mp3": "mp3",
    "m4a": "m4a",
    "aac": "m4a",
    "opus": "opus",
    "flac": "flac",
    "wav": "wav",
}
_QUALITIES = (128, 192, 256, 320)
_VOICES = ("deep", "ultra", "pt", "female")
_WM_EFFECTS = ("echo", "reverb", "deep", "radio")
_POSITIONS = ("start", "middle", "end")

# ---------------------------------------------------------------------------
# Vocabulário do domínio
# ---------------------------------------------------------------------------

# Ordem importa: o primeiro gênero reconhecido define o estilo principal.
GENRE_RULES: list[tuple[tuple[str, ...], str]] = [
    (("forro", "forrozinho", "xote", "baiao", "arrasta pe", "pe de serra"), "forró"),
    (("piseiro", "pisadinha", "piseiro sofrencia"), "piseiro"),
    (("sertanejo", "modao", "modao sertanejo", "agro", "agronejo",
      "sertanejo universitario"), "sertanejo"),
    (("sofrencia", "sofrência", "sofrer", "corno"), "sofrência"),
    (("arrocha", "arrocho"), "arrocha"),
    (("pagode", "pagode baiano"), "pagode"),
    (("samba", "samba enredo", "sambinha"), "samba"),
    (("funk", "baile funk", "funk carioca", "mandelao", "mandela"), "funk"),
    (("gospel", "louvor", "adoracao", "hino", "hinos", "catolico",
      "catolica", "catolicos", "catolicas"), "gospel"),
    (("brega", "breguinha", "tecnobrega"), "brega"),
    (("rock", "rock nacional", "rock internacional", "hard rock"), "rock"),
    (("pop", "pop nacional", "pop internacional"), "pop"),
    (("rap", "hip hop", "hip-hop", "trap", "drill", "boombap"), "rap"),
    (("eletronica", "edm", "house", "techno", "trance", "dubstep",
      "deep house"), "eletrônica"),
    (("mpb", "musica popular brasileira"), "MPB"),
    (("axe", "carnaval", "folia"), "axé"),
    (("reggae", "reggae roots"), "reggae"),
    (("country", "country americano"), "country"),
    (("blues",), "blues"),
    (("jazz",), "jazz"),
    (("classica", "classico", "classicos", "opera", "instrumental"), "clássica"),
    (("infantil", "criancas", "crianca", "desenho animado"), "infantil"),
    (("latina", "latino", "salsa", "bachata", "merengue", "reggaeton",
      "reggaeton"), "latina"),
    (("zouk", "lambada"), "zouk"),
    (("bolero", "boleros"), "bolero"),
    (("metal", "heavy metal"), "metal"),
    (("kpop", "k-pop"), "k-pop"),
    (("indie",), "indie"),
    (("afrobeat", "afro beat"), "afrobeat"),
]

MOOD_RULES: list[tuple[tuple[str, ...], str]] = [
    (("alegre", "feliz", "animada", "animado", "festinha", "festa",
      "dancante", "dancar", "balada", "pancada"), "alegre"),
    (("romantica", "romantico", "romance", "amor", "paixao", "namoro",
      "apaixonado", "apaixonada"), "romântica"),
    (("triste", "tristeza", "saudade", "chorar", "choro", "sofrimento",
      "depressao", "melancolica"), "triste"),
    (("relaxar", "relaxante", "calma", "tranquila", "chill", "dormir",
      "paz", "meditar", "meditacao"), "relaxar"),
    (("treino", "academia", "malhar", "corrida", "workout", "energia",
      "motivacao", "foco"), "treino"),
    (("estudar", "concentracao", "trabalho", "produtividade"), "foco"),
    (("viagem", "estrada", "dirigir", "rodovia", "viajar"), "estrada"),
    (("verao", "praia", "piscina"), "verão"),
    (("natal", "natalina", "natalino"), "natal"),
    (("churrasco", "boteco", "buteco", "resenha"), "resenha"),
]

REGION_RULES: list[tuple[tuple[str, ...], str]] = [
    (("nordestino", "nordestina", "nordestinos", "nordestinas", "nordeste",
      "nordestao"), "nordestino"),
    (("internacional", "internacionais", "gringo", "gringa", "estrangeira",
      "estrangeiras"), "internacional"),
    (("nacional", "nacionais", "brasileiro", "brasileira", "brasileiros",
      "brasileiras", "brasil"), "nacional"),
    (("baiano", "baiana", "bahia"), "baiano"),
    (("carioca", "rio de janeiro"), "carioca"),
    (("paulista", "sao paulo"), "paulista"),
    (("gaucho", "gaucha", "rio grande do sul"), "gaúcho"),
    (("mineiro", "mineira", "minas gerais"), "mineiro"),
    (("goiano", "goiana", "goias"), "goiano"),
    (("paraense",), "paraense"),
    (("latino", "latina", "america latina"), "latino"),
    (("americano", "americana", "estados unidos", "eua"), "americano"),
    (("europeu", "europeia", "europa"), "europeu"),
    (("africano", "africana", "africa"), "africano"),
]

ERA_RULES: list[tuple[tuple[str, ...], str]] = [
    (("atual", "atuais", "atualizado", "atualizada", "atualizados",
      "atualizadas", "lancamento", "lancamentos", "novas", "novos",
      "recente", "recentes", "hits", "top", "do momento", "de hoje",
      "2024", "2025", "2026"), "atual"),
    (("anos 80", "ano 80", "80s", "oitenta"), "anos 80"),
    (("anos 90", "ano 90", "90s", "noventa"), "anos 90"),
    (("anos 2000", "2000s", "dois mil"), "anos 2000"),
    (("anos 2010", "2010s"), "anos 2010"),
    (("antiga", "antigas", "antigo", "antigos", "classico", "classicos",
      "classica", "classicas", "retro", "nostalgia", "old school",
      "old-school"), "clássicas"),
]

_WORD_NUMBERS = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4,
    "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
    "onze": 11, "doze": 12, "treze": 13, "quatorze": 14, "catorze": 14,
    "quinze": 15, "dezesseis": 16, "dezessete": 17, "dezoito": 18,
    "dezenove": 19, "vinte": 20, "trinta": 30, "quarenta": 40,
    "cinquenta": 50,
}

_MUSIC_NOUNS = (
    "musicas", "musica", "faixas", "faixa", "cancoes", "cancao",
    "tracks", "track", "audios", "audio", "mp3s", "mp3", "hits", "hit",
    "hinos", "hino",
)

_SETTING_WORDS = (
    "assinatura", "marca", "watermark", "locucao", "vinheta", "jingle",
    "volume", "voz", "formato", "qualidade", "kbps", "mp3", "m4a",
    "aac", "opus", "flac", "wav", "numerar", "numerada", "numeradas",
    "numeracao", "numero",
)

_STOPWORDS = {
    "flow", "ei", "ola", "opa", "por", "favor", "procure", "procura",
    "busque", "busca", "buscar", "ache", "acha", "achar", "baixe",
    "baixar", "baixa", "manda", "mandar", "converte", "converter",
    "converta", "quero", "queria", "gostaria", "me", "arruma", "arrumar",
    "separa", "separar", "seleciona", "selecionar", "faz", "fazer",
    "ve", "ver", "olha", "olhar", "mostra", "mostrar", "manda", "mande",
    "meio", "metade", "inicio", "comeco", "fim", "final", "ultima",
    "ultimo", "abertura", "encerramento",
    "uma", "umas", "uns", "um", "de", "do", "da", "dos", "das", "com",
    "sem", "e", "em", "para", "pra", "por", "no", "na", "nos", "nas",
    "o", "a", "os", "as", "que", "se", "meu", "minha", "favor",
    "pacote", "playlist", "album", "selecao", "colecao", "mix",
    "so", "apenas", "mais", "muito", "bem", "tipo", "estilo", "som",
    "toca", "tocar", "coloca", "colocar", "poe", "por", "adiciona",
    # ajustes de configuração (não são tema de busca)
    "volume", "voz", "aumenta", "aumentar", "aumente", "diminui",
    "diminuir", "diminua", "abaixa", "abaixar", "abaixe", "ativa",
    "ativar", "ative", "desativa", "desativar", "desative", "liga",
    "ligar", "ligue", "desliga", "desligar", "desligue", "muda",
    "mudar", "mude", "troca", "trocar", "troque", "deixa", "deixar",
    "deixe", "ajusta", "ajustar", "ajuste", "formato", "qualidade",
    "assinatura", "marca", "watermark", "locucao", "vinheta", "jingle",
    "tag", "grave", "agudo", "aguda", "feminina", "masculino",
    "masculina", "portugues", "efeito", "efeitos", "eco", "reverb",
    "radio", "numeracao", "numerar", "numerada", "numeradas", "numero",
    "numeros", # seleção de opção
    "primeira", "primeiro", "segunda", "segundo", "terceira", "terceiro",
    "quarta", "quarto", "quinta", "quinto", "sexta", "sexto", "setima",
    "setimo", "oitava", "oitavo", "nona", "nono", "ultima", "ultimo",
    "penultima", "penultimo", "opcao", "opcoes", "item", "alternativa",
    "essa", "esse", "esta", "este", "dessa", "desse", "nela", "nele",
    "ai", "mesmo", "mesma", "pode", "poderia", "vai", "bora", "sim",
    "isso", "fechado", "confirma", "confirmar", "cancela", "cancelar",
    "pesado", "pesada", "brabo", "braba", "forte", "pancadao",
    "agora", "entao", "depois", "tambem", "ainda", "ja", "so",
    "como", "download", "baixando", "andamento", "status", "progresso",
    "melhores", "melhor", "tocadas", "mais", "top",
}

_ORDINALS = {
    "primeira": 0, "primeiro": 0, "1a": 0, "1ª": 0, "1": 0,
    "segunda": 1, "segundo": 1, "2a": 1, "2ª": 1, "2": 1,
    "terceira": 2, "terceiro": 2, "3a": 2, "3ª": 2, "3": 2,
    "quarta": 3, "quarto": 3, "4a": 3, "4ª": 3, "4": 3,
    "quinta": 4, "quinto": 4, "5a": 4, "5ª": 4, "5": 4,
    "sexta": 5, "sexto": 5, "6a": 5, "6ª": 5, "6": 5,
    "setima": 6, "setimo": 6, "7a": 6, "7ª": 6, "7": 6,
    "oitava": 7, "oitavo": 7, "8a": 7, "8ª": 7, "8": 7,
    "nona": 8, "nono": 8, "9a": 8, "9ª": 8, "9": 8,
}

_START_VERBS = (
    "baixa", "baixar", "baixe", "manda", "mandar", "comeca", "comecar",
    "inicia", "iniciar", "confirma", "confirmar", "bora", "vai com",
    "pode ser", "pode baixar", "quero essa", "quero esse", "essa mesmo",
    "essa mesma", "fechado", "sim", "isso", "manda ver",
)


# ---------------------------------------------------------------------------
# Utilidades de texto
# ---------------------------------------------------------------------------

def _fold(text: str) -> str:
    """Minúsculas sem acentos, para comparação de palavras-chave."""
    normalized = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in normalized if not unicodedata.combining(c)).lower()


def _has(folded: str, words: tuple[str, ...] | list[str]) -> bool:
    return any(re.search(r"\b" + re.escape(word) + r"\b", folded) for word in words)


def _clamp_quantity(value: int) -> int:
    return max(1, min(MAX_QUANTITY, int(value)))


def _clean_text(value: str) -> str:
    value = re.sub(r"[\"'“”‘’]", "", value or "")
    value = re.sub(r"\s+", " ", value).strip(" .,;:-")
    value = re.sub(
        r"^(?:a|o|as|os|de|do|da|dos|das|com|em|no|na)\s+",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(r"\s+(?:e|com)$", "", value, flags=re.IGNORECASE)
    return value.strip(" .,;:-")


def _match_rule(folded: str, rules) -> str | None:
    for aliases, label in rules:
        if _has(folded, aliases):
            return label
    return None


# ---------------------------------------------------------------------------
# Extração de campos
# ---------------------------------------------------------------------------

def _extract_quantity(folded: str) -> tuple[int | None, bool, bool]:
    """Devolve (quantidade, foi_limitada, foi_explicita)."""
    noun = "|".join(_MUSIC_NOUNS)

    match = re.search(rf"\b(\d{{1,3}})\s*(?:{noun})\b", folded)
    if match:
        raw = int(match.group(1))
        return _clamp_quantity(raw), raw > MAX_QUANTITY, True

    match = re.search(
        r"\b(?:umas?|uns?|cerca de|aproximadamente|mais ou menos|top)\s+"
        r"(\d{1,3})\b",
        folded,
    )
    if match:
        raw = int(match.group(1))
        return _clamp_quantity(raw), raw > MAX_QUANTITY, True

    match = re.search(
        r"\b(?:pacote|playlist|album|conjunto|selecao|mix)\s+"
        r"(?:de\s+|com\s+)?(\d{1,3})\b",
        folded,
    )
    if match:
        raw = int(match.group(1))
        return _clamp_quantity(raw), raw > MAX_QUANTITY, True

    match = re.search(
        r"\b(?:as|os)?\s*(\d{1,2})\s+(?:melhores|mais tocadas|top)\b",
        folded,
    )
    if match:
        raw = int(match.group(1))
        if 1 <= raw <= MAX_QUANTITY:
            return raw, False, True

    word_pattern = "|".join(_WORD_NUMBERS)
    match = re.search(rf"\b(?:umas?|uns?)?\s*({word_pattern})\s+(?:{noun})\b", folded)
    if match:
        return _WORD_NUMBERS[match.group(1)], False, True

    if re.search(r"\bmeia\s+duzia\b", folded):
        return 6, False, True
    if re.search(r"\buma?\s+duzia\b", folded) or re.search(r"\bduzia\b", folded):
        return 12, False, True
    if re.search(r"\bpoucas?\b", folded):
        return 10, False, True
    if re.search(r"\balgumas?\b", folded):
        return 15, False, True
    if re.search(r"\bbastante\b|\bum monte\b|\bum tanto\b", folded):
        return 40, False, True
    if re.search(r"\btodas?\b|\btudo\b|\binteira\b|\bcompleta\b", folded):
        return MAX_QUANTITY, True, True

    # "40 de forró", "20 pra festa" (sem a palavra música)
    match = re.search(r"\b(\d{1,2})\s+(?:de|do|da|pra|para)\s+", folded)
    if match:
        raw = int(match.group(1))
        if raw not in _QUALITIES:
            return _clamp_quantity(raw), raw > MAX_QUANTITY, True

    # "50 rock nacional", "30 trap" — número no começo seguido de estilo.
    match = re.search(
        r"^\s*(\d{1,2})\s+(?!vezes|minutos?|segundos?|kbps|anos?\b)(?=[a-z])",
        folded,
    )
    if match:
        raw = int(match.group(1))
        if 1 <= raw <= MAX_QUANTITY and raw not in _QUALITIES:
            return raw, False, True

    return None, False, False


def _extract_format(folded: str) -> str | None:
    if re.search(r"\b(?:lossless|sem perdas?|qualidade maxima|alta fidelidade)\b", folded):
        if "wav" in folded:
            return "wav"
        return "flac"
    match = re.search(r"\b(mp3|m4a|aac|opus|flac|wav)\b", folded)
    return _FORMATS.get(match.group(1)) if match else None


def _extract_quality(folded: str) -> int | None:
    match = re.search(r"\b(128|192|256|320)\s*(?:kbps|k)\b", folded)
    if not match:
        match = re.search(r"\bqualidade\s*(128|192|256|320)\b", folded)
    if not match:
        match = re.search(r"\b(128|192|256|320)\b", folded)
    if match:
        return int(match.group(1))
    if re.search(r"\b(?:qualidade maxima|alta qualidade|maxima|no talo)\b", folded):
        return 320
    if re.search(r"\b(?:arquivo leve|leve|economico|economica|baixa qualidade)\b", folded):
        return 128
    return None


def _extract_tracknum(folded: str) -> bool | None:
    if re.search(
        r"\b(?:sem|tira|tirar|remove|remover|desativa|desligar|desliga)\s+"
        r"(?:a\s+)?(?:numeracao|numero|numeros)\b",
        folded,
    ):
        return False
    if re.search(
        r"\b(?:numerar|numerada|numeradas|numerado|numerados|"
        r"numeracao|com numero|com numeros|numero das faixas|"
        r"ordenar as faixas)\b",
        folded,
    ):
        return True
    return None


def _extract_watermark(raw: str, folded: str) -> dict | None:
    """Extrai só os campos de assinatura citados. None = não falou disso."""
    wm_off = re.search(
        r"\b(?:sem|tira|tirar|remove|remover|desativa|desativar|desligar|"
        r"desliga|dispensa|dispensar|nao quero|nao precisa)\s+"
        r"(?:a\s+|o\s+|de\s+)?(?:assinatura|marca(?:\s+d.agua)?|watermark|"
        r"locucao|vinheta|jingle|tag|voz)\b",
        folded,
    )
    if wm_off:
        return {"enabled": False, "positions": []}

    voice_command = bool(
        re.search(r"\bvoz\b", folded)
        and (
            re.search(
                r"\b(?:feminina|masculina|grave|aguda|portugues|eco|reverb|"
                r"radio|volume|efeitos?|locutor)\b",
                folded,
            )
            or re.search(
                r"\b(?:coloca|colocar|poe|por|muda|mudar|troca|trocar|"
                r"ativa|ativar|desativa|desativar|aumenta|aumentar|diminui|"
                r"diminuir|abaixa|abaixar)\b",
                folded,
            )
        )
    )
    wm_word = bool(re.search(
        r"\b(?:assinatura|marca(?:\s+d.agua)?|watermark|locucao|vinheta|"
        r"jingle|tag)\b",
        folded,
    )) or voice_command or bool(re.search(r"\bvolume\b", folded))

    position_hits = re.findall(
        r"\b(meio|metade|inicio|comeco|primeira|primeiro|abertura|fim|"
        r"final|ultima|ultimo|encerramento)\b",
        folded,
    )
    # "com Lucas CDs no meio" é assinatura mesmo sem a palavra "assinatura".
    casual = bool(position_hits and re.search(r"\bcom\s+\S", folded))
    speech_cmd = bool(
        position_hits and re.search(r"\b(?:fala|falando|diz|dizendo)\b", folded)
    )
    if not (wm_word or casual or speech_cmd):
        return None

    text = ""

    quoted = re.search(r"[\"“”]([^\"“”]{2,60})[\"“”]", raw)
    if quoted:
        candidate = _clean_text(quoted.group(1))
        if _valid_wm_text(candidate):
            text = candidate

    if not text:
        patterns = [
            r"(?:assinatura|marca(?:\s+d[’' ]?[aá]gua)?|watermark|locucao|"
            r"locução|vinheta|jingle|tag)\s*(?:de|do|da|dos|das|com|:|=)?\s*"
            r"([^,.;]{2,60}?)(?=\s+(?:no|na|em|a cada|com volume|volume|voz|"
            r"repet|por|para|$))",
            r"\bcom\s+(?:a\s+)?(?:voz\s+(?:de|do|da)\s+)?"
            r"([^,.;]{2,60}?)\s+(?:no|na)\s+(?:meio|metade|inicio|comeco|"
            r"primeira|primeiro|fim|final|ultima|ultimo)\b",
            r"\b(?:voz|locucao|locução|falando|fala|dizendo|diz)\s+"
            r"(?:de|do|da|:)?\s*[\"“”']?([^,.;\"“”']{2,60})",
        ]
        for pattern in patterns:
            match = re.search(pattern, raw, flags=re.IGNORECASE)
            if not match:
                continue
            candidate = _clean_text(match.group(1))
            candidate = re.split(
                r"\s+(?:no|na|em)\s+(?:meio|metade|inicio|comeco|primeira|"
                r"primeiro|fim|final|ultima|ultimo)\b",
                candidate,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip()
            candidate = re.sub(
                r"\s+(?:a cada|com volume|volume|voz|repet\w*)\b.*$",
                "",
                candidate,
                flags=re.IGNORECASE,
            ).strip()
            if _valid_wm_text(candidate):
                text = candidate
                break

    wm: dict[str, Any] = {"enabled": True}
    if text:
        wm["text"] = text
    else:
        wm["text"] = DEFAULT_WATERMARK_TEXT

    positions: list[str] = []
    pos_map = {
        "meio": "middle",
        "metade": "middle",
        "inicio": "start",
        "comeco": "start",
        "primeira": "start",
        "primeiro": "start",
        "abertura": "start",
        "fim": "end",
        "final": "end",
        "ultima": "end",
        "ultimo": "end",
        "encerramento": "end",
    }
    for word in position_hits:
        pos = pos_map.get(_fold(word))
        if pos and pos not in positions:
            positions.append(pos)
    if positions:
        wm["positions"] = positions
        wm["position"] = positions[0]

    repeat = re.search(
        r"\ba cada\s+(\d{1,3})\s*(minuto|minutos|segundo|segundos)\b",
        folded,
    )
    if repeat:
        value = int(repeat.group(1))
        wm["repeat_every"] = value * 60 if repeat.group(2).startswith("minuto") else value

    repeat_count = re.search(
        r"\b(\d{1,2})\s*(?:vezes|repeti\w*)\b|\brepetir\s+(\d{1,2})\b",
        folded,
    )
    if repeat_count:
        value = repeat_count.group(1) or repeat_count.group(2)
        wm["repeat_count"] = max(1, min(50, int(value)))

    volume = re.search(
        r"\bvolume\s*(?:de|em|no|a)?\s*(\d{1,3})\s*(?:%|por cento)?\b",
        folded,
    )
    if not volume:
        volume = re.search(r"\b(\d{1,3})\s*(?:%|por cento)\s*(?:de\s+)?volume\b", folded)
    if volume:
        wm["volume"] = round(max(0.05, min(1.0, int(volume.group(1)) / 100.0)), 2)
    elif re.search(r"\b(?:bem baixinho|bem baixo|baixinho|discreto)\b", folded):
        wm["volume"] = 0.2
    elif re.search(r"\b(?:no talo|bem alto|bem forte|mais alto|aumenta(?:r)? o volume)\b", folded):
        wm["volume"] = 0.9
    elif re.search(r"\b(?:mais baixo|diminui(?:r)? o volume|abaixa(?:r)? o volume)\b", folded):
        wm["volume"] = 0.25

    effects: list[str] = []
    if re.search(r"\b(?:sem efeitos?|voz limpa|natural|sem eco|sem reverb)\b", folded):
        wm["effects"] = []
    else:
        if re.search(r"\beco\b", folded):
            effects.append("echo")
        if re.search(r"\breverb\b|\bcaverna\b|\bambiencia\b", folded):
            effects.append("reverb")
        if re.search(r"\b(?:voz grave|grave|grossa|encorpada)\b", folded):
            effects.append("deep")
        if re.search(r"\b(?:radio|locutor|locucao de radio)\b", folded):
            effects.append("radio")
        if effects:
            wm["effects"] = effects

    if re.search(r"\bfeminina\b|\bvoz de mulher\b|\bmulher\b", folded):
        wm["voice"] = "female"
    elif re.search(r"\b(?:ultra grave|super grave|bem grave|muito grave)\b", folded):
        wm["voice"] = "ultra"
    elif re.search(r"\b(?:voz masculina|voz de homem|homem|masculina)\b", folded):
        wm["voice"] = "deep"
    elif re.search(r"\b(?:em portugues|voz brasileira|sotaque brasileiro|voz pt)\b", folded):
        wm["voice"] = "pt"

    return wm


def _looks_like_music(value: str) -> bool:
    low = _fold(value)
    if not low:
        return True
    if re.search(r"\b(?:musicas?|faixas?|playlist|album|mp3|m4a|kbps|"
                 r"forro|sertanejo|funk|gospel|pagode|samba|rock|pop|"
                 r"rap|trap|eletronica|axe|mpb|reggae)\b", low):
        return True
    return not re.search(r"[a-z]", low)


def _valid_wm_text(value: str) -> bool:
    low = _fold(_clean_text(value))
    if not low or len(value) > 60:
        return False
    if _looks_like_music(value):
        return False
    if re.fullmatch(
        r"(?:no|na|em|ao|com|a|o)?\s*(?:meio|metade|inicio|comeco|primeira|"
        r"primeiro|abertura|fim|final|ultima|ultimo|encerramento)",
        low,
    ):
        return False
    if low in {
        "a", "o", "as", "os", "de", "do", "da", "com", "sem", "voz",
        "assinatura", "marca", "marca d agua", "watermark", "vinheta",
        "jingle", "tag", "locucao", "volume",
    }:
        return False
    descriptor_words = {
        "bem", "muito", "super", "ultra", "mais", "grave", "aguda",
        "agudo", "feminina", "feminino", "masculina", "masculino",
        "portugues", "eco", "reverb", "radio", "locutor", "locucao",
        "efeito", "efeitos", "volume", "voz", "de", "do", "da", "com",
        "e", "no", "na", "em",
    }
    if all(word in descriptor_words for word in low.split()):
        return False
    return True


def _strip_watermark(raw: str, wm: dict | None) -> str:
    if not wm:
        return raw
    text = raw
    if wm.get("text") and wm.get("enabled"):
        text = re.sub(re.escape(str(wm["text"])), " ", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\b(?:assinatura|marca|watermark|locucao|locução|vinheta|jingle|"
        r"tag|voz|fala|falando|diz|dizendo)\b",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\bd\s*[’' ]?\s*[aá]gua\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\b(?:meio|metade|inicio|comeco|primeira|primeiro|abertura|fim|"
        r"final|ultima|ultimo|encerramento)\b",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\ba cada\s+\d{1,3}\s*(?:minuto|minutos|segundo|segundos)\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\bvolume\b\s*(?:de|em|no|a)?\s*\d{1,3}\s*(?:%|por cento)?", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(?:eco|reverb|efeitos?|radio|locutor)\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\b\d{1,2}\s*vezes\b", " ", text, flags=re.IGNORECASE)
    return text


def _extract_free_query(
    raw: str,
    folded: str,
    wm: dict | None,
    quantity: int | None = None,
) -> str:
    clean = _strip_watermark(raw, wm)
    clean = _fold(clean)
    if quantity:
        clean = re.sub(rf"\b{int(quantity)}\b", " ", clean)

    for aliases, _label in GENRE_RULES:
        for alias in aliases:
            clean = re.sub(r"\b" + re.escape(alias) + r"\b", " ", clean)
    for aliases, _label in MOOD_RULES:
        for alias in aliases:
            clean = re.sub(r"\b" + re.escape(alias) + r"\b", " ", clean)
    for aliases, _label in REGION_RULES:
        for alias in aliases:
            clean = re.sub(r"\b" + re.escape(alias) + r"\b", " ", clean)
    for aliases, _label in ERA_RULES:
        for alias in aliases:
            clean = re.sub(r"\b" + re.escape(alias) + r"\b", " ", clean)

    clean = re.sub(
        rf"\b\d{{1,3}}\s*(?:{'|'.join(_MUSIC_NOUNS)})\b", " ", clean
    )
    clean = re.sub(rf"\b(?:{'|'.join(_MUSIC_NOUNS)})\b", " ", clean)
    clean = re.sub(
        r"\b(?:mp3|m4a|aac|opus|flac|wav|128|192|256|320|kbps|k)\b", " ", clean
    )
    clean = re.sub(
        r"\b(?:sem|tira|tirar|remove|remover|desativa|desligar|desliga)\s+"
        r"(?:a\s+)?(?:numeracao|numero|numeros)\b",
        " ",
        clean,
    )
    clean = re.sub(
        r"\b(?:numerar|numerada|numeradas|numerado|numerados|numeracao|"
        r"com numero|com numeros|numero das faixas|ordenar as faixas)\b",
        " ",
        clean,
    )
    # números soltos que não fazem parte de um nome artístico
    clean = re.sub(r"\b(?:128|192|256|320)\b", " ", clean)
    clean = re.sub(r"\b(?:meia duzia|uma? duzia|duzia)\b", " ", clean)
    clean = re.sub(r"\b(?:poucas?|algumas?|bastante|todos?|todas?|tudo|inteira|completa)\b", " ", clean)

    words = []
    for word in re.split(r"\s+", clean):
        word = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", word)
        if word and word not in _STOPWORDS and len(word) > 1:
            words.append(word)
    clean = " ".join(words).strip()
    clean = re.sub(r"\s+", " ", clean)
    return clean[:80]


def _extract(text: str) -> dict[str, Any]:
    """Devolve só o que foi dito, sem herdar contexto."""
    raw = re.sub(r"\s+", " ", (text or "").strip())[:400]
    folded = _fold(raw)

    quantity, capped, quantity_explicit = _extract_quantity(folded)
    genre = _match_rule(folded, GENRE_RULES)
    mood = _match_rule(folded, MOOD_RULES)
    region = _match_rule(folded, REGION_RULES)
    era = _match_rule(folded, ERA_RULES)
    if genre == "clássica" and era == "clássicas":
        era = None
    fmt = _extract_format(folded)
    quality = _extract_quality(folded)
    tracknum = _extract_tracknum(folded)
    watermark = _extract_watermark(raw, folded)
    free_query = _extract_free_query(
        raw, folded, watermark, quantity if quantity_explicit else None
    )

    # "e gospel?" / "agora antigas" são refinamentos, não uma busca nova.
    if free_query and len(free_query) <= 2:
        free_query = ""

    notes: list[str] = []
    if capped:
        notes.append(f"Limitei a {MAX_QUANTITY} faixas (máximo do site).")

    return {
        "quantity": quantity,
        "quantity_explicit": quantity_explicit,
        "format": fmt,
        "quality": quality,
        "tracknum": tracknum,
        "watermark": watermark,
        "genre": genre,
        "mood": mood,
        "region": region,
        "era": era,
        "free_query": free_query or None,
        "notes": notes,
        "folded": folded,
        "raw": raw,
    }


# ---------------------------------------------------------------------------
# Plano
# ---------------------------------------------------------------------------

def default_watermark() -> dict[str, Any]:
    return {
        "enabled": False,
        "text": DEFAULT_WATERMARK_TEXT,
        "position": "middle",
        "positions": ["middle"],
        "volume": 0.45,
        "effects": [],
        "voice": "deep",
        "repeat_every": 0,
        "repeat_count": 0,
    }


def _compose_query(plan: dict) -> str:
    if plan.get("free_query"):
        parts = [plan["free_query"]]
        if plan.get("region"):
            parts.append(plan["region"])
        if plan.get("era"):
            parts.append(plan["era"])
        return " ".join(p for p in parts if p).strip()
    parts = [
        plan.get("genre"),
        plan.get("mood"),
        plan.get("region"),
        plan.get("era"),
    ]
    return " ".join(p for p in parts if p).strip()


def normalize_plan(plan: dict | None) -> dict[str, Any]:
    """Sanitiza um plano vindo do cliente antes de executar qualquer coisa."""
    source = plan if isinstance(plan, dict) else {}

    try:
        quantity = _clamp_quantity(int(source.get("quantity") or DEFAULT_QUANTITY))
    except (TypeError, ValueError):
        quantity = DEFAULT_QUANTITY

    fmt = str(source.get("format") or DEFAULT_FORMAT).lower()
    if fmt not in _FORMATS.values():
        fmt = DEFAULT_FORMAT

    try:
        quality = int(source.get("quality") or DEFAULT_QUALITY)
    except (TypeError, ValueError):
        quality = DEFAULT_QUALITY
    if quality not in _QUALITIES:
        quality = DEFAULT_QUALITY

    wm_src = source.get("watermark") if isinstance(source.get("watermark"), dict) else {}
    wm = default_watermark()
    wm["enabled"] = bool(wm_src.get("enabled"))
    text = str(wm_src.get("text") or DEFAULT_WATERMARK_TEXT).strip()[:60]
    wm["text"] = text or DEFAULT_WATERMARK_TEXT

    positions = wm_src.get("positions")
    if not isinstance(positions, list):
        positions = [wm_src.get("position") or "middle"]
    clean_positions: list[str] = []
    for pos in positions:
        pos = str(pos or "").lower()
        if pos in _POSITIONS and pos not in clean_positions:
            clean_positions.append(pos)
    if not clean_positions:
        clean_positions = ["middle"]
    wm["positions"] = clean_positions
    wm["position"] = clean_positions[0]

    try:
        wm["volume"] = round(max(0.0, min(1.0, float(wm_src.get("volume", 0.45)))), 2)
    except (TypeError, ValueError):
        wm["volume"] = 0.45

    effects = wm_src.get("effects")
    if isinstance(effects, list):
        wm["effects"] = [e for e in _WM_EFFECTS if e in effects]
    else:
        wm["effects"] = []

    voice = str(wm_src.get("voice") or "deep")
    wm["voice"] = voice if voice in _VOICES else "deep"

    try:
        wm["repeat_every"] = max(0.0, min(900.0, float(wm_src.get("repeat_every") or 0)))
    except (TypeError, ValueError):
        wm["repeat_every"] = 0.0
    try:
        wm["repeat_count"] = max(0, min(100, int(wm_src.get("repeat_count") or 0)))
    except (TypeError, ValueError):
        wm["repeat_count"] = 0

    out = {
        "quantity": quantity,
        "format": fmt,
        "quality": quality,
        "tracknum": bool(source.get("tracknum")),
        "watermark": wm,
        "query": str(source.get("query") or "").strip()[:120],
        "genre": source.get("genre") or None,
        "mood": source.get("mood") or None,
        "region": source.get("region") or None,
        "era": source.get("era") or None,
        "free_query": source.get("free_query") or None,
        "notes": list(source.get("notes") or []),
    }
    if not out["query"]:
        out["query"] = _compose_query(out)
    if not out["query"]:
        out["query"] = "forró"
    return out


def settings_from_plan(plan: dict | None) -> dict[str, Any]:
    """Converte o plano do Flow nas configurações que o motor entende."""
    p = normalize_plan(plan)
    return {
        "format": p["format"],
        "quality": p["quality"],
        "tracknum": p["tracknum"],
        "watermark": p["watermark"],
        "limit": p["quantity"],
    }


def _merge_watermark(base: dict, fresh: dict | None) -> dict[str, Any]:
    wm = default_watermark()
    if isinstance(base, dict):
        wm.update(base)
    if not fresh:
        return wm

    for key in ("enabled", "text", "volume", "voice", "repeat_every", "repeat_count"):
        if key in fresh:
            wm[key] = fresh[key]

    if "positions" in fresh:
        positions = fresh.get("positions") or []
        if not positions and wm.get("enabled"):
            positions = [fresh.get("position") or wm.get("position") or "middle"]
        wm["positions"] = positions
        wm["position"] = positions[0] if positions else "middle"
    elif fresh.get("enabled") and not wm.get("positions"):
        wm["positions"] = ["middle"]
        wm["position"] = "middle"

    if "effects" in fresh:
        wm["effects"] = fresh["effects"]

    if wm.get("enabled") and not wm.get("text"):
        wm["text"] = DEFAULT_WATERMARK_TEXT
    if wm.get("enabled") and not wm.get("positions"):
        wm["positions"] = ["middle"]
        wm["position"] = "middle"
    return wm


def _build_plan(partial: dict, base: dict | None) -> dict[str, Any]:
    base_plan = normalize_plan(base) if base else None

    quantity = partial.get("quantity")
    if quantity is None:
        quantity = base_plan["quantity"] if base_plan else DEFAULT_QUANTITY

    fmt = partial.get("format")
    if fmt is None:
        fmt = base_plan["format"] if base_plan else DEFAULT_FORMAT

    quality = partial.get("quality")
    if quality is None:
        quality = base_plan["quality"] if base_plan else DEFAULT_QUALITY

    tracknum = partial.get("tracknum")
    if tracknum is None:
        tracknum = base_plan["tracknum"] if base_plan else False

    new_genre = partial.get("genre")
    new_mood = partial.get("mood")
    new_region = partial.get("region")
    new_era = partial.get("era")
    new_free = partial.get("free_query")

    if base_plan:
        if new_genre:
            # "e gospel?" troca o estilo, mas mantém época, quantidade,
            # formato e assinatura que já estavam combinados.
            genre = new_genre
            mood = new_mood
            region = new_region
            era = new_era or base_plan.get("era")
            free_query = None
        elif new_free:
            # Artista/tema novo: não mistura com o gênero anterior.
            genre = None
            mood = new_mood
            region = new_region
            era = new_era
            free_query = new_free
        else:
            genre = base_plan.get("genre")
            mood = new_mood or base_plan.get("mood")
            region = new_region or base_plan.get("region")
            era = new_era or base_plan.get("era")
            free_query = base_plan.get("free_query")
    else:
        genre = new_genre
        mood = new_mood
        region = new_region
        era = new_era
        free_query = new_free

    notes = list(partial.get("notes") or [])
    if base_plan and base_plan.get("notes"):
        for note in base_plan["notes"]:
            if note not in notes and "Limitei" not in note:
                notes.append(note)

    wm_base = base_plan["watermark"] if base_plan else default_watermark()
    watermark = _merge_watermark(wm_base, partial.get("watermark"))
    watermark = normalize_plan({"watermark": watermark})["watermark"]

    plan = {
        "quantity": _clamp_quantity(int(quantity)),
        "format": fmt,
        "quality": quality,
        "tracknum": bool(tracknum),
        "watermark": watermark,
        "genre": genre,
        "mood": mood,
        "region": region,
        "era": era,
        "free_query": free_query,
        "notes": notes,
    }
    plan["query"] = _compose_query(plan) or "forró"
    return normalize_plan(plan)


def parse(text: str, defaults: dict | None = None) -> dict[str, Any]:
    """Compatível com a API antiga: transforma a frase em um plano."""
    partial = _extract(text)
    base = None
    if defaults:
        base = normalize_plan({
            "quantity": defaults.get("quantity"),
            "format": defaults.get("format"),
            "quality": defaults.get("quality"),
            "tracknum": defaults.get("tracknum"),
            "watermark": defaults.get("watermark"),
        })
    return _build_plan(partial, base)


# ---------------------------------------------------------------------------
# Candidatos
# ---------------------------------------------------------------------------

def _score(result: dict, plan: dict) -> float:
    title = _fold(f"{result.get('title') or ''} {result.get('subtitle') or ''}")
    tokens = [t for t in _fold(plan.get("query") or "").split() if len(t) > 2]
    score = sum(3.0 for token in tokens if token in title)
    count = int(result.get("track_count") or 0)
    qty = int(plan.get("quantity") or DEFAULT_QUANTITY)
    if count >= qty:
        score += 2.0
    else:
        score -= 2.5
    score -= min(abs(count - qty), 400) / 400.0
    if result.get("type") == "playlist":
        score += 1.0
    return score


def _clean_candidate(result: dict) -> dict:
    return {
        "id": result.get("id"),
        "type": result.get("type") or "playlist",
        "title": result.get("title") or result.get("name") or "Playlist",
        "subtitle": result.get("subtitle") or "",
        "cover": result.get("cover") or result.get("thumb"),
        "track_count": result.get("track_count") or 0,
        "uri": result.get("uri") or "",
        "url": result.get("url") or "",
    }


def _search_playlists(plan: dict) -> list[dict]:
    queries: list[str] = [plan.get("query") or "forró"]
    fallbacks: list[str] = []
    if plan.get("genre"):
        fallbacks.append(plan["genre"])
        if plan.get("region"):
            fallbacks.append(f"{plan['genre']} {plan['region']}")
    if plan.get("free_query"):
        fallbacks.append(plan["free_query"])
    for query in fallbacks:
        if query and query not in queries:
            queries.append(query)

    for query in queries:
        try:
            results = search_api.search(query, kinds=("playlist",), limit=20)
        except search_api.SearchError as exc:
            log.warning("Flow: busca falhou (%s): %s", query, exc)
            continue
        if results:
            if query != queries[0]:
                plan.setdefault("notes", []).append(
                    f"Ampliei a busca para “{query}” para achar opções."
                )
            return results
    return []


def find_candidates(plan: dict, limit: int = 3) -> list[dict]:
    """Busca playlists boas para o pedido. Playlists grandes são aceitas:
    o motor baixa só a quantidade pedida."""
    plan = normalize_plan(plan)
    try:
        results = _search_playlists(plan)
    except Exception:  # noqa: BLE001
        log.exception("Flow: busca inesperada falhou")
        return []
    if not results:
        return []

    pool = [
        r for r in results
        if isinstance(r, dict) and r.get("track_count") and r.get("uri")
    ]
    if not pool:
        return []

    qty = int(plan["quantity"])
    good = [r for r in pool if int(r["track_count"]) >= qty]
    if not good:
        good = list(pool)
    good.sort(key=lambda r: _score(r, plan), reverse=True)

    seen: set[str] = set()
    picked: list[dict] = []
    for result in good:
        uri = str(result.get("uri") or "")
        if not uri or uri in seen:
            continue
        seen.add(uri)
        picked.append(_clean_candidate(result))
        if len(picked) >= limit:
            break
    return picked


# ---------------------------------------------------------------------------
# Descrição
# ---------------------------------------------------------------------------

_POSITION_LABEL = {
    "start": "no início",
    "middle": "no meio",
    "end": "no fim",
}
_EFFECT_LABEL = {
    "echo": "eco",
    "reverb": "reverb",
    "deep": "voz grave",
    "radio": "efeito rádio",
}
_VOICE_LABEL = {
    "deep": "voz grave",
    "ultra": "voz muito grave",
    "pt": "voz em português",
    "female": "voz feminina",
}


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _describe_style(plan: dict) -> str:
    parts: list[str] = []
    if plan.get("genre"):
        parts.append(plan["genre"])
    elif plan.get("free_query"):
        parts.append(f"“{plan['free_query']}”")
    if plan.get("mood"):
        parts.append(plan["mood"])
    if plan.get("region"):
        parts.append(plan["region"])
    if plan.get("era"):
        parts.append(plan["era"])
    return " ".join(parts)


def _describe_watermark(wm: dict, short: bool = False) -> str:
    if not wm or not wm.get("enabled"):
        return ""
    positions = wm.get("positions") or [wm.get("position") or "middle"]
    where = " e ".join(_POSITION_LABEL.get(pos, pos) for pos in positions)
    text = f"assinatura “{wm.get('text') or DEFAULT_WATERMARK_TEXT}”"
    if where:
        text += f" {where}"
    if not short:
        volume = int(round(float(wm.get("volume") or 0.45) * 100))
        if abs(volume - 45) >= 1:
            text += f", volume {volume}%"
        effects = wm.get("effects") or []
        if effects:
            text += ", " + ", ".join(_EFFECT_LABEL.get(e, e) for e in effects)
        if wm.get("voice") and wm["voice"] != "deep":
            text += f", {_VOICE_LABEL.get(wm['voice'], wm['voice'])}"
        repeat_every = float(wm.get("repeat_every") or 0)
        if repeat_every:
            if repeat_every % 60 == 0:
                text += f", a cada {int(repeat_every // 60)} min"
            else:
                text += f", a cada {int(repeat_every)} s"
        if wm.get("repeat_count"):
            text += f", até {wm['repeat_count']} vezes"
    return text


def describe(plan: dict) -> str:
    """Frase natural com o plano completo (sem ponto final)."""
    plan = normalize_plan(plan)
    text = _plural(int(plan["quantity"]), "faixa", "faixas")
    style = _describe_style(plan)
    if style:
        text += f" de {style}"
    text += f", em {plan['format'].upper()} {plan['quality']} kbps"
    if plan.get("tracknum"):
        text += ", numeradas"
    wm_text = _describe_watermark(plan["watermark"])
    if wm_text:
        text += f", com a {wm_text}"
    return text


def describe_settings(plan: dict) -> str:
    """Resumo curto das configurações (para comandos de ajuste)."""
    plan = normalize_plan(plan)
    parts = [f"{plan['format'].upper()} {plan['quality']} kbps"]
    if plan["tracknum"]:
        parts.append("faixas numeradas")
    wm_text = _describe_watermark(plan["watermark"], short=False)
    parts.append(wm_text if wm_text else "assinatura desligada")
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# Intenções de conversa
# ---------------------------------------------------------------------------

def _is_greeting(folded: str) -> bool:
    clean = re.sub(r"[^a-z ]", " ", folded)
    clean = re.sub(r"\s+", " ", clean).strip()
    return bool(re.fullmatch(
        r"(?:oi|ola|opa|e ai|eai|bom dia|boa tarde|boa noite|salve|hey|"
        r"hello|tudo bem|tudo bom|beleza|fala ai|fala tu)",
        clean,
    ))


def _is_help(folded: str) -> bool:
    return bool(re.search(
        r"\b(?:ajuda|me ajuda|como funciona|o que voce faz|o que voce sabe|"
        r"o que posso|quais comandos|comandos|me ensina|instrucoes|"
        r"como usar|o que da pra fazer)\b",
        folded,
    ))


def _is_status(folded: str) -> bool:
    return bool(re.search(
        r"\b(?:andamento|quanto falta|como esta|como ta|status|progresso|"
        r"ta baixando|esta baixando|terminou|acabou|finalizou|ja baixou|"
        r"como ficou|deu certo)\b",
        folded,
    ))


def _is_cancel(folded: str) -> bool:
    return bool(re.search(
        r"\b(?:cancela|cancelar|cancelamento|para o download|pare o download|"
        r"para tudo|pare tudo|stop|deixa pra depois|deixa para depois|"
        r"esquece|nao quero mais)\b",
        folded,
    ))


def _is_more(folded: str) -> bool:
    clean = re.sub(r"[^a-z ]", " ", folded)
    clean = re.sub(r"\s+", " ", clean).strip()
    return bool(re.search(
        r"\b(?:mais opcoes|mais resultados|outras opcoes|outros resultados|"
        r"tem mais|tem outras|mais alguma|mais algum|outra playlist|"
        r"outras playlists|mais playlists|quero mais|mostra mais|ver mais|"
        r"proximas|proximos)\b",
        clean,
    )) or clean in ("mais", "outra", "outras", "opcoes")


def _ordinal_index(folded: str, count: int) -> int | None:
    if count <= 0:
        return None
    if re.search(r"\b(?:ultima|ultimo|a de baixo|a ultima)\b", folded):
        return min(count - 1, MAX_CANDIDATES - 1)
    if re.search(r"\b(?:penultima|penultimo)\b", folded):
        return max(0, count - 2)
    if re.search(r"\b(?:a maior|maior playlist|com mais faixas|que tem mais)\b", folded):
        return -2
    if re.search(r"\b(?:a menor|menor playlist|com menos faixas|que tem menos)\b", folded):
        return -3

    for word in re.findall(r"\b([a-z0-9]+)\b", folded):
        if word in _ORDINALS:
            index = _ORDINALS[word]
            if index < count:
                return index

    match = re.search(r"\b(?:opcao|numero|número|item|alternativa)\s*(\d{1,2})\b", folded)
    if match:
        index = int(match.group(1)) - 1
        if 0 <= index < count:
            return index
    return None


def _select_candidate(folded: str, candidates: list[dict], current: int | None) -> int | None:
    if not candidates:
        return None
    if re.search(r"\b(?:essa|esse|esta|este|dessa|desse|nela|nele|essa ai|essa mesmo|essa mesma)\b", folded):
        return current if current is not None and current < len(candidates) else 0
    index = _ordinal_index(folded, len(candidates))
    if index in (-2, -3):
        scored = list(enumerate(candidates))
        if index == -2:
            scored.sort(key=lambda item: int(item[1].get("track_count") or 0), reverse=True)
        else:
            scored.sort(key=lambda item: int(item[1].get("track_count") or 0))
        return scored[0][0]
    return index


def _has_start_verb(folded: str) -> bool:
    return _has(folded, _START_VERBS)


def _has_music_signal(partial: dict) -> bool:
    return bool(
        partial.get("genre")
        or partial.get("mood")
        or partial.get("region")
        or partial.get("era")
        or partial.get("free_query")
        or partial.get("quantity_explicit")
    )


def _looks_like_settings(partial: dict) -> bool:
    if _has_music_signal(partial):
        return False
    folded = partial["folded"]
    return bool(
        partial.get("format")
        or partial.get("quality")
        or partial.get("tracknum") is not None
        or partial.get("watermark")
        or _has(folded, _SETTING_WORDS)
    )


def _suggestions(plan: dict, candidates: list[dict], selected: int | None, intent: str) -> list[str]:
    if intent == "greeting":
        return ["20 músicas de forró", "Gospel com assinatura", "Como funciona?", "Ajuda"]
    if intent == "help":
        return ["20 forró em MP3 320", "40 gospel com assinatura", "Mais opções"]

    items: list[str] = []
    if candidates:
        if selected is not None and selected < len(candidates):
            items.append(f"Baixar a {_ordinal_word(selected)}")
        else:
            items.append("Baixar a primeira")
        items.append("Mais opções")
    if plan.get("watermark", {}).get("enabled"):
        items.append("Sem assinatura")
    else:
        items.append("Com assinatura no meio")
    if plan.get("format") == "mp3" and plan.get("quality") == 320:
        items.append("Mudar para M4A")
    else:
        items.append("Mudar para MP3 320")
    if intent == "settings":
        qty = int(plan.get("quantity") or DEFAULT_QUANTITY)
        items.insert(0, f"Buscar {_plural(qty, 'faixa', 'faixas')}")
    if len(items) < 3:
        items.append("Ajuda")
    # sem duplicatas, no máximo 4
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out[:4]


def _ordinal_word(index: int) -> str:
    words = ["primeira", "segunda", "terceira", "quarta", "quinta", "sexta"]
    return words[index] if 0 <= index < len(words) else f"{index + 1}ª"


def _reply_music(plan: dict, candidates: list[dict]) -> str:
    base = describe(plan)
    if not candidates:
        return (
            f"Entendi: {base}. Mas não achei playlists boas para isso agora. "
            "Tente um gênero mais amplo, outra quantidade ou escreva o nome de um artista."
        )
    first = candidates[0]
    count = int(first.get("track_count") or 0)
    extra = ""
    if count and count > plan["quantity"]:
        extra = f" (ela tem {count} faixas; eu baixo só {plan['quantity']})"
    elif count:
        extra = f" ({_plural(count, 'faixa', 'faixas')})"
    options = _plural(len(candidates), "opção", "opções")
    return (
        f"Entendi: {base}. Achei {options} — a primeira é "
        f"“{first.get('title')}”{extra}. Escolha uma ou diga “baixa a segunda”."
    )


def _reply_help() -> str:
    return (
        "Sou o Flow, o cérebro do AudioFlow. Eu entendo o pedido e já preparo o download.\n"
        "• “40 músicas de forró nordestino atualizadas, MP3 320”\n"
        "• “20 gospel com Lucas CDs no meio e no fim”\n"
        "• “a segunda”, “baixa a primeira”, “mais opções”\n"
        "• “muda pra M4A 256”, “sem assinatura”, “volume 60%”, “voz feminina”\n"
        "Depois de escolher, acompanhe a fila aqui no site."
    )


def _reply_greeting(plan: dict) -> str:
    style = _describe_style(plan)
    if style:
        tail = f" Quer que eu continue com {style}?"
    else:
        tail = ""
    return (
        "Oi! Eu sou o Flow, seu assistente de música. "
        "Diga quantas faixas, o estilo e como quer a assinatura — eu cuido do resto."
        + tail
    )


def _reply_status(live: dict | None, plan: dict) -> str:
    if live and live.get("busy"):
        name = live.get("name") or "sua seleção"
        done = int(live.get("done") or 0)
        total = int(live.get("total") or 0)
        pct = int(live.get("percent") or 0)
        if total:
            return f"Estou baixando “{name}”: {done} de {total} faixas ({pct}%)."
        return f"Estou baixando “{name}” agora. Já concluí {done} faixa(s)."
    if live and live.get("files"):
        return (
            f"O último download terminou com {int(live['files'])} arquivo(s). "
            "Os arquivos e o ZIP estão logo abaixo no site."
        )
    base = describe(plan)
    return f"Nenhum download em andamento agora. Meu plano atual é: {base}."


def _reply_settings(plan: dict, candidates: list[dict], selected: int | None) -> str:
    text = f"Ajustado: {describe_settings(plan)}."
    if candidates:
        if selected is not None and selected < len(candidates):
            text += f" A opção escolhida continua sendo “{candidates[selected].get('title')}”."
            text += f" Diga “baixa a {_ordinal_word(selected)}” quando quiser."
        else:
            text += " As playlists que achei continuam abaixo; escolha uma quando quiser."
    else:
        text += (
            f" Agora me diga o estilo — por exemplo, “buscar "
            f"{_plural(int(plan['quantity']), 'faixa', 'faixas')} de forró”."
        )
    return text


def _reply_start(plan: dict, candidate: dict, started: dict | None, error: str | None = None) -> str:
    title = candidate.get("title") or "playlist escolhida"
    count = int(candidate.get("track_count") or 0)
    detail = f"“{title}”"
    if count:
        detail += f" ({count} faixas)"
    if error:
        return f"Não consegui iniciar {detail}: {error}"
    if started and started.get("job_id"):
        return (
            f"Fechado! {describe(plan)}. Baixando agora {detail}. "
            "Acompanhe o progresso na fila do site."
        )
    return f"Fechado! {describe(plan)}. Vou baixar {detail}."


def _reply_select(plan: dict, candidate: dict, index: int) -> str:
    title = candidate.get("title") or "playlist escolhida"
    count = int(candidate.get("track_count") or 0)
    detail = f"“{title}”"
    if count:
        detail += f" ({count} faixas)"
    return (
        f"Escolhi a {_ordinal_word(index)} opção: {detail}. "
        f"O plano é {describe(plan)}. Posso baixar?"
    )


def _reply_more(plan: dict, candidates: list[dict], exhausted: bool) -> str:
    if exhausted:
        return (
            "Essas foram todas as playlists que encontrei para esse pedido. "
            "Quer que eu tente outro gênero ou uma quantidade diferente?"
        )
    return f"Aqui estão mais {_plural(len(candidates), 'opção', 'opções')}. Qual você quer?"


# ---------------------------------------------------------------------------
# Interpretador principal
# ---------------------------------------------------------------------------

def interpret(text: str, context: dict | None = None, live: dict | None = None) -> dict[str, Any]:
    """Interpreta uma mensagem e atualiza o contexto da conversa.

    Retorna ``intent``, ``reply``, ``plan``, ``candidates``, ``suggestions``
    e ``action`` (``start``/``cancel``) para o front-end/API executarem.
    """
    ctx = context if isinstance(context, dict) else {}
    raw = re.sub(r"\s+", " ", (text or "").strip())[:400]
    folded = _fold(raw)
    partial = _extract(raw)
    base_plan = ctx.get("plan") if isinstance(ctx.get("plan"), dict) else None
    shown: list[dict] = [c for c in (ctx.get("shown") or []) if isinstance(c, dict)]
    selected = ctx.get("selected")
    if not isinstance(selected, int) or selected < 0 or selected >= len(shown):
        selected = 0 if shown else None

    history = list(ctx.get("history") or [])
    history.append({"role": "user", "text": raw})
    ctx["history"] = history[-20:]

    def finish(intent: str, reply: str, plan: dict, candidates: list[dict],
               suggestions: list[str] | None = None, action: dict | None = None,
               extra: dict | None = None) -> dict[str, Any]:
        ctx["plan"] = plan
        ctx["shown"] = candidates
        ctx["selected"] = selected
        ctx["last_intent"] = intent
        history.append({"role": "assistant", "text": reply})
        result = {
            "intent": intent,
            "reply": reply,
            "plan": plan,
            "candidates": candidates,
            "selected": selected,
            "suggestions": suggestions if suggestions is not None else _suggestions(
                plan, candidates, selected, intent
            ),
            "action": action,
            "can_start": bool(candidates),
        }
        if extra:
            result.update(extra)
        return result

    # 1) Comandos globais — não dependem de playlists.
    if not raw:
        plan = _build_plan({}, base_plan)
        return finish("help", _reply_help(), plan, shown)

    if _is_cancel(folded):
        plan = _build_plan({}, base_plan)
        shown = []
        selected = None
        return finish(
            "cancel",
            "Pedi para cancelar o download. Se não havia nada rodando, está tudo certo.",
            plan,
            [],
            suggestions=["Buscar 20 músicas", "Ajuda"],
            action={"type": "cancel"},
        )

    if _is_greeting(folded):
        plan = _build_plan({}, base_plan)
        return finish("greeting", _reply_greeting(plan), plan, shown)

    if _is_help(folded):
        plan = _build_plan({}, base_plan)
        return finish("help", _reply_help(), plan, shown)

    if _is_status(folded):
        plan = _build_plan({}, base_plan)
        return finish("status", _reply_status(live, plan), plan, shown)

    if (
        not shown
        and not _has_music_signal(partial)
        and re.search(
            r"\b(?:primeira|primeiro|segunda|segundo|terceira|terceiro|"
            r"quarta|quarto|quinta|quinto|sexta|sexto|ultima|ultimo)\b",
            folded,
        )
    ):
        plan = _build_plan({}, base_plan)
        return finish(
            "unknown",
            "Ainda não tenho playlists para escolher. Me diga o estilo e a "
            "quantidade — por exemplo, “20 músicas de forró”.",
            plan,
            [],
            suggestions=["20 músicas de forró", "Mais opções", "Ajuda"],
        )

    # 2) "Mais opções" — avança no pool de candidatos.
    if _is_more(folded) and shown and not _has_music_signal(partial):
        pool = [c for c in (ctx.get("pool") or []) if isinstance(c, dict)]
        offset = int(ctx.get("offset") or 0)
        next_batch = pool[offset:offset + SHOWN_CANDIDATES]
        plan = _build_plan(partial, base_plan)
        if not next_batch:
            return finish(
                "more",
                _reply_more(plan, [], True),
                plan,
                shown,
                suggestions=["Outro gênero", "Mudar quantidade", "Ajuda"],
            )
        ctx["offset"] = offset + len(next_batch)
        selected = 0
        return finish(
            "more",
            _reply_more(plan, next_batch, False),
            plan,
            next_batch,
            suggestions=[
                f"Baixar a {_ordinal_word(0)}",
                "Mais opções",
                "Mudar para MP3 320",
                "Ajuda",
            ],
        )

    # 3) Seleção / início de download.
    if shown:
        index = _select_candidate(folded, shown, selected)
        start_verb = _has_start_verb(folded)
        music_signal = _has_music_signal(partial)

        # "baixa 20 gospel" é um pedido novo, não a seleção atual.
        if (index is not None or start_verb or re.fullmatch(r"\s*(sim|isso|pode|bora|vai)\s*", folded)) \
                and not (music_signal or partial.get("quantity_explicit")):
            plan = _build_plan(partial, base_plan)
            if index is None:
                index = selected if selected is not None else 0
            if index < 0 or index >= len(shown):
                index = 0
            selected = index
            chosen = shown[index]
            should_start = start_verb or bool(re.fullmatch(r"\s*(sim|isso|pode|bora|vai)\s*", folded))
            if should_start:
                return finish(
                    "start",
                    _reply_start(plan, chosen, None),
                    plan,
                    shown,
                    suggestions=["Acompanhar download", "Mais opções", "Ajuda"],
                    action={"type": "start", "playlist_uri": chosen.get("uri")},
                )
            return finish(
                "select",
                _reply_select(plan, chosen, index),
                plan,
                shown,
                suggestions=[
                    f"Baixar a {_ordinal_word(index)}",
                    "Mais opções",
                    "Mudar para MP3 320",
                    "Sem assinatura",
                ],
            )

    # 4) Ajustes de configuração sem pedir música nova.
    if _looks_like_settings(partial) and not _has_music_signal(partial):
        plan = _build_plan(partial, base_plan)
        return finish(
            "settings",
            _reply_settings(plan, shown, selected),
            plan,
            shown,
            suggestions=_suggestions(plan, shown, selected, "settings"),
        )

    # 5) Pedido musical novo (ou refinamento).
    if _has_music_signal(partial) or re.search(
        r"\b(?:musicas?|faixas?|playlist|baixar|buscar|busca|quero|toca|som)\b",
        folded,
    ):
        plan = _build_plan(partial, base_plan)
        candidates = find_candidates(plan, limit=MAX_CANDIDATES)
        if candidates:
            ctx["pool"] = candidates
            ctx["offset"] = SHOWN_CANDIDATES
            selected = 0
            shown_new = candidates[:SHOWN_CANDIDATES]
            return finish(
                "music",
                _reply_music(plan, shown_new),
                plan,
                shown_new,
                suggestions=[
                    "Baixar a primeira",
                    "Mais opções",
                    "Sem assinatura",
                    "Mudar para MP3 320",
                ],
            )
        return finish(
            "music",
            _reply_music(plan, []),
            plan,
            [],
            suggestions=["Outro gênero", "Mudar quantidade", "Ajuda"],
        )

    # 6) Números soltos depois de um plano viram quantidade.
    if base_plan and re.fullmatch(r"\s*(\d{1,2})\s*", folded):
        number = int(folded)
        if 1 <= number <= MAX_QUANTITY:
            plan = _build_plan({"quantity": number, "quantity_explicit": True}, base_plan)
            candidates = find_candidates(plan, limit=MAX_CANDIDATES)
            ctx["pool"] = candidates
            ctx["offset"] = SHOWN_CANDIDATES
            selected = 0
            shown_new = candidates[:SHOWN_CANDIDATES]
            return finish("music", _reply_music(plan, shown_new), plan, shown_new)

    # 7) Fallback: não entendi, mas mantenho o contexto.
    plan = _build_plan(partial, base_plan)
    return finish(
        "unknown",
        "Não entendi esse comando. Eu busco músicas, ajusto formato/assinatura e baixo a playlist escolhida. "
        "Diga “ajuda” para ver exemplos.",
        plan,
        shown,
        suggestions=["Ajuda", "20 músicas de forró", "Mais opções"],
    )


def reset_context(context: dict | None) -> None:
    """Limpa a conversa mantendo o objeto (usado por “recomeçar”)."""
    if not isinstance(context, dict):
        return
    context.clear()


__all__ = [
    "parse",
    "interpret",
    "reset_context",
    "find_candidates",
    "describe",
    "describe_settings",
    "normalize_plan",
    "settings_from_plan",
    "default_watermark",
    "MAX_QUANTITY",
]
