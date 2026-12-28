"""Dec 28 2026: Zerodha's live OI is a 32-bit number, so above 4,294,967,295 it starts again from 0 (Vodafone Idea futures, 20 Nov and
Dec 2026: 4,291,686,125 became 39,599,204). The true value divides exactly by the lot size and the wrapped one does not."""
WRAP = 2 ** 32


def true_oi(oi, lot):
    """OI with the lost 2^32 put back. Only for very large lots (IDEA: 36,125+), where a chance match is practically impossible."""
    oi, lot = int(oi or 0), int(lot or 0)
    return oi + WRAP if lot >= 10000 and oi % lot and (oi + WRAP) % lot == 0 else oi
