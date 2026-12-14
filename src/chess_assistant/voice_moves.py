"""Offline push-to-talk recognition for legal moves on the local board."""

from __future__ import annotations

import json
import re
import threading

import chess


_SQUARE_WORDS = {
    "alpha": "a", "bravo": "b", "charlie": "c", "delta": "d", "echo": "e",
    "foxtrot": "f", "golf": "g", "hotel": "h", "one": "1", "two": "2",
    "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8",
}
_MODEL = None
_MODEL_LOCK = threading.Lock()


def preload_model() -> None:
    """Load the offline recognizer asynchronously before the first key press."""
    global _MODEL
    if _MODEL is not None:
        return
    try:
        from vosk import Model
        from .accessibility import bundled_voice_asset
        model_path = bundled_voice_asset("vosk-model-small-en-us-0.15", directory=True)
        if model_path.is_dir():
            with _MODEL_LOCK:
                if _MODEL is None:
                    _MODEL = Model(str(model_path))
    except Exception:
        # The user receives the actionable error when push-to-talk is attempted.
        return


def _phrase(board, move):
    return f"{_square_words(move.from_square)} to {_square_words(move.to_square)}"


def _square_words(square: int) -> str:
    name = chess.square_name(square)
    file_name, rank_name = name
    rank_word = {
        "1": "one", "2": "two", "3": "three", "4": "four",
        "5": "five", "6": "six", "7": "seven", "8": "eight",
    }[rank_name]
    return f"{file_name} {rank_word}"


def _spoken_phrases(board, move, legal_moves):
    """Provide easy-to-say move phrases in addition to SAN and coordinates."""
    phrases = [_phrase(board, move)]
    piece = board.piece_at(move.from_square)
    if piece and piece.piece_type != chess.PAWN:
        name = chess.piece_name(piece.piece_type)
        target = _square_words(move.to_square)
        same_target = [candidate for candidate in legal_moves
                       if candidate.to_square == move.to_square
                       and (source_piece := board.piece_at(candidate.from_square))
                       and source_piece.piece_type == piece.piece_type]
        if len(same_target) == 1:
            phrases.append(f"{name} to {target}")
        phrases.append(f"{name} from {_square_words(move.from_square)} to {target}")
        if board.is_capture(move):
            phrases.append(f"{name} from {_square_words(move.from_square)} takes {target}")
    elif piece:
        target = _square_words(move.to_square)
        if board.is_capture(move):
            phrases.append(f"pawn from {_square_words(move.from_square)} takes {target}")
        elif move.promotion:
            phrases.append(f"pawn from {_square_words(move.from_square)} to {target} queen")
        else:
            same_target = [candidate for candidate in legal_moves
                           if candidate.to_square == move.to_square
                           and (source_piece := board.piece_at(candidate.from_square))
                           and source_piece.piece_type == chess.PAWN]
            if len(same_target) == 1:
                phrases.append(f"pawn to {target}")
            phrases.append(f"pawn from {_square_words(move.from_square)} to {target}")
    return phrases


def recognize_move(board, released: threading.Event, on_ready=None) -> str:
    """Record microphone audio until released, then return Vosk's best utterance."""
    try:
        import sounddevice as sd
        from vosk import KaldiRecognizer
    except ImportError as exc:
        raise RuntimeError("Voice input dependencies are missing. Reinstall the complete app package.") from exc
    from .accessibility import bundled_voice_asset

    model_path = bundled_voice_asset("vosk-model-small-en-us-0.15", directory=True)
    if not model_path.is_dir():
        raise RuntimeError("The bundled English speech recognition model is missing.")
    global _MODEL
    if _MODEL is None:
        preload_model()
    with _MODEL_LOCK:
        model = _MODEL
    if model is None:
        raise RuntimeError("The bundled English speech model could not be loaded.")
    moves = list(board.legal_moves)
    phrases = []
    for move in moves:
        phrases.extend(_spoken_phrases(board, move, moves))
    san_names = [board.san(move) for move in moves]
    if any(name.startswith("O-O") for name in san_names):
        phrases.extend(("short castle", "castle short", "kingside castle", "king side castle", "castle kingside"))
    if any(name.startswith("O-O-O") for name in san_names):
        phrases.extend(("long castle", "castle long", "queenside castle", "queen side castle", "castle queenside"))
    for move in moves:
        san = board.san(move).replace("+", " check").replace("#", " checkmate")
        phrases.append(san)
    grammar = json.dumps(phrases + ["[unk]", "cancel", "never mind"])
    recognizer = KaldiRecognizer(model, 16000, grammar)
    completed: list[str] = []
    partial = ""
    with sd.RawInputStream(samplerate=16000, blocksize=4000, dtype="int16", channels=1) as stream:
        if on_ready is not None:
            on_ready()
        while not released.is_set():
            audio, _overflowed = stream.read(2000)
            data = bytes(audio)
            if recognizer.AcceptWaveform(data):
                result = json.loads(recognizer.Result())
                if result.get("text"):
                    completed.append(result["text"])
            else:
                partial = json.loads(recognizer.PartialResult()).get("partial", partial)
    final = json.loads(recognizer.FinalResult()).get("text", "")
    if final:
        return final
    return completed[-1] if completed else partial


def resolve_spoken_move(board, utterance: str):
    """Map a recognized SAN or spoken source/destination to a legal move."""
    if not isinstance(board, chess.Board):
        return None
    if not isinstance(utterance, str):
        return None
    raw_text = utterance.casefold().strip()
    compact = re.sub(r"[^a-z0-9]", "", raw_text)
    if compact in {"cancel", "nevermind", "stop", "never mind"}:
        return None
    legal = list(board.legal_moves)
    if compact in {"shortcastle", "shortcastling", "kingsidecastle", "kingsidecastling",
                   "castlekingside", "castleshort", "kingsidecastling", "kingsidecastle", "oo"}:
        return next((move for move in legal if board.is_kingside_castling(move)), None)
    if compact in {"longcastle", "longcastling", "queensidecastle", "queensidecastling",
                   "castlequeenside", "castlelong", "ooo"}:
        return next((move for move in legal if board.is_queenside_castling(move)), None)
    text = raw_text.replace("capture", "x").replace("takes", "x")
    text = re.sub(r"\bto\b", " ", text)
    text = re.sub(r"\bfrom\b", " from ", text)
    for word, replacement in _SQUARE_WORDS.items():
        text = re.sub(rf"\b{word}\b", replacement, text)
    text = re.sub(r"\b([a-h])\s+([1-8])\b", r"\1\2", text)
    piece_words = {"pawn": chess.PAWN, "knight": chess.KNIGHT, "bishop": chess.BISHOP,
                   "rook": chess.ROOK, "queen": chess.QUEEN, "king": chess.KING}
    piece_pattern = "|".join(piece_words)
    spoken_piece = re.fullmatch(
        rf"\s*({piece_pattern})(?:\s+from\s+([a-h][1-8]))?"
        rf"(?:\s+([a-h][1-8])\s+x)?\s+(?:x\s*)?([a-h][1-8])"
        rf"(?:\s+(?:promote\s+to\s+)?(queen|rook|bishop|knight))?\s*",
        text,
    )
    if spoken_piece:
        piece_name, source, _capture_source, destination, promotion_name = spoken_piece.groups()
        piece_type = piece_words[piece_name]
        destination_square = chess.parse_square(destination)
        source_square = chess.parse_square(source) if source else None
        promotion_type = ({"queen": chess.QUEEN, "rook": chess.ROOK,
                           "bishop": chess.BISHOP, "knight": chess.KNIGHT}.get(promotion_name))
        matches = [move for move in legal
                   if move.to_square == destination_square
                   and board.piece_at(move.from_square)
                   and board.piece_at(move.from_square).piece_type == piece_type
                   and (source_square is None or move.from_square == source_square)]
        if promotion_type:
            matches = [move for move in matches if move.promotion == promotion_type]
        elif any(move.promotion for move in matches):
            matches = [move for move in matches if move.promotion == chess.QUEEN]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None
    for word, replacement in (("queen", "q"), ("rook", "r"),
                              ("bishop", "b"), ("knight", "n"), ("king", "k")):
        text = re.sub(rf"\b{word}\b", replacement, text)
    text = re.sub(r"[^a-h1-8x+#qrbnk]", "", text)
    # Coordinate notation, including promotions; default spoken promotions to queen.
    match = re.search(r"([a-h][1-8])[x]?([a-h][1-8])([qrbn])?", text)
    if match:
        source, destination, promotion = match.groups()
        candidates = [move for move in legal if chess.square_name(move.from_square) == source
                      and chess.square_name(move.to_square) == destination]
        if candidates:
            wanted = promotion or "q"
            return next((move for move in candidates if move.promotion and
                         " pnbrq"[move.promotion] == wanted), candidates[0])
    normalized_text = re.sub(r"[^a-h1-8x+#qrbnk]", "", text)
    for move in legal:
        san = board.san(move).casefold()
        normalized_san = re.sub(r"[^a-h1-8x+#qrbnk]", "", san)
        if normalized_text and normalized_text == normalized_san:
            return move
    return None
