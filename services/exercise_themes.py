"""Themes for the traduzione exercise (Federico, 2026-12-29).

The exercise no longer forces sampled word-list entries into
the text (that produced word salad). Instead the prompt gets
the lesson titles of the user's level as the topics covered
and one theme from this list: the morning exercise rotates
deterministically by date, on-demand exercises pick at random
so repeated taps vary.
"""
import random
from datetime import date

EXERCISE_THEMES = (
    "la routine del mattino e la colazione",
    "una giornata di lavoro in ufficio",
    "fare la spesa al mercato",
    "cucinare una cena per gli amici",
    "un viaggio in treno verso un'altra città",
    "il tempo atmosferico e i piani per il fine settimana",
    "la casa: stanze, mobili e piccoli lavori",
    "la famiglia e una visita ai genitori",
    "lo sport e una passeggiata in montagna",
    "dal medico: salute e appuntamenti",
    "al ristorante con un amico",
    "la scuola e un corso serale",
    "comprare vestiti in un negozio",
    "un compleanno e i regali",
    "le vacanze al mare o in un paese straniero",
    "i mezzi di trasporto in città",
    "un hobby: musica, lettura o giardinaggio",
    "telefonare per prenotare o chiedere informazioni",
    "il quartiere: vicini, negozi e strade",
    "progetti per il futuro e desideri",
)


def theme_for_date(day) -> str:
    """Deterministic daily rotation over the 20 themes."""
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return EXERCISE_THEMES[day.toordinal() % len(EXERCISE_THEMES)]


def random_theme(rng: random.Random | None = None) -> str:
    """Random theme for on-demand exercises."""
    return (rng or random).choice(EXERCISE_THEMES)
