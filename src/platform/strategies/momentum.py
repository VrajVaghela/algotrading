"""Momentum signals at their observation event, never fill prices."""


def opening_momentum(opening, prior_high, prior_low, sigma, allow_short):
    if opening > prior_high * (1 + 0.1 * sigma):
        return 1
    if allow_short and opening < prior_low * (1 - 0.1 * sigma):
        return -1
    return 0
