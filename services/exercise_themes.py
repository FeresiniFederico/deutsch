"""Themes for the traduzione exercise (Federico, 2026-12-29).

The exercise no longer forces sampled word-list entries into
the text (that produced word salad). Instead the prompt gets
the lesson titles of the user's level as the topics covered
and one theme from this list: the morning exercise rotates
deterministically by date, on-demand exercises pick at random
so repeated taps vary.

The themes are deliberately broad and generic (Federico,
2026-12-29): a specific setting such as "fare la spesa al
mercato" scripts the same scene every time, while a broad
theme such as "un evento storico" leaves the model free to
pick a different concrete angle on each generation. The
prompt tells it to choose one specific aspect of the theme
and build a single coherent situation around it.
"""
import random
from datetime import date

EXERCISE_THEMES = (
    "un evento storico",
    "una discussione su un tema di attualità",
    "scienza e tecnologia",
    "la società e i cambiamenti sociali",
    "cultura e tradizioni",
    "economia e denaro",
    "ambiente e clima",
    "salute e benessere",
    "educazione e scuola",
    "il lavoro e il suo futuro",
    "la città e la vita urbana",
    "viaggi e paesi del mondo",
    "sport",
    "arte",
    "filosofia ed etica",
    "famiglia e relazioni",
    "cibo e cucina",
    "natura e animali",
    "media e informazione",
    "sogni e progetti per il futuro",
)


def theme_for_date(day) -> str:
    """Deterministic daily rotation over the 20 themes."""
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return EXERCISE_THEMES[day.toordinal() % len(EXERCISE_THEMES)]


def random_theme(rng: random.Random | None = None) -> str:
    """Random theme for on-demand exercises."""
    return (rng or random).choice(EXERCISE_THEMES)
