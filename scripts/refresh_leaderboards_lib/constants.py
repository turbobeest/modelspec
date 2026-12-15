"""Board URL constants, templates, and observation source URL mappings."""

from __future__ import annotations

from scripts import model_160_evidence as readers
from .models import MTEB_BOARDS

#: The Terminal-Bench board the declaration reads: the page's own name and title
#: (MODEL-493-F). A page that changes version at this address fails the board.
#: Boards whose first row for a card is held: an ``add_missing`` run (a release signal for
#: a new model) files nothing on them unless the caller passes ``release_held_boards=True``.
#: Held boards: none since 2026-11-17, MODEL-493; add a board here to hold its first rows
#: until the owner is told.
FIRST_ROW_BOARDS_HELD: frozenset[str] = frozenset()
TBENCH_URL = "https://www.tbench.ai/"
TBENCH_NAME = "4-1-0"
TBENCH_TITLE = "Terminal-Bench 4.1"
#: What a refreshed Terminal-Bench 4.0 board row stored: percent, the benchmark's own
#: board, the version, and the unregistered agent harness. Effort and agent come from the row.
TBENCH_ROW = {"unit": "percent", "source_kind": "benchmark_author",
              "benchmark_version": TBENCH_TITLE, "harness": "unregistered"}


#: site marks its final-answer and proof competitions deprecated; these still run.
MATHARENA_BOARDS = {
    "brokenarxiv": ("model-233-matharena-brokenarxiv",
                    "https://matharena.ai/competition_tables/overall--brokenarxiv"),
    "arxivmath": ("model-233-matharena-arxivmath",
                  "https://matharena.ai/competition_tables/overall--arxivmath"),
}
#: AIME 2025 uses ``project_matharena``. That projector's row has no date column.
MATHARENA_AIME_2025_URL = "https://matharena.ai/competition_tables/aime--aime_2025"
HLE_URL = "https://labs.scale.com/leaderboard/humanitys_last_exam"
DEEPSWE_CARD_URL = "https://deepswe.datacurve.ai/"
#: Card source URLs whose refresher projector puts none of ``_SOURCE_DATE_KEYS``
#: on a row. ``source_publishes_row_date`` is membership in this set. A blank
#: date that ``document`` drops does not move the URL into this set: an empty
#: Epoch ``Started at`` stays a dated projector. Read from each
#: projector's row dict: ``project_metr``, ``project_mteb``,
#: ``project_matharena``, ``project_cursorbench``, ``project_deepswe``,
#: ``project_vending``, ``project_frontiercode`` and ``_project_frontiercode``,
#: ``project_osworld`` and ``_project_osworld``, ``_project_scale_hle``.
#: Arena, Epoch, Terminal-Bench, Scale SWE-bench Pro, Finance Benchmark,
#: SWE-bench and tau-bench each emit ``date`` or ``leaderboard_publish_date``.
_OBSERVATION_SOURCE_URLS = frozenset({
    readers.METR_URL,
    *(board[1] for board in MTEB_BOARDS),
    readers.MATHARENA_URL,
    MATHARENA_AIME_2025_URL,
    *(url for _, url in MATHARENA_BOARDS.values()),
    readers.CURSOR_URL,
    readers.DEEPSWE_URL,
    DEEPSWE_CARD_URL,
    readers.VENDING_URL,
    readers.FRONTIERCODE_URL,
    readers.OSWORLD_URL,
    HLE_URL,
})


FINBENCH_URL = "https://finbenchmark.ai/"
