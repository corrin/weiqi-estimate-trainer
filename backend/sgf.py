import re

SGF_COLS = 'abcdefghijklmnopqrs'
GTP_COLS = 'ABCDEFGHJKLMNOPQRST'
_S2G_COL = {SGF_COLS[i]: GTP_COLS[i] for i in range(19)}
_S2G_ROW = {SGF_COLS[i]: 19 - i for i in range(19)}


def sgf_to_gtp(s):
    if s in ('', 'tt'):
        return 'pass'
    return '{}{}'.format(_S2G_COL[s[0]], _S2G_ROW[s[1]])


def parse_moves(sgf_text):
    moves = []
    for m in re.finditer(r';(B|W)\[([a-z]{2}|tt|)\]', sgf_text):
        moves.append((m.group(1), sgf_to_gtp(m.group(2))))
    return moves


_RULES = {
    'chinese': 'chinese', 'japanese': 'japanese', 'korean': 'japanese',
    'aga': 'aga', 'new zealand': 'new-zealand', 'nz': 'new-zealand',
}


def parse_rules(sgf_text):
    """Game's scoring rules as a KataGo rules string. Unknown/missing -> japanese
    (most untagged games here are; a wrong guess just fails Rule-1 validation,
    which is the safe direction)."""
    m = re.search(r'RU\[([^\]]*)\]', sgf_text)
    return _RULES.get(m.group(1).strip().lower(), 'japanese') if m else 'japanese'


def parse_setup_stones(sgf_text):
    """Pre-placed stones from AB/AW setup properties (handicap stones live here,
    not in the move list) as KataGo initialStones: [["B","D16"], ...].

    A property carries several whitespace/newline-separated values, e.g.
    AB[dd]\\n[pd]\\n\\n[dj], so we grab the whole [..][..] run after AB/AW.
    """
    stones = []
    for prop, color in (('AB', 'B'), ('AW', 'W')):
        for block in re.finditer(prop + r'((?:\s*\[[a-z]{2}\])+)', sgf_text):
            for pt in re.findall(r'\[([a-z]{2})\]', block.group(1)):
                stones.append([color, sgf_to_gtp(pt)])
    return stones
