"""A dependency-free guess at whether a request is written in English.

The pilot planner is evaluated on English only, so a turn in another language
goes to the keyword path, whose model fallback was built for exactly that.
This only has to separate English from the languages operators actually use;
it is a vote of common function words, not a language identifier.

A message with no function words at all - "wghat si teh torqeu settign", an
alarm code, a part number - counts as English: the planner handles typos, and
a bare identifier is not another language.
"""

import re

_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)

_ENGLISH = frozenset(
    "the a an is are was what which when where why how do does did can could should "
    "this that these those of for to in on with and or my our me show list any last "
    "there have has been it its from".split()
)
_OTHER = frozenset(
    # Italian
    "il lo la gli le un una che di del della dei delle per con sono è qual quali "
    "quando dove perché come ultimo ultimi ordini macchina manutenzione allarme "
    # Spanish
    "el los las unos unas que de del para con es son cuál cuáles cuándo dónde "
    "por qué cómo máquina mantenimiento pedidos alarma "
    # French
    "le les une des du est sont quel quelle quand où pourquoi comment machine "
    "entretien commandes "
    # German
    "der die das ein eine ist sind welche wann wo warum wie und mit für maschine "
    "wartung bestellungen".split()
) - _ENGLISH


def likely_english(text: str) -> bool:
    words = [word.casefold() for word in _WORD.findall(text)]
    english = sum(word in _ENGLISH for word in words)
    other = sum(word in _OTHER for word in words)
    return other <= english
