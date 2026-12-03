"""Confirm Azure's displayed USD prices against its selected-region metadata."""

from typing import Any


_SELECTED_PRICES_READY = r"""() => {
    const regions = document.querySelectorAll('#region-selector');
    const currencies = document.querySelectorAll('#currency-selector');
    if (regions.length !== 1 || currencies.length !== 1 ||
        regions[0].value !== 'us-east' || currencies[0].value !== 'usd') return false;
    const region = regions[0].value;
    for (const label of ['GPT-6 Series', 'GPT-5.6 Series', 'GPT 5.4 Series']) {
        const tables = document.querySelectorAll(`table[aria-label="${label}"]`);
        if (tables.length !== 1) return false;
        const prices = tables[0].querySelectorAll('tbody .price-data');
        if (!prices.length) return false;
        let confirmed = 0;
        for (const price of prices) {
            let amounts;
            try {
                amounts = JSON.parse(price.getAttribute('data-amount'))?.regional;
            } catch {
                return false;
            }
            if (!amounts || typeof amounts !== 'object' || Array.isArray(amounts)) return false;
            if (!Object.hasOwn(amounts, region)) {
                // A deployment not sold in the selected region shows exactly "N/A" and
                // no price value (MODEL-590). Any other text fails closed.
                if (price.querySelectorAll('.price-value').length !== 0 ||
                    price.textContent.trim() !== 'N/A') return false;
                continue;
            }
            const expected = amounts[region];
            if (typeof expected !== 'number' || !Number.isFinite(expected) || expected < 0)
                return false;
            const precision = price.getAttribute('data-decimals') ?? '4';
            if (!/^\d{1,2}$/.test(precision) || Number(precision) > 20) return false;
            const scale = 10 ** Number(precision);
            // Azure's pricing-layout formatter rounds upward after removing floating-point noise.
            const formatted = Math.ceil(Number((expected * scale).toPrecision(15))) / scale;
            if (!Number.isFinite(formatted)) return false;
            const values = price.querySelectorAll('.price-value');
            if (values.length !== 1) return false;
            const displayed = values[0].textContent.trim();
            if (!/^\$(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$/.test(displayed)) return false;
            if (Number(displayed.slice(1).replaceAll(',', '')) !== formatted) return false;
            confirmed += 1;
        }
        // A table must still show at least one confirmed price for the region.
        if (!confirmed) return false;
    }
    return true;
}"""


def wait_for_selected_prices(page: Any, timeout: float) -> None:
    """Wait within the recipe's remaining budget; unknown table shapes fail closed."""
    page.wait_for_function(_SELECTED_PRICES_READY, timeout=timeout * 1000)
