"""Game adapters: one module per game, each registering its rule cards and its adapter."""


def load_all() -> None:
    from apps.skills.games import breakthrough, chess, israelis  # noqa: F401
