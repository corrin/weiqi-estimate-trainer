"""
End-to-end game processing: take each eligible game all the way through both
rules before moving on, rather than running a whole phase at a time. So stopping
at any point leaves WHOLE, servable games (verified AND fully analyzed), not a
half-finished phase.

Per game:
  Rule 1 (verify)  -- phase3_verify.build_queries: KataGo scores the final under
                      the game's own rules+komi (reproduce the SGF?) and under
                      Chinese komi 7 (the answer). Sets verified + chinese_score.
  Rule 2 (analyze) -- phase4_analyze.turn_query: per-turn Chinese komi-7
                      score_lead; close_score=1 where it matches the final.

One warm KataGo for the whole run (no per-batch model reload). Closest final
margins first, so the most puzzle-rich games complete soonest. Fully resumable:
skips games already scored and turns already analyzed. Commits per game.

Usage: python process_games.py [--max N] [--batch K] [--visits V]
                               [--katago EXE] [--model BIN] [--config CFG]
"""
import sqlite3, json, time, os, sys, signal, argparse, queue
from backend.migrations import apply_games_db
import phase3_verify as p3
import phase4_analyze as p4
from katago_engine import Engine, add_engine_args, STDERR_LOG

DB = "games.db"
THRESHOLD = p3.THRESHOLD           # Rule 1: |kata(game rules) - SGF| <= this
CLOSE = p4.CLOSE_THRESHOLD         # Rule 2: |score_lead@T - final| <= this

INTERRUPTED = False


def pending_games(con, max_games):
    """Eligible games still needing work, closest final margin first.
    Needs work = not yet verified (chinese_score NULL) OR verified-but-not-yet
    -fully-analyzed (turns 76..num_moves-50, i.e. num_moves-125 of them)."""
    sql = """
        SELECT g.filepath, g.score_points, g.komi, g.num_moves, g.chinese_score,
               g.verified, COALESCE(a.c, 0) AS analyzed
        FROM games g
        LEFT JOIN (SELECT filepath, COUNT(*) c FROM game_analysis GROUP BY filepath) a
               ON a.filepath = g.filepath
        WHERE g.eligible = 1
          AND ( g.chinese_score IS NULL
                OR (g.verified = 1 AND COALESCE(a.c, 0) < g.num_moves - 125) )
        ORDER BY ABS(g.score_points), g.filepath
    """
    params = []
    if max_games is not None:
        sql += " LIMIT ?"
        params.append(int(max_games))
    return con.execute(sql, params).fetchall()


def drain(engine, want, on_restart):
    """Read responses until every id in `want` has been fully received.
    `want` maps id -> remaining set of turnNumbers still expected (use {None}
    for single-response queries). On engine death, restart and call on_restart()
    to resubmit. Returns id -> list of responses."""
    got = {qid: [] for qid in want}
    remaining = {qid: set(turns) for qid, turns in want.items()}
    restarts = 0
    while any(remaining.values()):
        try:
            line = engine.lines.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            restarts += 1
            if restarts > p3.MAX_RESTARTS:
                raise RuntimeError("KataGo keeps dying; see {}".format(STDERR_LOG))
            print("  KataGo died; restart {} and resubmit".format(restarts))
            engine.restart()
            on_restart()
            continue
        try:
            resp = json.loads(line)
        except json.JSONDecodeError:
            continue
        qid = resp.get("id")
        if qid not in remaining or not remaining[qid]:
            continue
        if "error" in resp:
            remaining[qid] = set()          # give up on this query
            got[qid].append(resp)
            continue
        key = resp.get("turnNumber") if None not in remaining[qid] else None
        if None in remaining[qid]:
            remaining[qid] = set()
        elif key in remaining[qid]:
            remaining[qid].discard(key)
        got[qid].append(resp)
    return got


def verify_batch(con, engine, games, visits):
    """Rule 1 for a batch. Returns list of (game-with-chinese) that verified."""
    built = {}
    for g in games:
        qs = p3.build_queries(g[:4], visits)     # (filepath, score, komi, num_moves)
        if qs is not None:
            built[g[0]] = qs
    want = {}
    for a, v in built.values():
        want[a["id"]] = {None}
        want[v["id"]] = {None}

    def send_all():
        for a, v in built.values():
            engine.send(a); engine.send(v)
    send_all()
    got = drain(engine, want, send_all)

    verified = []
    for g in games:
        fp = g[0]
        if fp not in built:
            print("  [verify] {}  SKIP (no moves)".format(fp)); continue
        a_resp = got["a|" + fp][0] if got.get("a|" + fp) else {}
        v_resp = got["v|" + fp][0] if got.get("v|" + fp) else {}
        chinese = p3.chinese_score_from(a_resp) if "error" not in a_resp else None
        lead = v_resp.get("rootInfo", {}).get("scoreLead") if "error" not in v_resp else None
        if chinese is None:
            print("  [verify] {}  FAILED (no answer)".format(fp)); continue
        ok = lead is not None and abs(lead - g[1]) <= THRESHOLD
        con.execute("UPDATE games SET chinese_score=?, verified=? WHERE filepath=?",
                    (chinese, 1 if ok else 0, fp))
        print("  [verify] {}  sgf={} kata={} answer={}  {}".format(
            fp, g[1], "{:+.1f}".format(lead) if lead is not None else "ERR",
            chinese, "VERIFIED" if ok else "mismatch"), flush=True)
        if ok:
            verified.append((fp, g[1], g[2], g[3], chinese))   # phase-4 game tuple
    con.commit()
    return verified


def analyze_game(con, engine, game, visits):
    """Rule 2 for ONE verified game: analyze all its pending turns, commit, done.
    Sequential per game (one game already fills KataGo's position batch, and this
    GPU is visit-bound) so each game COMPLETES and commits before the next —
    exactly the "whole games, stoppable" property. game = (filepath, score_points,
    komi, num_moves, chinese_score)."""
    fp, _sp, _komi, num_moves, chinese = game
    turns = p4.get_pending_turns(con, fp, num_moves)
    if not turns:
        return 0
    st = p4.load_state(game, turns)          # GameState: .moves .turns .awaiting .scores
    if st is None:
        return 0

    def send():
        engine.send(p4.turn_query(fp, st.moves, sorted(st.awaiting), visits,
                                  st.initial_stones, st.initial_player))
    send()
    restarts = 0
    while st.awaiting and not INTERRUPTED:
        try:
            line = engine.lines.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            restarts += 1
            if restarts > p3.MAX_RESTARTS:
                raise RuntimeError("KataGo keeps dying; see {}".format(STDERR_LOG))
            print("  KataGo died; restart {}, resubmit {}".format(restarts, fp), flush=True)
            engine.restart()
            send()
            continue
        try:
            resp = json.loads(line)
        except json.JSONDecodeError:
            continue
        if resp.get("id") != fp:
            continue
        if "error" in resp:
            print("  [analyze] {}  query error -> skip".format(fp), flush=True)
            return 0
        restarts = 0
        turn = resp.get("turnNumber")
        lead = resp.get("rootInfo", {}).get("scoreLead")
        v = resp.get("rootInfo", {}).get("visits", 0)
        if turn is None or lead is None:
            continue
        if turn in st.awaiting:
            st.awaiting.discard(turn)
            st.scores[turn] = (lead, v)
    if st.awaiting:                          # interrupted mid-game: don't commit partial
        return 0
    rows = [(fp, t, l, vis, 1 if abs(l - chinese) <= CLOSE else 0)
            for t, (l, vis) in st.scores.items()]
    con.executemany(
        "INSERT OR REPLACE INTO game_analysis (filepath, turn, score_lead, visits, close_score) "
        "VALUES (?, ?, ?, ?, ?)", rows)
    con.commit()
    close = sum(r[4] for r in rows)
    print("  [analyze] {}  turns={} puzzles(close=1)={}".format(fp, len(rows), close), flush=True)
    return close


def main():
    global INTERRUPTED
    parser = argparse.ArgumentParser()
    parser.add_argument("--max", type=int, default=None, help="Max games this run")
    parser.add_argument("--batch", type=int, default=10, help="Games verified per batch")
    parser.add_argument("--visits", type=int, default=1000)
    add_engine_args(parser)
    args = parser.parse_args()

    signal.signal(signal.SIGINT, lambda *a: globals().__setitem__("INTERRUPTED", True))

    con = sqlite3.connect(DB)
    con.execute("PRAGMA journal_mode=WAL")
    apply_games_db(DB)

    games = pending_games(con, args.max)
    print("Games needing work: {}   (batch {}, {} visits)".format(len(games), args.batch, args.visits))
    if not games:
        con.close(); print("Nothing to do."); return

    engine = Engine(args.katago, args.model, args.config)
    print("Starting KataGo...\n")

    done = puzzles = 0
    t0 = time.time()
    for i in range(0, len(games), args.batch):
        if INTERRUPTED:
            break
        batch = games[i:i + args.batch]
        to_verify = [g for g in batch if g[4] is None]            # chinese_score NULL
        already = [(g[0], g[1], g[2], g[3], g[4]) for g in batch if g[4] is not None and g[5] == 1]
        verified = verify_batch(con, engine, to_verify, args.visits) if to_verify else []
        for g in verified + already:
            if INTERRUPTED:
                break
            puzzles += analyze_game(con, engine, g, args.visits)
            done += 1
        rate = done / (time.time() - t0) * 3600 if time.time() > t0 else 0
        print("  -- {}/{} games done, {} puzzles, {:.0f} games/h --".format(
            done, len(games), puzzles, rate), flush=True)

    con.commit(); con.close(); engine.stop()
    print("\nDone. Games processed: {}  Puzzles (close_score=1): {}".format(done, puzzles))


if __name__ == "__main__":
    main()
