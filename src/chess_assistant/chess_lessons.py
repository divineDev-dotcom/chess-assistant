"""Curated, sequential chess lessons and legal board exercises."""

from __future__ import annotations


LESSONS = [
    {
        "unit": "Start here", "id": "chess_basics",
        "title": "What chess is: goal, history, and how to learn",
        "summary": "Understand the two-player game, its objective, and a short history.",
        "text": """Chess is a two-player strategy game played with White and Black pieces on a board of sixty-four squares. White moves first; after that, the players alternate one move at a time. A move changes the position, and both players must respond to the new possibilities. The goal is not to capture every opposing piece. The goal is checkmate: attack the enemy king so that no legal move can remove the attack. A king is never captured. If a king is attacked, its owner must answer the check immediately.

The game has a long history. Its early ancestor, chaturanga, was played in India more than a thousand years ago. The game travelled through Persia and the Arabic-speaking world into Europe. The modern queen and bishop moves became powerful in Europe around the late fifteenth century, making games faster and more tactical. International rules and organized competition developed over later centuries. The World Chess Federation, usually called FIDE, was founded in 1924 and maintains rules for over-the-board international chess. Chess culture includes casual play, clubs, tournaments, correspondence, online games, studies, puzzles, and computer analysis.

Every position is a small decision problem. Ask three questions before moving: what is attacked, what is undefended, and what will my opponent do next? A good move usually improves a piece, protects something important, creates a threat, or prevents an opponent's plan. Beginners often focus only on their own idea. Stronger players also inspect the opponent's checks, captures, and threats. You do not need to calculate ten moves to improve. First make sure your move is legal and safe; then compare a few sensible choices.

Chess is a draw as well as a win-or-loss game. A draw can arise from stalemate, agreement, repetition, the fifty-move rule, or a position where neither side has enough possible material to checkmate. Tournament rules add procedures for clocks, recording moves, touch-move, and claims. Online platforms can apply their own interface rules. This lesson teaches the board and pieces; later lessons separate the rules from strategic advice.

Use the board with the keyboard: arrows move the square cursor, Enter announces a square, and in a practice board Enter on a friendly piece followed by Enter on a destination makes the move. The screen reader should say the square and its occupant. Learn one idea at a time and replay the examples. When you make an error, pause, identify what changed, and try again. A mistake is useful information: it shows which rule or threat deserves another look. In this course, complete the board challenge to record this lesson and unlock the next one.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Play the central opening sequence: White develops a pawn, then the knight, then the bishop.",
        "solution": ["e4", "e5", "Nf3", "Nc6", "Bb5"],
    },
    {
        "unit": "Start here", "id": "board_coordinates",
        "title": "The board: files, ranks, square names, and notation",
        "summary": "Read coordinates and algebraic move notation confidently.",
        "text": """A chessboard has eight files running from White's left to right and eight ranks running from White's side toward Black. Files use the lowercase letters a through h. Ranks use the numbers 1 through 8. A square name combines its file letter and rank number: the lower-left corner from White's viewpoint is a1, the square beside it is b1, and the upper-right corner is h8. The word 'square' is important: e4 means file e, rank 4, not a move or a piece.

Orient the board before reading it. Each player must have a light square at the near right corner. White's pieces begin on ranks 1 and 2; Black's begin on ranks 8 and 7. The queens begin on their own colors: White's queen on d1, Black's on d8. The kings begin beside them on e1 and e8. The bishops start on opposite-colored squares, a useful fact throughout the game. If the board is flipped on a screen, square names do not change; only the visual viewpoint changes.

Algebraic notation records moves compactly. Most pieces use an initial: K for king, Q for queen, R for rook, B for bishop, and N for knight. Pawns have no letter. Thus Nf3 means a knight moves to f3, and e4 means a pawn moves to e4. A capture uses x, as in Bxe5. Check uses + and checkmate uses #. Castling is written O-O for the king-side castle and O-O-O for the queen-side castle. Promotion adds an equals sign and the chosen piece, such as e8=Q.

Sometimes two identical pieces could reach the same destination. Notation then adds enough of the source file, rank, or full square to identify the correct one. For instance, Nbd2 means the knight on the b-file moves to d2. A move list may number White's move and show Black's reply: 1. e4 e5 2. Nf3 Nc6. That notation describes a sequence, not a special rule.

Coordinates are useful for spoken accessibility because they make a position precise. When a screen reader says 'e4, White pawn,' it names both location and occupant. You can describe a move as 'knight from g1 to f3' or say the SAN 'Nf3.' When entering a move on the accessible board, select the source square, then the destination. Promotions may present a piece choice. If two pieces share a name, the square tells you which one. Practice reading every square aloud in file-then-rank order. FIDE's algebraic notation is the standard system used in chess literature and competition; this course uses it throughout.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Use the central files and record a three-move opening in algebraic notation.",
        "solution": ["d4", "d5", "c4"],
    },
    {
        "unit": "Start here", "id": "rules_and_material",
        "title": "Legal moves, piece values, and practical rules",
        "summary": "Learn legal play, material values, checks, draws, and competition basics.",
        "text": """A legal move follows the movement rule for that piece and leaves your own king safe. You may not move a piece if doing so exposes your king to attack. If your king is attacked, you are in check and must answer it on that turn. You can move the king, capture the attacking piece, or block a sliding attack when the geometry allows. A knight check cannot be blocked. Double check is usually answered by moving the king because two attacks must be stopped at once. The king is never actually captured.

The usual approximate material values are pawn 1, knight 3, bishop 3, rook 5, and queen 9. These are teaching estimates, not rules and not guarantees. A knight and bishop can be stronger than a rook in one position; a pawn one square from promotion can be more valuable than its usual count. The king has no exchange value because losing it by checkmate ends the game. Piece activity, king safety, passed pawns, and coordination matter alongside material.

Important special rules include castling, en passant, and promotion. Castling moves the king two squares toward a rook and places that rook next to the king. It is unavailable if the king or that rook has moved, the path is occupied, the king is in check, or the king crosses or lands on an attacked square. En passant is a one-move-only pawn capture after an opposing pawn advances two squares beside your pawn. A pawn reaching the last rank must promote to a queen, rook, bishop, or knight; it does not have to choose a piece that was previously captured.

Common draws include stalemate (the player to move has no legal move but is not in check), agreement, threefold repetition by claim, the fifty-move rule by claim, and dead positions where checkmate is impossible. Some tournament rules also specify automatic draws after fivefold repetition or seventy-five moves without a pawn move or capture, subject to checkmate taking precedence. Rules depend on the event and arbiter; online sites may automate claims differently. FIDE's current over-the-board Laws of Chess took effect on 1 January 2023: https://handbook.fide.com/chapter/e012023.

In a rated over-the-board event, clocks, touch-move, recording obligations, illegal moves, and arbiter instructions matter. A player must not use outside advice or analyze on another board during play. Online event policies can differ and should be read before play. For study, engines and coaches are useful after the game and in permitted training. Build a habit of checking legality and king safety before every move; material arithmetic only helps after your king is safe.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop a knight, then contest the center with a pawn.",
        "solution": ["Nf3", "d5", "g3"],
    },
    {
        "unit": "Pieces and special rules", "id": "pawns",
        "title": "Pawns: movement, captures, promotion, and en passant",
        "summary": "Master pawn pushes, captures, passed pawns, promotion, and the special capture.",
        "text": """A pawn moves forward but captures one square diagonally forward. White pawns move toward rank 8; Black pawns move toward rank 1. From its original rank, a pawn may advance one or two squares if both squares are empty. After that first move it advances only one square. Pawns cannot move backward, cannot jump over pieces, and cannot capture the piece directly in front of them. A pawn's small move set gives each pawn structure long-lasting consequences.

Pawns support one another when they stand on adjacent files and protect diagonally forward squares. A pawn chain is a diagonal line of pawns; the pawn at its base is often a target because no pawn behind it supports it. Doubled pawns share a file and can be hard to advance. Isolated pawns have no neighboring-file pawn to defend them. These structures are not automatically bad: an open file for a rook or active piece can be compensation. Before advancing, ask whether the pawn can be captured, whether it leaves a square weak, and whether it blocks your own bishop.

A passed pawn has no opposing pawn able to stop it or capture it on its way to promotion. Passed pawns become more dangerous as they advance, and the king often must help escort or stop them. A connected pair can be stronger than a single pawn because the pawns defend one another. Promotion occurs when a pawn reaches its last rank. Usually choose a queen, but underpromotion to a knight can give check or avoid stalemate; a rook or bishop can sometimes avoid an unwanted draw. The choice is part of the move.

En passant means 'in passing.' If an enemy pawn advances two squares from its starting rank and finishes beside your pawn, your pawn may capture it as if it had moved one square. You move diagonally to the square it passed over, and the enemy pawn is removed. The option expires immediately after the next move. The capture must still leave your king safe. In SAN it is written like an ordinary pawn capture, for example exd6.

In openings, a central pawn move can claim space and open lines for bishops and the queen. In endings, the king can escort pawns, and the opposition determines who can approach. Do not push every pawn simply because it can move: each push removes a retreat square and may create a permanent weakness. Use the practice board to play a central advance and calculate the reply. In the custom en-passant and promotion positions, read the prompt, select the pawn, and select the correct destination. An incorrect legal move leaves the exercise open so you can retry.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Play the center sequence and capture the advanced pawn with your pawn.",
        "solution": ["e4", "d5", "exd5"],
    },
    {
        "unit": "Pieces and special rules", "id": "en_passant",
        "title": "En passant: the one-move pawn capture",
        "summary": "Recognize when the special capture is available and where the pawn lands.",
        "text": """En passant is a special pawn capture with a short time limit. It is available when an opposing pawn moves two squares forward from its starting rank and finishes immediately beside your pawn. Your pawn may capture it as though it had moved only one square. The capturing pawn moves diagonally to the square the enemy pawn passed over, and the enemy pawn is removed from its final square. For White, this commonly means a pawn on the fifth rank captures a Black pawn that has just moved from the seventh rank to the fifth. For Black, the mirror image is a pawn on the fourth rank capturing a White pawn that has just advanced two squares.

The capture must be made on the very next move. If you make any other move, the opportunity disappears. This makes en passant different from ordinary captures, which remain possible as long as the piece is still present and the capture is legal. Notation writes the move like a normal pawn capture, such as exd6. Some move lists append 'e.p.' for explanation, but that text is not required in standard algebraic notation.

The rule prevents a pawn from using its two-square first move to pass beside an enemy pawn and avoid capture. It also creates unusual positions because the capturing pawn does not land on the square occupied by the captured pawn. That can open a file or diagonal, remove a blocker, or expose a king. Before making an en-passant capture, check the lines that open when both pawns leave their squares. A move that is legal geometrically may still be illegal if it exposes your own king to check.

For example, imagine White has a pawn on e5 and Black has a pawn on d7. Black plays d7-d5. White can play exd6 e.p.: the white pawn moves from e5 to d6, while the black pawn on d5 disappears. If White instead plays a knight move, the en-passant right is gone. If the white pawn were pinned to its king along the e-file, the capture might expose the king and therefore be illegal. Chess software calculates these details, but understanding them helps explain why a move is offered or rejected.

The practice position shows the exact moment after Black's two-square pawn advance. White's pawn on e5 can capture to d6. Use the arrow keys to d6 or select e5 and then d6 with Enter. A correct answer moves the pawn to the passed-over square and removes the pawn from d5. A wrong answer leaves the position unchanged so you can try again. After the exercise, inspect the resulting position and notice the empty d5 square. This rule is uncommon in some games, so deliberate practice prevents overlooking it when the one-move opportunity appears.""",
        "fen": "4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1",
        "prompt": "Capture en passant: the white pawn moves from e5 to d6 and removes the pawn on d5.",
        "solution": ["exd6"],
    },
    {
        "unit": "Pieces and special rules", "id": "promotion",
        "title": "Promotion: choosing a new piece",
        "summary": "Promote a pawn on the last rank and understand queen, rook, bishop, and knight choices.",
        "text": """A pawn that reaches the farthest rank must promote as part of that move. White promotes on rank 8 and Black on rank 1. The pawn is replaced immediately by a queen, rook, bishop, or knight of its own color. The player chooses the piece; promotion is not limited to pieces previously captured. A player may therefore have two or more queens, several rooks, or extra minor pieces. The pawn does not remain on the board after promotion.

Most of the time, a queen is the strongest choice because it combines rook and bishop movement. Promotion to a queen is called queening. However, choosing a queen can sometimes produce stalemate. If the opponent's king has no legal move but is not in check, the game is drawn. A rook promotion may avoid that stalemate by giving less control over nearby squares. A knight promotion can give an immediate check or create a fork that a queen cannot. Always calculate the position rather than selecting queen automatically.

Promotion can occur by moving straight ahead to an empty square or by capturing diagonally onto the last rank. The move is written with the destination and the chosen piece, for example a8=Q or axb8=N. A plus sign indicates check, and a hash indicates checkmate. The notation describes one move that both advances the pawn and changes its piece type. If an opponent can capture the pawn before it promotes, the race may fail; if the pawn promotes with check, the defender may not have time to stop it.

In pawn races, count how many moves each pawn needs, whose turn it is, and whether the promotion move gives check. The defending king may enter the pawn's square, while another piece may block or capture it. A passed pawn is not automatically unstoppable. The supporting king may need to escort it, and a rook can sometimes give checks from behind. A promotion threat can also force the opponent to spend a move stopping the pawn, allowing your king or another piece to act elsewhere.

The practice position has a white pawn on a7 and a black king on e8. Promote on a8 to a queen with check. The board handles the promotion choice by selecting the queen for this lesson; on other boards the app may ask which piece you want. Listen for the move announcement to confirm the promoted piece. For an advanced study, compare a queen promotion with a knight underpromotion in a position where the knight gives check. The correct piece is the one that achieves the position's goal, not always the most valuable-looking one.""",
        "fen": "4k3/P7/8/8/8/8/8/4K3 w - - 0 1",
        "prompt": "Promote the pawn to a queen on a8, giving check.",
        "solution": ["a8=Q+"],
    },
    {
        "unit": "Pieces and special rules", "id": "rooks_castling",
        "title": "Rooks: files, ranks, open lines, and castling",
        "summary": "Slide rooks, use open files, connect them, and castle legally on either side.",
        "text": """A rook moves any number of empty squares along a rank or file. It cannot jump over a piece, and it captures by landing on an enemy piece. Rooks are powerful when lines open. An open file contains no pawns; a half-open file has no friendly pawn but may contain an enemy pawn. Rooks often belong on open files, where they can enter the opponent's position. Two rooks on the same file or rank can support each other, pressure a target, or create a mating net.

Rooks are usually valued at about five pawns because they control long lines and work well with passed pawns. They can be awkward in crowded positions where pawns block them. A rook on the seventh rank can attack pawns and restrict the enemy king. Rooks also defend passed pawns from behind; this is often stronger than pushing the pawn too early. In an ending, activate your rook before collecting a distant pawn. A passive rook may allow the opponent's king and pawn to advance.

Castling is a special king move involving a rook. On the king side, White's king moves e1 to g1 and the rook h1 to f1; Black's king moves e8 to g8 and rook h8 to f8. On the queen side, the king moves to c1 or c8, and the rook moves from a1 or a8 to d1 or d8. The squares between king and rook must be empty. The king and chosen rook must not have moved before. The king may not castle out of check, through an attacked square, or into check. The rook may be attacked; that alone does not prohibit castling.

Castling usually brings the king toward safety and activates a rook. It is not always correct: the destination may be exposed, the center may be locked, or the opponent may have a direct attack on that side. Decide whether to castle by comparing king safety, development, and pawn structure. Once the king or rook moves, the right is lost even if it later returns to its original square. En passant or other moves do not restore castling rights.

For a beginner, the practical sequence is: develop minor pieces, make sure the path is clear, check the king's route for attacks, then castle. The exercise starts with a deliberately open board where both sides can castle. Play White's king-side castle; the reply is scripted so you can see how the rook also relocates. The board announces the resulting squares. A rook's movement is geometrically simple, but its value depends on open lines and coordination with the king and pawns.""",
        "fen": "r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1",
        "prompt": "Castle king side. Notice that the rook moves as part of the same move.",
        "solution": ["O-O"],
    },
    {
        "unit": "Pieces and special rules", "id": "bishops",
        "title": "Bishops: diagonals, color complexes, and planning",
        "summary": "Use long diagonals and understand same-color and opposite-color bishops.",
        "text": """A bishop moves diagonally any number of empty squares. It never changes square color: a bishop that starts on a light square remains on light squares for the whole game. Each player begins with one light-square bishop and one dark-square bishop. A bishop cannot jump over pieces, so its own pawns can restrict its lines. Before moving a pawn, notice which diagonals open or close. A bishop blocked by its own central pawns is sometimes called a bad bishop, while an active bishop with open diagonals is often strong.

Bishops can control distant squares and attack both sides of the board. A fianchetto develops a bishop to a long diagonal, often after moving the knight's pawn and advancing the bishop's pawn one square. The bishop may pressure the center from afar. Bishops are especially effective when play opens and pawns stand on both colors, giving them targets. Knights often do well in blocked positions and can jump over obstacles, while bishops prefer open lines. The comparison depends on the pawn structure, not a permanent rule that one piece is better.

When only one bishop remains for each player and both bishops operate on the same color complex, they can block one another's plans. Opposite-colored bishops cannot directly challenge each other's squares. In the middlegame this can increase attacking chances because one bishop may control squares the other cannot defend. In an ending, opposite-colored bishops often make it easier for the weaker side to build a blockade and draw, even when a pawn down. The stronger side may need a passed pawn on both wings to stretch the defender.

Color names can be hard to use for some players. Square coordinates are always reliable: a1 is dark, h1 is light, and adjacent squares alternate. A bishop's color is the color of its current square, not its piece color. The bishop remains on that complex even after moving many times. On an accessible board, arrows and spoken square names can help you follow its diagonal; choose a destination and confirm the legal move announcement.

In the exercise, White develops the bishop to c4 after the central pawns move. This gives the bishop a diagonal toward f7, a sensitive square near Black's king. Ask what the bishop attacks and what Black can do. Do not assume every line is an immediate threat: the opponent may defend or move a pawn. A bishop works best when supported by other pieces, and a pair of bishops can be potent when the position is open. Preserve an active bishop when it has a lasting target; trade it when doing so improves your king safety or pawn structure.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop the king-side bishop to an active diagonal.",
        "solution": ["e4", "e5", "Bc4", "Nc6", "Nf3"],
    },
    {
        "unit": "Pieces and special rules", "id": "knights",
        "title": "Knights: the L-shaped move, outposts, and forks",
        "summary": "Navigate knight jumps, centralization, outposts, and tactical attacks.",
        "text": """A knight moves two squares along one direction and then one square sideways, making an L shape. It can jump over pieces, which no other chess piece can do. A knight on d4 can move to eight possible squares when none are blocked by the board edge. It captures only an enemy piece on its destination square. Because the move is unusual, saying the source and destination aloud is helpful: 'knight g1 to f3.' In algebraic notation, that move is Nf3.

A knight's influence depends strongly on its location. Near the center it can reach more squares; on an edge it has fewer choices. A secure outpost is a square in enemy territory that cannot be driven away by an opposing pawn and is protected by a friendly pawn or piece. A knight on an outpost can attack targets and remain there. A knight is valuable in closed positions where bishops' diagonals are blocked. It may be less effective when the position opens and targets exist far across the board.

Knights create forks because a single jump can attack two or more pieces at once. A fork of the king and queen is powerful: the king must answer check, allowing the knight to capture the queen next. Always verify that the fork is real. The opponent may capture the knight, move the queen with check, or have a tactical defense. A knight can also give check while attacking a rook or another valuable target. Checks deserve special attention because they limit the opponent's choices.

In openings, developing a knight toward the center usually helps control central squares and prepares castling. Moving the same knight repeatedly while other pieces remain undeveloped can waste time. Knights can guard pawns and protect each other, but they may block a rook or bishop if placed carelessly. In endings, a knight can support a passed pawn and attack both wings, though it may struggle to catch a distant passer because it cannot travel in a straight line.

The exercise uses the ordinary opening development of a knight. Listen to the board's legal destinations and play the knight to f3. Then observe the opponent's scripted reply. When examining any knight move, list the squares it attacks after moving, and check whether it is itself defended. This simple habit turns a piece that seems mysterious into a predictable set of jumps. Coordinates, not visual color, identify its route.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop the king-side knight toward the center.",
        "solution": ["Nf3", "d5", "Nc3"],
    },
    {
        "unit": "Pieces and special rules", "id": "queen",
        "title": "The queen: power, coordination, and safe timing",
        "summary": "Combine rook and bishop movement without exposing the queen too early.",
        "text": """The queen combines the movement of a rook and a bishop: it may slide along a rank, file, or diagonal for any unobstructed distance. It cannot jump, and it captures by landing on an enemy piece. Its reach makes it the most powerful ordinary piece, usually estimated at nine pawns. Because the queen is valuable, an attack on it can gain time if the queen must retreat while the attacker develops a piece.

Beginners often bring the queen out early to attack the king or win a pawn. This can work when the opponent makes a serious mistake, but it can also let the opponent develop pieces by attacking the queen. The queen has to spend moves escaping instead of building coordination. A better general plan is to develop knights and bishops, secure the king, and bring the queen to a useful square when the position supports it. This is a guideline, not a rule: sometimes an early queen move is necessary to defend or exploit a tactic.

The queen is strongest when it cooperates with other pieces. A queen and bishop can aim at the same king-side squares; queen and rook can create a battery on a file; queen and knight can produce mating threats or forks. If the queen attacks a target, check whether another piece protects it. If it is alone, the opponent may simply defend. Avoid confusing reach with control: a queen may attack a square through a line, but an intervening piece blocks that line.

Trading queens often reduces immediate king danger, but the resulting endgame can favor either side. Before exchanging, compare pawn structure, king activity, passed pawns, and minor-piece quality. A queen can stop a passed pawn from far away, but a connected pair of passers may overwhelm it. In a queen ending, checks can force the king to move and can create perpetual-check draws, so king shelter and checking distance matter.

The exercise shows a simple opening where White develops without exposing the queen. It asks you to play e4, then the scripted Black reply, and continue with the queen only when the move is supported by the position. When you consider a queen move, ask: what is the threat, what can attack the queen, and what squares become weak after it leaves? The queen's power is most useful when it does not have to work alone.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Build a center before bringing the queen into the game.",
        "solution": ["e4", "e5", "Qh5", "Nc6", "Bc4"],
    },
    {
        "unit": "Pieces and special rules", "id": "king_and_check",
        "title": "The king: safety, check, double check, and the endgame",
        "summary": "Protect the king, answer checks, and activate it when queens are gone.",
        "text": """The king moves one square in any direction, provided the destination is not attacked by an enemy piece. It cannot move next to the opposing king. The king is the only piece that cannot be captured; an attack on it is called check. A player in check must make a legal move that removes the check. The response may move the king, capture the checking piece, or interpose a piece between a sliding attacker and the king. A knight's check cannot be blocked because a knight jumps to its target squares.

Double check means two pieces attack the king at once. Capturing one attacker or blocking one line does not stop both, so the king normally has to move to a safe square. Discoveries happen when one piece moves and reveals an attack from a piece behind it. A discovered check is especially forcing; if the moving piece also checks, the result may be double check. Always inspect every line when a piece moves from between an attacker and the king.

King safety is a central middlegame concern. Castling often moves the king away from the center and connects a rook, but castling does not make the king invulnerable. Pawns in front of the king can be pushed or captured, opening files and diagonals. Moving those pawns creates permanent holes. Do not launch an attack with pawns around your own king unless you understand the danger. Keep enough defenders nearby and watch for checks that remove a defender or force the king into the open.

When queens and many pieces are exchanged, the king changes from a piece to hide into a strong fighting unit. In an endgame the king can approach pawns, support its own passer, and attack the opponent's pawns. Centralize it when it is safe. Opposition is a key pawn-ending idea: kings facing each other with one square between them can use the side to move to determine who must give way. The king should not remain passive on the edge if it can help the action.

In the exercise, the White king is in rook check. Move it to f1, a square not controlled by the rook. The practice board rejects an illegal move and lets you retry. Before each king move, ask whether the destination is attacked, whether another check remains, and whether your move walks into a fork. In an ending, ask the same safety question but also look for the king's route to the pawns. The king's role depends on the phase of the game.""",
        "fen": "4k3/8/8/8/8/8/4r3/4K3 w - - 0 1",
        "prompt": "White is in check from the rook. Move the king to a safe square.",
        "solution": ["Kf1"],
    },
    {
        "unit": "Tactics", "id": "forks_double_attacks",
        "title": "Forks and double attacks",
        "summary": "Create one move that threatens two targets, especially with check.",
        "text": """A double attack creates two threats with one move. The opponent may be able to meet one threat but often cannot meet both. A fork is a familiar double attack in which one piece attacks two or more targets at the same time. Knights are famous for forks because their jumps can attack pieces that are not on the same line. Pawns, queens, rooks, bishops, and even kings can fork as well.

To find a fork, first list valuable targets: the king, queen, rooks, and loose minor pieces. Then look for a square from which one of your pieces attacks two targets. A fork involving check is especially forcing because the opponent must answer the check before dealing with the second target. In the sample position, a knight jumps to e5 with check and also attacks the queen on f7. The black king has to respond, and the queen may then be lost.

Do not count every pair of attacked pieces as a winning fork. The targets may be defended, one target may move with check, or your forking piece may be captured. Calculate the opponent's strongest response. After the fork, can you actually take the queen or rook? Is the king's escape square safe? Does the opponent have a counter-check? A tactic is a sequence, not just a picture of two attack arrows.

You can defend against forks by keeping important pieces on safe squares, avoiding loose pieces, and watching for enemy knight jumps. Before moving a king or queen, check all knight destinations. Before taking a pawn, verify that your queen will not become a target on the same move. Sometimes the best defense is to create a stronger threat of your own or move one target while protecting the other.

Practice by naming the two targets and the move that attacks them. The board exercise asks White to play Ne5+. Use arrows to locate the knight and press Enter on e5. A correct move receives a short success sound; a wrong move receives an error cue and leaves the position ready for another try. Afterward, replay the idea in your mind: the knight checks the king and attacks the queen. The check makes the second threat difficult to ignore. This pattern appears at every skill level.""",
        "fen": "8/5q2/6k1/8/2N5/8/8/4K3 w - - 0 1",
        "prompt": "Find the knight fork: give check while attacking the queen.",
        "solution": ["Ne5+"],
    },
    {
        "unit": "Tactics", "id": "pins_skewers",
        "title": "Pins and skewers",
        "summary": "Restrict a piece by attacking what stands behind it, then exploit the line.",
        "text": """A pin is a line attack against a piece that cannot safely move because something more valuable stands behind it. An absolute pin is against the king: moving the pinned piece would expose its king to check, so the move is illegal. A relative pin is against a queen, rook, or another valuable target. The pinned piece may legally move, but doing so can lose material. Bishops, rooks, and queens can pin along diagonals, files, or ranks.

A skewer is related but reverses the order of the targets. The more valuable piece is in front and is attacked first. When it moves away, the piece behind it may be captured. A rook or bishop can create a skewer along a straight line or diagonal. The defender may respond by moving the rear piece, interposing a piece, capturing the attacker, or counterattacking. A skewer only wins material if the line remains effective after the first target moves.

Pins and skewers depend on alignment. Imagine a line from the attacker through the first target toward the second. If a piece blocks the line, the attacker cannot reach the rear target. The piece in front may be a shield. Moving that shield can reveal the attack, while adding another defender may make the tactic harmless. When you see a pinned piece, ask whether you can increase pressure, attack its defender, or force it to move. Do not rush to capture a pinned piece if doing so opens a stronger counterattack.

Defending against a pin includes moving the king or valuable piece off the line, interposing a piece, exchanging the attacker, or adding support. Sometimes a pinned piece can still capture the attacker or move if the move keeps the king safe and the target behind it defended. Relative pins are not absolute restrictions. Check the actual legal moves before assuming a piece is stuck.

In the exercise, a bishop on b5 pins the knight on c6 to the king on e8 along the diagonal b5-c6-d7-e8. Bxc6+ removes the pinned knight and gives check along the newly opened diagonal. After solving, trace the line square by square. The lesson is not that every pinned piece must remain still; it is that moving it may uncover a more important loss. Read the board's square names to follow the geometry even if light and dark squares are difficult to distinguish.""",
        "fen": "4k3/8/2n5/1B6/8/8/8/4K3 w - - 0 1",
        "prompt": "Capture the pinned knight with check and open the bishop's line.",
        "solution": ["Bxc6+"],
    },
    {
        "unit": "Tactics", "id": "discovery_deflection",
        "title": "Discovered attacks, deflection, and zwischenzug",
        "summary": "Uncover a hidden attacker, lure a defender away, and look for an in-between move.",
        "text": """A discovered attack happens when a piece moves away and reveals an attack from a friendly piece behind it. The moving piece can create its own threat at the same time. If the revealed line attacks the king, it is a discovered check. If the moving piece also checks, both attacks occur together as double check. Because a discovered check forces a response, the moved piece may have time to capture another target or create a separate threat.

Deflection is a tactic that lures a defender away from an important square or piece. The defender may be overloaded: it has more defensive jobs than it can perform. If you attack one of its jobs with a forcing move, it may abandon another. A decoy lures an enemy piece onto a vulnerable square; interference places a piece between a defender and something it protects. These ideas often combine. A sacrifice can be correct if it pulls a king or queen away from the defense of a mating square.

Zwischenzug is German for an in-between move, often called an intermediate move. Instead of making the expected recapture immediately, a player inserts a forcing check, capture, or threat. The opponent must answer, and the position changes before the original exchange is resolved. For example, after an exchange, a checking move may win a tempo to save a piece or improve the result of the trade. The in-between move must be calculated carefully; if the opponent can ignore it, the move may simply lose time or material.

When a line opens, ask what the piece behind it attacks. When a defender is challenged, list every task it performs. When a capture seems automatic, pause and search for checks and forcing moves first. The opponent also has these resources, so do not assume a recapture is forced. Look at the king's safety, queen attacks, and loose pieces after every forcing move.

The exercise is a short demonstration line: White develops the bishop to b5 after the center opens, creating pressure on the knight that supports the center and placing the bishop on the king's diagonal. Later lessons use custom positions to explore discovered attacks and deflection in more depth. During practice, use the screen-reader announcements to identify pieces revealed by each move. The tactical idea is the change in the lines of attack, not merely the move's SAN name.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Open the center and reveal a bishop's diagonal pressure.",
        "solution": ["e4", "e5", "Nf3", "Nc6", "Bb5"],
    },
    {
        "unit": "Tactics", "id": "mate_patterns",
        "title": "Checkmate, double check, and escape squares",
        "summary": "Recognize mating nets and coordinate pieces around the enemy king.",
        "text": """Checkmate is check with no legal response. The king cannot move to a safe square, the attacking piece cannot be captured, and the check cannot be blocked. A mating net is a set of coordinated attacks that gradually removes the king's escape squares. The queen often delivers the final check, but a rook, bishop, knight, pawn, or discovered attack can give mate. One piece usually controls escape squares while another gives check.

To test whether a move is mate, examine every legal response, not only the king moves. The defender might capture the checking piece, interpose a piece, or use a counter-check if legal. Double check sharply limits defenses: the king normally must move because two attackers are checking. A discovered check may combine the moving piece's threat with the revealed line. These checks can win material even when they are not mate.

A familiar beginner pattern is the Scholar's Mate attempt. White may aim the queen and bishop at f7, but Black can defend that square, develop a knight with tempo, or move the king when appropriate. This pattern teaches coordination and defense, but copying an early queen attack without calculation is unreliable. The defender should count attackers and defenders, inspect the king's legal squares, and avoid moving a key defender away. A threatened mate is a reason to calculate; it is not a reason to panic.

When attacking, remove defenders and control escape squares. When defending, trade a dangerous attacker if possible, create an escape square before it is needed, or block the line. A pawn move can create luft, a small breathing square for the king, but it can also weaken the position. King safety is best prepared before the attack begins.

The exercise plays a short mating pattern on the board. The practice script advances only after your correct moves and speaks the opponent's reply. Follow the queen and bishop lines to f7, then check whether the king can capture, flee, or block. The course accepts only the saved line for this practice, but real positions may have multiple winning moves. The goal is to understand the geometry, then calculate the defender's best response rather than memorizing a trap.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Play the Scholar's Mate pattern and listen for the final checkmate announcement.",
        "solution": ["e4", "e5", "Bc4", "Nc6", "Qh5", "Nf6", "Qxf7#"],
    },
    {
        "unit": "Endgames", "id": "pawn_endgames",
        "title": "Pawn endings: opposition, the square, and promotion races",
        "summary": "Activate the king, calculate pawn races, and use opposition.",
        "text": """A pawn ending contains only kings and pawns. The king becomes an active piece and often decides the result. Before pushing a pawn, calculate whether the opponent's king can stop it. The rule of the square is a quick test for a lone passed pawn: imagine a square from the pawn to its promotion rank, with equal width and height. If the opposing king can enter that square on its move, it may catch the pawn; otherwise the pawn may promote. Side-to-move and pawn pushes can change the calculation, so verify with exact moves.

Opposition is a relationship between kings. When the kings face each other with one square between them, the player not forced to move may have the opposition. That player can make the opponent give way, then approach a key square. In a basic king-and-pawn ending, opposition can decide whether the attacking king escorts the pawn or the defending king blocks it. The direct route is not always best; sometimes the king must step to the side to gain the opposition.

Passed pawns should be supported by the king. A rook pawn can be especially difficult to promote if the defending king reaches the promotion corner and the attacking king cannot help. A pawn majority on one wing can create a passed pawn by advancing and exchanging pawns. Do not push a pawn merely because it is protected: calculate the opponent's king route and whether a breakthrough is possible. In a race, count moves to promotion, include whose turn it is, and check whether the promoting move gives check.

The king can escort a pawn from behind or beside it, but the exact route matters. A pawn often needs to reach a key square before advancing. If the pawn blocks its own king, it may prevent progress. Opposition, triangulation, and reserve tempi help manipulate who must move. A tempo is one move; a spare pawn move can be used to hand the move to the opponent at the right moment.

The practice position asks you to centralize the king before advancing. Move one square at a time and listen to the spoken occupant and legal destinations. The full line includes a scripted reply when required. After the exercise, count the pawn's remaining moves and compare that with the defending king's distance. These methods turn an ending into a concrete calculation rather than a vague race. A pawn ending can be drawn or won by a single tempo.""",
        "fen": "8/8/8/8/4k3/8/4P3/4K3 w - - 0 1",
        "prompt": "Centralize the king to support the pawn before trying to advance it.",
        "solution": ["Kf2"],
    },
    {
        "unit": "Endgames", "id": "rook_endgames",
        "title": "Rook endings: activity, checks, and passed pawns",
        "summary": "Use active rooks, cut off the king, and support passers from behind.",
        "text": """Rook endings are common because rooks often survive exchanges. They are difficult because rooks can give checks from far away and attack pawns across ranks and files. The first principle is activity: an active rook restricts the enemy king, attacks pawns, and supports its own passer. A passive rook that merely guards one pawn may let the opponent's king enter or create a second weakness. If you can activate the rook with tempo, do that before collecting material.

Rooks are often strongest behind passed pawns. From behind your own pawn, the rook can support its advance; from behind the enemy pawn, it can attack the passer without standing in front of it. A rook can also cut off the opposing king by occupying a rank or file. This separation gives your king and pawns time to act. When defending, use checks from behind or from the side to delay the passer. Avoid placing the rook where the advancing pawn attacks it with tempo.

King activity matters, but rooks can make king approaches dangerous with repeated checks. Seek shelter from checks by advancing toward the rook, using pawns as cover, or moving to a square where the checking rook has fewer safe angles. A king and rook can coordinate to build a bridge: the king shelters from checks while the rook supports a pawn's advance. Basic rook-and-pawn-versus-rook positions have exact drawing and winning methods, so do not assume an extra pawn guarantees victory.

When ahead, keep the rook active, avoid unnecessary exchanges if your rook is the stronger piece, and create a second weakness. When defending, keep checking distance, attack pawns from the side, and aim for a fortress or perpetual checking. Rook endings reward accurate calculation. Candidate moves include checks, captures, and threats; inspect all of them before choosing a quiet pawn move.

The board practice here develops a rook to an open line. As you play, name the file and rank the rook controls. On each turn ask whether the rook can become more active and whether the king can safely approach. The course's simple position introduces rook movement; later game reviews and saved positions let you explore more complex rook endings with Stockfish. Engine lines are evidence to study, not a substitute for understanding why activity and checking distance matter.""",
        "fen": "4k3/8/8/8/8/8/8/R3K3 w - - 0 1",
        "prompt": "Move the rook to the eighth rank and give check along the open file.",
        "solution": ["Ra8+"],
    },
    {
        "unit": "Endgames", "id": "queen_endgames",
        "title": "Queen endings: checks, king shelter, and perpetual check",
        "summary": "Manage checking distance and convert or defend passed pawns.",
        "text": """Queen endings are tactically sharp because both queens can give checks from a distance. A material advantage may not be enough to win if the defending queen can check forever. The king needs shelter: friendly pawns, pieces, or the edge of the board can reduce checking angles. Before advancing a pawn or exposing the king, calculate the opponent's forcing checks. A move that wins a pawn but opens a checking route may allow perpetual check and a draw.

Queens attack along ranks, files, and diagonals, so they can simultaneously defend a passer and threaten the enemy king. A queen behind a passed pawn may support it while giving checks. The defending queen often checks from the side or behind, trying to approach the king and pawn. The stronger side should coordinate queen and king, use checks to gain tempi, and avoid allowing the enemy queen to reach a perpetual-check setup. Sometimes trading queens is the clearest conversion, but only if the resulting pawn ending is favorable.

When you are defending, active checks are usually better than passive pawn defense. A queen that only guards one pawn may be tied down. Look for checks that force the king toward the edge or separate it from the passer. If there is no perpetual check, seek a counterattack against the enemy king or pawn. A queen can also sacrifice itself for a dangerous passer if that creates a drawn king-and-pawn ending.

Calculation should begin with forcing moves: checks, captures, and direct threats. For each check, identify every legal king response and whether the queen can be exchanged. Keep a mental count of repeated positions; in formal play, repetition may be claimed under the relevant rules. Do not confuse a series of checks with a guaranteed draw: the attacking side may be able to hide the king or trade queens.

The exercise is an opening-to-queen demonstration. It lets you practice moving the queen only after considering the central position and the opponent's development. On each move, say aloud what the queen attacks and which checking squares are available. For a more advanced study, import a queen ending and inspect candidate moves from both perspectives. The key lesson is king safety and active queen placement, not simply that the queen is the strongest piece.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop the queen only after opening the center and checking the opponent's reply.",
        "solution": ["e4", "e5", "Qh5", "Nc6", "Bc4"],
    },
    {
        "unit": "Endgames", "id": "minor_piece_endgames",
        "title": "Bishop and knight endings and mixed-piece material",
        "summary": "Use king activity, the right bishop, and piece coordination in minor endings.",
        "text": """Minor-piece endings contain bishops and knights, usually with kings and pawns. The king is active, and each pawn structure changes which minor piece is stronger. A bishop can control a long diagonal and both wings, but it only reaches one square color. A knight can reach either color and jump through blockades, but it needs several moves to cross the board. Open positions with targets on both wings often favor a bishop; locked positions with stable outposts can favor a knight.

When you have a bishop, place pawns on the opposite color of your bishop when possible so its diagonals remain open. This is a useful guideline rather than an absolute law. A bishop can attack pawns on both wings, create a passed pawn, and defend from a distance. In a same-colored bishop ending, the defender may build a blockade on the bishop's color. Opposite-colored bishops can make the position drawish because neither bishop can attack the squares controlled by the other; however, extra pieces or multiple passed pawns can change the result.

Knights need outposts and nearby targets. A knight can blockade a passed pawn by occupying a square in front of it, especially if a pawn cannot chase the knight away. It may struggle to stop a rook pawn that is far away. In a knight ending, calculate whether the king can support the knight's route. A knight cannot lose a tempo by sliding along a line; it changes color each move and may need several jumps to reach the target.

With bishop versus knight, avoid general slogans. Ask whether the bishop has open diagonals, whether the knight has an outpost, which pawns are fixed, and whether play is on one wing or two. A bishop pair can be strong in an open position, but blocked by its own pawns. A knight and bishop together can create checkmate; the classical bishop-and-knight mate drives the enemy king to a corner matching the bishop's color and requires precise coordination. It is rare in practical play but teaches piece cooperation.

In the practice board, develop the bishop to an active diagonal and listen for the squares it controls. Later, load positions from your own games and compare a bishop move with a knight move using Stockfish candidate analysis. Explain the reason in words: open line, protected outpost, passed pawn, blockade, or king activity. The engine score alone does not tell you what plan to follow. Minor-piece endings reward patient improvement and precise king routes.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop a bishop to an active diagonal and identify the square color it stays on.",
        "solution": ["e4", "e5", "Bc4", "Nc6", "Nf3"],
    },
]

# A separate, lesson-specific review keeps the article useful as a spoken
# teaching script and brings each lesson into the requested 500–1,000 word
# range without padding every topic with the same generic paragraph.
TEACHER_CHECKS = {
    "chess_basics": """Teacher's guided review: Imagine the board after 1. e4 e5. White's pawn leaves e2, opening a line for the bishop on f1 and queen on d1. Black's reply occupies e5 and contests the center. When White plays Nf3, the knight attacks e5 and controls central squares; Black's Nc6 adds support. Bb5 develops a bishop and pressures a knight that helps defend e5. This is a model of development and central influence, not a forced winning attack. Ask what each move changed and what the opponent can do. A position is not judged by one attractive threat alone. Count attackers and defenders, check the kings, and notice which pieces remain undeveloped. If you forget a rule, return to the relevant lesson rather than guessing. Repetition builds familiarity: study the position, name a candidate move, predict a reply, then compare it with the board. Keep a small notebook of questions that arise. Chess improvement comes from reviewing decisions and seeing patterns again, not from memorizing every opening variation.""",
    "board_coordinates": """Teacher's guided review: Say the coordinates in file-then-rank order. For example, e4 means file e and rank 4. Moving one square to the right from e4 is f4; moving one square upward for White is e5. A diagonal step changes both the file and rank, such as e4 to f5. In algebraic notation, the piece letter comes first, then the destination: Nf3 means a knight arrives on f3. The source may be omitted when only one knight can legally move there. If two knights could reach the same square, notation adds a source file or rank. Captures include an x, checks a plus, and mate a hash. Read 1. d4 d5 2. c4 as White's first pawn move, Black's reply, and White's next pawn move. A board may be visually flipped while coordinates stay fixed. Screen-reader users can move the square cursor, hear the occupant, and use source-then-destination selection. Coordinate language gives every player a shared, precise way to discuss a position.""",
    "rules_and_material": """Teacher's guided review: The piece values are memory aids, not scores printed in the Laws of Chess. A rook is often estimated at five pawns, but a rook trapped behind its own pawns may be less useful than an active knight. A passed pawn near promotion can be worth far more than one point. Before trading, identify what each piece does in this exact position. For a check, do not make a normal move that ignores the attack. Enumerate king moves, captures of the checker, and blocks if the attack is a rook, bishop, or queen line. A knight check cannot be blocked, and double check normally requires a king move. Stalemate is not checkmate: the king is not attacked, but the player has no legal move, so the result is a draw. Tournament procedures can decide how a claim is made and how clocks are handled. The official Laws cover over-the-board play; online sites may automate the rules differently. When you play for study, make the position legal first, then use material and strategy to compare choices.""",
    "pawns": """Teacher's guided review: In the exercise line, e4 advances two squares from the pawn's starting rank. Black's d5 challenges the center. White's exd5 moves the e-pawn diagonally to d5 and captures the pawn there. If the queen recaptures, material may be equal, but the queen has moved early and White may gain time by developing with an attack. This illustrates why a capture should be evaluated by the resulting position, not merely by counting the pawn exchange. A pawn move can open a bishop diagonal, support a knight, or create a weakness on a square it no longer controls. Look at the squares behind an advancing pawn: pieces may occupy them after the pawn passes. In an ending, a passed pawn can force the king to stop it. For promotion, count the moves required and check whether the promotion gives check. For en passant, remember the right exists for exactly one move. These details turn pawn play into a strategic subject rather than a simple forward march.""",
    "en_passant": """Teacher's guided review: Reconstruct the move that created the position. Black began with a pawn on d7 and advanced it two squares to d5. White already had a pawn on e5. The target square d6 is recorded in the position because the capture is available now. White's pawn goes from e5 to d6; the black pawn is removed from d5. The capture is diagonal, just like a normal pawn capture, but the destination is empty before the move. If White instead moves a king or knight, Black's pawn remains on d5 and the special right expires. This is why the FEN contains an en-passant target square. Check the opened e-file after the capture: removing the e5 pawn may reveal a rook or queen line toward a king. If that leaves White's king in check, the capture is illegal. The rule is symmetrical for Black and White. When reviewing a game, verify that the two-square pawn move came from its starting rank and that no intervening square was occupied. The legal-move announcement tells you whether the capture is available in this exact position.""",
    "promotion": """Teacher's guided review: In the exercise, the pawn is one move from the last rank. Select a7, then a8. The chosen queen replaces the pawn on a8 and attacks the black king along the eighth rank, so the notation includes a plus sign. The king must answer this check. A promotion can be quiet, check, or checkmate depending on the new piece's attacks and the escape squares. When underpromotion is relevant, compare the legal moves after choosing a knight, rook, or bishop. A knight's unusual jump can give a check that a queen cannot; a rook may avoid stalemate by controlling fewer nearby squares. Never promote to a queen automatically without checking whether the king is stalemated. Conversely, do not underpromote just because a puzzle mentions it: choose the piece that wins or saves the game. In a race, count both sides' moves, include the opponent's turn, and look for checks that gain time. A rook behind a pawn or a king near the promotion square can change the result. A pawn's destination and the new piece are part of the same legal move.""",
    "rooks_castling": """Teacher's guided review: A rook's line is clear only when every intervening square is empty. In the castling position the king and rooks occupy their starting squares, and the squares between each king and rook are empty. White's O-O moves the king from e1 to g1 and the rook from h1 to f1. It is a king move for move notation and clock purposes, even though two pieces change squares. Black's castling rights remain available in this sample. If the king had previously moved and returned, White could not castle. If f1 were attacked, White could not pass through that square during king-side castling. An attacked rook does not by itself prohibit castling. In ordinary play, the center can be open or closed; castle only after checking whether the destination is safe. Rooks often become stronger later when pawns leave their files. Open-file control, rook activity, and passed-pawn support are recurring plans. At the board, listen for both resulting squares after castling so you can confirm that the king and rook were placed correctly.""",
    "bishops": """Teacher's guided review: The bishop on f1 reaches c4 along e2, d3, and c4. The e-pawn's move clears e2; d3 is empty, so the diagonal is open. From c4, the bishop looks toward f7 through d5 and e6. Black's knight on c6 develops and helps control central squares. Note that the bishop on c4 occupies a light square, so it will remain on light squares even after moving. The second bishop began on a dark square and controls the other color complex. Do not call a bishop bad just because its pawns occupy the same color; ask whether it has targets and whether it can leave its own pawn chain. In an opposite-colored bishop ending, one bishop may not challenge the other's squares, often making defense easier, but extra rooks or queens can create a strong attack. Square names let you trace diagonals without relying on color perception. When evaluating a bishop move, check the line, target, pawn blockages, and whether the bishop is defended.""",
    "knights": """Teacher's guided review: From g1, the White knight can move to f3 or h3 in the starting position; the other theoretical L-shaped destinations are off the board or occupied by White pieces. Nf3 places it nearer the center and attacks e5 and g5. Black's d5 contests the center, then Nc3 adds support to d5 and e4. A knight's destinations change every turn, so list them after it moves. It cannot be blocked by a pawn on the path because it jumps, but it still cannot land on a friendly piece. When searching for forks, imagine the knight's next destinations and check whether two valuable targets lie there. A protected outpost can be more important than a pawn capture because it restricts the opponent for many moves. Avoid moving a knight to the edge without a clear reason; it may need several turns to return. The move Nf3 also helps prepare castling. After the challenge, explore the knight's legal destinations with arrows and listen to the square announcements.""",
    "queen": """Teacher's guided review: Queen moves obey the same blocking rule as rook and bishop moves. In the exercise, Qh5 travels diagonally from d1 through e2, f3, and g4 after the e-pawn and knight have moved away. Black's Nc6 develops while attacking the central position; White's Bc4 develops and supports pressure near f7. The queen and bishop aim at related squares, but Black is not obliged to allow a quick mate and can defend. Do not confuse a threat with a forced win. If the queen is attacked by a developing knight, calculate whether it has a safe retreat and what the attacker gains. A queen trade may remove danger or simplify into a favorable ending, but inspect the pawn ending before exchanging. In queen endings, forcing checks can create repetition, while a sheltered king may escape. For each queen move, name its targets, its defenders, and the opponent's forcing reply. The queen's greatest power comes from coordinating with pieces that can protect it and exploit its threats.""",
    "king_and_check": """Teacher's guided review: The rook on e2 attacks the White king on e1 along the e-file. Kf1 moves one square diagonally and leaves the rook's file, so the king is no longer in check. A move to e1 would be no move at all, and moving to e2 would attempt to capture a rook on a square the king can capture only if that square is not protected. This exercise asks you to find one safe response, but a real position can have several. A double check usually leaves only king moves because moving another piece cannot block both lines at once. In a middlegame, keep the king sheltered; in an endgame, bring it toward pawns and central squares. Castling helps only when its route and landing square are safe. A pawn shield is useful, but advancing it creates holes that cannot be restored. When the kings are near each other in an ending, each square matters: kings may not touch, and a king cannot move into an attacked square. Think of the king as a protected objective early and an active piece later.""",
    "forks_double_attacks": """Teacher's guided review: The White knight begins on c4. Ne5 is a legal knight jump. From e5 it attacks g6, where the Black king stands, and f7, where the queen stands. This is a fork with check. The king's obligation to escape gives White time to address the queen afterward. Before playing a fork, check if the knight can be captured on e5 and whether the king has a forcing counterattack. A double attack can also be made by moving a queen or rook so it attacks a king and a loose piece. Checks are forcing because the opponent cannot ignore them; a threat against two non-king pieces may allow the opponent to choose which one to save. The defender can prevent forks by moving a target, adding protection, or placing the pieces on squares where one attacker cannot reach both. When solving tactics, identify the exact targets rather than saying only 'I attack two things.' That makes the sequence easier to calculate and to explain to a coach.""",
    "pins_skewers": """Teacher's guided review: Follow the bishop's diagonal: b5, c6, d7, e8. The black knight on c6 is the first piece on that line, and the black king on e8 is behind it. If the knight moves away, the bishop would attack the king, so the knight is absolutely pinned and cannot legally move if it exposes check. Bxc6 removes the knight and opens the bishop's diagonal to the king, giving check. A skewer reverses the order: the valuable king or queen is attacked first, and when it moves the piece behind it may be captured. The attacker needs a clear line and a target behind the first piece. A relative pin to a queen is not a legal restriction; the pinned piece may move if the player accepts the loss or has a counter-tactic. Add pressure only after checking defenders. A pin can be broken by moving the king, interposing, exchanging the attacker, or adding protection. Name the attacking piece, the front blocker, and the rear target to describe the geometry.""",
    "discovery_deflection": """Teacher's guided review: A discovered attack changes the line behind a moving piece. Before that piece moves, it blocks a rook, bishop, or queen. Once it leaves, the rear piece attacks a target. The moving piece may also create a threat, giving the defender two problems. If the revealed line checks the king, calculate the king's legal responses first. Deflection is different: you deliberately force a defender to leave a square or target. An overloaded piece may be unable to protect everything. An intermediate move delays the expected capture or recapture; checks are common because they force an answer. Compare the position before and after the forcing move, including whose turn it is and whether the original target remains. The exercise's bishop move is a positional demonstration of a line and pressure, not a forced discovered-check combination; use the written example to understand the idea and then study a saved tactical position for a true discovery. In every case, inspect the opponent's best reply rather than assuming the threat succeeds.""",
    "mate_patterns": """Teacher's guided review: The Scholar's Mate line is a teaching example of coordinated pressure, not an opening recommendation. White's bishop and queen both influence f7. After the scripted Black moves, Qxf7 gives check. To verify mate, inspect each king move, each possible capture of the queen, and every possible block. The queen is protected by the bishop on c4 along the diagonal c4-d5-e6-f7; Black's king cannot capture it. The queen controls important escape squares, and the other pieces limit the remaining defenses. If one defensive move were legal, the position would be check but not checkmate. Double-check positions are usually answered by a king move because both attacks must be stopped at once. A mating net is built by controlling escape squares before the final check. When defending, count attackers and defenders and find a safe square or trade. When attacking, do not sacrifice unless the resulting line remains forcing. Replay the final board with the square names and identify which piece controls each escape square.""",
    "pawn_endgames": """Teacher's guided review: The white king's move toward the center should be evaluated by the squares controlled by the black king. Kf2 brings White's king closer to the e-pawn without stepping onto an attacked square in this position. It is not yet a forced win: Black can challenge the pawn and both sides must calculate. The rule of the square is a quick distance test for a passer, but opposition handles positions where kings block each other. If kings face with one square between them, the player to move may have to give ground. A spare pawn move can change whose turn it is and win the opposition. Count promotion moves with the side to move included. If the pawn reaches the last rank with check, the defender's king may not have time to capture it. Rook pawns can be drawn if the defending king reaches the corner. Do not push before bringing the king to a useful square. In a pawn ending, a king route and one tempo can be more important than a pawn's nominal value.""",
    "rook_endgames": """Teacher's guided review: In the diagram, the rook can travel from a1 up the a-file because every square is empty. Ra8+ reaches the eighth rank and attacks the king on e8 across the rank. The king must respond to check. The rook is active, but the exercise does not claim that this move wins; it demonstrates an open line and a forcing check. In a rook ending, active checking may delay a passed pawn, while a rook behind a passer can support or stop it. A rook on the seventh rank can attack pawns and restrict the king. Do not leave the rook tied to one pawn if it can create counterplay elsewhere. When ahead, activate the rook and king together; when defending, keep checking distance and attack the passer from the side. Rook endings are often drawn despite an extra pawn, so inspect king shelter and perpetual checks. Use engine analysis to compare candidate moves, then explain the purpose in plain language: activity, cutoff, support, or defense.""",
    "queen_endgames": """Teacher's guided review: The challenge line demonstrates queen development; the text's endgame ideas apply when few pieces remain. In a queen ending, start every calculation with checks because queens can attack from far away. Ask whether a check forces the king to a worse square, allows a queen exchange, or merely repeats the position. A perpetual check can save a losing position if the king cannot escape, but a series of checks is not automatically a draw. The stronger side should coordinate king and queen, shelter from checks, and support the passer. The defender should activate the queen and search for checking angles rather than guarding passively. If queens can be exchanged, calculate the pawn ending that follows: a queen trade may remove a dangerous attack but also simplify into a drawn position. Passed pawns can distract the queen, while a checking queen may force the king away from its support. Compare forcing moves before quiet pawn pushes. A saved game board can show candidate lines from both sides for a real example.""",
    "minor_piece_endgames": """Teacher's guided review: A bishop never changes its square color; a knight alternates square colors on each move and can jump over blockers. Compare the actual pawn structure before deciding which piece is better. Fixed pawns on the bishop's color may restrict it, but the bishop can still attack a target or defend a weak square. A knight outpost is valuable when a pawn cannot chase it and it attacks useful squares. In opposite-colored bishop endings, each bishop controls squares the other cannot contest, which often supports a blockade, while extra major pieces may still create mating attacks. The bishop-and-knight mate requires cooperation: the king and pieces drive the lone king toward the corner controlled by the bishop. For everyday endings, activate your king, create a passed pawn, and improve the minor piece before rushing. During review, record why a piece is strong in this position: open diagonals, stable outpost, target access, or blockade. This explanation is more useful than memorizing 'bishop beats knight' or the reverse.""",
}

from .chess_lessons_advanced import (  # noqa: E402 - append the advanced chapters after the foundational course.
    ENDGAMES as _ADVANCED_ENDGAMES,
    MIDDLEGAME as _MIDDLEGAME_LESSONS,
    OPENINGS as _OPENING_LESSONS,
    TACTICS as _TACTICAL_LESSONS,
    TEACHER_CHECKS as _ADVANCED_TEACHER_CHECKS,
)

_FOUNDATION_LESSONS = list(LESSONS)
LESSONS[:] = (
    _FOUNDATION_LESSONS[:3]
    + _FOUNDATION_LESSONS[3:11]
    + _OPENING_LESSONS
    + _MIDDLEGAME_LESSONS
    + _FOUNDATION_LESSONS[11:14]
    + _TACTICAL_LESSONS
    + _FOUNDATION_LESSONS[14:]
    + _ADVANCED_ENDGAMES
)
TEACHER_CHECKS.update(_ADVANCED_TEACHER_CHECKS)


def previous_lesson_id(lesson_id: str) -> str | None:
    """Return the previous lesson in the same curriculum section, if any."""
    index = lesson_index().get(lesson_id)
    if index is None:
        return None
    unit = LESSONS[index]["unit"]
    return next((lesson["id"] for lesson in reversed(LESSONS[:index])
                 if lesson["unit"] == unit), None)


def next_lesson_id(lesson_id: str) -> str | None:
    """Return the next lesson in the same curriculum section, if any."""
    index = lesson_index().get(lesson_id)
    if index is None:
        return None
    unit = LESSONS[index]["unit"]
    return next((lesson["id"] for lesson in LESSONS[index + 1:]
                 if lesson["unit"] == unit), None)


INDEPENDENT_REVIEW = """Independent teacher exercise: Before moving, say whose turn it is and name the piece and square involved. State the goal of your move in one short sentence. After the move, identify what changed: a line opened, a defender moved, a pawn structure changed, or a king became safer. Give the opponent one chance to respond and name its strongest legal reply. Then say whether your original plan still works. If you make a wrong move, return to the position and compare the piece's legal destinations before trying again. Replaying the line slowly is useful; memorizing a move without its reason is not. When you finish, summarize one idea from the lesson and one question you still have. The same routine works with a screen reader because every square, piece, and move can be described precisely by name."""


def lesson_index() -> dict[str, int]:
    return {lesson["id"]: index for index, lesson in enumerate(LESSONS)}
