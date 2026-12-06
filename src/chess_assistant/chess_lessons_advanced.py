"""Advanced follow-on lessons for openings, planning, tactics, and endings."""

OPENINGS = [
    {
        "unit": "Openings", "id": "opening_principles", "title": "Opening principles and the Italian Game",
        "summary": "Develop, contest the center, castle, and recognize a classic Italian main line.",
        "text": """The opening is the first phase of a chess game. Its purpose is to develop pieces, influence the center, protect the king, and connect the rooks. Development means bringing pieces from their starting squares to useful places where they control central squares or support a plan. Knights and bishops usually move before the queen and rooks because they have clear routes and prepare castling. A piece is not developed merely because it has moved; it should contribute to the position.

The center includes d4, e4, d5, and e5. You may occupy these squares with pawns or control them with pieces. A large pawn center can gain space but may become a target. A distant bishop can influence the center if its diagonal is open. After each pawn move, ask which squares it controls and which squares it has stopped guarding. A tempo is one move; repeatedly moving the same piece can let the opponent develop with useful threats.

The Italian Game begins 1. e4 e5 2. Nf3 Nc6 3. Bc4. White develops the bishop toward f7, a sensitive square near Black's king. Black often answers 3...Bc5, developing a bishop to an active diagonal. White can support the center with c3 and prepare d4, or castle and build more slowly. A common central line is 4. c3 Nf6 5. d4 exd4 6. cxd4 Bb4+ 7. Nc3. White's knight blocks check while developing. The line illustrates how opening moves have several purposes.

Opening principles are guides, not unbreakable laws. A tactical opportunity, a threat to the king, or a move that prevents a strong pawn break can be more important than routine development. A main line is a well-studied continuation, not a forced win. If an opponent deviates, identify the new threats and return to development, king safety, and central control. Do not copy moves without checking that their reason still applies.

In practice, name what each move does: develops, attacks the center, opens a line, protects the king, or creates a threat. The board challenge plays a short Italian setup and lets you hear the square names. Compare it with the Ruy Lopez, Queen's Gambit, and Sicilian lessons. Learning plans and pawn structures will help you respond when an opponent leaves the memorized line.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Play the Italian setup: control the center, develop the knight, then the bishop.",
        "solution": ["e4", "e5", "Nf3", "Nc6", "Bc4"],
    },
    {
        "unit": "Openings", "id": "ruy_lopez", "title": "Ruy Lopez: the Spanish Opening",
        "summary": "Learn the bishop's pressure on c6, central plans, and a classical main line.",
        "text": """The Ruy Lopez, also called the Spanish Opening, starts 1. e4 e5 2. Nf3 Nc6 3. Bb5. White's bishop attacks the knight on c6, which helps defend Black's e5-pawn. This is indirect pressure: the knight is not absolutely pinned because it can legally move, and other pieces may defend e5. White may later exchange the bishop for the knight to damage Black's pawn structure, but that trade is not automatically favorable. The opening is about lasting central pressure and piece coordination.

A popular main line continues 3...a6 4. Ba4 Nf6 5. O-O. Black asks the bishop to decide what it will do, and White usually preserves it on a4. Black develops a knight and attacks e4. White castles to protect the king and activate a rook. A common continuation is ...Be7, Re1, ...b5, Bb3, and ...d6, though move orders vary. The game can remain closed while both sides maneuver for a central break.

White often supports e4 and considers d4. Black can challenge with ...d5 or gain space on the queen side. The bishop on a4 may retreat to b3, exchange on c6, or continue supporting central pressure. Black should not move the c6-knight without checking what happens to e5. White should not assume that attacking the knight wins a pawn; Black can add support, counterattack, or change the center.

The Ruy Lopez is a useful lesson in targets. Ask what a piece defends, what supports that defender, and what pawn structure results if pieces are exchanged. Both players develop naturally, but their plans differ. White may use central space and long-term pressure. Black may seek active counterplay and a timely pawn break. The opening's reputation does not replace calculation: each move can change whether the bishop should stay or trade.

The challenge follows the classical moves through White's castle. Listen to how the bishop remains on a4 and the knight develops before the king moves. The exercise stops at a sensible training point rather than trying to encode every branch. When you review a real Ruy Lopez, explain whether the c6-knight is pinned, merely pressured, or free to move. That distinction prevents an opening idea from becoming a false tactical claim.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Play the Ruy Lopez main line and castle after developing the bishop.",
        "solution": ["e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6", "O-O"],
    },
    {
        "unit": "Openings", "id": "queens_gambit_sicilian", "title": "Queen's Gambit and Sicilian Defence main lines",
        "summary": "Compare a central pawn offer with an asymmetric counterattack.",
        "text": """The Queen's Gambit begins 1. d4 d5 2. c4. White's c-pawn challenges Black's central d-pawn. Black may accept, decline with ...e6, or choose another defense. Accepting does not guarantee that Black can keep the pawn: White may recover it with development or use the open c-file. A classical declined line is 1. d4 d5 2. c4 e6 3. Nc3 Nf6 4. Bg5 Be7 5. e3 O-O 6. Nf3. Both sides develop while maintaining central tension. White may prepare e4; Black often challenges with ...c5 or exchanges on c4.

The Sicilian Defence starts 1. e4 c5. Black challenges d4 from the side rather than mirroring White with ...e5. A common Open Sicilian is 1. e4 c5 2. Nf3 d6 3. d4 cxd4 4. Nxd4 Nf6 5. Nc3. White gets central space while Black exchanges the c-pawn for White's d-pawn and seeks active play on the c-file. The resulting structures are asymmetric, so each side has different plans and weaknesses.

The Queen's Gambit teaches central pressure and pawn structure. The Sicilian teaches counterplay and the value of an open file. Neither opening wins by name. In both, develop pieces, keep the king safe, and calculate pawn breaks. In the Sicilian, opposite-side castling sometimes leads to races, but many games remain positional. In the Queen's Gambit, the bishop on c1 may need careful development because the e6-pawn can restrict it.

When studying a main line, learn the purpose of each move and one or two typical plans. Do not memorize a sequence without knowing the opponent's threats. If the opponent deviates, identify whether the center is attacked, whether a piece is hanging, and whether a king can castle. A transposition occurs when different move orders reach the same position. Move order matters because it can avoid a tactic or prevent the opponent from choosing a preferred setup.

The practice challenge uses the Queen's Gambit Declined line. After completing it, replay the Sicilian sequence by reading its printed line aloud: e4, c5, Nf3, d6, d4, cxd4, Nxd4, Nf6, Nc3. Compare which pawn file opens and what each side attacks. This comparison develops a repertoire based on plans rather than memorized labels.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Play the Queen's Gambit Declined setup through White's knight development.",
        "solution": ["d4", "d5", "c4", "e6", "Nc3", "Nf6", "Bg5", "Be7", "e3", "O-O", "Nf3"],
    },
]

MIDDLEGAME = [
    {
        "unit": "Middlegame", "id": "middlegame_plans", "title": "Middlegame plans: structure, targets, and activity",
        "summary": "Build a plan from pawn structure, open files, weak squares, and piece activity.",
        "text": """The middlegame begins when the opening pieces are developed and plans become concrete. There is no single move that signals the phase. A good plan connects pieces to a target, improves the worst-placed piece, or changes the pawn structure in your favor. Before choosing a plan, identify the pawn structure, king safety, open files, weak squares, and possible pawn breaks. Avoid making unrelated moves that do not improve your position or answer a threat.

A pawn break is an advance or exchange that challenges the opponent's structure and opens lines. If the center is closed, a break may be necessary to activate bishops and rooks. If the center is open, king safety and development become urgent. A minority attack advances fewer pawns against a larger group to create a weakness. A space advantage restricts enemy pieces but can leave targets behind. Each plan has a cost, so calculate the opponent's counterplay before committing pawns.

Piece activity means useful influence, not simply how far a piece has moved. A rook on an open file can pressure a weakness. A knight on a protected outpost can restrict the opponent. A bishop may be strong when its diagonal reaches a target. If one piece has no useful role, improve it before launching an attack. Doubled rooks, queen-and-bishop batteries, and coordinated knights show how pieces support one another. An attack with only one piece is often easy to repel.

Weaknesses include isolated or backward pawns, squares that cannot be defended by a pawn, and an exposed king. Do not attack a weakness if the opponent can exchange it away or create a stronger threat. Sometimes the best plan is prophylaxis: prevent the opponent's intended pawn break or piece activity. Ask what the opponent would play if given a free move, then make that plan harder while improving your own position.

The practice line develops both knights and then opens the center with d4. Notice how exchanges create files and diagonals. This move is a pawn break, not a forced win. After each position, say the plan in one sentence: improve the rook, attack the weak pawn, or prepare a break. This habit turns a general strategic idea into a sequence you can evaluate and revise.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop both knights, then open the center with the d-pawn break.",
        "solution": ["e4", "e5", "Nf3", "Nc6", "d4"],
    },
    {
        "unit": "Middlegame", "id": "calculation_and_candidates", "title": "Calculation: candidate moves and variations",
        "summary": "Compare forcing moves, examine the opponent's best reply, and evaluate the result.",
        "text": """Calculation examines legal move sequences and judges the position at their end. It is not guessing a long line. Begin with forcing moves: checks, captures, and direct threats. These limit the opponent's choices and are easier to calculate than quiet moves. Then consider improving moves such as developing a piece, defending a weakness, or creating a pawn break. A candidate move is a serious option you intend to compare, not every legal move on the board.

For each candidate, imagine the opponent's strongest reply. Do not choose a line because it contains the response you hope to see. If you give check, list the legal king moves, captures of the checker, and possible blocks. If you capture, ask whether the opponent can recapture or create a stronger counter-threat. If you threaten the queen, look for a move that saves it with check or attacks your king. A forcing sequence matters only when you calculate the defenses that change the result.

Stop calculating when the position becomes quiet enough to evaluate. Ask who has material, king safety, active pieces, pawn weaknesses, and a useful plan. A line that wins a pawn but exposes your king may be worse than a quiet move. Avoid analyzing the same variation repeatedly; compare the key branch aloud or write it down. In time trouble, use a short safety scan: checks, captures, threats, hanging pieces, and king safety.

Calculation and evaluation are different. Calculation tells you what can happen; evaluation tells you whether the final position is favorable and why. Stockfish can show a line, but understanding the reason helps you remember the lesson. If the engine changes its preferred move at greater depth, inspect the tactical detail instead of treating the number as certainty. Good players balance forcing calculation with positional judgment.

The exercise line contains a central exchange and a queen recapture. Before each move, name the checks, captures, and threats. After Nc3, describe the position in one sentence: material, king safety, and piece activity. In your own games, compare two or three candidates and calculate the opponent's strongest reply for each instead of committing to the first attractive idea.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Calculate the central exchange line and develop after the queen recaptures.",
        "solution": ["e4", "d5", "exd5", "Qxd5", "Nc3"],
    },
]

TACTICS = [
    {
        "unit": "Tactics", "id": "discovered_check", "title": "Discovered check and double attack patterns",
        "summary": "Move a blocker to reveal a rook or bishop attack on the king.",
        "text": """A discovered check occurs when a piece moves away from a line and reveals check from a rook, bishop, or queen behind it. The moving piece may attack another target because the king must answer the revealed check. If the moving piece also checks, both pieces give check at once; this is double check. The opponent normally has to move the king because capturing one attacker or blocking one line cannot stop two separate attacks.

To find a discovered check, look for a line between a sliding piece and the enemy king that is blocked by one of your pieces. List the legal squares for the blocker. A useful move should reveal the attack and also threaten a target, escape an attack, or capture material. Not every discovered check wins: the king may move safely, capture a target, or counterattack. Calculate the king's replies before choosing the blocker's destination.

Discovered attacks also target a queen, rook, or loose piece instead of the king. The moving piece can create two threats that cannot both be answered. A discovery differs from a pin: a pin restricts a piece already on the line, while a discovery opens a line by moving the blocker. The ideas can combine if the new line attacks a pinned piece or king.

Before making the move, verify the whole line. No piece may remain between the rook and king after the blocker moves. The moving piece must land legally, and the king must truly be attacked. Then identify the opponent's strongest king move. A discovered check can look quiet because the moving piece does not itself give check; the rook or bishop behind it is the checker.

The practice position places a knight between a rook and the opposing king. Nc6 moves the knight away and opens the e-file, giving check. Trace the squares e1, e2 through e7, and e8 before and after the move. After solving, imagine possible king replies and note how a check limits choice. Square names make the geometry explicit even when the board's colors are hard to distinguish.""",
        "fen": "4k3/8/8/4N3/8/8/8/K3R3 w - - 0 1",
        "prompt": "Move the knight to reveal the rook's discovered check on the e-file.",
        "solution": ["Nc6+"],
    },
    {
        "unit": "Tactics", "id": "removing_defenders", "title": "Removing defenders, deflection, and overload",
        "summary": "Distract or capture a defender so a second target becomes vulnerable.",
        "text": """A defender protects a piece, square, or mating point. Removing the defender means capturing, exchanging, or distracting that piece so a second target becomes vulnerable. The target may be a queen, rook, pawn, or king's escape square. First identify which defender performs the important job and what happens if it disappears. A piece may be overloaded when it has more defensive jobs than it can perform.

Deflection forces a defender away from its post. A sacrifice can lure the king or queen to a square where it no longer protects a rook. A decoy lures an enemy piece onto a vulnerable square; attraction draws it toward a mating net. These tactics often combine with check because the opponent must respond immediately. A sacrifice is justified only if the sequence wins material, gives mate, or obtains a concrete positional benefit.

To calculate the tactic, list each defender's jobs. If a knight protects a mating square and a queen, attacking the knight with a forcing move may make it abandon one job. Then verify that the exposed target can actually be taken. The opponent may have an intermediate move, a counter-check, or an exchange that changes the order. Count attackers and defenders before and after each move rather than assuming the tactic works.

Defensive habits include protecting important pieces, noticing when one piece has too many duties, and challenging the attacker before a deflection is forced. A defender can sometimes be replaced by another piece, or the target can move. If you are attacked, do not automatically defend the target; seek a counter-threat that forces the attacker to respond.

The challenge revisits a forcing knight fork: Ne5+ checks the king while attacking the queen. The king must respond, allowing White to address the queen. Name both targets and calculate what may happen after the king moves. Although the board example is a fork, it demonstrates the broader principle that a forcing move can distract a defender from a second job. Apply this checklist to sacrifices and mating attacks in your own games.""",
        "fen": "8/5q2/6k1/8/2N5/8/8/4K3 w - - 0 1",
        "prompt": "Use a forcing check to distract the king while attacking the queen.",
        "solution": ["Ne5+"],
    },
    {
        "unit": "Tactics", "id": "zwischenzug_interference", "title": "Zwischenzug, interference, clearance, and counterattack",
        "summary": "Look for an in-between forcing move and tactics that interrupt a defender's line.",
        "text": """Zwischenzug means an in-between move. Instead of making an expected recapture immediately, a player inserts a forcing check, capture, or threat. The opponent must answer, and the position changes before the original exchange is resolved. A check may save a piece with tempo or improve the result of the trade. The move must be concrete: if the opponent can ignore it or answer with a stronger threat, the in-between move may simply lose time.

Interference interrupts the line between a defender and something it protects. A piece can be placed on that line, sometimes as a sacrifice, so that the defender can no longer support its target. Clearance is the opposite geometric idea: move one of your pieces away from a square or line so another piece can use it. A clearance sacrifice deliberately gives up material to vacate a key square. These tactics often create a discovered attack or open a mating line.

Counterattack is a defensive resource. When attacked, you may threaten the opponent's queen, king, or a more valuable target. The opponent may have to abandon the original attack. A counterattack is not automatically safe; compare the forcing moves on both sides. Checks, captures, and threats should be examined in order. If you are winning material, a simple retreat may be better than a flashy counter-tactic.

To recognize these patterns, visualize the lines before a move and after it. Identify what is blocking a rook, bishop, or queen. Ask whether an expected recapture can be delayed, whether a defender can be cut off, and whether a square must be vacated. Then calculate the opponent's strongest reply and assess the final position. The names help you remember the geometry, but the board and legal move sequence determine whether the tactic works.

The challenge plays a short central opening line and develops a bishop onto an active diagonal. Use the board to trace which lines are open and which remain blocked. It is a geometry exercise rather than a forced combination. After solving, return to a tactical position from your library and search specifically for an in-between check or a line that could be interrupted. This connects the pattern to practical game analysis.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Open the center and develop the bishop onto a clear diagonal.",
        "solution": ["e4", "e5", "Nf3", "Nc6", "Bb5"],
    },
]

ENDGAMES = [
    {
        "unit": "Endgames", "id": "lucena_philidor", "title": "Rook endings: Lucena bridge and Philidor defence",
        "summary": "Recognize a classic winning bridge and the defender's drawing setup.",
        "text": """The Lucena position is a winning method in a rook-and-pawn-versus-rook ending when the pawn has reached the seventh rank and the attacking king stands in front of it. The defending rook gives checks from the side. The attacking rook builds a bridge: it shields the king from checks so the pawn can advance and promote. The exact squares depend on the pawn file and king placement, so calculate checking distance instead of memorizing only a name. The method shows how the rook can protect its king while supporting promotion.

The Philidor position is a drawing setup for the defender. The defending king blocks the pawn's advance, while the rook controls the promotion rank or checks the attacking king from behind. When the attacking king approaches to support the pawn, the defender switches to rear checks and keeps enough distance to avoid attack. If the defender waits passively, the king may be driven away and the pawn can advance. Timing the rook's switch is essential.

In practical rook endings, activity comes first. The defending rook should give checks or attack pawns; the attacking rook should support the passer and cut off the enemy king. A rook behind a pawn can support it or attack it depending on which side owns the pawn. A king trapped in front of its own pawn can obstruct progress. If the position is not a textbook ending, these principles still identify useful candidates.

An extra pawn does not guarantee a win. The rook may sacrifice itself for the passer, the king may be cut off, or repeated checks may save the defender. Count the pawn's moves, check the king's shelter, and inspect whether the rook can reach the checking side. When ahead, improve the king and rook before pushing. When defending, remain active and aim for the blockade or rear-check setup.

This challenge introduces rook activity on an open line; it is not itself a Lucena diagram. Practice the rook's forcing check, then study the bridge and Philidor setups in saved-game positions. Use Stockfish to compare candidate rook moves, then explain the purpose: shelter, cutoff, support, or checking distance. The names are memory aids for methods, while the exact board determines whether they apply.""",
        "fen": "4k3/8/8/8/8/8/8/R3K3 w - - 0 1",
        "prompt": "Activate the rook with check on the open eighth rank.",
        "solution": ["Ra8+"],
    },
    {
        "unit": "Endgames", "id": "bishop_endgame_colors", "title": "Bishop endings: same and opposite colors",
        "summary": "Use square colors, bishop activity, and blockade plans to judge the ending.",
        "text": """A bishop can only move on the color complex where it began. A light-square bishop always stays on light squares; a dark-square bishop stays on dark squares. In a same-colored bishop ending, both bishops operate on the same complex and can challenge each other's squares. An active bishop may attack pawns and support a passer, while a blocked bishop can struggle behind its own pawns. The king can escort a pawn or help remove a blockade.

In opposite-colored bishop endings, the bishops cannot directly attack each other's controlled squares. A pure ending with only bishops and pawns often offers the weaker side good drawing chances by building a blockade on squares the opposing bishop cannot reach. This is not an automatic draw. Multiple passed pawns, an active king, or a distant weakness can change the result. With rooks or queens still present, opposite-colored bishops may increase attacking chances because one bishop controls squares the other cannot defend.

The bishop pair is valuable in open positions because the bishops cover both colors and can attack on opposite wings. If your opponent has one bishop, consider placing targets on both colors. If you have one bishop, open diagonals and avoid fixing all your pawns on the same color unless that structure serves a purpose. A bishop behind its own pawn chain may need a pawn break to become active. Before trading bishops, consider what ending and pawn structure will remain.

Technique relies on the king and bishop together. The king creates a second weakness while the bishop shifts between diagonals. If defending, keep the bishop active and use it to blockade from a distance; a passive bishop tied to one pawn can become overloaded. Check whether the passed pawn is on the bishop's color and whether the king can help. Color matters because the bishop cannot change which squares it controls.

The exercise develops a bishop to c4. Trace its diagonal and name the color of c4. The practice board announces coordinates, so color vision is not required. The position is an introduction rather than a full endgame; use the checklist with a saved bishop ending: color complex, targets, blocked pawns, king route, and possible passer.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop the bishop and trace its diagonal using square names.",
        "solution": ["e4", "e5", "Bc4", "Nc6"],
    },
    {
        "unit": "Endgames", "id": "knight_endgame_routes", "title": "Knight endings: outposts, blockades, and pawn races",
        "summary": "Coordinate king and knight and calculate whether a passer can be stopped.",
        "text": """Knight endings contain kings, knights, and pawns. A knight can jump over a blockade and reach either square color, but it may need several moves to cross the board. A distant passed pawn can be difficult to stop if the knight is far away. The king must help: it can approach the target, support its own passer, or create an outpost for the knight. Count tempi rather than assuming the knight can catch every pawn.

A knight outpost is a protected square in enemy territory that cannot be chased by a pawn. From it, the knight can attack pawns, block a file, and restrict the king. A knight placed directly in front of an enemy passer may be a strong blocker, especially if its king supports it. Before moving to an outpost, check whether a bishop or pawn can exchange the knight and whether the square is actually protected.

The knight's route is not a straight line. It alternates square colors with each move and may need to jump around a pawn chain. In a race, count how many moves the knight needs to reach the pawn, how many moves until promotion, whose turn it is, and whether a checking move gains time. A knight check can force the king away, but it may also let the pawn advance. Do not trade a knight automatically for a pawn if that knight is the only piece stopping promotion.

When attacking, create a passer on the wing farthest from the opposing king, then use the knight to control key squares. When defending, blockade and seek forks. A knight can attack two targets at once, but its own safety must be checked. An edge knight has fewer destinations and may struggle to return. A king on an active square can make the difference between a successful blockade and a lost race.

The challenge develops both knights toward the center. After Nf3 and Nc3, listen to the legal destinations and identify which central squares are controlled. Then apply the route checklist to a saved knight ending: target square, number of jumps, king support, pawn moves to promotion, and forcing checks. Each square has a name, making the route easy to describe aloud.""",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "prompt": "Develop both knights and notice how they control central squares.",
        "solution": ["Nf3", "d5", "Nc3"],
    },
    {
        "unit": "Endgames", "id": "rook_vs_minor", "title": "Rook against bishop or knight",
        "summary": "Compare open lines and activity with blockades, outposts, and fortress defense.",
        "text": """A rook against a bishop or knight is not decided by material labels alone. A rook is usually stronger when pawns stand on both wings, open files exist, and targets can be attacked from a distance. A bishop or knight can hold a position with a strong king, a secure blockade, and few weaknesses to defend. Passed pawns and king activity can outweigh the ordinary point values. First ask whether the rook can create a second weakness or cut off the opposing king.

Against a bishop, the rook may attack pawns on both colors or restrict the king. The bishop can defend one color complex and build a fortress, but it may become overloaded if targets are spread apart. Against a knight, the rook can use open lines and checks to drive the king away from the passer. The knight may defend a key square and fork the rook if it approaches carelessly. The rook should avoid giving the knight a tempo to attack it while a pawn advances.

If you have the rook, keep it active and look for checks, lateral attacks, and king cutoffs. Avoid trading all pawns if the minor piece can build an easy fortress. If you have the minor piece, centralize the king, protect key squares, and establish a blockade. A bishop attacks from a distance; a knight can occupy an outpost. If a passer appears, calculate whether it can be stopped before promotion and whether the rook can sacrifice itself for it.

These endings can be theoretically drawn, but practical defense is difficult. The defender may need to keep the king in front of a pawn or force a favorable exchange. The attacker may need to push the king away before advancing. Do not rely on a tablebase result without understanding the method. In practical play, checks and threats make the opponent solve concrete problems.

The challenge revisits rook activity on an open line. In a mixed ending, compare the rook's active squares with the minor piece's blockade squares. Name one immediate threat for each side, then calculate forcing moves. This avoids assuming that a rook always wins against a minor piece or that a fortress is always safe.""",
        "fen": "4k3/8/8/8/8/8/8/R3K3 w - - 0 1",
        "prompt": "Use the rook's long range to give check and restrict the king.",
        "solution": ["Ra8+"],
    },
]

TEACHER_CHECKS = {
    "opening_principles": """Teacher's worked review: After 1. e4 e5, White has occupied a central square and opened lines for the bishop and queen. Nf3 develops with an attack on e5; Nc6 adds support. Bc4 aims at f7 and prepares castling. In the Italian's central line, c3 supports d4. When Black captures on d4 and White recaptures with c-pawn, the bishop check on b4 can be blocked by Nc3. That knight move answers check and develops at once. This shows how to value a move by its purpose and its reply. If your opponent chooses another move, do not continue the line blindly. Check for a direct threat and adapt. Opening knowledge is a map: it helps you recognize plans, but the current board always decides the legal move.""",
    "ruy_lopez": """Teacher's worked review: Bb5 attacks the knight that supports e5. Black's a6 asks the bishop to declare its intention. Ba4 preserves the bishop and keeps pressure. Nf6 attacks e4, so White castles to secure the king and connect a rook. This line does not trap the knight or win a pawn by force. Black has many sound ways to maintain the center. On each move, name the piece under pressure and the pawn it supports. That distinction explains why the bishop's attack is indirect. If the knight moves, evaluate whether e5 is still protected. If White trades on c6, assess the resulting pawn structure and open lines. A positional target can remain useful for many moves without being tactically pinned.""",
    "queens_gambit_sicilian": """Teacher's comparison: The Queen's Gambit starts d4, d5, c4; White's c-pawn challenges the central d-pawn. In the declined line, e6 adds support and development follows. The Sicilian starts e4, c5; Black attacks d4 from the side. In its Open variation, White's d-pawn exchanges for the c-pawn, and the c-file becomes a long-term feature. The two openings create different pawn structures. In the Queen's Gambit, look for c-file play and a prepared e4 break. In the Sicilian, watch Black's queenside counterplay and White's central space. Say which files are open and which pawn breaks are possible. This compares plans without claiming that either opening is superior in every position.""",
    "middlegame_plans": """Teacher's planning exercise: After e4, e5, Nf3, Nc6, d4, the central d-pawn challenges the e5-pawn. Black must choose whether to capture, advance, or maintain the tension. Each choice changes lines for the pieces. If the center opens, rooks may use central files and kings may become less safe. If pawns lock, a flank break may be needed. Before playing a pawn break, ask which piece benefits from the opened line and whether the opponent can use it first. A plan should include a target and a sequence of improvements. For example: double rooks on the open file, attack a backward pawn, then create a second weakness. Plans are flexible; if the opponent changes the structure, reassess rather than following a script.""",
    "calculation_and_candidates": """Teacher's calculation review: The line e4, d5, exd5, Qxd5, Nc3 begins with a central challenge and an exchange. White's knight attacks the queen, so Black must respond to a threat. Before Nc3, verify whether White's pawn on e4 remains safe and whether the knight is protected. The candidate move is useful because it develops and gains tempo against the queen. In another position, list checks, captures, and threats for both sides. For each candidate, calculate the opponent's best reply, not the first reply you notice. Stop when the position becomes quiet, then evaluate material, king safety, activity, and pawn structure. A variation is only as sound as the defensive resources you considered.""",
    "discovered_check": """Teacher's board walkthrough: The white rook sits on e1, the white knight blocks on e5, and the black king is on e8. Before the move, the knight prevents the rook from checking along the e-file. Nc6 moves the blocker away. The squares e2, e3, e4, e5, e6, and e7 become clear, so the rook attacks the king. The knight itself does not give check; the rook does. This is why the move is a discovered check. If any piece remained on the e-file, the line would not be open. After the king responds, inspect what the knight attacks and whether another target is available. The check limits the defender's choice and can create a second threat.""",
    "removing_defenders": """Teacher's tactical review: Ne5+ attacks the king on g6 and the queen on f7. The king must answer check, so the queen is left exposed to the next move. This is a fork and a forcing distraction. In other positions, the same logic begins by asking what defends the queen, rook, or mating square. A defender with two jobs may be overloaded. Attack one job with check or a capture, then exploit the other. Before sacrificing, calculate the exact recapture and counter-check. If the target remains protected, the tactic may fail. Defense works by adding another defender, moving the target, or challenging the attacker. The exercise demonstrates the forcing principle; it does not mean every check wins a queen.""",
    "zwischenzug_interference": """Teacher's geometry review: A sliding piece attacks along a line only when every square between it and the target is clear. A blocker can hide that attack. Moving the blocker away is clearance; placing a piece on an enemy line can be interference. A zwischenzug changes the expected move order with a forcing check, capture, or threat. For each candidate, identify which line opens or closes and who benefits. The practice line opens the center and places a bishop on a long diagonal. Trace the bishop's route using coordinates. Then imagine how a blocking move would change that line. The opening line is a geometric demonstration rather than a forced tactical win. In a real position, calculate the opponent's response before calling a move an interference tactic.""",
    "lucena_philidor": """Teacher's endgame review: In Lucena, the attacking king shelters in front of its pawn while the rook builds a bridge against side checks. In Philidor, the defending king blocks the pawn and the rook controls the promotion rank; once the attacking king advances, rear checks can hold the draw. These are different roles for the same rook. In the practice position Ra8+ is simply a rook activity exercise, not a complete textbook ending. A real rook ending needs a board with a pawn on the seventh rank and both kings placed correctly. When you import one, compare the rook's checking distance and whether the king can hide. If checks stop, ask whether the rook can still reach the pawn. The names describe plans; precise squares decide the result.""",
    "bishop_endgame_colors": """Teacher's color-complex review: The bishop on c4 remains on light-colored squares for its whole life. It controls the diagonal c4-d5-e6-f7 and cannot attack a pawn on a dark square unless another piece helps. In an opposite-colored bishop ending, the two bishops cannot directly challenge one another's squares. A pawn blockade can therefore be durable. In a same-colored ending, the bishops can contest common squares, and an active king may support a passer. Always include rooks and queens in your evaluation: opposite bishops can be drawish in a pure ending but dangerous in a middlegame attack. Say the target square names rather than relying on visual color. Then decide whether to open a diagonal, trade bishops, or create a second weakness.""",
    "knight_endgame_routes": """Teacher's route exercise: After Nf3, the knight attacks e5 and g5. Nc3 adds control to central squares. In an ending, choose a destination first, then trace the knight's jumps to reach it. It cannot move like a rook, and each jump changes square color. Compare the number of knight moves with the pawn's distance to promotion. The king may shorten the route by stopping the passer or supporting a blockade. A protected outpost is valuable because a pawn cannot chase the knight away. If the knight is on the edge, count whether it can return in time. This is a tempo calculation: every move matters, including whose turn it is. Use coordinates to describe each step clearly.""",
    "rook_vs_minor": """Teacher's material review: A rook can attack targets on both wings and give long-distance checks. A bishop can defend one color complex; a knight can blockade or fork. The rook's practical advantage grows when open files and multiple targets exist. The minor piece's drawing chances grow when the king is active and the passer is blocked. In the exercise, Ra8+ uses an open rank to force a king response; in a real ending, that check must also serve a plan. Ask whether the rook can cut off the king, whether the minor piece can establish a fortress, and whether pawns can be exchanged into a favorable ending. Material points are only a starting estimate. Activity, king safety, and pawn races determine the practical result.""",
}

