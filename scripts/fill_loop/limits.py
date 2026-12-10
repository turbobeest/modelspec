"""The fill loop's limits. Constants only: nothing here is read from the environment, a file or an argument."""

SEARCH_CHARGE = 2  # credits one search costs
MAX_CREDITS_PER_RUN = 40  # credits one run may spend
MAX_CREDITS_PER_MONTH = 400  # credits all runs of a calendar month may spend
MIN_BALANCE = 500  # the account balance below which a run does not start
SEARCH_RESULTS = 8  # results asked of one search
SEARCH_TIMEOUT_SECONDS = 120  # seconds one search may take
MAX_RUN_SECONDS = 5400  # seconds one run may take
MAX_PAGES_PER_RUNG = 3  # addresses kept for one rung of one model
SEARCH_MAX_AGE_DAYS = 90  # days a recorded search stands before the rung is searched again
