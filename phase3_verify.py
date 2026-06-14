"""
Phase 3 — Verify: KataGo Chinese final query for eligible games.

For each eligible game not yet verified, two queries on the final position
(handicap stones placed):
  - ANSWER:     Chinese rules, komi 7 -> chinese_score from ownership. This is
                the score the user is graded against (they count Chinese komi 7).
  - VALIDATION: the game's OWN rules+komi -> scoreLead. Rule 1 ("we understand
                the game"): set verified=1 iff this reproduces the recorded SGF
                result (abs(scoreLead - score_points) <= 1.5). KataGo applies
                each ruleset's komi/handicap conventions itself, so no formula.

We do NOT require chinese_score itself to equal the SGF — for a handicap or
non-komi-7 game it legitimately differs (different komi), and that's fine: the
komi-7 count is the right answer for the position, and the game-rules check is
what confirms we read the board correctly.

Queries are pipelined: up to WINDOW games (2 queries each) are in flight at once.
Resumable: skips games that already have chinese_score computed.

Usage: python phase3_verify.py [--max GAMES] [--visits V]
                               [--katago EXE] [--model BIN] [--config CFG]
"""
import sqlite3, json, time, os, sys, signal, argparse, queue
from collections import deque
from backend.migrations import apply_games_db
from backend.sgf import parse_moves, parse_setup_stones, parse_rules
from katago_engine import Engine, add_engine_args, STDERR_LOG

DB = "games.db"
ROOT = "games"

THRESHOLD = 1.5
WINDOW = 64
COMMIT_EVERY = 20
MAX_RESTARTS = 5

INTERRUPTED = False


def get_pending(con, max_games=None):
    sql = """
        SELECT g.filepath, g.score_points, g.komi, g.num_moves
        FROM games g
        WHERE g.eligible = 1
          AND g.chinese_score IS NULL
        ORDER BY g.filepath
    """
    params = []
    if max_games is not None:
        sql += " LIMIT ?"
        params.append(int(max_games))
    return con.execute(sql, params).fetchall()


def build_queries(game, max_visits):
    """Two queries for one game's final position, both with the handicap stones:
      'a|<path>'  ANSWER:     Chinese, komi 7 -> ownership -> chinese_score
                  (the komi-7 count the user is graded against)
      'v|<path>'  VALIDATION: the game's OWN rules+komi -> scoreLead
                  (Rule 1: must reproduce the SGF result; KataGo handles each
                  ruleset's komi/handicap conventions itself)
    Returns (answer_query, validate_query), or None if unreadable / no moves.
    """
    rel_path, _score_points, komi, _num_moves = game
    filepath = os.path.join(ROOT, rel_path)
    try:
        with open(filepath, 'rb') as f:
            text = f.read().decode('utf-8', errors='replace')
    except OSError:
        return None
    moves = parse_moves(text)
    if not moves:
        return None

    setup = parse_setup_stones(text)            # AB/AW: handicap stones
    initial_player = 'W' if any(c == 'B' for c, _ in setup) else 'B'
    common = {
        'boardXSize': 19, 'boardYSize': 19,
        'maxVisits': max_visits,
        'analyzeTurns': [len(moves)],
        'includePolicy': False,
        'initialStones': setup, 'initialPlayer': initial_player,
        'moves': moves,
        'overrideSettings': {'reportAnalysisWinratesAs': 'BLACK'},
    }
    answer = dict(common, id='a|' + rel_path, rules='chinese', komi=7.0,
                  includeOwnership=True)
    validate = dict(common, id='v|' + rel_path, rules=parse_rules(text), komi=komi,
                    includeOwnership=False)
    return answer, validate


def chinese_score_from(resp):
    """Our score: KataGo's Chinese count at komi 7 (what the user counts)."""
    ownership = resp.get('ownership')
    if not ownership or len(ownership) != 361:
        return None
    area_diff = sum(ownership)
    return round((area_diff - 7.0) / 2) * 2


def main():
    global INTERRUPTED

    parser = argparse.ArgumentParser()
    parser.add_argument('--max', type=int, default=None, help='Max games this run')
    parser.add_argument('--visits', type=int, default=1000, help='KataGo visits for final query')
    parser.add_argument('--window', type=int, default=WINDOW, help='Game queries in flight at once')
    add_engine_args(parser)
    args = parser.parse_args()

    def on_signal(sig, frame):
        global INTERRUPTED
        INTERRUPTED = True
        print("\n*** Interrupt received, draining in-flight queries and exiting...")

    signal.signal(signal.SIGINT, on_signal)

    con = sqlite3.connect(DB)
    con.execute("PRAGMA journal_mode=WAL")
    apply_games_db(DB)

    pending = deque(get_pending(con, max_games=args.max))
    total = len(pending)
    print("Eligible games awaiting verification: {}".format(total))
    print("KataGo: {}".format(args.katago))

    if not pending:
        con.close()
        print("Nothing to do.")
        return

    engine = Engine(args.katago, args.model, args.config)
    print("Starting KataGo (responses begin once the model is loaded)...\n")

    MISSING = object()   # query half not yet received
    in_flight = {}       # rel_path -> {'game', 'a': chinese_score, 'v': scoreLead}
    done = verified = mismatch = failed = 0
    uncommitted = 0
    restarts = 0
    session_start = time.time()

    while pending or in_flight:
        while pending and len(in_flight) < args.window and not INTERRUPTED:
            game = pending.popleft()
            queries = build_queries(game, args.visits)
            if queries is None:
                done += 1
                failed += 1
                print("[{:5d}/{}] {}  FAILED (no moves)".format(done, total, game[0]))
                continue
            in_flight[game[0]] = {'game': game, 'a': MISSING, 'v': MISSING}
            try:
                for q in queries:
                    engine.send(q)
            except OSError:
                break  # engine died; the None sentinel below handles resubmission

        if not in_flight:
            break

        try:
            line = engine.lines.get(timeout=1.0)
        except queue.Empty:
            continue

        if line is None:
            restarts += 1
            if restarts > MAX_RESTARTS:
                print("KataGo keeps dying; aborting. See {}".format(STDERR_LOG))
                break
            print("KataGo died; restarting and resubmitting {} games...".format(len(in_flight)))
            engine.restart()
            try:
                for st in in_flight.values():
                    queries = build_queries(st['game'], args.visits)
                    if queries is not None:
                        for q in queries:
                            engine.send(q)
            except OSError:
                pass
            continue

        try:
            resp = json.loads(line)
        except json.JSONDecodeError:
            continue

        kind, _, rel_path = (resp.get('id') or '').partition('|')
        st = in_flight.get(rel_path)
        if st is None or kind not in ('a', 'v'):
            continue
        restarts = 0

        # Record this half. 'a' = Chinese komi-7 ownership -> chinese_score (the
        # answer); 'v' = scoreLead under the game's own rules+komi (Rule 1). An
        # errored or missing half resolves to None.
        if 'error' in resp:
            st[kind] = None
        elif kind == 'a':
            st['a'] = chinese_score_from(resp)
        else:
            st['v'] = resp.get('rootInfo', {}).get('scoreLead')

        if st['a'] is MISSING or st['v'] is MISSING:
            continue  # still awaiting the other half

        del in_flight[rel_path]
        score_points = st['game'][1]
        chinese, lead = st['a'], st['v']
        done += 1

        if chinese is None:
            failed += 1
            print("[{:5d}/{}] {}  FAILED (no answer ownership)".format(done, total, rel_path))
            continue

        # Rule 1: the game is "understood" only if KataGo's score under the
        # game's OWN rules+komi reproduces the recorded SGF result. The answer we
        # store/grade against stays the Chinese komi-7 count.
        match = lead is not None and abs(lead - score_points) <= THRESHOLD
        con.execute(
            "UPDATE games SET chinese_score = ?, verified = ? WHERE filepath = ?",
            (chinese, 1 if match else 0, rel_path),
        )
        uncommitted += 1
        if uncommitted >= COMMIT_EVERY:
            con.commit()
            uncommitted = 0

        if match:
            verified += 1
            status = "VERIFIED"
        else:
            mismatch += 1
            status = "MISMATCH"

        elapsed = time.time() - session_start
        rate = done / elapsed * 3600 if elapsed > 0 else 0
        leadstr = "{:+.1f}".format(lead) if lead is not None else "ERR"
        print("[{:5d}/{}] {}  sgf={}  kata(rules)={}  answer(k7)={}  {}  ({:.0f} games/h)".format(
            done, total, rel_path, score_points, leadstr, chinese, status, rate,
        ))
        sys.stdout.flush()

    con.commit()
    con.close()
    engine.stop()

    elapsed = time.time() - session_start
    print("\n=== Phase 3 Complete ===")
    print("Verified: {}  Mismatch: {}  Failed: {}".format(verified, mismatch, failed))
    print("Time: {:.1f} min".format(elapsed / 60))


if __name__ == '__main__':
    main()
