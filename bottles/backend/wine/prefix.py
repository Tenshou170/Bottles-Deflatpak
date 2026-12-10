from pathlib import Path

from bottles.backend.utils.steam import SteamUtils


class PrefixLayout:
    def __init__(self, bottle_path: str | Path):
        self.bottle_path = Path(bottle_path)

    @classmethod
    def for_runner(
        cls, bottle_path: str | Path, runner_path: str
    ) -> "PrefixLayout":
        if SteamUtils.is_proton(runner_path):
            return ProtonPrefixLayout(bottle_path)
        return WinePrefixLayout(bottle_path)

    @property
    def prefix_path(self) -> Path:
        return self.bottle_path

    @property
    def is_proton(self) -> bool:
        return False

    @property
    def profile_user(self) -> str | None:
        return None

    def prepare(self) -> Path:
        return self.prefix_path

    def after_template(self) -> Path:
        return self.prefix_path


class WinePrefixLayout(PrefixLayout):
    pass


class ProtonPrefixLayout(PrefixLayout):
    @property
    def is_proton(self) -> bool:
        return True

    @property
    def prefix_path(self) -> Path:
        return self.bottle_path / "pfx"

    @property
    def profile_user(self) -> str | None:
        return "steamuser"

    def prepare(self) -> Path:
        return SteamUtils.prepare_proton_prefix(self.bottle_path)

    def after_template(self) -> Path:
        return SteamUtils.prepare_proton_prefix(self.bottle_path)
